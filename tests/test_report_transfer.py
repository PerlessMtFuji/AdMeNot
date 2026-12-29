import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from admenot.engine.journal.db import Journal
from admenot.engine.report.pdf import find_edge, html_to_pdf
from admenot.engine.report.texts import TRANSFER_TEXTS
from admenot.engine.report.transfer_model import APPS_NAMED, build_transfer_protocol
from admenot.engine.report.transfer_render import render_transfer_html
from admenot.engine.settings import ServiceInfo

NOW = datetime(2026, 11, 8, 15, 12)
COPY = "SRC/2026-11-01_100000"
SOURCE = {"manufacturer": "samsung", "model": "SM-A525F", "android": "14", "imei": "351234567890123",
          "serial": "SRCSER", "bytes": 30_000_000_000,
          "counts": {"contacts": 412, "sms": 8000, "mms": 230, "calls": 980, "files_photos": 14000,
                     "files_videos": 210, "files_downloads": 312, "files_whatsapp": 40},
          "selection_groups": ["contacts_messages", "files", "apps"]}
TARGET = {"manufacturer": "OPPO", "model": "CPH2239", "android": "13", "imei": "867654321098765",
          "market_name": "OPPO A54"}


def _files(**over):
    base = {"status": "complete", "target_serial": "T1", "files_done": 14562, "files_exists": 0,
            "apk_skipped": 0, "apk_suspicious_skipped": 0, "hashed": True,
            "groups": {"photos": {"done": 14000, "exists": 0, "skipped": 0, "failed": 0},
                       "videos": {"done": 210, "exists": 0, "skipped": 0, "failed": 0},
                       "downloads": {"done": 312, "exists": 0, "skipped": 0, "failed": 0},
                       "whatsapp": {"done": 40, "exists": 0, "skipped": 0, "failed": 0}}}
    base.update(over)
    return base


def _kind(written, **over):
    return {"written": written, "existed": 0, "skipped_synced": 0, "skipped_messenger": 0, "failed": 0,
            "manual": 0, "path": "app_process", "visible_warning": False, **over}


def _tel(**over):
    kinds = {"contacts": _kind(412), "sms": _kind(8000), "mms": _kind(230), "calls": _kind(980)}
    kinds.update(over)
    return {"kinds": kinds, "safety": {}, "manual": [], "cleanup": {"ok": True}, "synced_accounts": [],
            "seconds": 5, "stopped": False, "status": "complete"}


def _apps(rows):
    inst = sum(1 for r in rows if r["status"] == "installed")
    failed = {}
    for r in rows:
        if r["status"] == "failed":
            failed[r["reason"]] = failed.get(r["reason"], 0) + 1
    return {"selected": len(rows), "installed": inst, "exists": 0, "skipped": {}, "failed": failed,
            "codes": {}, "blocked": False, "stopped": False, "rows": rows, "play_installer": True}


def _row(label, status="installed", reason=None, package=None):
    return {"package": package or "com." + label.lower().replace(" ", ""), "label": label,
            "status": status, "reason": reason}


def _result(rows=None, status="done", **over):
    rows = [_row("Allegro"), _row("Bolt")] if rows is None else rows
    result = {"files": _files(), "tel": _tel(), "apps": _apps(rows), "status": status,
              "finished_at": "2026-11-08T14:00:00"}
    result.update(over)
    return result


@pytest.fixture
def journal(tmp_path):
    with Journal(tmp_path / "j.db") as j:
        yield j


def _order(journal, result=None, status="done", source=None, target=TARGET, whatsapp=False):
    order = journal.create_transfer_order(
        "SRCSER", "SM-A525F", "Anna K.", {"imei": "351234567890123"}, copy_id=COPY,
        source=source or SOURCE, received_at=datetime(2026, 11, 1, 10, 0),
        copy_expires=datetime(2026, 11, 15, 10, 0))
    if target is not None:
        journal.set_transfer_target(order.id, "T1", target)
    if result is not None:
        journal.save_transfer_result(order.id, result)
    journal.set_order_status(order.id, status)
    if whatsapp:
        journal.set_whatsapp_restored(order.id, True)
    return order


def _html(p):
    return render_transfer_html(p, ServiceInfo(name="Serwis GSM"), NOW)


