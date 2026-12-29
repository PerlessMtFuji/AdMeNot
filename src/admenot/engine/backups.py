"""Kopie APK usuniętych aplikacji: zajętość i sprzątanie (spec 2026-12-29 §2).

Znamy tylko katalogi, do których odwołuje się dziennik: folder kopii może być współdzielony z innym
komputerem. Kopię usuwamy, gdy jej aplikacja jest rozliczona w każdym zleceniu, które z niej korzysta.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from admenot.engine.actions.backup import COMPLETE
from admenot.engine.journal.db import BackupRef, Journal
from admenot.engine.oplock import DeviceBusy, device_lock

BackupState = Literal["present", "gone", "unknown"]
TRASH_PREFIX = ".del-"


@dataclass(frozen=True)
class BackupUsage:
    count: int
    size_bytes: int
    removable: int  # tyle z nich można usunąć teraz
    removable_bytes: int


@dataclass(frozen=True)
class Cleared:
    deleted: int
    freed_bytes: int
    kept: int  # zostały mimo sprzątania: nierozliczona aplikacja, otwarty plik albo zajęty telefon


def backup_state(path: Path) -> BackupState:
    """`gone` tylko wtedy, gdy widać folder telefonu: bez niego dysk może być odłączony."""
    if path.is_dir():
        return "present"
    return "gone" if path.parent.parent.is_dir() else "unknown"


def _is_dir_within(path: Path, wait: float) -> bool:
    """`is_dir`, na które czekamy najwyżej `wait` sekund; bez odpowiedzi folder uznajemy za niedostępny."""
    found: list[bool] = []
    thread = threading.Thread(target=lambda: found.append(path.is_dir()), daemon=True, name="admenot-backup-dir")
    thread.start()
    thread.join(wait)
    return bool(found and found[0])


def backup_states(wait: float | None = None) -> Callable[[Path], BackupState]:
    """`backup_state` dla wielu kopii naraz: folder telefonu sprawdzany raz, bo każde pytanie
    niedostępnego zasobu sieciowego trwa sekundy. `wait`: tyle sekund czekamy łącznie na wszystkie foldery."""
    phones: dict[Path, bool] = {}
    left = wait

    def state(path: Path) -> BackupState:
        nonlocal left
        phone = path.parent.parent
        if phone not in phones:
            if left is None:
                phones[phone] = phone.is_dir()
            else:
                start = time.monotonic()
                phones[phone] = _is_dir_within(phone, left)
                left = max(0.0, left - (time.monotonic() - start))
        return backup_state(path) if phones[phone] else "unknown"

    return state


def _is_backup(path: Path, package: str) -> bool:
    return path.is_dir() and path.parent.name == package and (path / COMPLETE).is_file()


def _size(path: Path) -> int:
    total = 0
    for file in path.rglob("*"):
        with contextlib.suppress(OSError):
            total += file.stat().st_size if file.is_file() else 0
    return total


def _trash(path: Path) -> Path:
    return path.with_name(TRASH_PREFIX + path.name)


def remove_backup(path: Path, package: str) -> bool:
    """Usuwa kopię w całości albo wcale: najpierw zmiana nazwy, która nie udaje się przy otwartym pliku."""
    if path.parent.name != package:
        return False
    trash = _trash(path)
    shutil.rmtree(trash, ignore_errors=True)  # resztka po przerwanym usuwaniu
    if not _is_backup(path, package):
        return False
    try:
        path.rename(trash)
    except OSError:
        return False
    shutil.rmtree(trash, ignore_errors=True)
    return True


def _by_directory(journal: Journal) -> dict[str, list[BackupRef]]:
    found: dict[str, list[BackupRef]] = defaultdict(list)
    for ref in journal.backup_refs():
        found[os.path.normcase(os.path.normpath(ref.dir))].append(ref)
    return found


def _settled(refs: list[BackupRef]) -> bool:
    return all(ref.settled for ref in refs)


def usage(journal: Journal) -> BackupUsage:
    count = size = removable = removable_bytes = 0
    state = backup_states()
    for refs in _by_directory(journal).values():
        path = Path(refs[0].dir)
        if state(path) != "present" or not _is_backup(path, refs[0].package):
            continue
        bytes_ = _size(path)
        count, size = count + 1, size + bytes_
        if _settled(refs):
            removable, removable_bytes = removable + 1, removable_bytes + bytes_
    return BackupUsage(count, size, removable, removable_bytes)


def clear(journal: Journal, *, before: datetime | None = None, order_id: int | None = None,
          on_error: Callable[[Exception], None] | None = None) -> Cleared:
    """Usuwa kopie rozliczonych aplikacji. `before`: wszystkie zlecenia kopii muszą być starsze (młodsze nie
    liczą się do `kept`); `order_id`: tylko kopie tego zlecenia. Nie wołać pod blokadą telefonu."""
    groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
    deleted = freed = kept = 0
    state = backup_states()
    for key, refs in _by_directory(journal).items():
        if order_id is not None and all(ref.order_id != order_id for ref in refs):
            continue
        if before is not None and any(ref.created_at >= before for ref in refs):
            continue
        path = Path(refs[0].dir)
        if state(path) == "gone" and path.parent.name == refs[0].package:
            shutil.rmtree(_trash(path), ignore_errors=True)  # program zamknięto w trakcie usuwania
            continue
        if state(path) != "present" or not _is_backup(path, refs[0].package):
            continue
        if _settled(refs):
            groups[tuple(sorted({ref.serial for ref in refs}))].append(key)
        else:
            kept += 1
    for serials, keys in groups.items():
        left = len(keys)
        try:
            with contextlib.ExitStack() as locks:
                for serial in serials:
                    locks.enter_context(device_lock(journal.path, serial))
                fresh = _by_directory(journal)  # pod blokadą: ktoś mógł zacząć cofanie
                for key in keys:
                    refs = fresh.get(key, [])
                    if not refs or not _settled(refs):
                        continue
                    if before is not None and any(ref.created_at >= before for ref in refs):
                        left -= 1  # w międzyczasie skończyła się nowa naprawa: kopia jest za młoda
                        continue
                    path = Path(refs[0].dir)
                    try:
                        size = _size(path)
                        if remove_backup(path, refs[0].package):
                            deleted, freed, left = deleted + 1, freed + size, left - 1
                    except Exception as exc:  # noqa: BLE001 — jedna kopia nie zatrzymuje sprzątania
                        if on_error is not None:
                            on_error(exc)
        except DeviceBusy:
            pass
        kept += left
    return Cleared(deleted, freed, kept)
