from datetime import datetime, timedelta

import pytest

from admenot.engine import backups
from admenot.engine.backups import BackupUsage, Cleared
from admenot.engine.journal.db import Journal
from admenot.engine.oplock import device_lock
from admenot.engine.paths import journal_path

NOW = datetime(2026, 12, 29, 12, 0)
FILES = {"base.apk": b"APK" * 100, "split_pl.apk": b"S" * 50, ".complete": b"{}"}
SIZE = sum(len(data) for data in FILES.values())


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


@pytest.fixture
def clock():
    return {"t": NOW}


@pytest.fixture
def journal(env, clock):
    with Journal(journal_path(), now=lambda: clock["t"]) as j:
        yield j


def _backup(tmp_path, name="7", package="com.ad"):
    folder = tmp_path / "backups" / "dev" / package / name
    folder.mkdir(parents=True)
    for file, data in FILES.items():
        (folder / file).write_bytes(data)
    return folder


def _step(j, order, package, kind, status, **params):
    action = j.add_action(order.id, package, "remove", {"kind": kind, "package": package, "params": params}, kind)
    j.set_action_status(action, status)


def _order(j, folder, package="com.ad", status="done", order_status="done", extra=()):
    """Zlecenie usunięcia aplikacji: kopia, odinstalowanie i dodatkowe kroki (pakiet, rodzaj, stan)."""
    order = j.create_order("S1", "M")
    _step(j, order, package, "backup", "done", dir=str(folder), version_code="7")
    _step(j, order, package, "installed", status, installed="0", backup_dir=str(folder))
    for step in extra:
        _step(j, order, *step)
    j.set_order_status(order.id, order_status)
    return order


def test_clear_removes_settled_backup(journal, tmp_path):
    folder = _backup(tmp_path)
    order = _order(journal, folder)
    assert backups.clear(journal) == Cleared(1, SIZE, 0)
    assert not folder.exists() and list(folder.parent.iterdir()) == []
    assert journal.order_by_number(order.number) is not None


@pytest.mark.parametrize("case", [
    {"extra": [("com.other", "appop", "pending")]},
    {"extra": [("com.ad", "appop", "failed")], "order_status": "failed"},
    {"status": "failed", "order_status": "failed"},
    {"order_status": "partially_undone"},
])
def test_unsettled_app_keeps_backup(journal, tmp_path, case):
    folder = _backup(tmp_path)
    _order(journal, folder, **case)
    assert backups.clear(journal) == Cleared(0, 0, 1)
    assert sorted(p.name for p in folder.iterdir()) == sorted(FILES)


def test_failure_of_another_app_does_not_hold_backup(journal, tmp_path):
    folder = _backup(tmp_path)
    _order(journal, folder, order_status="failed",
           extra=[("com.other", "appop", "failed"), ("com.android.chrome", "site", "failed")])
    assert backups.clear(journal).deleted == 1


def test_restored_app_releases_backup(journal, tmp_path):
    folder = _backup(tmp_path)
    _order(journal, folder, status="undone", order_status="partially_undone",
           extra=[("com.ad", "appop", "failed")])
    assert backups.clear(journal).deleted == 1


def test_shared_backup_needs_every_order_settled(journal, tmp_path):
    folder = _backup(tmp_path)
    _order(journal, folder)
    waiting = _order(journal, folder, status="pending", order_status="running")
    assert backups.clear(journal) == Cleared(0, 0, 1)
    for action in journal.actions(waiting.id):
        journal.set_action_status(action.id, "done")
    assert backups.clear(journal).deleted == 1


def test_the_same_directory_written_differently_is_one_backup(journal, tmp_path):
    folder = _backup(tmp_path)
    _order(journal, folder)
    _order(journal, str(folder).upper().replace("COM.AD", "com.ad"), status="failed", order_status="failed")
    assert backups.usage(journal).count == 1
    assert backups.clear(journal) == Cleared(0, 0, 1)


def test_before_uses_the_newest_order(journal, tmp_path, clock):
    folder = _backup(tmp_path)
    clock["t"] = NOW - timedelta(days=10)
    _order(journal, folder)
    clock["t"] = NOW - timedelta(days=2)
    _order(journal, folder)
    assert backups.clear(journal, before=NOW - timedelta(days=7)) == Cleared(0, 0, 0)
    assert folder.exists()
    assert backups.clear(journal, before=NOW - timedelta(days=1)).deleted == 1


