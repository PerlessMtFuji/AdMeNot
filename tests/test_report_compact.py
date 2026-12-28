"""Protokół na jednej stronie (spec 2026-12-29 §1): wybór wierszy, budżet miejsca i wydruk w Edge."""

import base64
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime

import pytest
from test_report_render import FULL_SCOPE, GENERATED, make_protocol

from admenot.engine.journal.db import Journal
from admenot.engine.paths import journal_path
from admenot.engine.report import files
from admenot.engine.report.compact import fit_rows, render_compact_html, split_rows
from admenot.engine.report.fit import cut_list, footer_text, text_lines
from admenot.engine.report.model import (
    AppRow,
    Consent,
    DeviceBlock,
    PhoneCheck,
    PhoneCheckRow,
    ProtocolShot,
    Recommendation,
    ScanScope,
    build_protocol,
)
from admenot.engine.report.pdf import find_edge, html_to_pdf
from admenot.engine.report.render import render_html
from admenot.engine.report.texts import TEXTS
from admenot.engine.report.transfer_model import build_transfer_protocol
from admenot.engine.report.transfer_render import render_transfer_html
from admenot.engine.settings import ServiceInfo, save_settings

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
SERVICE = ServiceInfo("Serwis testowy", "ul. Próbna 1", "600 000 000", None, "biuro@example.com", "1234563218",
                      "example.com", "Jan Kowalski", "Gwarancja 30 dni")


def row(package, verdict="review", outcome="none", level=None, **kw):
    return AppRow(package, kw.pop("label", None), verdict, kw.pop("problems", ["Reklamy"]),
                  level or (None if outcome == "none" else "disable"), outcome, **kw)


def compact(service=SERVICE, **changes):
    return render_compact_html(make_protocol(**changes), service, GENERATED)


def text_of(html):
    body = re.sub(r"<style>.*?</style>", "", html, flags=re.DOTALL)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))


# --- fit.py -----------------------------------------------------------------------------------

def test_text_lines_counts_wrapped_and_explicit_lines():
    assert text_lines("", 20) == 0
    assert text_lines("krótko", 20) == 1
    assert text_lines("raz\ndwa", 20) == 2
    assert text_lines("słowo " * 10, 20) >= 3
    assert text_lines("a" * 100, 20) >= 5  # długi wyraz łamie się w środku
    assert text_lines("W" * 40, 20) > text_lines("i" * 40, 20)  # szerokie znaki zajmują więcej


def test_cut_list_says_how_many_are_hidden():
    assert cut_list(["a", "b"], 3) == (["a", "b"], 0)
    assert cut_list(["a", "b", "c", "d", "e"], 3) == (["a", "b", "c"], 2)
    assert cut_list(["a"], 0) == ([], 1)


def test_footer_keeps_four_lines_and_joins_more():
    assert footer_text(None) is None and footer_text("  \n ") is None
    assert footer_text("a\nb\nc\nd") == "a<br>b<br>c<br>d"
    assert footer_text("a\nb\nc\n\nd\ne") == "a · b · c · d · e"
    assert footer_text("<b>&") == "&lt;b&gt;&amp;"
    long = "x" * 500
    assert str(footer_text(long)) == long


# --- wybór wierszy ----------------------------------------------------------------------------

def test_split_rows_puts_unfinished_first_then_untouched_threats():
    rows = [row("done", outcome="done"), row("watch"), row("bad", "malicious"), row("active", outcome="still_active"),
            row("watch2", incomplete=True, gaps=["apk"]), row("susp", "suspicious"), row("undone", outcome="undone"),
            row("cut", outcome="interrupted"), row("failed", outcome="failed")]
    table, unchanged = split_rows(rows)
    assert [r.package for r in table] == ["failed", "cut", "active", "bad", "susp", "done", "undone"]
    assert [r.package for r in unchanged] == ["watch", "watch2"]


