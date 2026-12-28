"""Ustawienia programu: %LOCALAPPDATA%\\AdMeNot\\settings.json (spec §9.2 ekran 6, §9.3, §11).

`Settings` to klucze ekranu ustawień (`KEYS`), `ServiceInfo` to sekcja `service` (dane serwisu
do protokołu). Każdy zapis zmienia tylko swoją część pliku, reszta zostaje.
Uszkodzony plik nie blokuje startu: wartości domyślne, a zły plik zostaje jako `.bad`.
Plik ma pole `schema` (brak = 0). `MIGRATIONS[i]` podnosi dane z wersji i do i+1; odczyt stosuje
brakujące migracje w pamięci, zapis zapisuje wynik z `schema = len(MIGRATIONS)`. Pliku z nowszej
wersji programu nie nadpisujemy (`SettingsTooNew`) — tak jak dziennik (`journal/db.py`).
"""

from __future__ import annotations

import json
import locale
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from admenot.engine.oplock import try_lock, unlock
from admenot.engine.paths import data_dir, reports_dir, settings_path

LANGS = ("pl", "en")
MODES = ("simple", "expert")
THEMES = ("system", "light", "dark")
SELECT_LEVELS = ("silence", "disable", "remove")  # poziomy akcji (actions/planner.LEVELS)
APK_MODES = ("ask", "full", "manual")  # co po szybkim skanie: pytać, pełna analiza APK, tryb ręczny
RETENTION_DAYS = (30, 60, 90, 180, 365)  # okres przechowywania zleceń do wyboru; None = nie usuwaj
BACKUP_KEEP_CHOICES = (0, 7, 30)  # dni trzymania kopii usuniętych aplikacji; 0 = do końca naprawy, None = razem ze zleceniem
DEFAULT_RETENTION_DAYS = 60  # RODO: domyślnie ograniczone przechowywanie danych klientów
TRANSFER_KEEP_DAYS = (3, 7, 14, 30)  # jak długo trzymać kopie przeniesionych danych
DEST_MODES = ("last", "fixed", "ask")  # folder docelowy kopii z eksploratora: ostatni, stały, pytaj
FOOTER_MAX = 500  # znaków w stopce protokołu
TRANSFER_ROOTS_MAX = 20
KEYS = ("lang", "mode", "adb_path", "backups_dir", "report_pdf_dir", "theme", "mirror_auto", "explorer_view", "explorer_peek",
        "apk_cache_limit_gb", "apk_cache_clear_after_repair", "select_level",
        "check_updates", "dismissed_update", "last_run_version", "retention_days",
        "apk_mode_default", "transfers_dir", "transfer_keep_days", "transfer_apps_default", "verify_copies",
        "explorer_hidden", "explorer_dest_mode", "explorer_dest_fixed", "report_open",
        "backup_keep_days", "report_compact")
# Klucze zmieniane tylko przez dedykowane funkcje (ostrzeżenie, zgody telemetrii), nigdy z ekranu
# ustawień: UI nie może podstawić własnego ID instalacji ani „zaakceptować” ostrzeżenia bokiem.
INTERNAL_KEYS = ("welcome_version", "welcome_at", "telemetry", "telemetry_packages",
                 "telemetry_id", "telemetry_at", "telemetry_start_day",
                 "donate_count", "donate_shown_at", "donate_off", "explorer_dest", "explorer_recents",
                 "transfer_roots")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LOGO_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".svg": "image/svg+xml",
}
MAX_LOGO_BYTES = 1_000_000
SCHEMA_KEY = "schema"
EXPLORER_RECENT_MAX = 8  # „Ostatnio” w eksploratorze plików (na telefon)
EXPLORER_RECENT_PHONES = 20  # tylu telefonów „Ostatnio” pamiętamy; najdawniej używany wypada


def _v1(data: dict[str, Any]) -> dict[str, Any]:
    return data  # wersja 1 = format sprzed wersjonowania


# Tylko dopisujemy na końcu — nigdy nie zmieniamy ani nie usuwamy istniejących migracji.
MIGRATIONS: tuple[Callable[[dict[str, Any]], dict[str, Any]], ...] = (_v1,)


class SettingsTooNew(Exception):
    def __init__(self, found: int, known: int) -> None:
        super().__init__(f"Ustawienia pochodzą z nowszej wersji AdMeNot (schemat {found}, "
                         f"ten program zna {known}) — zaktualizuj program.")
        self.found = found
        self.known = known


