"""Dziennik zleceń i akcji (SQLite, spec §7.4). Każdy krok trafia tu PRZED wykonaniem na telefonie.

`order_scans` trzyma migawkę skanu i wynik weryfikacji zlecenia — z nich powstaje protokół (§9.3).

Wersja schematu siedzi w `PRAGMA user_version`; `MIGRATIONS[i]` podnosi bazę z wersji i do i+1.
Migracji się nie zmienia po wydaniu — nowa zmiana schematu to nowy element na końcu krotki.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Any, Self

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    number TEXT NOT NULL UNIQUE,
    device_serial TEXT NOT NULL,
    device_model TEXT,
    client_name TEXT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    package TEXT NOT NULL,
    level TEXT NOT NULL,
    step TEXT NOT NULL,
    command TEXT NOT NULL,
    prev_state_json TEXT,
    inverse_json TEXT,
    status TEXT NOT NULL,
    ts TEXT NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS actions_by_order ON actions(order_id);
CREATE TABLE IF NOT EXISTS order_scans (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
    snapshot_json TEXT,
    verification_json TEXT
);
CREATE TABLE IF NOT EXISTS screenshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_serial TEXT NOT NULL,
    taken_at TEXT NOT NULL,
    context_json TEXT,
    order_id INTEGER REFERENCES orders(id),
    in_report INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS screenshots_by_order ON screenshots(order_id);
"""

_V2_IDENTITY = """
ALTER TABLE orders ADD COLUMN device_identity TEXT;
"""

_V3_ORDER_SEQ = """
CREATE TABLE IF NOT EXISTS order_seq (
    prefix TEXT PRIMARY KEY,
    last INTEGER NOT NULL
);
"""

_V4_TRANSFERS = """
ALTER TABLE orders ADD COLUMN kind TEXT NOT NULL DEFAULT 'repair';
CREATE TABLE IF NOT EXISTS transfers (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
    copy_id TEXT NOT NULL,
    source_json TEXT NOT NULL,
    received_at TEXT NOT NULL,
    target_serial TEXT,
    target_json TEXT,
    result_json TEXT,
    whatsapp_restored INTEGER NOT NULL DEFAULT 0,
    copy_expires TEXT,
    copy_deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS transfers_by_copy ON transfers(copy_id);
"""

# v1 to schemat sprzed wersjonowania — `IF NOT EXISTS` przyjmuje też bazy z user_version = 0.
# v2: tożsamość telefonu w zleceniu (android_id, IMEI, model) — przegląd 2026-10-11.
# v3: licznik numerów zleceń dnia — numer usuniętego zlecenia nie wraca (protokół mógł trafić do klienta).
# v4: rodzaj zlecenia (naprawa / przeniesienie danych) i tabela przeniesień.
MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1, _V2_IDENTITY, _V3_ORDER_SEQ, _V4_TRANSFERS)

ORDER_STATUSES = frozenset({"running", "done", "failed", "undone", "partially_undone", "expired"})
ACTION_STATUSES = frozenset({"pending", "done", "failed", "undone"})

MAX_REPORT_SCREENSHOTS = 8  # protokół pokazuje najwyżej tyle zrzutów (Plan 6b §5.3)


class JournalTooNew(Exception):
    """Dziennik zapisała nowsza wersja programu — starsza go nie rusza."""

    def __init__(self, found: int, known: int) -> None:
        super().__init__(f"Dziennik zleceń pochodzi z nowszej wersji AdMeNot (schemat {found}, "
                         f"ten program zna {known}). Zaktualizuj program.")
        self.found = found
        self.known = known


class ScreenshotLimit(Exception):
    """W zleceniu jest już MAX_REPORT_SCREENSHOTS zrzutów zaznaczonych do protokołu."""


@dataclass(frozen=True)
class Order:
    id: int
    number: str
    device_serial: str
    device_model: str | None
    client_name: str | None
    created_at: datetime
    status: str
    device_identity: dict[str, Any] | None = None
    kind: str = "repair"


@dataclass(frozen=True)
class TransferRecord:
    order_id: int
    copy_id: str
    source: dict[str, Any]
    received_at: datetime
    target_serial: str | None
    target: dict[str, Any] | None
    result: dict[str, Any] | None
    whatsapp_restored: bool
    copy_expires: datetime | None
    copy_deleted_at: datetime | None