def test_fit_rows_shortens_in_stages():
    rows = [row(f"com.app{i}", outcome="done") for i in range(150)]
    free = 120.0
    assert fit_rows(rows[:11], free).stage == 1 and fit_rows(rows[:11], free).shown == rows[:11]
    assert fit_rows(rows[:40], free).stage == 2 and fit_rows(rows[:40], free).shown == rows[:40]
    cut = fit_rows(rows, free)
    assert cut.stage == 3 and 0 < len(cut.shown) < 150 and len(cut.shown) + cut.hidden == 150
    assert cut.shown == rows[:len(cut.shown)]
    none = fit_rows([], free)
    assert (none.stage, none.shown, none.hidden) == (1, [], 0)
    full = fit_rows(rows, -5.0)
    assert (full.stage, full.shown, full.hidden) == (3, [], 150)


# --- treść ------------------------------------------------------------------------------------

def test_table_gives_the_first_reason_and_an_untouched_threat_its_verdict():
    html = text_of(compact(rows=[
        row("com.a", "malicious", "done", "remove", label="Cleaner", problems=["Ukryta ikona", "Reklamy nad aplikacjami"]),
        row("com.b", "suspicious", label="Pogoda", problems=[]), row("com.c", label="Gra")]))
    assert "Ukryta ikona" in html and "Reklamy nad aplikacjami" not in html
    assert "Podejrzana: bez zmian" in html and "—" in html
    assert "Do sprawdzenia, bez zmian (1): Gra" in html
    assert "usunięto 1 · bez zmian 1" in html


def test_recommendations_are_limited_and_name_three_apps():
    rows = [row(f"com.f{i}", outcome="failed", label=f"Aplikacja {i}") for i in range(5)]
    recs = [Recommendation("unfinished", {"apps": ", ".join(r.label for r in rows)}), Recommendation("incomplete_scan"),
            Recommendation("disabled"), Recommendation("old_patch", {"date": "2024-01-01"}), Recommendation("general")]
    html = compact(rows=rows, recommendations=recs)
    assert html.count("<li>") == 3
    assert "Nie wszystko udało się naprawić: Aplikacja 0, Aplikacja 1, Aplikacja 2 i jeszcze 2." in html
    assert "Ostatnie poprawki" not in html


def test_long_list_of_unchanged_apps_says_how_many_are_missing():
    rows = [row(f"com.w{i}", label=f"Bardzo zwyczajna aplikacja {i}") for i in range(60)]
    html = text_of(compact(rows=rows, recommendations=[Recommendation("general")]))
    assert "Do sprawdzenia, bez zmian (60): Bardzo zwyczajna aplikacja 0," in html
    shown = html.count("Bardzo zwyczajna aplikacja")
    assert 3 < shown < 60 and f"i jeszcze {60 - shown}" in html


def test_all_service_and_client_data_stay():
    html = compact(consent=Consent("AB12", datetime(2026, 9, 26, 13, 55), datetime(2026, 9, 26, 13, 56)), manual=True)
    text = text_of(html)
    for part in ("ZS/2026/0926/01", "Samsung Galaxy A14", "SM-A145R", "Android 14", "R58T00TEST", "26.09.2026",
                 "Serwis testowy", "ul. Próbna 1", "600 000 000", "biuro@example.com", "example.com", "NIP 1234563218",
                 "Jan Kowalski", "Podpis serwisanta", "Gwarancja 30 dni", "kod AB12, 13:55", "wskazał serwisant"):
        assert part in text, part
    assert "Anna &lt;b&gt;Nowak&lt;/b&gt; &amp; Syn" in html and "<script>" not in html
    assert "2026-07-01" not in text  # data poprawek tylko w zaleceniu


def test_imei_replaces_the_serial_number():
    device = DeviceBlock("Samsung Galaxy A14", "SM-A145R", "14", "R58T00TEST", None, "499001200000004")
    text = text_of(compact(device=device))
    assert "IMEI 499001200000004" in text and "R58T00TEST" not in text


