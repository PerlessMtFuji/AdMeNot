"""Odczyt statystyk użycia z D1 (spec kroku H §8): active | phones | verdicts | packages | missed | fields | delete.

`fields`: każde pole treści zdarzeń (liczby: suma/min/max/średnia, reszta: rozkład wartości) z
podziałem `--by phone|android|app`.

Jak `reports.py`: wrangler z `server/node_modules`, zalogowany autor. Do SQL trafiają tylko
liczba dni (int), ID instalacji sprawdzony wzorcem oraz typ i podział z list `TYPES`/`GROUPS`.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence

from reports import ReportsError, Run, _safe, run_sql

_CELL = re.compile(r"[\t\r\n]")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def _since(days: int) -> str:
    return f"created >= datetime('now', '-{int(days)} days')"


def _final(alias: str) -> str:
    """Skan `alias` to ocena końcowa sesji: po analizie APK, a bez niej — skan podstawowy."""
    return (f"(json_extract({alias}.body, '$.apk_stage') = 1 OR NOT EXISTS ("
            f"SELECT 1 FROM events a WHERE a.type = 'scan' AND a.install = {alias}.install "
            f"AND json_extract(a.body, '$.session') = json_extract({alias}.body, '$.session') "
            "AND json_extract(a.body, '$.apk_stage') = 1))")


QUERIES = {
    "active": lambda d: (
        "SELECT date(created) AS day, COUNT(DISTINCT install) AS installs, "
        "group_concat(DISTINCT app) AS versions FROM events "
        f"WHERE type = 'start' AND {_since(d)} GROUP BY day ORDER BY day DESC"),
    "phones": lambda d: (
        "SELECT json_extract(body, '$.device.manufacturer') AS maker, "
        "json_extract(body, '$.device.model') AS model, json_extract(body, '$.device.android') AS android, "
        "COUNT(*) AS scans, COUNT(DISTINCT install) AS installs FROM events "
        f"WHERE type = 'scan' AND json_extract(body, '$.apk_stage') = 0 AND {_since(d)} "
        "GROUP BY maker, model, android ORDER BY scans DESC LIMIT 100"),
    "verdicts": lambda d: (
        "SELECT type, COUNT(*) AS events, "
        "SUM(json_extract(body, '$.verdicts.malicious')) AS malicious, "
        "SUM(json_extract(body, '$.verdicts.suspicious')) AS suspicious, "
        "SUM(json_extract(body, '$.verdicts.review')) AS review, "
        "SUM(json_extract(body, '$.levels.silence')) AS silence, "
        "SUM(json_extract(body, '$.levels.disable')) AS disable, "
        "SUM(json_extract(body, '$.levels.remove')) AS remove, "
        "SUM(json_extract(body, '$.sources.manual')) AS manual, "
        "SUM(json_extract(body, '$.sources.blind')) AS blind, "
        "SUM(json_extract(body, '$.apps')) AS apps FROM events e "
        f"WHERE (e.type IN ('repair', 'undo') OR (e.type = 'scan' AND {_final('e')})) "
        f"AND e.{_since(d)} GROUP BY type"),
    "packages": lambda d: (
        "SELECT json_extract(p.value, '$.package') AS package, json_extract(p.value, '$.level') AS level, "
        "json_extract(p.value, '$.source') AS source, COUNT(*) AS times, COUNT(DISTINCT e.install) AS installs "
        "FROM events e, json_each(e.body, '$.packages') p "
        f"WHERE e.type = 'repair' AND e.{_since(d)} GROUP BY package, level, source ORDER BY times DESC LIMIT 100"),
    "left": lambda d: (
        "SELECT json_extract(p.value, '$.package') AS package, json_extract(p.value, '$.verdict') AS verdict, "
        "COUNT(*) AS times FROM events s, json_each(s.body, '$.packages') p "
        f"WHERE s.type = 'scan' AND {_final('s')} AND s.{_since(d)} "
        "AND COALESCE(json_extract(s.body, '$.apk_mode'), 'full') = 'full' AND NOT EXISTS ("
        "SELECT 1 FROM events r, json_each(r.body, '$.packages') q WHERE r.type = 'repair' "
        "AND r.install = s.install AND json_extract(r.body, '$.session') = json_extract(s.body, '$.session') "
        "AND json_extract(q.value, '$.package') = json_extract(p.value, '$.package')) "
        "GROUP BY package, verdict ORDER BY times DESC LIMIT 100"),
    "missed": lambda d: (
        "SELECT json_extract(q.value, '$.package') AS package, COUNT(*) AS times, "
        "COUNT(DISTINCT r.install) AS installs FROM events r, json_each(r.body, '$.packages') q "
        f"WHERE r.type = 'repair' AND r.{_since(d)} AND json_extract(q.value, '$.source') = 'blind' "
        "AND NOT EXISTS (SELECT 1 FROM events s, json_each(s.body, '$.packages') p "
        "WHERE s.type = 'scan' AND s.install = r.install "
        "AND json_extract(s.body, '$.session') = json_extract(r.body, '$.session') "
        "AND json_extract(p.value, '$.package') = json_extract(q.value, '$.package')) "
        "GROUP BY package ORDER BY times DESC LIMIT 100"),
}


TYPES = ("start", "scan", "repair", "undo", "transfer_backup", "transfer_restore", "transfer_apps",
         "transfer_report", "explorer")
_GROUP_SQL = {
    "none": "'*'",
    "phone": "COALESCE(json_extract(e.body, '$.device.manufacturer') || ' ' || "
             "json_extract(e.body, '$.device.model'), '—')",
    "android": "COALESCE(json_extract(e.body, '$.device.android'), '—')",
    "app": "e.app",
}
GROUPS = tuple(_GROUP_SQL)
# Klucze najwyższego poziomu bez widoku `fields`: identyfikatory, klucz podziału i pakiety (własne widoki).
SKIP = ("install", "type", "t", "session", "device", "packages")


def fields_query(days: int, type_: str, by: str) -> str:
    """Każde pole treści zdarzeń: liczby jako suma/min/max/średnia, reszta jako rozkład wartości."""
    if type_ not in (*TYPES, "all") or by not in _GROUP_SQL:
        raise ValueError(f"{type_!r} / {by!r}")
    kind = "1 = 1" if type_ == "all" else f"e.type = '{type_}'"
    # Pierwszy segment ścieżki (`$.tel.sms.written` → `tel`, `$.errors[0]` → `errors`); bez LIKE,
    # bo `_` w nazwach pól to w LIKE dowolny znak.
    # Nowsze SQLite cytują w `fullkey` klucze spoza [A-Za-z0-9] (`$."apk_stage"`); serwer przyjmuje
    # tylko znane klucze bez cudzysłowów, więc zdejmujemy je, a nazwa pola zostaje czytelna.
    rest = "replace(substr(j.fullkey, 3), '\"', '')"
    top = f"substr({rest}, 1, min(instr({rest} || '.', '.'), instr({rest} || '[', '[')) - 1)"
    skip = ", ".join(f"'{k}'" for k in SKIP)
    return (
        "WITH leaves AS ("
        f"SELECT {_GROUP_SQL[by]} AS grp, e.type AS type, e.install AS install, "
        f"CASE WHEN typeof(j.key) = 'integer' THEN replace(substr(j.path, 3), '\"', '') || '[]' ELSE {rest} END AS field, "
        "j.type AS jtype, CASE WHEN j.type IN ('object', 'array') THEN j.value ELSE j.atom END AS atom "
        f"FROM events e, json_tree(e.body) j WHERE {kind} AND e.{_since(days)} "
        # Pusta lista/słownik (`errors: []` po udanej naprawie) nie ma liści — pokazujemy ją jako `[]`/`{}`.
        f"AND (j.type NOT IN ('object', 'array') OR j.value IN ('[]', '{{}}')) AND {top} NOT IN ({skip})) "
        "SELECT grp, type, field, NULL AS value, COUNT(*) AS events, COUNT(DISTINCT install) AS installs, "
        "SUM(atom) AS sum, MIN(atom) AS min, MAX(atom) AS max, ROUND(AVG(atom), 1) AS avg "
        "FROM leaves WHERE jtype IN ('integer', 'real') GROUP BY grp, type, field "
        "UNION ALL "
        "SELECT grp, type, field, CASE WHEN jtype IN ('text', 'object', 'array') THEN atom ELSE jtype END AS value, "
        "COUNT(*), COUNT(DISTINCT install), NULL, NULL, NULL, NULL "
        "FROM leaves WHERE jtype NOT IN ('integer', 'real') GROUP BY grp, type, field, value "
        "ORDER BY grp, type, field, value")


def _print(rows: list[dict]) -> None:
    if not rows:
        print("Brak danych.")
        return
    print("\t".join(rows[0]))
    for r in rows:  # tabulator/nowa linia z obcej instalacji nie może przesunąć kolumn ani dodać wiersza
        print("\t".join(_CELL.sub(" ", _safe("" if v is None else v)) for v in r.values()))


def _days(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("co najmniej 1")
    return value


def main(argv: Sequence[str] | None = None, run: Run = subprocess.run) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Statystyki użycia AdMeNot (D1)")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, days in (("active", 30), ("phones", 90), ("verdicts", 90), ("packages", 90), ("missed", 90)):
        p = sub.add_parser(name)
        p.add_argument("--days", type=_days, default=days)
    sub.choices["packages"].add_argument("--left", action="store_true",
                                         help="oznaczone w skanie, a nieruszone w naprawie")
    fields = sub.add_parser("fields", help="wszystkie pola zdarzeń: liczby i rozkład wartości")
    fields.add_argument("type", choices=(*TYPES, "all"))
    fields.add_argument("--by", choices=GROUPS, default="none",
                        help="podział: telefon, wersja Androida, wersja AdMeNot")
    fields.add_argument("--days", type=_days, default=90)
    sub.add_parser("delete").add_argument("install")
    for p in sub.choices.values():
        p.add_argument("--local", action="store_true", help="lokalna D1 z wrangler dev")
    args = parser.parse_args(argv)
    try:
        if args.command == "delete":
            if not UUID_RE.fullmatch(args.install):
                print(f"Zły identyfikator instalacji: {args.install!r}.", file=sys.stderr)
                return 2
            rows = run_sql(f"DELETE FROM events WHERE install = '{args.install}' RETURNING install",
                           args.local, run)
            print(f"Usunięto {len(rows)} zdarzeń.")
            return 0
        if args.command == "fields":
            _print(run_sql(fields_query(args.days, args.type, args.by), args.local, run))
            return 0
        key = "left" if args.command == "packages" and args.left else args.command
        _print(run_sql(QUERIES[key](args.days), args.local, run))
        return 0
    except ReportsError as exc:
        print(f"Błąd wranglera: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
