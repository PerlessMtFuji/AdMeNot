"""Polecenia CLI zmieniające telefon (spec §7): fix | undo | resume | history | cache."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any

from admenot.engine import donate
from admenot.engine.actions.context import read_phone_context
from admenot.engine.actions.executor import ExecOptions, resume, run_order
from admenot.engine.actions.planner import LEVELS, AppPlan, Blocked
from admenot.engine.actions.steps import Step, site_url
from admenot.engine.adb.sessionlog import SessionLogAdb, session_log_path
from admenot.engine.adb.transport import AdbTransport
from admenot.engine.apk.analyze import clean_label
from admenot.engine.apk.cache import GB, cache_size, clear_cache, usage
from admenot.engine.apk.fetch import default_cache_dir
from admenot.engine.apk.providers import ApkProvider, ProgressFn
from admenot.engine.device.identity import same_device
from admenot.engine.device.info import DeviceInfo, read_device_info
from admenot.engine.facts import AppFacts
from admenot.engine.incident import load_incident
from admenot.engine.journal.db import Journal, Order
from admenot.engine.oplock import DeviceBusy
from admenot.engine.paths import incident_path, journal_path, logs_dir
from admenot.engine.phones.provider import PhoneProvider
from admenot.engine.session import ScanReport, run_scan
from admenot.engine.settings import load_settings
from admenot.engine.texts import (
    TEXTS,
    browser_name,
    error_text,
    fix_step_texts,
    site_resubscribe,
    step_label,
)
from admenot.engine.workflow import (
    OrderInterrupted,
    Runner,
    clear_backups_after_repair,
    clear_cache_after_repair,
    execute_order,
    plan_order,
    recommended_requests,
    start,
    targeted_actions,
    undo_order,
)

MSG: dict[str, dict[str, str]] = {
    "pl": {
        "plan": "Plan dla {device}:",
        "confirm": "Wykonać? [t/N] ",
        "cancelled": "Anulowano — telefon bez zmian.",
        "nothing": "Nic do zrobienia. Wskaż aplikację: --app PAKIET=silence|disable|remove "
                   "albo użyj --recommended.",
        "bad_app": "Zły format --app: {value} (oczekiwane PAKIET=silence|disable|remove).",
        "admin_wait": "Potrzebny jeden ruch na telefonie: na otwartym ekranie stuknij "
                      "„Dezaktywuj” przy {package}. Czekam do {minutes:.0f} min…",
        "site_wait": "Włącz na telefonie powiadomienia witryny {site} ({browser}) — czekam {minutes:.0f} min…",
        "admin_retry": "Nie odebrano uprawnień administratora {package}. "
                       "Spróbować ponownie? [t/N] ",
        "ok": "✓ {name}",
        "still_active": "⚠ {name}: nadal aktywna ({kinds})",
        "failed": "✗ {name}: {errors}",
        "order": "Zlecenie {number}. Cofnięcie: admenot undo --order {number} · "
                 "Protokół: admenot report --order {number}",
        "interrupted": "Przerwane zlecenie {number} z {date}. Dokończ: admenot resume "
                       "--order {number} · Cofnij: admenot undo --order {number}",
        "disconnected": "Telefon odłączony w trakcie zlecenia {number}. Podłącz go i uruchom: "
                        "admenot resume --order {number} albo admenot undo --order {number}.",
        "history_empty": "Brak zleceń dla telefonu {serial}.",
        "unknown_order": "Nie znaleziono zlecenia {number}.",
        "no_target": "Nie ma takiej aplikacji ani kroku w zleceniu {number}.",
        "nothing_to_resume": "Zlecenie {number} nie ma kroków do dokończenia.",
        "device_mismatch": "To nie jest telefon ze zlecenia {number} — inny telefon z tym samym numerem "
                           "seryjnym albo telefon po przywróceniu ustawień fabrycznych. Nic nie zmieniono.",
        "undone": "Zlecenie {number}: {status}.",
        "admin_not_restored": "Uwaga: cofnięcie nie przywraca uprawnień administratora urządzenia.",
        "cache": "Pamięć podręczna APK: {mb:.0f} MB w {path}. Limit {limit:.0f} GB, teraz zmieści się "
                 "{effective:.1f} GB (wolne na dysku {free:.1f} GB).",
        "cache_no_disk": "Pamięć podręczna APK: {mb:.0f} MB w {path}. Limit {limit:.0f} GB "
                         "(nie udało się odczytać wolnego miejsca na dysku).",
        "cache_after_repair": "Usunięto pamięć podręczną APK po naprawie ({mb:.0f} MB).",
        "backups_after_repair": "Usunięto kopie usuniętych aplikacji: {count} ({mb:.0f} MB).",
        "cache_cleaned": "Usunięto pamięć podręczną APK ({mb:.0f} MB) z {path}. "
                         "Kopie zapasowe zostały.",
    },
    "en": {
        "plan": "Plan for {device}:",
        "confirm": "Proceed? [y/N] ",
        "cancelled": "Cancelled — the phone was not changed.",
        "nothing": "Nothing to do. Pick an app: --app PACKAGE=silence|disable|remove "
                   "or use --recommended.",
        "bad_app": "Bad --app value: {value} (expected PACKAGE=silence|disable|remove).",
        "admin_wait": "One tap needed on the phone: on the open screen tap “Deactivate” "
                      "for {package}. Waiting up to {minutes:.0f} min…",
        "site_wait": "Turn on notifications from {site} ({browser}) on the phone — waiting up to "
                     "{minutes:.0f} min…",
        "admin_retry": "Device admin rights of {package} were not removed. Try again? [y/N] ",
        "ok": "✓ {name}",
        "still_active": "⚠ {name}: still active ({kinds})",
        "failed": "✗ {name}: {errors}",
        "order": "Order {number}. Undo: admenot undo --order {number} · "
                 "Report: admenot report --order {number}",
        "interrupted": "Interrupted order {number} from {date}. Finish: admenot resume "
                       "--order {number} · Undo: admenot undo --order {number}",
        "disconnected": "Phone disconnected during order {number}. Reconnect it and run: "
                        "admenot resume --order {number} or admenot undo --order {number}.",
        "history_empty": "No orders for phone {serial}.",
        "unknown_order": "Order {number} not found.",
        "no_target": "No such app or step in order {number}.",
        "nothing_to_resume": "Order {number} has no steps left to finish.",
        "device_mismatch": "This is not the phone from order {number} — another phone with the same "
                           "serial number, or the phone after a factory reset. Nothing was changed.",
        "undone": "Order {number}: {status}.",
        "admin_not_restored": "Note: undo does not restore device admin rights.",
        "cache": "APK cache: {mb:.0f} MB in {path}. Limit {limit:.0f} GB, room now for "
                 "{effective:.1f} GB (free on disk {free:.1f} GB).",
        "cache_no_disk": "APK cache: {mb:.0f} MB in {path}. Limit {limit:.0f} GB "
                         "(could not read free disk space).",
        "cache_after_repair": "Removed the APK cache after the repair ({mb:.0f} MB).",
        "backups_after_repair": "Removed backups of removed apps: {count} ({mb:.0f} MB).",
        "cache_cleaned": "Removed the APK cache ({mb:.0f} MB) from {path}. Backups were kept.",
    },
}


def _m(lang: str, key: str, **kw: Any) -> str:
    return MSG[lang][key].format(**kw)


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("t", "tak", "y", "yes")


def _ask(ask: Callable[[str], str] | None, prompt: str) -> str:
    try:
        return (ask or input)(prompt)
    except EOFError:  # zamknięte wejście (skrypt, potok) = odpowiedź „nie”
        print()
        return ""


def _name(package: str, facts: dict[str, AppFacts]) -> str:
    f = facts.get(package)
    label, _ = clean_label(f.label if f else None)
    return f"{label} ({package})" if label else package


def _device_name(report: ScanReport) -> str:
    d = report.device
    return d.market_name or f"{d.brand} {d.model}".strip()


def _printer(lang: str, manufacturer: str,
             journal: Journal | None = None) -> Callable[[dict[str, Any]], None]:
    marks = {"done": "✓", "failed": "✗", "skipped": "–", "undone": "↺"}

    def show(event: dict[str, Any]) -> None:
        if event["type"] == "user_wait" and event["step"] == "admin":
            print(_m(lang, "admin_wait", package=event["package"], minutes=event["timeout"] / 60))
            return
        if event["type"] == "user_wait" and event["step"] == "channel" and journal is not None:
            texts = fix_step_texts(journal.action(event["action_id"]).step, lang)
            # wspólny kanał przeglądarki nie ma witryny: nazwa przeglądarki wystarczy
            print(_m(lang, "site_wait", site=texts["site"] or browser_name(event["package"]),
                     browser=browser_name(event["package"]), minutes=event["timeout"] / 60))
            return
        if event["type"] not in ("step", "undo"):
            return
        mark = marks.get(event["status"])
        if mark is None:
            return
        error = f" — {error_text(event['error'], lang, manufacturer)}" if event.get("error") else ""
        print(f"  {mark} {event['package']}: {step_label(event['step'], lang)}{error}")

    return show


def _options(args: argparse.Namespace, lang: str, manufacturer: str,
             ask: Callable[[str], str] | None, journal: Journal | None = None) -> ExecOptions:
    def on_admin_timeout(package: str) -> str:
        if getattr(args, "yes", False):
            return "skip"
        answer = _ask(ask, _m(lang, "admin_retry", package=package))
        return "retry" if _yes(answer) else "skip"

    return ExecOptions(
        apk_cache_dir=default_cache_dir(),
        admin_timeout=getattr(args, "admin_timeout", 180.0),
        on_event=_printer(lang, manufacturer, journal),
        on_admin_timeout=on_admin_timeout,
    )


def _warn_interrupted(journal: Journal, serial: str, lang: str) -> None:
    for order in journal.interrupted_orders(serial):
        print(_m(lang, "interrupted", number=order.number, date=f"{order.created_at:%Y-%m-%d %H:%M}"))


def _requests(args: argparse.Namespace, report: ScanReport) -> dict[str, str]:
    requests = recommended_requests(report) if args.recommended else {}
    for value in args.app:
        package, sep, level = value.partition("=")
        if not package or not sep or level not in LEVELS:
            raise ValueError(value)
        requests[package] = level
    return requests


def _print_plan(results: list[AppPlan | Blocked], facts: dict[str, AppFacts], device: str,
                lang: str) -> None:
    texts = TEXTS[lang]
    print(_m(lang, "plan", device=device))
    for r in results:
        name = _name(r.package, facts)
        if isinstance(r, Blocked):
            print(f"  ✗ {name}: {texts['reasons'][r.reason].format(package=r.package, detail=r.detail)}")
            continue
        print(f"  {texts['levels'][r.level]}  {name}")
        for step in r.steps:
            print(f"      - {step_label(step.to_dict(), lang)}")
        for warning in r.warnings:
            print(f"      ⚠ {texts['warnings'][warning]}")


def _execute_and_report(adb: AdbTransport, journal: Journal, order: Order, options: ExecOptions,
                        lang: str, manufacturer: str, facts: dict[str, AppFacts],
                        runner: Runner) -> int:
    try:
        result = execute_order(adb, journal, order, options, runner)
    except OrderInterrupted:
        print(_m(lang, "disconnected", number=order.number), file=sys.stderr)
        return 3
    except DeviceBusy:
        print(error_text("device_busy", lang, manufacturer), file=sys.stderr)
        return 4
    code = 0
    print()
    for app in result.apps:
        name = _name(app.package, facts)
        if app.status == "failed":
            errors = "; ".join(dict.fromkeys(error_text(key, lang, manufacturer)
                                             for key in app.errors))
            print(_m(lang, "failed", name=name, errors=errors))
            code = 5
        elif app.status == "still_active":
            print(_m(lang, "still_active", name=name, kinds=", ".join(app.kinds)))
            code = 5
        else:
            print(_m(lang, "ok", name=name))
    if donate.succeeded(result):
        donate.count_success()  # licznik obejmuje pracę w CLI; przypomnienie pokazuje tylko GUI
    freed = clear_cache_after_repair(result, load_settings(), options.apk_cache_dir
                                     or default_cache_dir())
    if freed:
        print(_m(lang, "cache_after_repair", mb=freed / 1e6))
    cleared = clear_backups_after_repair(journal, result, load_settings())
    if cleared is not None and cleared.deleted:
        print(_m(lang, "backups_after_repair", count=cleared.deleted, mb=cleared.freed_bytes / 1e6))
    print(_m(lang, "order", number=order.number))
    return code


def cmd_fix(args: argparse.Namespace, adb: AdbTransport, lang: str,
            ask: Callable[[str], str] | None = None, apk: ApkProvider | None = None,
            progress: ProgressFn | None = None) -> int:
    # --apk: nazwy i ikony aplikacji w protokole; nagranie incydentu jak w `scan` (ten sam wynik)
    report = run_scan(adb, apk=apk, progress=progress,
                      incidents=load_incident(incident_path(adb.serial), datetime.now()))
    with Journal(journal_path()) as journal:
        _warn_interrupted(journal, report.device.serial, lang)
        try:
            requests = _requests(args, report)
        except ValueError as exc:
            print(_m(lang, "bad_app", value=exc.args[0]), file=sys.stderr)
            return 2
        if not requests:
            print(_m(lang, "nothing"))
            return 0
        ctx = read_phone_context(adb, report.device.manufacturer)
        plan = plan_order(adb, report, requests, args.unlock, ctx=ctx)
        _print_plan(plan.results, plan.facts, _device_name(report), lang)
        if not plan.plans:
            return 1
        if not args.yes and not _yes(_ask(ask, _m(lang, "confirm"))):
            print(_m(lang, "cancelled"))
            return 1
        match = PhoneProvider.default().match(report.device)
        order = start(journal, plan, args.client, report, match)
        manufacturer = plan.ctx.manufacturer
        options = _options(args, lang, manufacturer, ask)
        return _execute_and_report(adb, journal, order, options, lang, manufacturer, plan.facts,
                                   run_order)


def cmd_history(serial: str, lang: str) -> int:
    texts = TEXTS[lang]
    with Journal(journal_path()) as journal:
        _warn_interrupted(journal, serial, lang)
        orders = journal.orders_for(serial)
        if not orders:
            print(_m(lang, "history_empty", serial=serial))
            return 0
        for order in orders:
            client = f" · {order.client_name}" if order.client_name else ""
            status = texts["order_status"][order.status]
            print(f"\n{order.number}  {order.created_at:%Y-%m-%d %H:%M}  {status}{client}")
            for a in journal.actions(order.id):
                error = f" — {error_text(a.error, lang)}" if a.error else ""
                level = texts["levels"].get(a.level, a.level)
                print(f"  #{a.id:<5}{a.package:<40} {level:<8} {step_label(a.step, lang):<45} "
                      f"{texts['action_status'][a.status]}{error}")
    return 0


def with_session_log(adb: AdbTransport) -> AdbTransport:
    return SessionLogAdb(adb, session_log_path(logs_dir(), datetime.now()))


def _order_or_none(journal: Journal, number: str, lang: str) -> Order | None:
    order = journal.order_by_number(number)
    if order is None:
        print(_m(lang, "unknown_order", number=number), file=sys.stderr)
    return order


def _same_phone(order: Order, adb: AdbTransport, lang: str) -> DeviceInfo | None:
    """Telefon zlecenia albo None (komunikat już wypisany): ten sam numer seryjny, inny telefon."""
    device = read_device_info(adb)
    if same_device(order.device_identity, device) is False:
        print(_m(lang, "device_mismatch", number=order.number), file=sys.stderr)
        return None
    return device


def cmd_undo(args: argparse.Namespace, host: AdbTransport, lang: str,
             pick: Callable[[AdbTransport, str | None, str], str]) -> int:
    with Journal(journal_path()) as journal:
        order = _order_or_none(journal, args.order, lang)
        if order is None:
            return 2
        targeted = targeted_actions(journal, order.id, args.app, args.action)
        if not targeted:
            print(_m(lang, "no_target", number=order.number), file=sys.stderr)
            return 2
        adb = with_session_log(host.with_serial(pick(host, order.device_serial, lang)))
        device = _same_phone(order, adb, lang)
        if device is None:
            return 6
        manufacturer = device.manufacturer
        try:
            # Bez pytania o ponowienie: po limicie czasu witryna zostaje do włączenia z historii.
            options = ExecOptions(admin_timeout=getattr(args, "admin_timeout", 180.0),
                                  on_event=_printer(lang, manufacturer, journal))
            result = undo_order(adb, journal, order, package=args.app, action_id=args.action,
                                options=options)
        except OrderInterrupted:
            print(_m(lang, "disconnected", number=order.number), file=sys.stderr)
            return 3
        except DeviceBusy:
            print(error_text("device_busy", lang, manufacturer), file=sys.stderr)
            return 4
        if result.admin_not_restored:
            print(_m(lang, "admin_not_restored"))
        for action_id in result.restored_sites:  # strona musi zapisać się od nowa
            url = site_url(Step.from_dict(journal.action(action_id).step))
            if url:
                print(site_resubscribe(url, lang))
        status = TEXTS[lang]["order_status"][result.order.status]
        print(_m(lang, "undone", number=order.number, status=status))
        return 5 if result.errors else 0


def cmd_resume(args: argparse.Namespace, host: AdbTransport, lang: str,
               pick: Callable[[AdbTransport, str | None, str], str]) -> int:
    with Journal(journal_path()) as journal:
        order = _order_or_none(journal, args.order, lang)
        if order is None:
            return 2
        adb = with_session_log(host.with_serial(pick(host, order.device_serial, lang)))
        device = _same_phone(order, adb, lang)
        if device is None:
            return 6
        if not any(a.status == "pending" for a in journal.actions(order.id)):
            print(_m(lang, "nothing_to_resume", number=order.number))
            return 0
        manufacturer = device.manufacturer
        options = _options(args, lang, manufacturer, None)
        return _execute_and_report(adb, journal, order, options, lang, manufacturer, {}, resume)


def cmd_cache(args: argparse.Namespace, lang: str) -> int:
    path = default_cache_dir()
    if args.clean:
        freed = clear_cache(path)  # kopie zapasowe (backups/) są gdzie indziej
        print(_m(lang, "cache_cleaned", mb=freed / 1e6, path=path))
        return 0
    limit = load_settings().apk_cache_limit_gb * GB
    try:
        use = usage(path, limit)
    except OSError:  # dysk nie odpowiada: pokaż rozmiar, bez danych o wolnym miejscu
        print(_m(lang, "cache_no_disk", mb=cache_size(path) / 1e6, path=path, limit=limit / GB))
        return 0
    print(_m(lang, "cache", mb=use.size_bytes / 1e6, path=path, limit=use.limit_bytes / GB,
             effective=use.effective_bytes / GB, free=use.free_bytes / GB))
    return 0
