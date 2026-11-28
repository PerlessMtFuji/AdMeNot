import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "telemetry.py"
ID = "3f2a9c1e-5b7d-4e8f-9a0b-1c2d3e4f5a6b"


@pytest.fixture(scope="module")
def script():
    sys.path.insert(0, str(SCRIPT.parent))  # skrypt importuje `reports` z tego samego katalogu
    try:
        spec = importlib.util.spec_from_file_location("telemetry_script", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path.remove(str(SCRIPT.parent))


class Wrangler:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def __call__(self, args, **kw):
        self.sql.append(args[args.index("--command") + 1])
        return subprocess.CompletedProcess(args, 0, json.dumps([{"results": self.rows}]), "")


@pytest.mark.parametrize("command", [["active"], ["phones"], ["verdicts"], ["packages"],
                                     ["packages", "--left"], ["missed"]])
def test_queries_run_and_print(script, command, capsys):
    run = Wrangler([{"a": 1, "b": "x\x1b[31m"}])
    assert script.main([*command, "--days", "7", "--local"], run=run) == 0
    assert "-7 days" in run.sql[0] and "\x1b" not in capsys.readouterr().out


def test_delete_checks_uuid(script):
    run = Wrangler([{"install": ID}, {"install": ID}])
    assert script.main(["delete", "abc"], run=run) == 2 and run.sql == []
    assert script.main(["delete", ID], run=run) == 0
    assert f"install = '{ID}'" in run.sql[0]


def test_days_must_be_positive(script):
    with pytest.raises(SystemExit):
        script.main(["active", "--days", "0"], run=Wrangler([]))


def _db(*events):
    """Prawdziwa tabela z migracji serwera; zapytania skryptu wykonywane przez SQLite."""
    import sqlite3

    db = sqlite3.connect(":memory:")
    sql = (ROOT / "server" / "migrations" / "0003_telemetry.sql").read_text("utf-8")
    db.executescript(sql.replace("UPDATE schema_info SET version = 3;", ""))
    for e in events:
        db.execute("INSERT INTO events VALUES (?, datetime('now'), ?, ?, ?, ?)",
                   (ID, "2026-10-10T13:00:00Z", e["type"], "0.9.2", json.dumps(e)))
    return db


def _scan(session, apk_stage, review, packages):
    return {"type": "scan", "session": session, "apk_stage": apk_stage, "apps": 10,
            "verdicts": {"malicious": 0, "suspicious": 0, "review": review},
            "packages": [{"package": p, "verdict": "review"} for p in packages]}


def test_verdicts_and_left_use_the_final_scan_of_a_session(script):
    db = _db(_scan("s1", False, 1, ["a.a"]), _scan("s1", True, 3, ["a.a", "b.b", "c.c"]),
             _scan("s2", False, 2, ["d.d", "e.e"]),
             {"type": "repair", "session": "s1", "packages": [{"package": "b.b"}]})
    cur = db.execute(script.QUERIES["verdicts"](30))
    names = [c[0] for c in cur.description]
    scan = next(dict(zip(names, r)) for r in cur.fetchall() if r[0] == "scan")
    assert (scan["events"], scan["review"]) == (2, 5)  # s1 po APK (3) + s2 bez APK (2)
    left = {r[0] for r in db.execute(script.QUERIES["left"](30))}
    assert left == {"a.a", "c.c", "d.d", "e.e"}


def test_manual_mode_is_not_left_and_blind_picks_not_flagged_are_missed(script):
    manual = {**_scan("s3", False, 1, ["f.f"]), "apk_mode": "manual"}
    repair = {"type": "repair", "session": "s3", "sources": {"flagged": 0, "manual": 0, "blind": 2},
              "packages": [{"package": "f.f", "source": "blind"}, {"package": "g.g", "source": "blind"}]}
    db = _db(manual, repair)
    assert list(db.execute(script.QUERIES["left"](30))) == []  # ukryte werdykty to nie przeoczenia serwisanta
    assert [r[0] for r in db.execute(script.QUERIES["missed"](30))] == ["g.g"]  # f.f było w skanie


DEVICE = {"device": {"manufacturer": "OPPO", "model": "CPH2483", "android": "14"}}


def _fields(db, script, type_="all", by="none"):
    cur = db.execute(script.fields_query(30, type_, by))
    names = [c[0] for c in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def test_fields_aggregates_numbers(script):
    rows = _fields(_db({"type": "explorer", "seconds": 10, "mb_s": 30},
                       {"type": "explorer", "seconds": 30, "mb_s": None}), script, "explorer")
    sec = next(r for r in rows if r["field"] == "seconds")
    assert (sec["value"], sec["events"], sec["installs"], sec["sum"], sec["min"], sec["max"], sec["avg"]) \
        == (None, 2, 1, 40, 10, 30, 20.0)
    mb = [r for r in rows if r["field"] == "mb_s"]
    assert {(r["value"], r["events"]) for r in mb} == {(None, 1), ("null", 1)}  # liczba albo brak pomiaru


def test_fields_counts_text_and_flags(script):
    rows = _fields(_db({"type": "transfer_report", "status": "ok", "whatsapp_restored": True},
                       {"type": "transfer_report", "status": "ok", "whatsapp_restored": False}),
                   script, "transfer_report")
    got = {(r["field"], r["value"]): r["events"] for r in rows}
    assert got[("status", "ok")] == 2
    assert got[("whatsapp_restored", "true")] == 1 and got[("whatsapp_restored", "false")] == 1
    assert all(r["sum"] is None for r in rows if r["field"] == "whatsapp_restored")  # flaga to nie liczba


def test_fields_merges_array_items_and_skips_private_paths(script):
    rows = _fields(_db({"type": "repair", "session": "s1", "errors": ["adb_timeout", "denied"],
                        "packages": [{"package": "a.a"}], "devices_seen": 2, **DEVICE}), script, "repair")
    fields = {r["field"] for r in rows}
    assert {"errors[]", "devices_seen"} <= fields  # pomijanie po segmencie, nie po prefiksie napisu
    assert not fields & {"install", "type", "t", "session"}
    assert not any(f.startswith(("device.", "packages")) for f in fields)
    assert {(r["value"], r["events"]) for r in rows if r["field"] == "errors[]"} \
        == {("adb_timeout", 1), ("denied", 1)}


def test_fields_groups_by_phone_android_app(script):
    db = _db({"type": "scan", "apps": 5, **DEVICE}, {"type": "start", "mode": "simple"})
    assert {r["grp"] for r in _fields(db, script, "all", "phone")} == {"OPPO CPH2483", "—"}
    assert {r["grp"] for r in _fields(db, script, "all", "android")} == {"14", "—"}
    assert {r["grp"] for r in _fields(db, script, "all", "app")} == {"0.9.2"}
    assert {r["grp"] for r in _fields(db, script, "all", "none")} == {"*"}
    assert {r["type"] for r in _fields(db, script)} == {"scan", "start"}
    assert {r["type"] for r in _fields(db, script, "start")} == {"start"}


def test_fields_query_rejects_unknown_values(script):
    with pytest.raises(ValueError):
        script.fields_query(30, "scan'; DROP TABLE events; --", "none")
    with pytest.raises(ValueError):
        script.fields_query(30, "scan", "model")


def test_fields_command_runs_and_cleans_output(script, capsys):
    run = Wrangler([{"grp": "*", "type": "start", "field": "os", "value": "Win\x1b[31m"}])
    assert script.main(["fields", "start", "--by", "phone", "--days", "7", "--local"], run=run) == 0
    assert "-7 days" in run.sql[0] and "json_tree" in run.sql[0]
    assert "\x1b" not in capsys.readouterr().out  # tekst z obcej instalacji bez znaków sterujących


def test_fields_command_defaults_and_rejects_unknown_type(script):
    run = Wrangler([])
    assert script.main(["fields", "all"], run=run) == 0 and "-90 days" in run.sql[0]
    with pytest.raises(SystemExit):
        script.main(["fields", "nope"], run=Wrangler([]))


def test_fields_keeps_empty_lists_and_dicts(script):
    rows = _fields(_db({"type": "repair", "errors": []}, {"type": "explorer", "errors": {}}), script)
    got = {(r["type"], r["field"], r["value"]): r["events"] for r in rows}
    assert got[("repair", "errors", "[]")] == 1 and got[("explorer", "errors", "{}")] == 1


def test_print_keeps_one_row_per_record(script, capsys):
    script._print([{"field": "os", "value": "Win\tfake\nrow\r"}])
    assert capsys.readouterr().out.splitlines() == ["field\tvalue", "os\tWin fake row"]
