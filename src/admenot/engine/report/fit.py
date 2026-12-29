"""Budżet miejsca jednostronicowych raportów: ostrożne szacowanie wierszy tekstu i skracanie list.

Edge drukuje raz, więc o skróceniu decydujemy przed wydrukiem. Szacunek ma prawo być za duży, nigdy za mały:
nadmiar uciąłby kontener strony.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from markupsafe import Markup, escape

PAGE_MM = 297.0
FOOTER_LINES = 4  # tyle łamań wierszy stopki zostaje; więcej zamieniamy na „ · ”
MM_PER_PT = 25.4 / 72
_NARROW = frozenset("fijlrtI.,:;'|!·()[]/ ")
_WIDE = frozenset("mwMW@%—–…•&")


def _units(char: str) -> float:
    """Szerokość znaku Segoe UI w połówkach stopnia pisma (typowa litera to około 1)."""
    if char in _NARROW:
        return 0.75
    if char in _WIDE:
        return 1.95
    code = ord(char)
    if code >= 0x1F000:  # emoji
        return 2.9
    if code >= 0x1100:  # pismo wschodnioazjatyckie
        return 2.1
    return 1.5 if char.isupper() else 1.2 if code >= 0x250 else 1.1


def per_line(width_mm: float, size_pt: float) -> int:
    """Ile znaków szerokości 1 mieści wiersz; 4% zapasu na zaokrąglenia i kerning."""
    return max(1, int(width_mm / (0.5 * size_pt * MM_PER_PT) * 0.96))


def text_lines(text: str, chars_per_line: int) -> int:
    """Ile wierszy zajmie tekst łamany na spacjach (za długi wyraz łamie się w środku)."""
    lines = 0
    for part in text.splitlines():
        used, count = 0.0, 1 if part.strip() else 0
        for word in part.split():
            width = sum(map(_units, word))
            if used and used + 0.75 + width <= chars_per_line:
                used += 0.75 + width
                continue
            if used:
                count += 1
            extra = max(0, math.ceil(width / chars_per_line) - 1)
            count += extra
            used = width - extra * chars_per_line
        lines += count
    return lines


def cut_list(items: Sequence[str], limit: int) -> tuple[list[str], int]:
    """(pokazane, ile ukryto)"""
    shown = list(items[:max(0, limit)])
    return shown, len(items) - len(shown)


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def plural(count: int, lang: str) -> str:
    """Forma liczby mnogiej: one | few | many (angielski: one | many)."""
    if count == 1:
        return "one"
    if lang == "pl" and 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return "few"
    return "many"


def footer_lines(footer: str | None) -> list[str]:
    lines = [line.strip() for line in (footer or "").splitlines()]
    if not any(lines):
        return []
    return lines if len(lines) <= FOOTER_LINES else [" · ".join(line for line in lines if line)]


def footer_text(footer: str | None) -> Markup | None:
    """Stopka serwisu zawsze w całości: może zawierać warunki gwarancji."""
    lines = footer_lines(footer)
    return Markup("<br>").join(escape(line) for line in lines) if lines else None
