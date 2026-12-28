"""Protokół przeniesienia → samodzielny HTML (Jinja2, wariant „Kafelki”). Jak `render.py`: bez zależności
od plików obok i sieci; ikony to inline SVG.

`compact=True` to ta sama treść ściśnięta na jedną stronę (spec 2026-12-29 §1.4): najpierw skracamy listy
problemów, potem ramki z informacjami, potem nazwy aplikacji. Wymiary w `_height` odpowiadają
`templates/transfer_compact.css` — zmieniaj je razem; pilnuje tego wydruk w tests/test_report_transfer.py.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from admenot import __version__
from admenot.engine.report.fit import (
    PAGE_MM,
    cut_list,
    footer_lines,
    footer_text,
    per_line,
    shorten,
    text_lines,
)
from admenot.engine.report.render import _env, _footer, data_uri
from admenot.engine.report.texts import TRANSFER_TEXTS
from admenot.engine.report.transfer_model import TransferProtocol
from admenot.engine.settings import ServiceInfo

TEMPLATE = "transfer.html.j2"
MAX_PROBLEMS = 6  # dalsze problemy zlicza linia „i K innych” — strona zostaje jedna
MAX_COMPACT = 5
SHEET_MM = PAGE_MM - 24.0  # marginesy @page
SPARE_MM = 5.0
WIDTH = 182.0
NAME_MAX = 80  # klient i telefon w nagłówku

Rows = Sequence[tuple[str, str]]


@dataclass(frozen=True)
class _Layout:
    boxes: bool = True  # pełne ramki „Czego nie da się przenieść” i „Informacje dla klienta”
    names: bool = True  # nazwy zainstalowanych aplikacji
    limit: int = MAX_COMPACT


# Od najpełniejszego. Listy krótsze niż 5 to ostatnia deska ratunku przy bardzo długich danych serwisu.
_LAYOUTS = (_Layout(), _Layout(boxes=False), *(_Layout(False, False, n) for n in range(MAX_COMPACT, 0, -1)))


def _file_first(name: str) -> str:
    """„nazwa · folder”: wielokropek nie zjada nazwy pliku."""
    folder, _, file = name.rpartition("/")
    return f"{file} · {folder}" if folder else name


def _lines(text: str | None, width: float, size: float) -> int:
    return text_lines(text or "", per_line(width, size))


def _height(ctx: dict[str, Any], layout: _Layout) -> float:
    """Ostrożna wysokość strony w mm dla danego układu."""
    p, t, service, tiles = ctx["p"], ctx["t"], ctx["service"], ctx["tiles"]
    text_w = 102.0 - (37.0 if ctx["logo"] else 0)
    contact = " · ".join(filter(None, [service.address, service.phone, service.email, service.website]))
    total = max(12.0 if ctx["logo"] else 0, 9.6, _lines(service.name, text_w, 11.2) * 4.7
                + _lines(contact, text_w, 8.5) * 3.6 + (3.6 if service.nip else 0)) + 2.6
    names = [p.source.name, *([p.target.name] if p.target else [])]
    total += 4 + 2.8 + 3.2 + 7 + 4.7 * max(_lines(name, 80, 11.2) for name in names)
    meta = f"{t['client']} {p.client or '—'} {t['received']} {ctx['received']} {t['issued']} {ctx['issued']}"
    meta_lines = _lines(meta, WIDTH - 14, 9)
    total += 3.9 * (meta_lines + (meta_lines > 1)) + 1.6
    total += 2.4 + 4.4 * _lines(p.headline, 168, 10)
    if tiles:
        columns = 4 if len(tiles) > 6 else 3
        inner = (WIDTH - 1.6 * (columns - 1)) / columns - 5.6
        heights = [2.8 + max(4.8, 3.8 * _lines(x["name"], inner - 6.2, 9.6))
                   + 5.4 * _lines(f"{x['big']} {x['rest']}", inner, 11.5) + 3.5 * _lines(x["state"], inner, 8.6)
                   for x in tiles]
        rows = [max(heights[i:i + columns]) for i in range(0, len(heights), columns)]
        total += 7.4 + sum(rows) + 1.6 * (len(rows) - 1)

    def listed(rows: Rows) -> float:
        return 0.8 + 4.6 * (min(len(rows), layout.limit) + (len(rows) > layout.limit)) if rows else 0

    if p.data_problems:
        total += 7.4 + listed(p.data_problems)
    if p.apps_total:
        total += 7.4 + 3.2 + 5 + listed(p.apps_problems)
        if layout.names and ctx["names"]:
            total += 0.8 + 3.7 * _lines(ctx["names"], 175, 8.5)
        if ctx["malicious"]:
            total += 0.8 + 3.7 * _lines(ctx["malicious"], 175, 8.5)
    if layout.boxes:
        total += 2.4 + 3.2 + 3.2 + 1 + max(sum(3.7 * _lines(x, 79, 8.5) + 0.4 for x in items)
                                           for items in (t["cannot"], ctx["info"]))
    else:
        total += sum(1.6 + 3.7 * _lines(f"{title}: {' '.join(items)}", WIDTH, 8.8)
                     for title, items in ((t["cannot_title"], t["cannot"]), (t["info_title"], ctx["info"])))
    if ctx["copy_line"]:
        total += 1.6 + 3.7 * _lines(ctx["copy_line"], WIDTH, 8.5)
    total += 9 + max(4, 4 * _lines(service.technician, 80, 9.5)) + 1.5 + 3.5
    if footer := footer_lines(service.footer):
        total += 2.4 + 3.4 * sum(max(1, _lines(x, WIDTH, 8)) for x in footer)
    return total + 1.6 + 3.2


def render_transfer_html(p: TransferProtocol, service: ServiceInfo, generated_at: datetime, *,
                         compact: bool = False, clip: bool = True) -> str:
    """`clip=False` zdejmuje kontener ucinający nadmiar wersji kompaktowej (testy wydruku)."""
    t = TRANSFER_TEXTS[p.lang]
    fmt = t["date_format"]
    if compact:
        p = replace(p, client=shorten(p.client, NAME_MAX) if p.client else None,
                    source=replace(p.source, name=shorten(p.source.name, NAME_MAX)),
                    target=replace(p.target, name=shorten(p.target.name, NAME_MAX)) if p.target else None,
                    data_problems=[(_file_first(name), reason) for name, reason in p.data_problems])
    tiles = []
    for tile in p.tiles:
        big, _, rest = tile.count.partition(f" {t['of']} ")
        tiles.append({"key": tile.key, "name": t["tiles"][tile.key], "big": big,
                      "rest": f"{t['of']} {rest}" if rest else "", "state": tile.state, "tone": tile.tone})
    info = [t["info_login"] + " " + t["info_bank"]]
    if p.whatsapp == "on_phone":
        info.append(t["info_whatsapp"])
    ctx = {
        "p": p, "t": t, "service": service,
        "footer": footer_text(service.footer) if compact else _footer(service.footer),
        "logo": data_uri(service.logo) if service.logo else None,
        "received": p.received.strftime(fmt), "issued": p.issued.strftime(fmt), "tiles": tiles,
        "percent": round(100 * p.apps_installed / p.apps_total) if p.apps_total else 0,
        "names": ", ".join(p.apps_named) + ("" if not p.apps_more else
                                            f" {t['names_more'].format(n=p.apps_more)}"),
        "malicious": t["malicious_apps"].format(n=p.apps_malicious_skipped) if p.apps_malicious_skipped else None,
        "info": info,
        "copy_line": (t["copy_deleted"].format(date=p.copy_deleted.strftime(fmt)) if p.copy_deleted
                      else t["copy_until"].format(date=p.copy_until.strftime(fmt)) if p.copy_until else None),
        "generated": t["generated"].format(version=__version__, date=generated_at.strftime(t["datetime_format"])),
    }
    layout = _Layout()
    if compact:
        layout = next((x for x in _LAYOUTS if _height(ctx, x) <= SHEET_MM - SPARE_MM), _LAYOUTS[-1])

    def cut(rows: Rows, full_limit: int, more: str) -> tuple[list[tuple[str, str]], str | None]:
        shown, hidden = cut_list(rows, layout.limit if compact else full_limit)
        return shown, (t["compact_more"] if compact else more).format(n=hidden) if hidden else None

    data_problems, data_more = cut(p.data_problems, len(p.data_problems), "")
    problems, problems_more = cut(p.apps_problems, MAX_PROBLEMS, t["problems_more"])
    if not layout.names:
        ctx["names"] = ""
    return _env().get_template(TEMPLATE).render(
        **ctx, compact=compact, clip=compact and clip, sheet_mm=SHEET_MM - 0.5, boxes=layout.boxes,
        data_problems=data_problems, data_more=data_more, problems=problems, problems_more=problems_more)