def test_order_id_limits_to_that_order(journal, tmp_path):
    mine, other = _backup(tmp_path, "1"), _backup(tmp_path, "2")
    order = _order(journal, mine)
    _order(journal, other)
    assert backups.clear(journal, order_id=order.id).deleted == 1
    assert not mine.exists() and other.exists()


def test_unreferenced_and_oddly_shaped_directories_stay(journal, tmp_path):
    foreign, partial = _backup(tmp_path, "1"), _backup(tmp_path, "2")
    (partial / ".complete").unlink()
    wrong = _backup(tmp_path, "3", package="com.elsewhere")
    _order(journal, partial)
    _order(journal, wrong)
    assert backups.usage(journal) == BackupUsage(0, 0, 0, 0)
    assert backups.clear(journal) == Cleared(0, 0, 0)
    assert foreign.exists() and partial.exists() and wrong.exists()


def test_open_file_keeps_the_whole_backup(journal, tmp_path):
    folder = _backup(tmp_path)
    _order(journal, folder)
    with (folder / "base.apk").open("rb"):  # Windows: otwarty plik nie da się usunąć
        assert backups.clear(journal) == Cleared(0, 0, 1)
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == FILES


def test_leftover_of_an_interrupted_removal_does_not_block_the_next_one(journal, tmp_path):
    folder = _backup(tmp_path)
    leftover = folder.with_name(".del-7")
    leftover.mkdir()
    (leftover / "base.apk").write_bytes(b"x")
    _order(journal, folder)
    assert backups.clear(journal).deleted == 1
    assert not folder.exists() and not leftover.exists()


def test_busy_phone_is_skipped(journal, tmp_path):
    folder = _backup(tmp_path)
    _order(journal, folder)
    with device_lock(journal.path, "S1"):
        assert backups.clear(journal) == Cleared(0, 0, 1)
    assert folder.exists()


def test_one_failure_does_not_stop_the_rest(journal, tmp_path, monkeypatch):
    broken, fine = _backup(tmp_path, "1"), _backup(tmp_path, "2")
    _order(journal, broken)
    _order(journal, fine)
    real, seen = backups.remove_backup, []

    def flaky(path, package):
        if path == broken:
            raise PermissionError("dysk")
        return real(path, package)

    monkeypatch.setattr(backups, "remove_backup", flaky)
    assert backups.clear(journal, on_error=seen.append) == Cleared(1, SIZE, 1)
    assert [type(e) for e in seen] == [PermissionError]


def test_backup_state(tmp_path):
    folder = _backup(tmp_path)
    assert backups.backup_state(folder) == "present"
    assert backups.backup_state(folder.with_name("8")) == "gone"
    assert backups.backup_state(folder.parent.parent / "com.never" / "1") == "gone"
    assert backups.backup_state(tmp_path / "odlaczony" / "dev" / "com.ad" / "7") == "unknown"


def test_usage_counts_each_directory_once(journal, tmp_path):
    shared, held = _backup(tmp_path, "1"), _backup(tmp_path, "2")
    _order(journal, shared)
    _order(journal, shared)
    _order(journal, held, status="failed", order_status="failed")
    assert backups.usage(journal) == BackupUsage(2, 2 * SIZE, 1, SIZE)


def test_order_has_backup_only_of_a_removed_app(journal, tmp_path):
    folder, failed = _backup(tmp_path, "1"), _backup(tmp_path, "2", "com.stays")
    order = _order(journal, folder, extra=[("com.other", "appop", "done")])
    _step(journal, order, "com.stays", "installed", "failed", installed="0", backup_dir=str(failed))
    assert backups.order_has_backup(journal, order.id) is True
    backups.remove_backup(folder, "com.ad")
    assert backups.order_has_backup(journal, order.id) is False
    unplugged = _order(journal, tmp_path / "odlaczony" / "dev" / "com.ad" / "7")
    assert backups.order_has_backup(journal, unplugged.id) is True