def test_green_protocol_all_ok(journal):
    order = _order(journal, _result())
    p = build_transfer_protocol(journal, order.id, "pl", NOW)
    assert p.tone == "ok"
    assert [t.key for t in p.tiles] == ["contacts", "sms", "calls", "photos", "downloads", "whatsapp"]
    assert len(p.tiles) == 6 and all(t.tone == "ok" for t in p.tiles)
    # ✓ tylko przy tym, co naprawdę wróciło; WhatsApp bez potwierdzenia serwisanta go nie ma
    assert all("✓" in t.state for t in p.tiles if t.key != "whatsapp")
    assert "✓" not in next(t for t in p.tiles if t.key == "whatsapp").state
    assert p.apps_installed == p.apps_total == 2
    assert p.copy_until.isoformat() == "2026-11-15"
    assert "Serwis GSM" in _html(p) and "Anna K." in _html(p)


def test_warn_when_apps_failed(journal):
    rows = [_row("Allegro"), _row("Gra XYZ", "failed", "too_old"), _row("Pilot TV", "failed", "failed"),
            _row("Bolt")]
    order = _order(journal, _result(rows))
    p = build_transfer_protocol(journal, order.id, "pl", NOW)
    assert p.tone == "warn" and "2" in p.headline
    assert p.apps_problems == [("Gra XYZ", "za stara dla tego Androida"),
                               ("Pilot TV", "telefon odrzucił instalację")]
    assert (p.apps_installed, p.apps_total) == (2, 4)


def test_unknown_error_code_falls_back(journal):
    rows = [_row("Dziwna", "failed", "cosmic_ray")]
    p = build_transfer_protocol(journal, _order(journal, _result(rows)).id, "pl", NOW)
    assert p.apps_problems == [("Dziwna", "błąd instalacji (cosmic_ray)")]


def test_copy_deleted_protocol_still_builds(journal):
    order = _order(journal, _result())
    journal.mark_copy_deleted(COPY, datetime(2026, 11, 10, 9, 0))
    p = build_transfer_protocol(journal, order.id, "pl", NOW)
    assert p.copy_deleted.isoformat() == "2026-11-10" and p.copy_until is None
    assert "została usunięta" in _html(p)


def test_failed_restore_is_bad_and_marks_missing(journal):
    result = {"files": _files(), "tel": None, "apps": None, "status": "failed", "finished_at": None}
    order = _order(journal, result, status="failed")
    p = build_transfer_protocol(journal, order.id, "pl", NOW)
    assert p.tone == "bad"
    sms = next(t for t in p.tiles if t.key == "sms")
    assert sms.state == "nie wgrano" and sms.tone == "bad"
    assert next(t for t in p.tiles if t.key == "photos").tone == "ok"


def test_no_result_at_all_is_bad(journal):
    order = _order(journal, None, status="expired", target=None)
    p = build_transfer_protocol(journal, order.id, "pl", NOW)
    assert p.tone == "bad" and p.target is None
    assert all(t.state == "nie wgrano" for t in p.tiles)
    assert "nie wgrano" in _html(p)


def test_partial_category_is_warn(journal):
    result = _result()
    result["files"]["groups"]["downloads"] = {"done": 311, "exists": 0, "skipped": 0, "failed": 0}
    result["files"]["apk_skipped"] = 1
    p = build_transfer_protocol(journal, _order(journal, result).id, "pl", NOW)
    tile = next(t for t in p.tiles if t.key == "downloads")
    assert tile.tone == "warn" and tile.count == "311 z 312"
    assert "szkodliwe" in tile.state and p.tone == "warn"
    assert "usunięto" not in _html(p)


def test_whatsapp_restored_drops_client_hint(journal):
    pending = build_transfer_protocol(journal, _order(journal, _result()).id, "pl", NOW)
    assert pending.whatsapp == "on_phone" and "Przywróć" in _html(pending)
    assert "Czaty przywrócone" not in _html(pending) and "jeszcze nieprzywrócone" in _html(pending)
    done = build_transfer_protocol(journal, _order(journal, _result(), whatsapp=True).id, "pl", NOW)
    assert done.whatsapp == "restored"
    html = _html(done)
    assert "Przywróć" not in html and "Czaty przywrócone" in html
    assert "Sklepu Play" in html and "zaloguj" in html.lower()


