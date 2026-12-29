import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from apphelpers import NOW, SlowApk, make_api
from conftest import SERIAL
from fakephone import make_cli_phone

from admenot.engine.adb.transport import AdbError
from admenot.engine.apk.fetch import default_cache_dir
from admenot.engine.journal.db import Journal
from admenot.engine.paths import backups_dir, journal_path, logs_dir
from admenot.engine.settings import save_settings

WLIVE = {"com.wlive.forecast": "disable"}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "data"))
    monkeypatch.setenv("ADMENOT_ASSETS", str(tmp_path / "no-assets"))


def _repaired():
    phone = make_cli_phone()
    api, rec = make_api(phone)
    api.start_scan(SERIAL, "Anna")
    rec.wait_for("apk:done")
    api.execute(WLIVE, [])
    return api, rec.of("exec:order")[0]["order"]


def test_delete_order_from_history():
    api, number = _repaired()
    assert api.delete_order(number) == {"deleted": number}
    assert api.history()["orders"] == []
    assert api.delete_order(number)["error"]["key"] == "unknown_order"
    assert api.delete_order("  ")["error"]["key"] == "bad_request"


def _age(days):
    with Journal(journal_path()) as j:  # cofamy datę zlecenia
        j._db.execute("UPDATE orders SET created_at = ?",
                      ((NOW - timedelta(days=days)).isoformat(timespec="seconds"),))
        j._db.commit()


def test_default_retention_purges_orders_older_than_60_days_and_old_logs():
    _repaired()
    _age(61)
    old_log = logs_dir() / "2025-01-01.log"
    old_log.write_text("x", "utf-8")
    fresh, _ = make_api(make_cli_phone())  # bez ustawienia: domyślne 60 dni
    assert fresh.history(SERIAL)["orders"] == []
    assert not old_log.exists()


def test_default_retention_keeps_an_order_from_59_days_ago():
    _api, number = _repaired()
    _age(59)
    fresh, _ = make_api(make_cli_phone())
    assert [o["number"] for o in fresh.history(SERIAL)["orders"]] == [number]


def test_never_delete_keeps_old_orders():
    _api, number = _repaired()
    _age(400)
    save_settings({"retention_days": None})
    fresh, _ = make_api(make_cli_phone())
    assert [o["number"] for o in fresh.history(SERIAL)["orders"]] == [number]


def test_purge_removes_transfer_row_with_order():
    from admenot.engine.retention import purge
    with Journal(journal_path()) as j:
        order = j.create_transfer_order(
            "SRC", "M", None, None, copy_id="c1", source={"model": "M"},
            received_at=NOW - timedelta(days=70), copy_expires=NOW - timedelta(days=63))
        j._db.execute("UPDATE orders SET created_at = ? WHERE id = ?",
                      ((NOW - timedelta(days=70)).isoformat(timespec="seconds"), order.id))
        j._db.commit()
        assert purge(j, NOW, 60) == [order.number]
        assert j._db.execute("SELECT count(*) FROM transfers").fetchone()[0] == 0
        assert j._db.execute("SELECT count(*) FROM orders").fetchone()[0] == 0


# --- kopie APK usuniętych aplikacji (spec 2026-12-29 §2) ---------------------------------------

REMOVE = {"com.wlive.forecast": "remove"}


def _ready(keep_days, phone=None, **kw):
    phone = phone or make_cli_phone()
    api, rec = make_api(phone, **kw)
    api.save_settings({"backup_keep_days": keep_days})
    api.start_scan(SERIAL, "Anna")
    rec.wait_for("apk:done")
    return phone, api, rec


def _copies():
    """Pakiety, których kopie leżą na dysku."""
    return sorted(p.parent.parent.name for p in backups_dir().glob("*/*/*/.complete"))


def _gone(api):
    (order,) = api.history()["orders"]
    return {a["package"]: a["backup_gone"] for a in order["actions"] if a["kind"] == "backup"}


def test_repair_removes_its_backups_at_once_when_chosen():
    _phone, api, rec = _ready(0)
    api.execute(REMOVE, [])
    cleanup = rec.of("exec:done")[0]["cleanup"]
    assert cleanup["backups"] == 1 and cleanup["backups_bytes"] > 0 and cleanup["cache_bytes"] == 0
    assert _copies() == [] and _gone(api) == {"com.wlive.forecast": True}


def test_repair_keeps_backups_by_default():
    _phone, api, rec = _ready(None)
    api.execute(REMOVE, [])
    assert rec.of("exec:done")[0]["cleanup"] is None
    assert _copies() == ["com.wlive.forecast"] and _gone(api) == {"com.wlive.forecast": False}


def test_backup_of_a_failed_removal_stays():
    phone = make_cli_phone()
    phone.fail["pm uninstall --user 0 com.whatsapp"] = AdbError("command_failed", "Failure [DELETE_FAILED]")
    _phone, api, rec = _ready(0, phone)
    api.execute({**REMOVE, "com.whatsapp": "remove"}, ["com.whatsapp"])
    done = rec.of("exec:done")[0]
    assert {a["package"]: a["outcome"] for a in done["apps"]} == {
        "com.wlive.forecast": "ok", "com.whatsapp": "failed"}
    assert done["cleanup"]["backups"] == 1 and _copies() == ["com.whatsapp"]


def test_resumed_repair_cleans_up_too():
    phone, api, rec = _ready(0)
    phone.lose_response.add("pm uninstall --user 0 com.wlive.forecast")
    api.execute(REMOVE, [])
    (lost,) = rec.of("exec:disconnected")
    assert _copies() == ["com.wlive.forecast"]
    phone.lose_response.clear()
    phone.disconnected = False
    api.resume(lost["order"])
    assert rec.of("exec:done")[-1]["cleanup"]["backups"] == 1 and _copies() == []