@dataclass(frozen=True)
class Settings:
    lang: str | None = None  # None = jeszcze nie wybrany (pierwsze uruchomienie)
    mode: str = "simple"
    adb_path: str | None = None
    backups_dir: str | None = None
    report_pdf_dir: str | None = None  # None = katalog reports w danych programu (report/files.py)
    theme: str = "system"
    mirror_auto: bool = False
    apk_cache_limit_gb: int = 10  # górna granica; działa tyle, ile mieści dysk (apk/cache.py)
    apk_cache_clear_after_repair: bool = False
    select_level: str = "silence"  # akcja po zaznaczeniu aplikacji, dla której silnik nic nie proponuje
    apk_mode_default: str = "ask"  # tryb po szybkim skanie (spec trybu ręcznego §5.4)
    check_updates: bool = True  # wyłączone = zero zapytań o aktualizacje (spec aktualizacji §4.3)
    dismissed_update: str | None = None  # wersja ukryta krzyżykiem na banerze
    last_run_version: str | None = None  # komunikat „Zaktualizowano” po zmianie wersji
    retention_days: int | None = DEFAULT_RETENTION_DAYS  # starsze zlecenia usuwa engine.retention przy starcie okna
    welcome_version: int | None = None  # zaakceptowana wersja ostrzeżenia (welcome.WELCOME_VERSION)
    welcome_at: str | None = None
    telemetry: bool = False  # zgoda na statystyki (spec kroku H §4)
    telemetry_packages: bool = False  # osobna zgoda na nazwy pakietów
    telemetry_id: str | None = None  # UUIDv4 instalacji; istnieje tylko przy telemetry=True
    telemetry_at: str | None = None
    telemetry_start_day: str | None = None  # dzień (UTC) ostatniego zdarzenia „start”
    donate_count: int = 0  # udane zlecenia od ostatniego przypomnienia o wsparciu (spec kroku J §4)
    donate_shown_at: str | None = None  # dzień (lokalny) ostatniego przypomnienia
    donate_off: bool = False  # „Już wspieram, nie pokazuj więcej”
    explorer_dest: str | None = None  # eksplorator: ostatni folder docelowy na komputerze
    explorer_view: str | None = None  # None: domyślny dla miejsca, potem jawny wybór użytkownika
    explorer_peek: bool = True  # eksplorator: podgląd pliku w dymku po najechaniu
    # eksplorator: numer seryjny telefonu → jego ostatnie foldery (kolejność: najdawniej używany telefon
    # pierwszy). Stary klucz `explorer_recent` (jedna lista dla wszystkich telefonów) jest pomijany przy
    # odczycie — nazwy folderów poprzedniego klienta nie trafią do „Ostatnio” innego telefonu.
    explorer_recents: dict[str, list[str]] = field(default_factory=dict)
    transfers_dir: str | None = None  # None = katalog transfers w danych programu
    # wszystkie foldery, w których kiedykolwiek leżały kopie (po zmianie `transfers_dir` stare dalej widać)
    transfer_roots: list[str] = field(default_factory=list)
    transfer_keep_days: int = 7
    transfer_apps_default: bool = True
    verify_copies: bool = False
    explorer_hidden: bool = False
    explorer_dest_mode: str = "last"
    explorer_dest_fixed: str | None = None
    report_open: bool = True
    report_compact: bool = True  # protokół i raport przeniesienia na jednej stronie A4
    backup_keep_days: int | None = None  # kopie APK usuniętych aplikacji (engine/backups.py)


@dataclass(frozen=True)
class ServiceInfo:
    name: str | None = None
    address: str | None = None
    phone: str | None = None
    logo: Path | None = None
    email: str | None = None
    nip: str | None = None
    website: str | None = None
    technician: str | None = None
    footer: str | None = None


class LogoError(ValueError):
    def __init__(self, key: str) -> None:  # missing | type | size
        super().__init__(key)
        self.key = key


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        try:
            shutil.copyfile(path, path.with_name(path.name + ".bad"))
        except OSError:
            pass
        return {}
    return data