def test_many_apps_named_limit_and_escaping(journal):
    rows = [_row("<b>&x 🙂" if i == 0 else f"App{i:03d}", package=f"com.p{i}") for i in range(120)]
    p = build_transfer_protocol(journal, _order(journal, _result(rows)).id, "pl", NOW)
    assert len(p.apps_named) == APPS_NAMED == 8 and p.apps_more == 112
    html = _html(p)
    assert "&lt;b&gt;&amp;x" in html and "<b>&x" not in html


def test_no_client_duty_section(journal):
    html = _html(build_transfer_protocol(journal, _order(journal, _result()).id, "pl", NOW))
    assert "Do zrobienia z klientem" not in html and "usunięto" not in html.lower()
    assert "<svg" in html and "@page" in html


def test_imei_shown_serial_only_without_imei(journal):
    p = build_transfer_protocol(journal, _order(journal, _result()).id, "pl", NOW)
    html = _html(p)
    assert "351234567890123" in html and "SRCSER" not in html
    src = {**SOURCE, "imei": None}
    p2 = build_transfer_protocol(journal, _order(journal, _result(), source=src).id, "pl", NOW)
    assert "SRCSER" in _html(p2)


def test_english_protocol(journal):
    p = build_transfer_protocol(journal, _order(journal, _result()).id, "en", NOW)
    html = _html(p)
    assert "Data transfer report" in html and "Contacts" in html and "of 412" in html


def test_texts_keys_match():
    def shape(x):
        return {k: shape(v) for k, v in x.items()} if isinstance(x, dict) else None
    assert shape(TRANSFER_TEXTS["pl"]) == shape(TRANSFER_TEXTS["en"])


def test_issued_date_is_now(journal):
    order = _order(journal, _result())
    p = build_transfer_protocol(journal, order.id, "pl", NOW + timedelta(days=1))
    assert p.issued == NOW + timedelta(days=1) and p.received == datetime(2026, 11, 1, 10, 0)


def test_malicious_apps_line_shown_only_when_counted(journal):
    src = {**SOURCE, "counts": {**SOURCE["counts"], "apps_malicious": 3}}
    p = build_transfer_protocol(journal, _order(journal, _result(), source=src).id, "pl", NOW)
    assert p.apps_malicious_skipped == 3
    html = _html(p)
    assert "Pominięto 3 aplikacji ocenionych jako szkodliwe" in html and "usunięto" not in html.lower()
    zero = build_transfer_protocol(journal, _order(journal, _result()).id, "pl", NOW)
    assert zero.apps_malicious_skipped == 0 and "szkodliwe" not in _html(zero)


def test_suspicious_skips_are_not_called_harmful(journal):
    result = _result()
    result["files"]["groups"]["downloads"]["done"] = 311
    result["files"]["apk_suspicious_skipped"] = 1
    tile = next(t for t in build_transfer_protocol(journal, _order(journal, result).id, "pl", NOW).tiles
                if t.key == "downloads")
    assert "podejrzane" in tile.state and "szkodliwe" not in tile.state


def test_malicious_wording_not_used_when_files_failed(journal):
    result = _result()
    result["files"]["groups"]["downloads"] = {"done": 310, "exists": 0, "skipped": 0, "failed": 1}
    result["files"]["apk_skipped"] = 1
    tile = next(t for t in build_transfer_protocol(journal, _order(journal, result).id, "pl", NOW).tiles
                if t.key == "downloads")
    assert "szkodliwe" not in tile.state


def test_ok_headline_makes_no_overclaim(journal):
    p = build_transfer_protocol(journal, _order(journal, _result()).id, "pl", NOW)
    assert p.headline == "Dane przeniesione."


def test_done_order_with_missing_stage_is_bad(journal):
    result = _result(tel=None)
    p = build_transfer_protocol(journal, _order(journal, result).id, "pl", NOW)
    assert p.tone == "bad" and p.headline.startswith("Wgrywanie przerwane")


@pytest.mark.parametrize("field", ["tel_error", "apps_error"])
def test_stage_error_is_bad(journal, field):
    result = _result(status="failed", **{field: "restore_failed"})
    p = build_transfer_protocol(journal, _order(journal, result, status="failed").id, "pl", NOW)
    assert p.tone == "bad"
    done = _order(journal, _result(**{field: "x"}))  # nawet zapisany jako done: błąd etapu = bad
    assert build_transfer_protocol(journal, done.id, "pl", NOW).tone == "bad"