@dataclass(frozen=True)
class Action:
    id: int
    order_id: int
    package: str
    level: str
    step: dict[str, Any]
    command: str
    prev_state: dict[str, Any] | None
    inverse: dict[str, Any] | None
    status: str
    ts: datetime
    error: str | None


@dataclass(frozen=True)
class BackupRef:
    """Użycie katalogu kopii APK przez jedno zlecenie. `settled`: to zlecenie już kopii nie potrzebuje."""

    dir: str
    package: str
    order_id: int
    serial: str
    created_at: datetime
    settled: bool


@dataclass(frozen=True)
class Screenshot:
    id: int
    device_serial: str
    taken_at: datetime
    context: dict[str, Any]
    order_id: int | None
    in_report: bool


def unresolved(actions: Iterable[Action]) -> bool:
    """Czy coś z tych kroków może nadal zmieniać telefon: wykonane, oczekujące albo „failed” z
    zapisanym krokiem odwrotnym, którego nie udało się cofnąć (audyt 2026-10-11, BUG-09)."""
    return any(a.status in ("done", "pending")
               or (a.status == "failed" and a.prev_state is not None and a.inverse is not None)
               for a in actions)


def _dump(value: dict[str, Any] | None) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)


def _load(text: str | None) -> dict[str, Any] | None:
    return None if text is None else json.loads(text)


def _statements(script: str) -> Iterator[str]:
    """Polecenia skryptu migracji po jednym: `executescript` zatwierdza otwartą transakcję,
    więc pod blokadą zapisu nie da się go użyć."""
    pending = ""
    for part in script.split(";"):
        pending += part + ";"
        if sqlite3.complete_statement(pending):
            if pending.strip().strip(";").strip():
                yield pending
            pending = ""


def _migrate(db: sqlite3.Connection, path: Path | str, migrations: Sequence[str]) -> None:
    """Podnosi schemat do najnowszej wersji. Dziennik otwiera kilka wątków okna i CLI naraz,
    dlatego wersję czytamy drugi raz już pod blokadą zapisu — kto czekał na cudzą migrację,
    nie powtarza jej (raporty R-6V6BWW i R-AEW0J4: „duplicate column name”)."""
    def version() -> int:
        return db.execute("PRAGMA user_version").fetchone()[0]

    if version() == len(migrations):
        return
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        current = version()
        if current > len(migrations):
            raise JournalTooNew(current, len(migrations))
        if current < len(migrations) and current >= 1 and str(path) != ":memory:":
            # osobne połączenie do odczytu: kopia z `db`, które trzyma blokadę zapisu, czeka sama na siebie
            with (closing(sqlite3.connect(str(path))) as source,
                  closing(sqlite3.connect(f"{path}.bak-v{current}")) as backup):
                source.backup(backup)
        for target in range(current + 1, len(migrations) + 1):
            for statement in _statements(migrations[target - 1]):
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {target}")
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise


def _order(row: sqlite3.Row) -> Order:
    return Order(row["id"], row["number"], row["device_serial"], row["device_model"],
                 row["client_name"], datetime.fromisoformat(row["created_at"]), row["status"],
                 _load(row["device_identity"]), row["kind"])