def test_failed_restore_holds_the_backup(monkeypatch):
    phone, api, rec = _ready(None)
    api.execute(REMOVE, [])

    def refuse(files):
        raise AdbError("command_failed", "Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]")

    monkeypatch.setattr(phone, "_install", refuse)
    api.undo(rec.of("exec:order")[0]["order"])
    assert rec.of("undo:done")[0]["errors"]
    assert api.backup_usage()["removable"] == 0
    assert api.clear_backups() == {"deleted": 0, "freed_bytes": 0, "kept": 1}
    assert _copies() == ["com.wlive.forecast"]


def test_clear_backups_on_demand():
    _phone, api, _rec = _ready(None)
    api.execute(REMOVE, [])
    before = api.backup_usage()
    assert before["count"] == before["removable"] == 1
    assert before["size_bytes"] == before["removable_bytes"] > 0
    assert api.clear_backups() == {"deleted": 1, "freed_bytes": before["size_bytes"], "kept": 0}
    assert api.backup_usage() == {"count": 0, "size_bytes": 0, "removable": 0, "removable_bytes": 0}


def test_apk_cache_cleanup_is_reported_without_backups():
    _phone, api, rec = _ready(None)
    api.save_settings({"apk_cache_clear_after_repair": True})
    entry = default_cache_dir() / "com.old" / "id"
    entry.mkdir(parents=True)
    (entry / "base.apk").write_bytes(b"x")
    api.execute(REMOVE, [])
    cleanup = rec.of("exec:done")[0]["cleanup"]
    assert cleanup["cache_bytes"] > 0 and cleanup["backups"] == cleanup["backups_bytes"] == 0
    assert _copies() == ["com.wlive.forecast"]


@pytest.mark.parametrize(("keep", "age", "left"), [
    (7, 8, []), (7, 6, ["com.wlive.forecast"]), (30, 8, ["com.wlive.forecast"]),
    (0, 0, []), (None, 50, ["com.wlive.forecast"]),
])
def test_opening_the_window_removes_backups_past_their_period(keep, age, left):
    _phone, api, rec = _ready(None)
    api.execute(REMOVE, [])
    number = rec.of("exec:order")[0]["order"]
    _age(age)
    api.save_settings({"backup_keep_days": keep})
    assert _copies() == ["com.wlive.forecast"]  # samo ustawienie niczego nie usuwa
    fresh, _ = make_api(make_cli_phone())
    assert _copies() == left
    assert [o["number"] for o in fresh.history(SERIAL)["orders"]] == [number]


def test_the_daily_loop_removes_backups_past_their_period(monkeypatch):
    _phone, api, _rec = _ready(None)
    api.execute(REMOVE, [])
    _age(8)
    api.save_settings({"backup_keep_days": 7})
    ticks = iter([False, True])
    monkeypatch.setattr(api, "_purge_stop", SimpleNamespace(wait=lambda every: next(ticks)))
    api._purge_loop(1.0)
    assert _copies() == []


def test_clear_backups_is_refused_while_a_job_runs():
    slow = SlowApk()
    api, rec = make_api(make_cli_phone(), sync=False, apk=slow)
    api.start_scan(SERIAL)
    rec.wait_for("apk:progress")
    assert api.clear_backups()["error"]["key"] == "busy"
    slow.release.set()
    rec.wait_for("apk:done")


def test_cleanup_failure_does_not_change_the_repair_result(monkeypatch):
    from admenot.engine import workflow

    def boom(*args, **kw):
        raise OSError("dysk")

    monkeypatch.setattr(workflow.backups, "clear", boom)
    _phone, api, rec = _ready(0)
    api.execute(REMOVE, [])
    done = rec.of("exec:done")[0]
    assert done["apps"][0]["outcome"] == "ok" and done["cleanup"] is None and rec.of("job:error") == []


def test_unplugged_backup_drive_is_not_a_removed_backup():
    _phone, api, _rec = _ready(None)
    api.execute(REMOVE, [])
    backups_dir().rename(backups_dir().with_name("odlaczony"))
    assert _gone(api) == {"com.wlive.forecast": False}


def test_backup_cleanup_does_not_hold_the_window(monkeypatch):
    # Folder kopii na wyłączonym dysku sieciowym odpowiada po kilkudziesięciu sekundach.
    from admenot.app import api as api_module

    save_settings({"backup_keep_days": 7})
    started, release = threading.Event(), threading.Event()

    def clear(*args, **kw):
        started.set()
        release.wait(10)

    monkeypatch.setattr(api_module.backups, "clear", clear)
    opened = threading.Event()
    made = []
    worker = threading.Thread(target=lambda: (made.append(make_api(make_cli_phone(), sync=False)[0]), opened.set()))
    worker.start()
    try:
        assert started.wait(10)
        assert opened.wait(5)
    finally:
        release.set()
        worker.join(10)
        made[0]._purge_stop.set()


def test_history_waits_only_a_moment_for_the_backup_folder(monkeypatch):
    from admenot.app import present

    _phone, api, _rec = _ready(None)
    api.execute(REMOVE, [])
    asked = []
    real = present.backup_states
    monkeypatch.setattr(present, "backup_states", lambda **kw: asked.append(kw) or real(**kw))
    assert api.history(SERIAL)["orders"]
    assert asked == [{"wait": present.BACKUP_WAIT_S}]