def test_unselected_category_has_no_tile(journal):
    src = {**SOURCE, "selection_groups": ["contacts_messages"]}
    p = build_transfer_protocol(journal, _order(journal, _result(), source=src).id, "pl", NOW)
    assert [t.key for t in p.tiles] == ["contacts", "sms", "calls"]
    src2 = {**SOURCE, "counts": {k: v for k, v in SOURCE["counts"].items() if k != "calls"}}
    p2 = build_transfer_protocol(journal, _order(journal, _result(), source=src2).id, "pl", NOW)
    assert "calls" not in [t.key for t in p2.tiles]


# --- wybór przy wgrywaniu (`choice`): odznaczone kategorie to nie porażka ---------------------------
def _choice(groups=("photos", "videos", "downloads", "whatsapp"), tel=("contacts", "sms", "mms", "calls"), apps=2,
            tel_plan=None):
    plan = {"contacts": {"write": 412, "existing": 0, "synced": 0, "messenger": 0},
            "sms": {"write": 8000, "existing": 0, "synced": 0, "messenger": 0},
            "mms": {"write": 230, "existing": 0, "synced": 0, "messenger": 0},
            "calls": {"write": 980, "existing": 0, "synced": 0, "messenger": 0}}
    plan.update(tel_plan or {})
    return {"groups": list(groups), "tel": list(tel), "apps": apps, "tel_plan": plan}


def test_deselected_synced_contacts_are_ok_with_sync_wording(journal):
    tel = _tel()
    del tel["kinds"]["contacts"]
    choice = _choice(tel=("sms", "mms", "calls"),
                     tel_plan={"contacts": {"write": 0, "existing": 12, "synced": 400, "messenger": 0}})
    p = build_transfer_protocol(journal, _order(journal, _result(tel=tel, choice=choice)).id, "pl", NOW)
    contacts = next(t for t in p.tiles if t.key == "contacts")
    # całość na górze, podział pod spodem — nie „12 z 412”, które wygląda na zgubione kontakty
    assert contacts.tone == "ok" and contacts.count == "412" and contacts.state == "✓ 12 wgrano, 400 z konta"
    assert p.tone == "ok" and p.headline == "Dane przeniesione."
    assert "nie wgrano" not in _html(p) and "przerwane" not in _html(p)


def test_deselected_tel_kind_with_records_is_neutral(journal):
    tel = _tel()
    del tel["kinds"]["calls"]
    choice = _choice(tel=("contacts", "sms", "mms"))
    p = build_transfer_protocol(journal, _order(journal, _result(tel=tel, choice=choice)).id, "pl", NOW)
    calls = next(t for t in p.tiles if t.key == "calls")
    assert calls.tone == "mut" and calls.state == "nie wybrano do wgrania"
    assert p.tone == "ok" and "nie wgrano" not in _html(p)


def test_deselected_file_group_is_no_failure(journal):
    files = _files(groups={g: v for g, v in _files()["groups"].items() if g != "downloads"})
    files["groups"]["downloads"] = {"done": 0, "exists": 0, "skipped": 312, "failed": 0}
    choice = _choice(groups=("photos", "videos", "whatsapp"))
    p = build_transfer_protocol(journal, _order(journal, _result(files=files, choice=choice)).id, "pl", NOW)
    assert "downloads" not in [t.key for t in p.tiles]
    assert p.tone == "ok" and all(t.tone == "ok" for t in p.tiles)


def test_deselected_member_of_tile_not_counted(journal):
    files = _files()
    files["groups"]["videos"] = {"done": 0, "exists": 0, "skipped": 210, "failed": 0}
    choice = _choice(groups=("photos", "downloads", "whatsapp"))
    p = build_transfer_protocol(journal, _order(journal, _result(files=files, choice=choice)).id, "pl", NOW)
    photos = next(t for t in p.tiles if t.key == "photos")
    assert photos.tone == "ok" and photos.count == "14 000 z 14 000"


def test_no_files_chosen_has_no_file_tiles(journal):
    choice = _choice(groups=())
    p = build_transfer_protocol(journal, _order(journal, _result(files=None, choice=choice)).id, "pl", NOW)
    assert [t.key for t in p.tiles] == ["contacts", "sms", "calls"] and p.tone == "ok"