def _opt_dt(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


def _transfer_record(row: sqlite3.Row) -> TransferRecord:
    return TransferRecord(
        row["order_id"], row["copy_id"], _load(row["source_json"]) or {},
        datetime.fromisoformat(row["received_at"]), row["target_serial"], _load(row["target_json"]),
        _load(row["result_json"]), bool(row["whatsapp_restored"]), _opt_dt(row["copy_expires"]),
        _opt_dt(row["copy_deleted_at"]))


def _action(row: sqlite3.Row) -> Action:
    return Action(row["id"], row["order_id"], row["package"], row["level"], json.loads(row["step"]),
                  row["command"], _load(row["prev_state_json"]), _load(row["inverse_json"]),
                  row["status"], datetime.fromisoformat(row["ts"]), row["error"])


def _screenshot(row: sqlite3.Row) -> Screenshot:
    return Screenshot(row["id"], row["device_serial"], datetime.fromisoformat(row["taken_at"]),
                      _load(row["context_json"]) or {}, row["order_id"], bool(row["in_report"]))


class Journal:
    def __init__(self, path: Path | str, now: Callable[[], datetime] = datetime.now,
                 migrations: Sequence[str] = MIGRATIONS) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._path = str(path)
        self._db = sqlite3.connect(str(path))
        self._db.row_factory = sqlite3.Row
        # Usunięte wiersze (nazwiska, IMEI) nadpisywane zerami, nie zostają w wolnych stronach pliku.
        self._db.execute("PRAGMA secure_delete = ON")
        try:
            _migrate(self._db, path, migrations)
        except BaseException:
            self._db.close()
            raise
        self._now = now

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _ts(self) -> str:
        return self._now().isoformat(timespec="seconds")

    # --- zlecenia -----------------------------------------------------------------------------

    def create_order(self, serial: str, model: str | None, client_name: str | None = None,
                     identity: dict[str, Any] | None = None) -> Order:
        return self._insert_order(serial, model, client_name, identity, "repair")

    def _insert_order(self, serial: str, model: str | None, client_name: str | None,
                      identity: dict[str, Any] | None, kind: str,
                      extra: Callable[[int], None] | None = None) -> Order:
        now = self._now()
        prefix = f"ZS/{now:%Y}/{now:%m%d}/"
        with self._db:
            # Licznik dnia, nie COUNT ani MAX z tabeli: po usunięciu zlecenia (także ostatniego)
            # jego numer nie wraca. MAX z tabeli — dla zleceń sprzed licznika (v3).
            (last,) = self._db.execute(
                "SELECT MAX(COALESCE((SELECT last FROM order_seq WHERE prefix = ?1), 0),"
                " COALESCE((SELECT MAX(CAST(substr(number, ?2) AS INTEGER)) FROM orders"
                " WHERE number LIKE ?1 || '%'), 0))",
                (prefix, len(prefix) + 1)).fetchone()
            self._db.execute(
                "INSERT INTO order_seq (prefix, last) VALUES (?, ?)"
                " ON CONFLICT(prefix) DO UPDATE SET last = excluded.last", (prefix, last + 1))
            cur = self._db.execute(
                "INSERT INTO orders (number, device_serial, device_model, client_name, created_at, status,"
                " device_identity, kind) VALUES (?, ?, ?, ?, ?, 'running', ?, ?)",
                (f"{prefix}{last + 1:02d}", serial, model, client_name or None,
                 now.isoformat(timespec="seconds"), _dump(identity), kind))
            if extra is not None:
                extra(cur.lastrowid)
        return self.order(cur.lastrowid)

    def order(self, order_id: int) -> Order:
        row = self._db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise KeyError(order_id)
        return _order(row)

    def order_by_number(self, number: str) -> Order | None:
        row = self._db.execute("SELECT * FROM orders WHERE number = ?", (number,)).fetchone()
        return _order(row) if row else None

    def orders_for(self, serial: str) -> list[Order]:
        rows = self._db.execute(
            "SELECT * FROM orders WHERE device_serial = ? AND kind = 'repair' ORDER BY id DESC", (serial,))
        return [_order(r) for r in rows]

    def interrupted_orders(self, serial: str) -> list[Order]:
        rows = self._db.execute(
            "SELECT DISTINCT o.* FROM orders o JOIN actions a ON a.order_id = o.id"
            " WHERE o.device_serial = ? AND o.kind = 'repair' AND a.status = 'pending'"
            " ORDER BY o.id DESC", (serial,))
        return [_order(r) for r in rows]

    def recent_serials(self, limit: int = 20) -> list[str]:
        rows = self._db.execute(
            "SELECT device_serial FROM orders WHERE kind = 'repair' GROUP BY device_serial"
            " ORDER BY MAX(id) DESC LIMIT ?",
            (limit,))
        return [r[0] for r in rows]

    def set_order_status(self, order_id: int, status: str) -> None:
        if status not in ORDER_STATUSES:
            raise ValueError(f"invalid order status: {status!r}")
        with self._db:
            self._db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))

    def orders_before(self, cutoff: datetime) -> list[Order]:
        rows = self._db.execute("SELECT * FROM orders WHERE created_at < ? ORDER BY id",
                                (cutoff.isoformat(timespec="seconds"),))
        return [_order(r) for r in rows]

    def delete_order(self, order_id: int) -> None:
        """Wiersze zlecenia; pliki (zrzuty, protokół, kopie APK) usuwa `engine.retention`."""
        with self._db:
            for table, column in (("actions", "order_id"), ("order_scans", "order_id"),
                                  ("screenshots", "order_id"), ("transfers", "order_id"),
                                  ("orders", "id")):
                self._db.execute(f"DELETE FROM {table} WHERE {column} = ?", (order_id,))  # stałe nazwy

    # --- przeniesienia danych ----------------------------------------------------------------

    def create_transfer_order(self, serial: str, model: str | None, client_name: str | None,
                              identity: dict[str, Any] | None, *, copy_id: str, source: dict[str, Any],
                              received_at: datetime, copy_expires: datetime) -> Order:
        def add_transfer(order_id: int) -> None:
            self._db.execute(
                "INSERT INTO transfers (order_id, copy_id, source_json, received_at, copy_expires)"
                " VALUES (?, ?, ?, ?, ?)",
                (order_id, copy_id, _dump(source), received_at.isoformat(timespec="seconds"),
                 copy_expires.isoformat(timespec="seconds")))

        return self._insert_order(serial, model, client_name, identity, "transfer", add_transfer)

    def transfer(self, order_id: int) -> TransferRecord:
        row = self._db.execute("SELECT * FROM transfers WHERE order_id = ?", (order_id,)).fetchone()
        if row is None:
            raise KeyError(order_id)
        return _transfer_record(row)

    def transfers_for_copy(self, copy_id: str) -> list[Order]:
        rows = self._db.execute(
            "SELECT o.* FROM orders o JOIN transfers t ON t.order_id = o.id"
            " WHERE t.copy_id = ? ORDER BY o.id", (copy_id,))
        return [_order(r) for r in rows]

    def transfer_orders(self) -> list[tuple[Order, TransferRecord]]:
        rows = self._db.execute(
            "SELECT o.*, t.* FROM orders o JOIN transfers t ON t.order_id = o.id ORDER BY o.id DESC"
        ).fetchall()
        return [(_order(r), _transfer_record(r)) for r in rows]

    def set_transfer_target(self, order_id: int, serial: str, target: dict[str, Any]) -> None:
        with self._db:
            self._db.execute("UPDATE transfers SET target_serial = ?, target_json = ? WHERE order_id = ?",
                             (serial, _dump(target), order_id))

    def save_transfer_result(self, order_id: int, result: dict[str, Any]) -> None:
        with self._db:
            self._db.execute("UPDATE transfers SET result_json = ? WHERE order_id = ?",
                             (_dump(result), order_id))

    def set_whatsapp_restored(self, order_id: int, on: bool) -> None:
        with self._db:
            self._db.execute("UPDATE transfers SET whatsapp_restored = ? WHERE order_id = ?",
                             (int(on), order_id))

    def mark_copy_deleted(self, copy_id: str, when: datetime) -> None:
        """Kopia przeniesienia usunięta: zlecenia bez celu (nic nie wgrano) przechodzą w „expired”."""
        with self._db:
            self._db.execute(
                "UPDATE orders SET status = 'expired' WHERE id IN (SELECT order_id FROM transfers"
                " WHERE copy_id = ? AND target_serial IS NULL)", (copy_id,))
            self._db.execute("UPDATE transfers SET copy_deleted_at = ? WHERE copy_id = ?",
                             (when.isoformat(timespec="seconds"), copy_id))

    def set_transfer_source(self, copy_id: str, source: dict[str, Any]) -> None:
        """Odświeża migawkę źródła we wszystkich zleceniach kopii (wznowiona kopia kończy się ponownie)."""
        with self._db:
            self._db.execute("UPDATE transfers SET source_json = ? WHERE copy_id = ?",
                             (_dump(source), copy_id))

    def set_copy_expires(self, copy_id: str, expires: datetime) -> None:
        with self._db:
            self._db.execute("UPDATE transfers SET copy_expires = ? WHERE copy_id = ?",
                             (expires.isoformat(timespec="seconds"), copy_id))

    def backup_dirs(self, exclude: int | None = None) -> set[str]:
        """Katalogi kopii APK, do których odwołują się kroki zleceń (poza `exclude`)."""
        found: set[str] = set()
        for (text,) in self._db.execute("SELECT step FROM actions WHERE order_id IS NOT ?", (exclude,)):
            params = json.loads(text).get("params") or {}
            found.update(params[key] for key in ("dir", "backup_dir") if params.get(key))
        return found

    def backup_refs(self) -> list[BackupRef]:
        """Kopie APK z kroków zleceń, po jednym wpisie na (katalog, zlecenie).

        Aplikacja jest rozliczona, gdy zlecenie nie ma kroków `pending` i albo aplikację przywrócono, albo
        żaden jej krok nie jest `failed`. Zlecenie częściowo cofnięte trzyma kopie nieprzywróconych
        aplikacji: dziennik nie odróżnia nieudanego cofnięcia od niewykonanego."""
        rows = self._db.execute(
            "SELECT o.id, o.device_serial, o.created_at, o.status AS order_status, a.package, a.status, a.step"
            " FROM orders o JOIN actions a ON a.order_id = o.id ORDER BY o.id, a.id")
        found: list[BackupRef] = []
        for _, group in groupby(rows, key=lambda row: row["id"]):
            steps = [(row, json.loads(row["step"])) for row in group]
            order = steps[0][0]
            pending = any(row["status"] == "pending" for row, _ in steps)
            dirs: dict[str, str] = {}
            failed, removals = set(), defaultdict(list)
            for row, step in steps:
                params = step.get("params") or {}
                for key in ("dir", "backup_dir"):
                    if params.get(key):
                        dirs.setdefault(params[key], row["package"])
                if row["status"] == "failed":
                    failed.add(row["package"])
                if step.get("kind") == "installed":
                    removals[row["package"]].append(row["status"])
            for path, package in dirs.items():
                statuses = removals.get(package, [])
                restored = bool(statuses) and all(status == "undone" for status in statuses)
                settled = not pending and (restored or (
                    package not in failed and order["order_status"] != "partially_undone"))
                found.append(BackupRef(path, package, order["id"], order["device_serial"],
                                       datetime.fromisoformat(order["created_at"]), settled))
        return found

    # --- akcje --------------------------------------------------------------------------------

    def add_action(self, order_id: int, package: str, level: str, step: dict[str, Any],
                   command: str) -> int:
        with self._db:
            cur = self._db.execute(
                "INSERT INTO actions (order_id, package, level, step, command, status, ts)"
                " VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (order_id, package, level, _dump(step), command, self._ts()))
        return cur.lastrowid

    def record_prev_state(self, action_id: int, prev_state: dict[str, Any],
                          inverse: dict[str, Any] | None) -> bool:
        """Zapisuje stan sprzed zmiany tylko raz (porównaj-i-ustaw): False, gdy był już zapisany —
        drugi zapis z nieaktualnej migawki nadpisałby krok odwrotny (audyt 2026-10-11, BUG-06)."""
        with self._db:
            cur = self._db.execute(
                "UPDATE actions SET prev_state_json = ?, inverse_json = ?, ts = ?"
                " WHERE id = ? AND prev_state_json IS NULL",
                (_dump(prev_state), _dump(inverse), self._ts(), action_id))
        return cur.rowcount == 1

    @property
    def path(self) -> str:
        return self._path

    def set_action_status(self, action_id: int, status: str, error: str | None = None) -> None:
        if status not in ACTION_STATUSES:
            raise ValueError(f"invalid action status: {status!r}")
        with self._db:
            self._db.execute("UPDATE actions SET status = ?, error = ?, ts = ? WHERE id = ?",
                             (status, error, self._ts(), action_id))

    def actions(self, order_id: int) -> list[Action]:
        rows = self._db.execute("SELECT * FROM actions WHERE order_id = ? ORDER BY id", (order_id,))
        return [_action(r) for r in rows]

    def action(self, action_id: int) -> Action:
        row = self._db.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
        if row is None:
            raise KeyError(action_id)
        return _action(row)

    # --- migawka skanu i weryfikacja (protokół, spec §9.3) ------------------------------------

    def save_scan(self, order_id: int, snapshot: dict[str, Any]) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO order_scans (order_id, snapshot_json) VALUES (?, ?)"
                " ON CONFLICT(order_id) DO UPDATE SET snapshot_json = excluded.snapshot_json",
                (order_id, _dump(snapshot)))

    def scan(self, order_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT snapshot_json FROM order_scans WHERE order_id = ?", (order_id,)).fetchone()
        return _load(row[0]) if row else None

    def save_verification(self, order_id: int, problems: dict[str, list[str]]) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO order_scans (order_id, verification_json) VALUES (?, ?)"
                " ON CONFLICT(order_id) DO UPDATE SET verification_json = excluded.verification_json",
                (order_id, _dump(problems)))

    def verification(self, order_id: int) -> dict[str, list[str]] | None:
        row = self._db.execute(
            "SELECT verification_json FROM order_scans WHERE order_id = ?", (order_id,)).fetchone()
        return _load(row[0]) if row else None

    # --- zrzuty ekranu (Plan 6b §5) ----------------------------------------------------------

    def _in_report_count(self, order_id: int) -> int:
        (count,) = self._db.execute(
            "SELECT COUNT(*) FROM screenshots WHERE order_id = ? AND in_report = 1",
            (order_id,)).fetchone()
        return count

    def add_screenshot(self, serial: str, context: dict[str, Any],
                       order_id: int | None = None) -> Screenshot:
        # Zrzut ponad limit nie wypycha wyboru serwisanta: wchodzi niezaznaczony.
        in_report = order_id is None or self._in_report_count(order_id) < MAX_REPORT_SCREENSHOTS
        with self._db:
            cur = self._db.execute(
                "INSERT INTO screenshots (device_serial, taken_at, context_json, order_id, in_report)"
                " VALUES (?, ?, ?, ?, ?)",
                (serial, self._ts(), _dump(context), order_id, int(in_report)))
        return self.screenshot(cur.lastrowid)

    def screenshot(self, shot_id: int) -> Screenshot:
        row = self._db.execute("SELECT * FROM screenshots WHERE id = ?", (shot_id,)).fetchone()
        if row is None:
            raise KeyError(shot_id)
        return _screenshot(row)

    def screenshots(self, order_id: int) -> list[Screenshot]:
        rows = self._db.execute(
            "SELECT * FROM screenshots WHERE order_id = ? ORDER BY id", (order_id,))
        return [_screenshot(r) for r in rows]

    def screenshot_count(self, order_id: int) -> int:
        (count,) = self._db.execute(
            "SELECT COUNT(*) FROM screenshots WHERE order_id = ?", (order_id,)).fetchone()
        return count

    def attach_screenshots(self, ids: list[int], order_id: int) -> None:
        if not ids:
            return
        marks = ",".join("?" * len(ids))
        # Jak w add_screenshot: dołączane zrzuty nie wypychają wyboru serwisanta (wznowione
        # zlecenie) — z nich zostaje zaznaczonych tyle najnowszych, ile brakuje do limitu.
        room = max(0, MAX_REPORT_SCREENSHOTS - self._in_report_count(order_id))
        with self._db:
            cur = self._db.execute(
                f"UPDATE screenshots SET order_id = ? WHERE order_id IS NULL AND id IN ({marks})"
                " RETURNING id", (order_id, *ids))
            attached = [r[0] for r in cur.fetchall()]
            if not attached:
                return
            marks = ",".join("?" * len(attached))
            self._db.execute(
                f"UPDATE screenshots SET in_report = 0 WHERE in_report = 1 AND id IN ({marks})"
                f" AND id NOT IN (SELECT id FROM screenshots WHERE in_report = 1 AND id IN ({marks})"
                " ORDER BY id DESC LIMIT ?)", (*attached, *attached, room))

    def set_screenshot_in_report(self, shot_id: int, on: bool) -> Screenshot:
        shot = self.screenshot(shot_id)
        if (on and not shot.in_report and shot.order_id is not None
                and self._in_report_count(shot.order_id) >= MAX_REPORT_SCREENSHOTS):
            raise ScreenshotLimit(shot_id)
        with self._db:
            self._db.execute("UPDATE screenshots SET in_report = ? WHERE id = ?",
                             (int(on), shot_id))
        return self.screenshot(shot_id)

    def orphan_screenshots(self) -> list[int]:
        rows = self._db.execute("SELECT id FROM screenshots WHERE order_id IS NULL ORDER BY id")
        return [r[0] for r in rows]

    def delete_screenshots(self, ids: list[int]) -> None:
        if not ids:
            return
        marks = ",".join("?" * len(ids))
        with self._db:
            self._db.execute(f"DELETE FROM screenshots WHERE id IN ({marks})", tuple(ids))
