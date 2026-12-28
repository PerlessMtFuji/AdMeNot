"""Protokół naprawy na jednej stronie A4 (spec 2026-12-29 §1.2–1.6).

Liczymy miejsce zajęte przez bloki o zmiennej długości, a reszta strony należy do tabeli aplikacji. Wysokości
i szerokości (mm) oraz stopnie pisma odpowiadają `templates/protocol_compact.css` — zmieniaj je razem;
pilnuje tego wydruk bez kontenera strony w tests/test_report_compact.py.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from admenot.engine.report.fit import (
    PAGE_MM,
    cut_list,
    footer_lines,
    footer_text,
    per_line,
    plural,
    shorten,
    text_lines,
)
from admenot.engine.report.model import (
    AppRow,
    PhoneCheck,
    Protocol,
    Recommendation,
    needs_attention,
    unfinished_rows,
)
from admenot.engine.report.render import _env, _headline, data_uri, scope_lines
from admenot.engine.report.texts import TEXTS
from admenot.engine.settings import ServiceInfo
from admenot.engine.texts import verdict_label

TEMPLATE = "protocol_compact.html.j2"
WIDTH = 184.0
SHEET_MM = PAGE_MM - 24.0  # marginesy @page: 12 mm u góry i u dołu
SPARE_MM = 5.0  # zapas na zaokrąglenia Edge
TITLE_W, LOGO_W, LOGO_H = 50.0, 39.0, 12.0  # kolumna z numerem; logo z odstępem
PHONE_W, CLIENT_W = 108.0, 70.0
RECS_W, SIGN_W = 116.0, 56.0
LINE, LINE_BIG = 3.7, 4.7  # wiersz tekstu 8,5 pt i 10,5 pt
FOOTER_LINE = 3.4
HEAD_MM, ROW_MM, ROW_SHORT_MM = 5.4, 5.6, 4.6
MAX_RECOMMENDATIONS = 3
MAX_NAMED = 3
NAME_MAX = 40  # znaków nazwy w wyliczeniach; w tabeli długość ogranicza szerokość kolumny
BLOCK_NAME_MAX = 120
UNCHANGED_LINES = 3

_UNFINISHED_ORDER = ("failed", "interrupted", "still_active")
_THREATS = ("malicious", "suspicious")
_RESULT_ORDER = ("failed", "interrupted", "still_active", "undone", "partially_undone", "none")


@dataclass(frozen=True)
class CompactRows:
    stage: Literal[1, 2, 3]  # 1 pełne wiersze, 2 dwie kolumny bez powodu, 3 dwie kolumny i ucięta lista
    shown: list[AppRow]
    hidden: int


def _rank(row: AppRow) -> int:
    if row.outcome in _UNFINISHED_ORDER:
        return _UNFINISHED_ORDER.index(row.outcome)
    return len(_UNFINISHED_ORDER) + (row.outcome != "none")


def split_rows(rows: Sequence[AppRow]) -> tuple[list[AppRow], list[AppRow]]:
    """(tabela, bez zmian). Obcięcie tabeli od końca nigdy nie ukrywa problemu przed sukcesem."""
    unchanged = [r for r in rows if r.outcome == "none" and r.verdict not in _THREATS]
    table = [r for r in rows if r.outcome != "none" or r.verdict in _THREATS]
    return sorted(table, key=_rank), unchanged


def fit_rows(table: Sequence[AppRow], free_mm: float) -> CompactRows:
    rows = list(table)
    if not rows or HEAD_MM + len(rows) * ROW_MM <= free_mm:
        return CompactRows(1, rows, 0)
    if (len(rows) + 1) // 2 * ROW_SHORT_MM <= free_mm:
        return CompactRows(2, rows, 0)
    room = max(0, int((free_mm - LINE) / ROW_SHORT_MM)) * 2
    return CompactRows(3, rows[:room], len(rows) - len(rows[:room]))


def _name(row: AppRow) -> str:
    return row.label or row.package


def _named(rows: Sequence[AppRow], limit: int, c: dict[str, Any]) -> str:
    shown, hidden = cut_list([shorten(_name(r), NAME_MAX) for r in rows], limit)
    return ", ".join(shown) + (f" {c['more'].format(count=hidden)}" if hidden else "")


def _action(row: AppRow, t: dict[str, Any], lang: str) -> str:
    c = t["compact"]
    if row.outcome == "none":
        return c["untouched"].format(verdict=verdict_label(row.verdict, lang))
    if row.outcome == "done":
        return t["outcomes"]["done"].get(row.level, row.level or "")
    return c["outcomes"][row.outcome].format(level=t["levels"].get(row.level, row.level))


def _result(protocol: Protocol, table: list[AppRow], unchanged: list[AppRow], t: dict[str, Any]) -> str:
    c = t["compact"]
    if not table:
        return c["nothing_changed"] if unchanged else (_headline(protocol, t) or t["no_rows"])
    done = Counter(r.level for r in table if r.outcome == "done")
    other = Counter(r.outcome for r in table)
    parts = [c["done"][level].format(count=done[level]) for level in ("remove", "disable", "silence") if done[level]]
    parts += [c["result"][key].format(count=other[key]) for key in _RESULT_ORDER if other[key]]
    return " · ".join(parts)


def _phone(checks: Sequence[PhoneCheck], c: dict[str, Any]) -> str | None:
    if not checks:
        return None
    p = c["phone"]
    rows = [row for check in checks for row in check.rows]
    if not rows:
        return p["unrecognized"] if any(check.state == "unrecognized" for check in checks) else p["empty"]
    unread = sum(row.before in ("unrecognized", "unsupported") for row in rows)
    counts = Counter(row.outcome for row in rows if row.before not in ("unrecognized", "unsupported"))
    parts = [p[key].format(count=counts[key]) for key in ("done", *_RESULT_ORDER) if counts[key]]
    return " · ".join(parts + ([p["unread"].format(count=unread)] if unread else []))


def _recommendation(rec: Recommendation, protocol: Protocol, t: dict[str, Any]) -> str:
    params = dict(rec.params)
    rows = {"unfinished": unfinished_rows, "review_left": needs_attention}.get(rec.key)
    if rows is not None:
        params["apps"] = _named(rows(protocol.rows), MAX_NAMED, t["compact"])
    return t["recommendations"][rec.key].format(**params)


def _unchanged(rows: list[AppRow], c: dict[str, Any]) -> tuple[str, str] | None:
    """(tytuł, nazwy) skrócone tak, żeby zmieściły się w `UNCHANGED_LINES` wierszach."""
    if not rows:
        return None
    title, room = c["unchanged"].format(count=len(rows)), per_line(WIDTH, 8.5)
    limit = len(rows)
    while limit > 1 and text_lines(f"{title} {_named(rows, limit, c)}", room) > UNCHANGED_LINES:
        limit -= 1
    return title, _named(rows, limit, c)


def render_compact_html(protocol: Protocol, service: ServiceInfo, generated_at: datetime, *,
                        clip: bool = True) -> str:
    """`clip=False` zdejmuje kontener ucinający nadmiar (testy: strona ma być jedna i bez niego)."""
    lang = protocol.lang
    t = TEXTS[lang]
    c = t["compact"]
    device = protocol.device
    table, rest = split_rows(protocol.rows)

    logo = data_uri(service.logo) if service.logo else None
    contact = " · ".join(filter(None, [service.address, service.phone, service.email, service.website,
                                       f"{t['nip']} {service.nip}" if service.nip else None]))
    phone_name = shorten(device.name, BLOCK_NAME_MAX)
    if device.model and device.model not in phone_name:
        phone_name += f" ({device.model})"
    phone_meta = " · ".join(filter(None, [
        f"{t['android']} {device.android}" if device.android else None,
        f"IMEI {device.imei}" if device.imei else f"{t['serial']} {device.serial}"]))
    client = shorten(protocol.client_name or "—", BLOCK_NAME_MAX)
    result = _result(protocol, table, rest, t)
    notes = [text for text in (
        t["consent"].format(code=protocol.consent.code, time=protocol.consent.shown_at.strftime("%H:%M"))
        if protocol.consent else None,
        t["manual_note"] if protocol.manual else None,
        c["no_scan"] if not protocol.has_scan else None) if text]
    unchanged = _unchanged(rest, c)
    phone = _phone(protocol.phone_checks, c)
    limits = "; ".join(scope_lines(protocol.scope, c, sum(r.incomplete for r in protocol.rows)))
    recommendations = [_recommendation(r, protocol, t) for r in protocol.recommendations[:MAX_RECOMMENDATIONS]]
    footer = footer_lines(service.footer)

    def lines(text: str | None, width: float, size: float = 8.5) -> int:
        return text_lines(text or "", per_line(width, size))

    service_w = WIDTH - TITLE_W - 4 - (LOGO_W if logo else 0)
    blocks = [
        # nagłówek: logo, dane serwisu, numer
        max(LOGO_H if logo else 0, LINE + LINE_BIG + 1,
            lines(service.name, service_w, 11.2) * LINE_BIG + lines(contact, service_w) * LINE) + 5,
        # telefon i klient (nazwy pogrubione: o 7% szersze)
        max(lines(phone_name, PHONE_W, 11.2) * LINE_BIG + lines(phone_meta, PHONE_W) * LINE,
            lines(f"{t['client']}: {client}", CLIENT_W, 10.2) * LINE_BIG + LINE) + 3,
        lines(f"{c['result_title']}: {result}", WIDTH, 11.2) * LINE_BIG + 2,
        sum(lines(note, WIDTH) for note in notes) * LINE,
        2,  # odstęp przed tabelą
        lines(" ".join(unchanged), WIDTH, 8.8) * LINE + 1.5 if unchanged else 0,
        lines(f"{t['phone_title']}: {phone}", WIDTH, 8.8) * LINE + 1.5 if phone else 0,
        lines(f"{c['scope_title']}: {limits}.", WIDTH, 8.8) * LINE + 1.5 if limits else 0,
        # zalecenia obok podpisu
        max(LINE_BIG + sum(lines(x, RECS_W) * LINE + 0.6 for x in recommendations),
            11 + lines(service.technician, SIGN_W, 9.2) * LINE + LINE) + 3,
        sum(max(1, lines(x, WIDTH, 8)) for x in footer) * FOOTER_LINE + 2 if footer else 0,
        LINE + 1,  # kiedy i czym wygenerowano
    ]
    fitted = fit_rows(table, SHEET_MM - SPARE_MM - sum(blocks))

    return _env().get_template(TEMPLATE).render(
        lang=lang, t=t, c=c, clip=clip, sheet_mm=SHEET_MM - 0.5, number=protocol.number,
        logo=logo, service=service, contact=contact, phone_name=phone_name, phone_meta=phone_meta,
        client=client, date=protocol.created_at.strftime(t["date_format"]), result=result, notes=notes,
        stage=fitted.stage,
        rows=[{"name": _name(r), "package": r.package if r.label else None,
               "reason": r.problems[0] if r.problems else "—", "action": _action(r, t, lang),
               "outcome": r.outcome} for r in fitted.shown],
        hidden=(c["more_apps"][plural(fitted.hidden, lang)].format(count=fitted.hidden)
                if fitted.hidden else None),
        unchanged=unchanged, phone=phone, limits=limits, recommendations=recommendations,
        footer=footer_text(service.footer),
        generated=t["generated"].format(date=generated_at.strftime(t["datetime_format"])))