def test_zero_apps_chosen_has_no_apps_failure(journal):
    choice = _choice(apps=0)
    src = {**SOURCE, "counts": {**SOURCE["counts"], "apps": 5}}
    order = _order(journal, _result(apps=None, choice=choice), source=src)
    p = build_transfer_protocol(journal, order.id, "pl", NOW)
    assert p.tone == "ok" and p.apps_total == 0
    html = _html(p)
    assert "Aplikacje nie zostały wgrane" not in html and p.headline == "Dane przeniesione."


def test_interrupted_chosen_stage_still_bad(journal):
    choice = _choice()
    result = _result(tel=None, apps=None, status="failed", choice=choice)
    p = build_transfer_protocol(journal, _order(journal, result, status="failed").id, "pl", NOW)
    assert p.tone == "bad" and p.headline.startswith("Wgrywanie przerwane")
    assert next(t for t in p.tiles if t.key == "contacts").tone == "bad"
    assert p.apps_total == 2 and p.apps_installed == 0
    done = _result(apps=None, choice=choice)  # zapisany jako done, ale wybranych aplikacji nie ma
    q = build_transfer_protocol(journal, _order(journal, done).id, "pl", NOW)
    assert q.tone == "warn" and "Aplikacje nie zostały wgrane" in q.headline


def _fail(kind, name, reason, folder="", count=1, group="photos"):
    return {"kind": kind, "group": group, "name": name, "folder": folder, "reason": reason, "count": count,
            "retryable": True}


def test_report_lists_failed_files_and_tel(journal):
    failures = [_fail("file", "IMG_1.jpg", "denied", "DCIM/Camera"), _fail("file", "a.pdf", "no_space", "Download"),
                _fail("tel", "sms", "other", count=3, group="sms")]
    order = _order(journal, _result(failures=failures))
    p = build_transfer_protocol(journal, order.id, "pl", NOW)
    html = _html(p)
    assert "DCIM/Camera/IMG_1.jpg" in html and "Download/a.pdf" in html
    assert "telefon odmówił dostępu" in html and "brak miejsca" in html
    assert "SMS" in html and "inny błąd (3)" in html
    assert "denied" not in html and "no_space" not in html
    en = _html(build_transfer_protocol(journal, order.id, "en", NOW))
    assert "the phone denied access" in en and "other error (3)" in en


def test_full_report_lists_all_failures(journal):
    failures = [_fail("file", f"f{i:02}.jpg", "other", "DCIM") for i in range(40)]
    order = _order(journal, _result(failures=failures))
    html = _html(build_transfer_protocol(journal, order.id, "pl", NOW))
    assert all(f"DCIM/f{i:02}.jpg" in html for i in range(40))


def test_old_result_without_failures_renders_as_before(journal):
    p = build_transfer_protocol(journal, _order(journal, _result()).id, "pl", NOW)
    assert p.data_problems == [] and p.tone == "ok"
    assert t_title(p) not in _html(p)


def t_title(p):
    return TRANSFER_TEXTS[p.lang]["fail_title"]


# --- wersja na jednej stronie (spec 2026-12-29 §1.4) -------------------------------------------

FOOTER = "Warunki gwarancji i reklamacji serwisu. " * 13
MORE = "i jeszcze 7 — pełną listę ma serwis"


def _compact(p, service=None, **kw):
    return render_transfer_html(p, service or ServiceInfo(name="Serwis GSM"), NOW, compact=True, **kw)


def _protocol(journal, lang="pl", files=0, apps=0, **kw):
    failures = [_fail("file", f"plik{i:03}.jpg", "other", "DCIM/Camera") for i in range(files)]
    rows = [_row("Allegro"), *(_row(f"Gra {i:02}", "failed", "too_old") for i in range(apps))]
    return build_transfer_protocol(journal, _order(journal, _result(rows, failures=failures), **kw).id, lang, NOW)


def test_full_report_is_the_default_and_keeps_every_failure(journal):
    p = _protocol(journal, files=40, apps=12)
    html = _html(p)
    assert html == render_transfer_html(p, ServiceInfo(name="Serwis GSM"), NOW, compact=False)
    assert all(f"DCIM/Camera/plik{i:03}.jpg" in html for i in range(40)) and MORE not in html