def test_no_screenshots_and_no_phone_picture(tmp_path):
    image = tmp_path / "1.jpg"
    image.write_bytes(b"JPG")
    html = compact(screenshots=[ProtocolShot(image, GENERATED, {})])
    assert "Załącznik" not in html and "<img" not in html


def test_scope_and_phone_state_take_one_short_line_each():
    rows = [PhoneCheckRow("Chrome", f"w{i}.example", "active", o) for i, o in
            enumerate(["done"] * 4 + ["failed", "none"])]
    rows.append(PhoneCheckRow("Opera", None, "unsupported", "none"))
    text = text_of(compact(scope=ScanScope([10], False, True, 5.0, 2),
                           phone_checks=[PhoneCheck("site_notifications", "review", rows)]))
    assert ("Stan telefonu: wyłączono powiadomienia witryn: 4 · nie powiodło się: 1 · bez zmian: 1"
            " · niesprawdzone przeglądarki: 1") in text
    assert "Zakres skanu niepełny: " in text and "mało danych o zachowaniu aplikacji" in text
    text = text_of(compact(phone_checks=[PhoneCheck("site_notifications", "ok", [])]))
    assert "Stan telefonu: nie znaleziono witryn z włączonymi powiadomieniami" in text
    text = text_of(compact(phone_checks=[PhoneCheck("site_notifications", "unrecognized", [])]))
    assert "Stan telefonu: nie udało się odczytać ustawień powiadomień" in text


def test_without_table_rows_the_result_still_says_something():
    assert "Nie wykryto oznak zagrożenia w zakresie wykonanego skanu." in text_of(compact(rows=[]))
    assert "Nie znaleziono aplikacji wymagających działań." in text_of(compact(rows=[], manual=True))
    no_scan = text_of(compact(rows=[row("com.a", None, "done", problems=[])], has_scan=False, scope=None))
    assert "Brak zapisu skanu" in no_scan


def test_hidden_rows_are_counted():
    rows = [row(f"com.x{i}", "suspicious", "done", label=f"Aplikacja {i}") for i in range(400)]
    text = text_of(compact(rows=rows))
    hidden = int(re.search(r"i jeszcze (\d+) aplikac\w+ — pełną listę ma serwis", text).group(1))
    assert text.count("Wyłączono") + hidden == 400


def test_compact_texts_have_the_same_keys():
    def keys(value):
        return {k: keys(v) for k, v in value.items()} if isinstance(value, dict) else None

    assert keys(TEXTS["pl"]["compact"]) == keys(TEXTS["en"]["compact"])


# --- który raport powstaje --------------------------------------------------------------------