def write_atomic(path: Path, text: str) -> None:
    """Zapis przez unikalny plik tymczasowy w tym samym katalogu i `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write(path: Path, data: dict[str, Any]) -> None:
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


_LOCK_WAIT = 10.0
_local = threading.local()
_thread_lock = threading.RLock()


@contextmanager
def settings_transaction(path: Path | None = None) -> Iterator[None]:
    """Odczyt i zapis ustawień bez przeplotu z innym wątkiem lub procesem (audyt 2026-10-11,
    PRIV-01): zapis motywu ze starej migawki nie może przywrócić cofniętej zgody na statystyki.
    Zagnieżdżone wywołania w tym samym wątku korzystają z już trzymanej blokady."""
    path = path or settings_path()
    with _thread_lock:
        depth = getattr(_local, "depth", 0)
        if depth:
            _local.depth = depth + 1
            try:
                yield
            finally:
                _local.depth = depth
            return
        lock = path.with_name(path.name + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + _LOCK_WAIT
            while not try_lock(fd):
                if time.monotonic() > deadline:
                    raise TimeoutError(f"settings locked: {lock}")
                time.sleep(0.02)
            _local.depth = 1
            try:
                yield
            finally:
                _local.depth = 0
                unlock(fd)
        finally:
            os.close(fd)


def _schema(data: dict[str, Any]) -> int:
    value = data.get(SCHEMA_KEY, 0)
    valid = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if valid else 0


def _load(path: Path) -> dict[str, Any]:
    """Dane po brakujących migracjach; plik z nowszej wersji czytamy bez zmian (znane klucze)."""
    data = _read(path)
    for step in MIGRATIONS[_schema(data):]:
        data = step(data)
    return data


def check_writable(path: Path | None = None) -> None:
    """SettingsTooNew, gdy plik pochodzi z nowszej wersji programu (zapis by go zepsuł)."""
    found = _schema(_read(path or settings_path()))
    if found > len(MIGRATIONS):
        raise SettingsTooNew(found, len(MIGRATIONS))


def _save(path: Path, update: Callable[[dict[str, Any]], None]) -> None:
    with settings_transaction(path):  # odczyt świeżego pliku i zapis pod jedną blokadą
        check_writable(path)
        data = _load(path)
        update(data)
        data[SCHEMA_KEY] = len(MIGRATIONS)
        _write(path, data)


def archive_dir_ok(value: str) -> bool:
    """Folder PDF to archiwum serwisu: tylko ścieżka bezwzględna (względna zależałaby od katalogu
    startu programu) i nie katalog `reports` programu — stamtąd usunięcie zlecenia kasuje protokoły."""
    path = Path(value)
    if not path.is_absolute():
        return False
    try:
        same = os.path.normcase(path.resolve()) == os.path.normcase(reports_dir().resolve())
    except OSError:  # niedostępny dysk sieciowy: nie blokujemy zapisu, błąd wyjdzie przy protokole
        same = False
    return not same


def transfers_dir_ok(value: str) -> bool:
    """Folder kopii: ścieżka bezwzględna i nie wewnątrz danych programu (tam porządkowanie
    danych mogłoby pomylić kopie z plikami programu)."""
    path = Path(value)
    if not path.is_absolute():
        return False
    try:
        return not path.resolve().is_relative_to(data_dir().resolve())
    except OSError:  # niedostępny dysk: nie blokujemy zapisu
        return True


def _recent_ok(value: Any) -> bool:
    return (isinstance(value, list) and len(value) <= EXPLORER_RECENT_MAX
            and all(isinstance(p, str) and (p == "/sdcard" or p.startswith("/sdcard/")) and "\n" not in p
                    for p in value))


def _valid(key: str, value: Any) -> bool:
    if key == "transfer_roots":
        return (isinstance(value, list) and len(value) <= TRANSFER_ROOTS_MAX
                and all(isinstance(p, str) and p.strip() and Path(p).is_absolute() for p in value))
    if key == "transfer_keep_days":
        return type(value) is int and value in TRANSFER_KEEP_DAYS
    if key == "explorer_dest_mode":
        return value in DEST_MODES
    if key in ("transfer_apps_default", "verify_copies", "explorer_hidden", "report_open", "report_compact"):
        return isinstance(value, bool)
    if key == "transfers_dir" and isinstance(value, str) and value.strip():
        return transfers_dir_ok(value.strip())
    if key == "explorer_dest_fixed" and isinstance(value, str) and value.strip():
        return os.path.isabs(value.strip())
    if key == "explorer_view":
        return value is None or value in ("list", "grid")
    if key == "explorer_recents":
        return (isinstance(value, dict) and len(value) <= EXPLORER_RECENT_PHONES
                and all(isinstance(k, str) and k and "\n" not in k and _recent_ok(v) for k, v in value.items()))
    if key == "donate_count":
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if key == "donate_off":
        return isinstance(value, bool)
    if key in ("telemetry_start_day", "donate_shown_at"):
        return value is None or (isinstance(value, str) and DAY_RE.match(value) is not None)
    if key in ("telemetry", "telemetry_packages"):
        return isinstance(value, bool)
    if key == "welcome_version":
        return value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 1)
    if key == "telemetry_id":
        return value is None or (isinstance(value, str) and UUID_RE.match(value) is not None)
    if key in ("mirror_auto", "apk_cache_clear_after_repair", "check_updates", "explorer_peek"):
        return isinstance(value, bool)
    if key == "apk_cache_limit_gb":
        # bool to podklasa int — True nie może znaczyć „1 GB"
        return isinstance(value, int) and not isinstance(value, bool) and value >= 1
    if key == "lang":
        return value in LANGS
    if key == "mode":
        return value in MODES
    if key == "theme":
        return value in THEMES
    if key == "select_level":
        return value in SELECT_LEVELS
    if key == "apk_mode_default":
        return value in APK_MODES
    if key == "retention_days":
        return value is None or (type(value) is int and value in RETENTION_DAYS)
    if key == "backup_keep_days":
        return value is None or (type(value) is int and value in BACKUP_KEEP_CHOICES)
    if key == "report_pdf_dir" and isinstance(value, str) and value.strip():
        return archive_dir_ok(value.strip())
    return value is None or (isinstance(value, str) and value.strip() != "")


def load_settings(path: Path | None = None) -> Settings:
    data = _load(path or settings_path())
    return Settings(**{k: data[k] for k in KEYS + INTERNAL_KEYS if k in data and _valid(k, data[k])})


def save_settings(changes: dict[str, Any], path: Path | None = None) -> Settings:
    path = path or settings_path()
    unknown = sorted(set(changes) - set(KEYS))
    bad = sorted(k for k, v in changes.items() if k in KEYS and not _valid(k, v))
    if unknown or bad:
        raise ValueError(f"unknown={unknown} bad={bad}")
    _save(path, lambda data: data.update(changes))
    return load_settings(path)


def save_internal(changes: dict[str, Any], path: Path | None = None) -> Settings:
    """Zapis kluczy wewnętrznych (`INTERNAL_KEYS`) — tylko z `welcome`, `app.telemetry`, `donate`
    i eksploratora plików (`app.explorer_api`)."""
    path = path or settings_path()
    unknown = sorted(set(changes) - set(INTERNAL_KEYS))
    bad = sorted(k for k, v in changes.items() if k in INTERNAL_KEYS and not _valid(k, v))
    if unknown or bad:
        raise ValueError(f"unknown={unknown} bad={bad}")
    _save(path, lambda data: data.update(changes))
    return load_settings(path)


def system_lang() -> str:
    name = (locale.getlocale()[0] or "").lower()
    return "pl" if name.startswith(("pl", "polish")) else "en"


def effective_lang(settings: Settings) -> str:
    return settings.lang or system_lang()


def _text(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    return (value.strip() or None) if isinstance(value, str) else None


def load_service(path: Path | None = None) -> ServiceInfo:
    raw = _load(path or settings_path()).get("service")
    if not isinstance(raw, dict):
        return ServiceInfo()
    logo = _text(raw, "logo")
    return ServiceInfo(_text(raw, "name"), _text(raw, "address"), _text(raw, "phone"),
                       Path(logo) if logo else None, _text(raw, "email"), _text(raw, "nip"),
                       _text(raw, "website"), _text(raw, "technician"), _text(raw, "footer"))


def save_service(info: ServiceInfo, path: Path | None = None) -> None:
    if info.footer is not None and len(info.footer) > FOOTER_MAX:
        raise ValueError("footer")
    service = {"name": info.name, "address": info.address, "phone": info.phone,
               "logo": str(info.logo) if info.logo else None, "email": info.email, "nip": info.nip,
               "website": info.website, "technician": info.technician, "footer": info.footer}
    _save(path or settings_path(), lambda data: data.update(service=service))  # KEYS zostają


def check_logo(path: Path) -> Path:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise LogoError("missing")
    if path.suffix.lower() not in LOGO_TYPES:
        raise LogoError("type")
    if path.stat().st_size > MAX_LOGO_BYTES:
        raise LogoError("size")
    return path