def test_compact_lists_five_failures_and_counts_the_rest(journal):
    html = _compact(_protocol(journal, files=12))
    assert html.count(".jpg") == 5 and html.count(MORE) == 1
    assert "plik000.jpg · DCIM/Camera" in html and "DCIM/Camera/" not in html
    html = _compact(_protocol(journal, apps=12))
    assert html.count("za stara dla tego Androida") == 5 and html.count(MORE) == 1
    assert "innych z problemem" not in html


def test_compact_file_without_a_folder_and_phone_data(journal):
    failures = [_fail("file", "IMG_1.jpg", "denied"), _fail("tel", "sms", "other", count=3, group="sms")]
    p = build_transfer_protocol(journal, _order(journal, _result(failures=failures)).id, "pl", NOW)
    html = _compact(p)
    assert "<b>IMG_1.jpg</b>" in html and "<b>SMS</b>" in html and "i jeszcze" not in html


def test_compact_shortens_boxes_before_names_and_lists(journal):
    calm = _compact(_protocol(journal))
    assert 'class="box"' in calm and "Allegro" in calm
    full = _compact(_worst(journal, "pl"), ServiceInfo("Serwis " * 12, "ul. Próbna 1 " * 8, footer=FOOTER[:500]))
    assert 'class="box"' not in full
    for text in TRANSFER_TEXTS["pl"]["cannot"]:  # treść ramek zostaje, zmienia się tylko układ
        assert text in full
    assert "Aplikację banku" in full and FOOTER[:500].strip() in full


def _worst(journal, lang):
    wide = "W" * 80
    counts = {**SOURCE["counts"], "files_others": 90, "apps_malicious": 3}
    source = {**SOURCE, "manufacturer": "", "market_name": wide, "counts": counts}
    failures = [_fail("file", f"{'W' * 110}{i}.jpg", "verify", "DCIM/Camera/" + "W" * 60) for i in range(400)]
    rows = [_row(f"{i:02} {wide}", "failed", "user_restricted") for i in range(60)]
    rows += [_row(f"{wide} {i}") for i in range(20)]
    groups = {**_files()["groups"], "others": {"done": 10, "exists": 0, "skipped": 0, "failed": 80}}
    order = journal.create_transfer_order(
        "SRCSER", None, wide, None, copy_id=f"{COPY}-{lang}", source=source, received_at=NOW,
        copy_expires=NOW + timedelta(days=7))
    journal.set_transfer_target(order.id, "T1", {**TARGET, "market_name": wide, "manufacturer": ""})
    journal.save_transfer_result(order.id, _result(rows, files=_files(groups=groups), failures=failures))
    journal.set_order_status(order.id, "done")
    return build_transfer_protocol(journal, order.id, lang, NOW)


@pytest.mark.skipif(find_edge() is None, reason="Microsoft Edge nie jest zainstalowany")
def test_compact_is_one_page_without_the_clip(journal, tmp_path):
    logo = tmp_path / "logo.svg"
    logo.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="900" height="300"><rect width="900" height="300"/></svg>',
                    "utf-8")
    broken = ServiceInfo("Serwis telefonów " * 4, "ul. Bardzo Długa 123, 00-000 Miejscowość", "600 000 000", logo,
                         "biuro@serwis.example.com", "1234563218", "serwis.example.com", "Jan Kowalski",
                         "\n".join(["Warunki gwarancji i reklamacji, WWWWWW"] * 13)[:500])
    calm = ServiceInfo("Serwis GSM", "ul. Próbna 1", "600 000 000", technician="Jan Kowalski", footer="Gwarancja 30 dni")
    pages = {}
    for lang in ("pl", "en"):
        worst = _worst(journal, lang)
        assert len(worst.tiles) == 7
        pages[f"{lang}-najgorszy"] = _compact(worst, broken, clip=False)
        pages[f"{lang}-zwykly"] = _compact(_protocol(journal, lang), calm, clip=False)
        assert 'class="box"' in pages[f"{lang}-zwykly"]

    def printed(name):
        html = tmp_path / f"{name}.html"
        html.write_text(pages[name], "utf-8")
        html_to_pdf(html, html.with_suffix(".pdf"))
        return name, len(re.findall(rb"/Type\s*/Page\b", html.with_suffix(".pdf").read_bytes()))

    with ThreadPoolExecutor(4) as pool:
        assert dict(pool.map(printed, pages)) == dict.fromkeys(pages, 1)