def test_write_report_is_compact_unless_switched_off(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with Journal(journal_path(), now=lambda: GENERATED) as journal:
        order = journal.create_order("R58", "SM-A145R", "Anna")
        protocol = build_protocol(journal, order.id, "pl")

    def written():
        return files.write_report(order.number, "pl", pdf=False, now=lambda: GENERATED).html.read_text("utf-8")

    assert written() == render_compact_html(protocol, ServiceInfo(), GENERATED)
    save_settings({"report_compact": False})
    assert written() == render_html(protocol, ServiceInfo(), GENERATED)


def test_transfer_report_follows_the_same_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with Journal(journal_path(), now=lambda: GENERATED) as journal:
        order = journal.create_transfer_order("R58", None, "Anna", None, copy_id="c", source={}, received_at=GENERATED,
                                              copy_expires=GENERATED)
        protocol = build_transfer_protocol(journal, order.id, "pl", GENERATED)
    for compact in (True, False):
        save_settings({"report_compact": compact})
        html = files.write_report(order.number, "pl", pdf=False, now=lambda: GENERATED).html.read_text("utf-8")
        assert html == render_transfer_html(protocol, ServiceInfo(), GENERATED, compact=compact)


# --- wydruk -----------------------------------------------------------------------------------

def worst(count, lang, logo):
    wide = "W" * 80
    outcomes = ["failed", "done", "none", "still_active", "interrupted", "partially_undone"]
    rows = [AppRow(f"com.{wide.lower()}.app{i}", wide, "malicious", [f"{wide} {i}"],
                   None if outcomes[i % 6] == "none" else "disable", outcomes[i % 6]) for i in range(count)]
    rows += [AppRow(f"com.watch{i}", f"{wide}{i}", "review", ["x"], None, "none", True, ["apk"]) for i in range(60)]
    site = [PhoneCheckRow(wide, f"{wide}.example", "active", o) for o in
            ["done", "failed", "interrupted", "undone", "partially_undone", "none"] * 8]
    site += [PhoneCheckRow(wide, None, "unsupported", "none")] * 4
    protocol = make_protocol(
        lang=lang, client_name=wide, rows=rows, manual=True, clean_count=300,
        device=DeviceBlock(wide, "SM-A576B", "17", "R58T00TEST", "2020-01-01", "499001200000004"),
        scope=ScanScope([10, 11, 150], False, True, 5.0, 30),
        consent=Consent("AB12", GENERATED, GENERATED), phone_checks=[PhoneCheck("site_notifications", "review", site)],
        recommendations=[Recommendation("unfinished", {"apps": ", ".join([wide] * 5)}),
                         Recommendation("review_left", {"apps": ", ".join([wide] * 3)}),
                         Recommendation("incomplete_scan"), Recommendation("removed"), Recommendation("disabled"),
                         Recommendation("old_patch", {"date": "2020-01-01"}), Recommendation("general")])
    footer = "\n".join(["Warunki gwarancji i reklamacji serwisu, WWWW"] * 12)[:500].ljust(500, "W")
    service = ServiceInfo(wide, f"ul. {wide}", "600 000 000", logo, f"{'biuro' * 8}@example.com", "1234563218",
                          f"https://{'serwis' * 8}.example.com", wide, footer)
    return protocol, service


def ordinary(lang):
    rows = [AppRow(f"com.samsung.android.app.pakiet{i}", f"Samsung News {i}", "suspicious",
                   ["zainstalowana spoza Sklepu Play"], "disable", "failed" if i == 3 else "done") for i in range(11)]
    return make_protocol(lang=lang, client_name="Anna Nowak", rows=rows, scope=replace(FULL_SCOPE, low_behavior_data=True),
                         recommendations=[Recommendation("unfinished", {"apps": "Samsung News 3"}),
                                          Recommendation("disabled"), Recommendation("general")])


def pages(pdf):
    return len(re.findall(rb"/Type\s*/Page\b", pdf.read_bytes()))


@pytest.mark.skipif(find_edge() is None, reason="Microsoft Edge nie jest zainstalowany")
def test_one_page_without_the_clip(tmp_path):
    logo = tmp_path / "logo.svg"  # wysokie logo zajmuje całe przewidziane miejsce
    logo.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="400" height="400"><rect width="400" height="400"/></svg>',
                    "utf-8")
    cases = {(lang, count): render_compact_html(*worst(count, lang, logo), GENERATED, clip=False)
             for lang in ("pl", "en") for count in (0, 11, 40, 150)}
    cases |= {(lang, "zwykły"): render_compact_html(ordinary(lang), SERVICE, GENERATED, clip=False)
              for lang in ("pl", "en")}
    for lang in ("pl", "en"):
        assert 'class="rows stage1"' in cases[lang, "zwykły"]

    def printed(key):
        html = tmp_path / f"{key[0]}-{key[1]}.html"
        html.write_text(cases[key], "utf-8")
        html_to_pdf(html, html.with_suffix(".pdf"))
        return key, pages(html.with_suffix(".pdf"))

    with ThreadPoolExecutor(4) as pool:
        assert dict(pool.map(printed, cases)) == dict.fromkeys(cases, 1)
