"""Dane silnika → JSON dla UI w wybranym języku. Czyste funkcje, bez telefonu i bez okna.

Teksty z silnika (werdykty, opisy reguł, kroki, błędy) tłumaczymy tutaj; UI tłumaczy tylko
własne napisy.
"""

from __future__ import annotations

import base64
import math
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

from admenot.engine.actions.planner import FIX_LEVEL, Blocked, default_level
from admenot.engine.actions.steps import Step, site_url
from admenot.engine.apk.analyze import clean_label, scope_notes
from admenot.engine.apk.cache import CacheUsage, Estimate, free_bytes
from admenot.engine.apk.timing import Eta
from admenot.engine.backups import BackupState, backup_state, backup_states
from admenot.engine.browsers.known import known_browsers
from admenot.engine.device.info import DeviceInfo
from admenot.engine.device_checks import DeviceCheck, fix_steps
from admenot.engine.evidence import ladders
from admenot.engine.facts import AppFacts
from admenot.engine.journal.db import Action, Journal, Order, TransferRecord
from admenot.engine.paths import transfers_dir
from admenot.engine.phones.provider import SILHOUETTE, PhoneMatch
from admenot.engine.report.model import device_block
from admenot.engine.rules.model import CATEGORIES, Finding
from admenot.engine.scoring import AppResult
from admenot.engine.session import ScanReport
from admenot.engine.share import plan_code
from admenot.engine.texts import (
    TEXTS,
    browser_name,
    capability_label,
    check_state_label,
    confidence_label,
    error_text,
    fix_step_texts,
    gap_label,
    level_label,
    order_status_label,
    reason_text,
    scope_label,
    step_label,
    verdict_label,
    warning_text,
)
from admenot.engine.transfer.apps import AppsPlan, AppsResult
from admenot.engine.transfer.backup import BackupResult
from admenot.engine.transfer.failures import Failure
from admenot.engine.transfer.inventory import FILE_CATEGORIES, Inventory
from admenot.engine.transfer.restore import RestoreResult
from admenot.engine.transfer.restore_plan import UPLOAD_GROUPS, GroupTotals, RestorePlan
from admenot.engine.transfer.restore_state import read_restores
from admenot.engine.transfer.restore_tel import TelResult
from admenot.engine.transfer.store import CopyDir, CopyMeta, resolve
from admenot.engine.transfer.telplan import TelPlan
from admenot.engine.workflow import OrderPlan, OrderResult

MAX_PROBLEMS = 3
_MIME = {".webp": "image/webp", ".svg": "image/svg+xml", ".png": "image/png",
         ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


def plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(plain(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def image_uri(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    mime = _MIME.get(path.suffix.lower(), "application/octet-stream")
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


INSTALLER_NAMES: dict[str, str | dict[str, str]] = {
    "com.android.vending": {"pl": "Sklep Play", "en": "Play Store"},
    "com.android.chrome": "Chrome",
    "com.sec.android.app.sbrowser": "Samsung Internet",
    "org.mozilla.firefox": "Firefox",
    "com.apkpure.aegon": "APKPure",
    "com.google.android.packageinstaller": {"pl": "Instalator pakietów", "en": "Package installer"},
    "com.android.packageinstaller": {"pl": "Instalator pakietów", "en": "Package installer"},
    # sklepy producentów: pełny pakiet nie mieści się w kolumnie „Źródło”
    "com.xiaomi.mipicks": "GetApps",
    "com.xiaomi.market": "GetApps",
    "com.huawei.appmarket": "AppGallery",
    "com.sec.android.app.samsungapps": "Galaxy Store",
    "com.heytap.market": "App Market",  # OPPO, Realme, OnePlus
    "com.oppo.market": "App Market",
    "com.bbk.appstore": "V-Appstore",  # vivo
    "com.amazon.venezia": "Amazon Appstore",
}
SOURCE_TEXTS = {"pl": {"system": "systemowa", "unknown": "nieznane", "play": "Sklep Play"},
                "en": {"system": "system", "unknown": "unknown", "play": "Play Store"}}


def severity(weight: int) -> str:
    return "bad" if weight >= 20 else "warn" if weight >= 10 else "neutral"


def symptoms(findings: list[Finding], lang: str) -> list[dict[str, Any]]:
    """Jeden objaw na kategorię: zdania prostych opisów od najcięższej reguły, bez powtórzeń."""
    groups: dict[str, list[Finding]] = {}
    for f in findings:
        if f.category in CATEGORIES:
            groups.setdefault(f.category, []).append(f)
    ranked = []
    for category, items in groups.items():
        items = sorted(items, key=lambda f: -f.weight)
        text = " ".join(dict.fromkeys(f.text(lang) for f in items))
        ranked.append((-items[0].weight, CATEGORIES.index(category),
                       {"category": category, "severity": severity(items[0].weight), "text": text}))
    return [entry for *_, entry in sorted(ranked, key=lambda r: (r[0], r[1]))]


def source_view(facts: AppFacts, lang: str) -> dict[str, Any]:
    texts = SOURCE_TEXTS[lang]
    if facts.is_system:
        label = texts["system"]
    elif facts.installer is None:
        label = texts["unknown"]
    elif facts.from_play:
        label = texts["play"]
    else:
        name = INSTALLER_NAMES.get(facts.installer, facts.installer)
        label = name[lang] if isinstance(name, dict) else name
    days = None if facts.installed_days is None else round(facts.installed_days)
    return {"label": label, "days": days}


def app_name(facts: AppFacts | None, package: str) -> str:
    label, _ = clean_label(facts.label if facts else None)
    return label or package


def device_card(info: DeviceInfo, match: PhoneMatch | None) -> dict[str, Any]:
    if match is not None and match.phone is not None:
        name = match.phone.name
    else:
        name = info.market_name or f"{info.brand} {info.model}".strip() or info.serial
    return {
        "serial": info.serial, "name": name, "brand": info.brand,
        "manufacturer": info.manufacturer, "model": info.model, "market_name": info.market_name,
        "android": info.android_release, "sdk": info.sdk, "patch": info.security_patch,
        "uptime_s": info.uptime_s, "imei": info.imei,
        "match": ({"confidence": match.confidence, "step": match.step, "matched": match.matched}
                  if match is not None else None),
        "image": image_uri(SILHOUETTE),
    }


def _shown_findings(findings: list[Finding]) -> list[Finding]:
    """Reguły jednej grupy o tej samej nazwie (np. niewidoczne znaki z APK i z ekranu telefonu) to jeden
    sygnał: wynik liczy z grupy najsilniejszą, więc i lista punktów pokazuje ją raz."""
    seen: set[tuple[str, str]] = set()
    shown = []
    for f in sorted(findings, key=lambda f: -f.weight):
        key = (f.group, f.label_text("pl"))
        if f.group and key in seen:
            continue
        seen.add(key)
        shown.append(f)
    return shown


def app_view(r: AppResult, lang: str, sdk: int = 0) -> dict[str, Any]:
    findings = [
        {"rule_id": f.rule_id, "class": f.rule_class, "weight": f.weight,
         "text": f.text(lang), "text_expert": f.text(lang, expert=True),
         "evidence": plain(f.evidence), "category": f.category, "label": f.label_text(lang),
         "basis": f.basis, "source": f.source, "locations": list(f.locations)}
        for f in _shown_findings(r.findings)
    ]
    facts = r.facts
    label_key = "safe_incomplete" if r.verdict == "safe" and r.incomplete else r.verdict
    return {
        "package": facts.package, "name": app_name(facts, facts.package), "score": r.score,
        "verdict": r.verdict, "verdict_label": verdict_label(label_key, lang),
        "confidence": r.confidence, "confidence_label": confidence_label(r.confidence, lang),
        "gaps": [{"key": g, "label": gap_label(g, lang)} for g in sorted(facts.gaps)],
        "scope": [{"key": k, "label": scope_label(k, lang)} for k in scope_notes(facts)],
        "trusted": r.trusted, "incomplete": r.incomplete, "is_system": facts.is_system,
        "enabled": facts.enabled,
        "first_install": (facts.first_install.isoformat(timespec="seconds")
                          if facts.first_install else None),
        "from_play": facts.from_play, "installer": facts.installer,
        "is_admin": facts.is_device_admin, "is_home": bool(facts.is_home_holder),
        "default_level": default_level(r, sdk),
        "problems": list(dict.fromkeys(f["text"] for f in findings))[:MAX_PROBLEMS],
        "findings": findings, "apk_error": facts.apk_error, "icon": facts.icon,
        "ad_sdks": sorted(facts.ad_sdks) if facts.ad_sdks is not None else None,
        "symptoms": symptoms(r.findings, lang), "source": source_view(facts, lang),
        "capabilities": [{"key": ld.capability, "label": capability_label(ld.capability, lang),
                          "levels": ld.levels} for ld in ladders(facts)],
    }


def browser_names(checks: list[DeviceCheck]) -> dict[str, str]:
    """Pakiet → nazwa przeglądarki z kontroli „Stan telefonu” (do etykiet kroków i zdarzeń)."""
    return {b.package: b.name for c in checks for b in c.browsers}


def _fix_label(fix: str | None, checks: list[DeviceCheck], lang: str) -> str | None:
    found = fix_steps(fix, checks) if fix else None
    if found is None:
        return None
    return step_label(found[1].to_dict(), lang, browser_names(checks))


def _block_action(package: str) -> bool:
    """Czy aktywne powiadomienie witryny ma akcję „Blokuj” — tylko wtedy UI każe ją dotknąć."""
    known = known_browsers().get(package)
    return bool(known and known.block_action)


def device_checks_view(checks: list[DeviceCheck], lang: str,
                       labels: Mapping[str, str | None] | None = None) -> list[dict[str, Any]]:
    """labels: nazwy aplikacji znane już po skanie (z ekranu telefonu, z APK) — kontrola czytana przy skanie
    mogła zostać z samym pakietem zamiast nazwy."""
    labels = labels or {}
    return [{
        "id": c.id, "state": c.state, "state_label": check_state_label(c.state, lang),
        "browsers": [{
            "package": b.package, "name": (labels.get(b.package) or b.name) if b.name == b.package else b.name,
            "mode": b.mode, "read": b.read,
            "rdp_hint": b.rdp_hint, "all_fix": b.all_fix, "block_action": _block_action(b.package),
            "all_fix_label": _fix_label(b.all_fix, checks, lang),
            "sites": [{"host": s.host, "origin": s.origin, "blocked": s.blocked, "active": s.active,
                       "fix": s.fix, "fix_label": _fix_label(s.fix, checks, lang)}
                      for s in b.sites],
        } for b in c.browsers],
        "home": [{"package": h.package, "system": h.system,
                  "name": (labels.get(h.package) or h.name) if h.name == h.package else h.name}
                 for h in c.home],
    } for c in checks]


def scan_view(report: ScanReport, lang: str) -> dict[str, Any]:
    results = report.results
    statuses = list(report.collectors.values())
    verdicts = [r.verdict for r in results]
    return {
        "collectors": {"ok": sum(s.ok for s in statuses), "total": len(statuses),
                       "failed": [{"name": s.name, "error": s.error} for s in statuses if not s.ok],
                       "partial": [{"name": s.name, "count": len(s.partial)}
                                   for s in statuses if s.ok and s.partial]},
        "low_behavior_data": report.low_behavior_data,
        "apk": plain(asdict(report.apk)) if report.apk else None,
        "apk_mode": report.apk_mode,
        "on_demand": sorted(report.analyzed_on_demand),
        "apps": [app_view(r, lang, report.device.sdk) for r in results],
        "device_checks": device_checks_view(report.device_checks, lang,
                                            {r.facts.package: r.facts.label for r in results}),
        "profiles": {"others": list(report.profiles.others) if report.profiles else [],
                     "known": bool(report.profiles and report.profiles.present is not None)},
        "usage_window_h": report.usage_window_h,
        "counts": {
            "malicious": verdicts.count("malicious"), "suspicious": verdicts.count("suspicious"),
            "review": verdicts.count("review"), "safe": verdicts.count("safe"),
            "non_play": sum(not r.facts.is_system and not r.facts.from_play for r in results),
            "admins": sum(r.facts.is_device_admin for r in results),
            "total": len(results), "user": sum(not r.facts.is_system for r in results),
        },
    }


def plan_view(plan: OrderPlan, lang: str) -> dict[str, Any]:
    apps = []
    names = {p: app_name(f, p) for p, f in plan.facts.items()}
    for r in plan.results:
        # poprawka witryn: nazwa przeglądarki z tabeli, gdy etykiety aplikacji jeszcze nie odczytano
        name = browser_name(r.package, names) if r.level == FIX_LEVEL else names.get(r.package, r.package)
        base = {"package": r.package, "name": name,
                "level": r.level, "level_label": level_label(r.level, lang)}
        if isinstance(r, Blocked):
            apps.append({**base, "blocked": True, "reason": r.reason,
                         "reason_text": reason_text(r.reason, lang, r.package, r.detail),
                         "steps": [], "warnings": []})
        else:
            apps.append({**base, "blocked": False, "reason": None, "reason_text": None,
                         "steps": [step_label(s.to_dict(), lang, names) for s in r.steps],
                         "warnings": [warning_text(w, lang) for w in r.warnings]})
    return {"apps": apps, "runnable": len(plan.plans), "code": plan_code(plan)}


def fix_texts(plan: OrderPlan, lang: str) -> list[dict[str, str]]:
    """Zmiany ustawień telefonu dla klienta (strona planu, spec stanu telefonu): zdanie `t` i, do grupowania
    pod ikoną przeglądarki, pakiet `p`, nazwa `n` i host `h` (bez `h`: wszystkie witryny)."""
    names = {p: app_name(f, p) for p, f in plan.facts.items()}
    out = []
    for p in plan.plans:
        if p.level != FIX_LEVEL:
            continue
        for s in p.steps:
            step = s.to_dict()
            texts = fix_step_texts(step, lang, names)
            entry = {"t": str(texts["client"]), "p": step["package"], "n": browser_name(step["package"], names)}
            if texts["site"]:
                entry["h"] = str(texts["site"])
            out.append(entry)
    return out


def step_view(event: dict[str, Any], lang: str, manufacturer: str,
              names: dict[str, str]) -> dict[str, Any]:
    package = event["package"]
    return {
        "action_id": event["action_id"], "package": package, "name": names.get(package, package),
        "kind": event["step"]["kind"], "label": step_label(event["step"], lang, names),
        "status": event["status"],
        "error": error_text(event["error"], lang, manufacturer) if event.get("error") else None,
        # Surowy klucz błędu: UI rozróżnia po nim stany (np. `channel_gone`), tekst jest do czytania.
        "error_key": event.get("error"),
        "restore_bytes": event.get("restore_bytes"),
    }


def result_view(result: OrderResult, names: dict[str, str], lang: str,
                manufacturer: str) -> dict[str, Any]:
    status = result.order.status
    return {
        "order": result.order.number, "status": status,
        "status_label": order_status_label(status, lang),
        "stopped": result.stopped,
        "apps": [{"package": a.package, "name": names.get(a.package, a.package),
                  "outcome": a.status,
                  "errors": [error_text(k, lang, manufacturer) for k in a.errors],
                  "kinds": list(a.kinds)} for a in result.apps],
    }


def action_view(a: Action, lang: str, names: dict[str, str] | None = None,
                state: Callable[[Path], BackupState] = backup_state) -> dict[str, Any]:
    # Ścieżka ręczna tylko dla kanału, którego przeglądarka już nie ma (cofanie nie ma co włączać).
    gone = a.step["kind"] == "channel" and a.error == "channel_gone"
    manual = fix_step_texts(a.step, lang, names)["manual_undo"] if gone else None
    # Adres witryny po udanym cofnięciu: strona musi zapisać się od nowa (otwiera ją `Api.open_site`).
    restored = a.step["kind"] == "channel" and a.status == "undone" and a.error is None
    url = site_url(Step.from_dict(a.step)) if restored else None
    # Kopia niewidoczna na odłączonym dysku to nie kopia usunięta.
    backup_gone = (a.step["kind"] == "backup" and a.status == "done"
                   and state(Path(a.step["params"]["dir"])) == "gone")
    return {
        "id": a.id, "package": a.package, "level": a.level,
        "level_label": level_label(a.level, lang), "kind": a.step["kind"],
        "step_label": step_label(a.step, lang, names), "status": a.status,
        "manual_undo": manual, "site_url": url, "backup_gone": backup_gone,
        "status_label": TEXTS[lang]["action_status"].get(a.status, a.status),
        "error": error_text(a.error, lang) if a.error else None,
    }


def _history_device(journal: Journal, serial: str, orders: list[Order]) -> dict[str, Any]:
    # Nazwa jak w protokole: z migawki najnowszego zlecenia, które ją ma.
    if not orders:
        return {"serial": serial, "name": serial, "model": None, "image": image_uri(SILHOUETTE),
                "imei": None}
    order, snap = orders[0], None
    for o in orders:
        snap = journal.scan(o.id)
        if snap is not None:
            order = o
            break
    block = device_block(snap or {}, order)
    return {"serial": serial, "name": block.name, "model": block.model, "image": image_uri(SILHOUETTE),
            "imei": block.imei}


def device_identity(journal: Journal, serial: str) -> tuple[str, str | None]:
    """Nazwa i IMEI telefonu z zapisanych zleceń, jak na ekranie historii (zapas nazwy: numer seryjny)."""
    device = _history_device(journal, serial, journal.orders_for(serial))
    return device["name"], device["imei"]


def _order_apps(snap: dict[str, Any] | None, actions: list[Action]) -> dict[str, dict[str, Any]]:
    # Nazwy i ikony z migawki tego zlecenia: historia nie zależy od bieżącego skanu ani telefonu.
    if snap is None:
        return {}
    saved = {a["package"]: a for a in snap.get("apps", [])}
    browsers = {b.get("package"): b.get("name") for c in snap.get("device_checks") or []
                for b in c.get("browsers") or []}
    return {p: {"name": saved.get(p, {}).get("label") or _browser_fallback(p, browsers),
                "icon": saved.get(p, {}).get("icon")}
            for p in dict.fromkeys(a.package for a in actions)}


def _browser_fallback(package: str, browsers: dict[str, str | None]) -> str | None:
    """Przeglądarka, którą zlecenie zmieniało tylko w ustawieniach witryn, nie ma wiersza w migawce."""
    if package in browsers:
        return browsers[package] or package
    name = browser_name(package)
    return None if name == package else name


BACKUP_WAIT_S = 1.5  # folder kopii na wyłączonym dysku sieciowym odpowiada po kilkudziesięciu sekundach


def history_view(journal: Journal, serial: str | None, serials: list[str],
                 lang: str) -> dict[str, Any]:
    devices = []
    for s in serials:
        found = journal.orders_for(s)
        devices.append(_history_device(journal, s, found))
    if serial is None:
        return {"serial": None, "serials": serials, "devices": devices, "orders": []}
    interrupted = {o.id for o in journal.interrupted_orders(serial)}
    state = backup_states(wait=BACKUP_WAIT_S)
    orders = []
    for o in journal.orders_for(serial):
        actions = journal.actions(o.id)
        snap = journal.scan(o.id)
        apps = _order_apps(snap if actions else None, actions)
        names = {p: a["name"] for p, a in apps.items() if a["name"]}
        orders.append({
            "id": o.id, "number": o.number,
            "created_at": o.created_at.isoformat(timespec="minutes"),
            "status": o.status,
            "status_label": order_status_label(o.status, lang),
            "client": o.client_name, "model": o.device_model,
            "interrupted": o.id in interrupted,
            "screenshots": journal.screenshot_count(o.id),
            "actions": [action_view(a, lang, names, state) for a in actions],
            "apps": apps,
            "manual": (snap or {}).get("apk_mode") in ("manual", "partial"),
        })
    return {"serial": serial, "serials": serials, "devices": devices, "orders": orders}


def eta_view(eta: Eta | None) -> dict[str, Any]:
    if eta is None:
        return {"eta_s": None, "eta_kind": None, "eta_min_s": None, "eta_max_s": None}
    return {"eta_s": eta.seconds, "eta_kind": eta.kind, "eta_min_s": eta.low, "eta_max_s": eta.high}


def estimate_view(est: Estimate, use: CacheUsage) -> dict[str, int]:
    return {"to_fetch_bytes": est.to_fetch_bytes, "total_bytes": est.total_bytes, "apps": est.apps,
            "unknown": est.unknown, "cached": est.cached, "largest_bytes": est.largest_bytes,
            "limit_bytes": use.limit_bytes, "effective_bytes": use.effective_bytes,
            "free_bytes": use.free_bytes}


# --- przenoszenie danych (kopia starego telefonu) ----------------------------------------------

def _free_pc() -> int:
    """Wolne miejsce na dysku z kopiami (jedyny odczyt spoza inwentarza; brak odczytu = 0)."""
    try:
        return free_bytes(transfers_dir())
    except OSError:
        return 0


def _iso_mtime(mtime: int) -> str | None:
    """Czas pliku z `stat` telefonu; ujemny albo spoza zakresu dat (zły zegar, uszkodzony plik) — `None`."""
    try:
        return datetime.fromtimestamp(mtime).isoformat(timespec="seconds")
    except (OSError, ValueError, OverflowError):
        return None


def inventory_view(inv: Inventory, lang: str) -> dict[str, Any]:
    """Ekran wyboru kopii. Folder `""` w `others` to luźne pliki w głównym folderze — nazwę
    pokazuje UI. `bytes` aplikacji = base + splity APK; None, gdy nie udało się odczytać. `lang`: jak w innych widokach;
    nazwy aplikacji pochodzą z telefonu, więc tu nic nie tłumaczymy."""
    del lang
    categories = {c: {"files": 0, "bytes": 0} for c in FILE_CATEGORIES}
    for f in inv.files:
        if f.category in categories:
            categories[f.category]["files"] += 1
            categories[f.category]["bytes"] += f.size
    return {
        "contacts": inv.contacts, "sms": inv.sms, "mms": inv.mms, "mms_bytes": inv.mms_bytes,
        "calls": inv.calls, "categories": categories,
        "others": [{"name": name, "files": n, "bytes": size}
                   for name, (n, size) in sorted(inv.others.items())],
        "apps": [{"package": a.package, "label": a.label, "verdict": a.verdict,
                  "default_on": a.default_on, "bytes": a.size} for a in inv.apps],
        "skipped_apps": [{"package": a.package, "label": a.label} for a in inv.skipped_apps],
        "whatsapp_backup": (inv.whatsapp_backup.isoformat(timespec="seconds")
                            if inv.whatsapp_backup else None),
        "storage": {"used": inv.storage[0], "total": inv.storage[1]} if inv.storage else None,
        "free_pc": _free_pc(),
        "unreadable": inv.unreadable,
        "denied": sorted(inv.denied),
        "exports": {kind: [{"remote": e.remote, "name": e.remote.rsplit("/", 1)[-1], "size": e.size,
                            "mtime": _iso_mtime(e.mtime),
                            "count": e.count} for e in files]
                    for kind, files in inv.exports.items()},
    }


def copy_view(meta: CopyMeta, now: datetime, restoring: str | None = None) -> dict[str, Any]:
    """`days_left`: pełne dni do usunięcia, zaokrąglone w górę (0 = po terminie). `now` z zegara
    `Api` (w testach stały), bo widok sam nie czyta czasu. `selection`: wybór zapisany w kopii —
    wznowienie przerwanej kopii zaczyna od niego (pusty słownik = kopia bez wyboru). `restores`:
    wgrywania tej kopii na nowe telefony (stany z `<kopia>/restore/`, najnowsze pierwsze) — „wgrano
    na …” i Banner wznowienia wgrywania (`resumable`: ta sama reguła co w `transfer:restore_plan`).
    `restoring`: id kopii, którą właśnie wgrywa zadanie `restore`; stan `running` bez takiego
    zadania został po twardym zamknięciu programu — pokazujemy go jako `stopped`."""
    left = (meta.expires - now).total_seconds()
    try:
        copy = resolve(meta.id)  # kopia może leżeć w folderze używanym wcześniej
    except ValueError:  # zniknęła między odczytem a widokiem: bez notatki i wgrywań
        copy = CopyDir(transfers_dir() / meta.id)
    restores = read_restores(copy)
    return {"id": meta.id, "serial": meta.serial, "model": meta.model, "manufacturer": meta.manufacturer,
            "client": meta.client, "created": meta.created.isoformat(timespec="seconds"),
            "expires": meta.expires.isoformat(timespec="seconds"),
            "days_left": max(0, math.ceil(left / 86_400)), "status": meta.status,
            "bytes": meta.bytes, "counts": dict(meta.counts), "selection": dict(meta.selection),
            "note": copy.read_note(), "order": meta.order,
            "restores": [{"serial": r.serial, "imei": r.imei,
                          "status": "stopped" if r.status == "running" and restoring != meta.id else r.status,
                          "updated": r.updated, "resumable": r.resumable} for r in restores]}


def failure_view(f: Failure) -> dict[str, Any]:
    """Nieudana pozycja kopii albo wgrywania. `reason` to klucz z `REASONS` — surowy kod błędu
    zostaje w logu i nie wychodzi do UI."""
    return {"kind": f.kind, "group": f.group, "name": f.name, "folder": f.folder,
            "reason": f.reason, "count": f.count, "retryable": f.retryable}


def backup_result_view(r: BackupResult) -> dict[str, Any]:
    return {**{k: v for k, v in asdict(r).items() if k != "telephony"},
            "telephony": {k: {"status": v.status, "count": v.count, "error": v.error,
                              "source": v.source}
                          for k, v in r.telephony.items()}}


# --- przenoszenie danych (wgrywanie kopii na nowy telefon) ---------------------------------------

def _totals(g: GroupTotals | None) -> dict[str, int]:
    g = g or GroupTotals(0, 0, 0, 0)
    return {"files": g.files, "bytes": g.bytes, "exists": g.exists, "rename": g.rename}


def restore_plan_view(plan: RestorePlan) -> dict[str, Any]:
    """Ekran wgrywania. `groups`: zawsze cztery grupy (pusta = zera); `bytes` = do wgrania bez plików
    „już są” i z domyślnym wyborem APK. `others`: foldery „Inne” z kopii (`""` = luźne pliki
    w głównym folderze). `apks`: każdy oceniony plik APK z grupą, rozmiarem i akcją planu — UI liczy
    z nich „brakuje / zmieści się” po zaznaczeniu podejrzanego; `name` (nazwa pliku) tylko do UI."""
    others = sorted((g[len("other:"):], t) for g, t in plan.groups.items() if g.startswith("other:"))
    return {
        "groups": {g: _totals(plan.groups.get(g)) for g in UPLOAD_GROUPS},
        "others": [{"name": name, **_totals(t)} for name, t in others],
        "apks": [{"remote": f.remote, "name": f.remote.rsplit("/", 1)[-1], "group": f.group, "bytes": f.size,
                  "action": f.action, "outcome": f.apk.outcome, "level": f.apk.level,
                  "default_on": f.apk.default_on}
                 for f in sorted(plan.files, key=lambda f: f.remote) if f.apk is not None],
        "space": {"free": plan.space.free, "total": plan.space.total},
        "reserve": plan.reserve,
        "missing": plan.missing,
    }


def restore_result_view(r: RestoreResult) -> dict[str, Any]:
    return asdict(r)


def _accounts(counts: Mapping[str, int]) -> list[dict[str, Any]]:
    """Konta (adresy e-mail) z liczbą pominiętych kontaktów — tylko do UI, nigdy do telemetrii."""
    return [{"account": a, "count": n} for a, n in sorted(counts.items())]


def tel_plan_view(p: TelPlan) -> dict[str, Any]:
    """Telefonia na ekranie wgrywania: ile rekordów każdej kategorii trafi na telefon (`write`) i ile już
    na nim jest (`existing`). Kategoria, której nie ma w kopii, to `None`. `readable`: kategorie, których
    telefon nie dał odczytać, nie mają `existing` (duplikatom zapobiega wtedy stan wgrywania)."""
    src, c = p.sources, p.contacts
    contacts = None if src.contacts is None or c is None else {
        "write": len(c.write), "existing": p.existing.get("contacts", 0),
        "skipped_synced": _accounts(c.skipped_synced), "skipped_messenger": c.skipped_messenger}

    def kind(present: object, records: list[Any], name: str) -> dict[str, int] | None:
        return None if present is None else {"write": len(records), "existing": p.existing.get(name, 0)}

    return {"contacts": contacts, "sms": kind(src.sms, p.sms, "sms"), "mms": kind(src.mms, p.mms, "mms"),
            "calls": kind(src.calls, p.calls, "calls"), "phone_has_contacts": p.phone_has_contacts,
            "readable": dict(p.readable)}


def restore_choice_view(groups: frozenset[str], tel_kinds: frozenset[str], apps: int,
                        plan: TelPlan) -> dict[str, Any]:
    """Wybór serwisanta przy starcie wgrywania do wyniku w dzienniku (protokół: kategoria odznaczona to nie
    porażka). `tel` w kategoriach silnika (`sms` z MMS); `tel_plan` — co plan wiedział o każdej kategorii
    kopii: ile do zapisu, ile już na telefonie, ile przyjdzie z synchronizacją konta / z komunikatora."""
    src, c = plan.sources, plan.contacts
    known: dict[str, dict[str, int]] = {}
    if src.contacts is not None and c is not None:
        known["contacts"] = {"write": len(c.write), "existing": plan.existing.get("contacts", 0),
                             "synced": sum(c.skipped_synced.values()), "messenger": c.skipped_messenger}
    for name, present, records in (("sms", src.sms, plan.sms), ("mms", src.mms, plan.mms),
                                   ("calls", src.calls, plan.calls)):
        if present is not None:
            known[name] = {"write": len(records), "existing": plan.existing.get(name, 0), "synced": 0,
                           "messenger": 0}
    return {"groups": sorted(groups), "tel": sorted(tel_kinds), "apps": apps, "tel_plan": known}


def tel_result_view(r: TelResult) -> dict[str, Any]:
    """Wynik telefonii: liczby per kategoria, kopia bezpieczeństwa, pliki do ręcznego importu (sama nazwa
    pliku w `Pobranych`), przywrócenie telefonu (`cleanup.ok`) i konta pominiętych kontaktów (tylko UI)."""
    return {"kinds": {k: asdict(v) for k, v in r.kinds.items()}, "safety": dict(r.safety),
            "manual": [{"kind": m.kind, "name": m.remote.rsplit("/", 1)[-1]} for m in r.manual],
            "cleanup": {**asdict(r.cleanup), "ok": r.cleanup.ok},
            "synced_accounts": _accounts(r.synced_accounts), "seconds": r.seconds, "stopped": r.stopped,
            "status": r.status}


def apps_plan_view(plan: AppsPlan) -> dict[str, Any]:
    """Aplikacje z kopii na ekranie wgrywania. `name` = etykieta ze starego telefonu (albo pakiet);
    `skip` = powód, dla którego aplikacji nie da się zainstalować (`installed`, `too_old`, …) albo `None`.
    `bytes` = suma rozmiarów wszystkich instalowalnych pozycji (`skip` pusty) — UI dolicza do „Do wgrania”
    tylko zaznaczone. `block`: `xiaomi`, gdy telefon blokuje instalację przez USB."""
    return {"items": [{"package": c.package, "name": c.label, "bytes": c.bytes, "verdict": c.verdict,
                       "default_on": c.default_on, "skip": c.skip} for c in plan.apps],
            "block": plan.block,
            "bytes": sum(c.bytes for c in plan.apps if c.skip is None)}


def apps_result_view(r: AppsResult) -> dict[str, Any]:
    """Wynik instalacji: liczby, kody błędów (`INSTALL_FAILED_…`), wiersze `{package, label, status,
    reason}` (etykiety tylko do UI) i flagi `blocked` / `stopped` / `play_installer`."""
    return asdict(r)


# pominięcia aplikacji, które protokół pokazuje na żółto (inaczej niż „już jest”)
_NOTED_APP_SKIPS = ("user_restricted", "too_old", "too_new", "no_abi")


def result_notes(result: dict[str, Any] | None) -> int:
    """Liczba uwag do wyniku wgrywania — to, co protokół pokazuje na żółto: aplikacje z błędem albo pominięte
    z powodu blokady / za stare / za nowe / bez wersji dla procesora + grupy plików z błędami + kategorie
    telefonii z błędami albo do ręcznego importu + błąd całej telefonii. „Już jest” uwagą nie jest, a kategorie
    niewybrane przy wgrywaniu nie mają wyniku, więc też nie."""
    if not result:
        return 0
    notes = 0
    files = result.get("files") or {}
    notes += sum(1 for g in (files.get("groups") or {}).values() if g.get("failed"))
    tel = result.get("tel") or {}
    kinds = tel.get("kinds") or {}
    notes += sum(1 for k in kinds.values() if k.get("failed"))
    manual = {m.get("kind") for m in tel.get("manual") or ()} | {n for n, k in kinds.items() if k.get("manual")}
    notes += len({n for n in manual if not (kinds.get(n) or {}).get("failed")})
    notes += 1 if result.get("tel_error") else 0
    apps = result.get("apps") or {}
    notes += sum((apps.get("failed") or {}).values())
    notes += sum((apps.get("skipped") or {}).get(r, 0) for r in _NOTED_APP_SKIPS)
    return notes


def _apps_waiting(apps: dict[str, Any]) -> bool:
    """Aplikacje do doinstalowania po blokadzie Xiaomi (wynik etapu „Aplikacje” zlecenia)."""
    return bool(apps.get("blocked") or (apps.get("skipped") or {}).get("user_restricted"))


def transfer_order_view(order: Order, rec: TransferRecord, meta: CopyMeta | None,
                        now: datetime, running: bool = False) -> dict[str, Any]:
    """Zlecenie ZS przeniesienia danych w Historii. `state`: `expired`/`failed` ze statusu zlecenia;
    bez telefonu docelowego albo z wgrywaniem w toku — `copy_ready`; po wgraniu `restored` albo
    `restored_notes` (`notes` > 0, patrz `result_notes`). Zlecenie `running` z celem i zapisanym wynikiem,
    którego wgrywanie nie trwa (`running` — zadanie dla tego zlecenia), to przerwane (program zamknięty):
    `failed`; `partial` — czy przed przerwaniem coś wgrano. `copy`: kopia, która jeszcze jest (dni do
    usunięcia) albo `deleted_at` po jej usunięciu; `None` — brak kopii i brak daty."""
    notes = result_notes(rec.result)
    if order.status == "expired":
        state = "expired"
    elif order.status == "failed" or (order.status == "running" and rec.target_serial is not None
                                      and rec.result is not None and not running):
        state = "failed"
    elif rec.target_serial is None or rec.result is None or rec.result.get("status") != "done":
        state = "copy_ready"
    else:
        state = "restored_notes" if notes else "restored"
    copy: dict[str, Any] | None = None
    if meta is not None:
        left = (meta.expires - now).total_seconds()
        copy = {"id": meta.id, "days_left": max(0, math.ceil(left / 86_400)), "deleted_at": None}
    elif rec.copy_deleted_at is not None:
        copy = {"id": rec.copy_id, "days_left": 0, "deleted_at": rec.copy_deleted_at.isoformat(timespec="seconds")}

    def phone(d: dict[str, Any] | None) -> dict[str, Any] | None:
        if not d:
            return None
        name = d.get("market_name") or " ".join(x for x in (d.get("manufacturer"), d.get("model")) if x)
        return {"name": name or None, "imei": d.get("imei")}

    return {"number": order.number, "client": order.client_name,
            "created_at": order.created_at.isoformat(timespec="seconds"),
            "source": phone(rec.source) or {"name": None, "imei": None}, "target": phone(rec.target),
            "state": state, "notes": notes, "copy": copy, "whatsapp_restored": rec.whatsapp_restored,
            # przerwane po części: coś już wgrano (Historia: „przerwane” zamiast „nie wgrano”)
            "partial": any((rec.result or {}).get(k) for k in ("files", "tel", "apps")),
            "target_serial": rec.target_serial,
            # czeka na doinstalowanie: blokada albo pominięte przez nią aplikacje, które zostały po
            # zatrzymanym dokończeniu (zamknięcie programu w trakcie zapisuje `blocked: false`)
            "apps_blocked": _apps_waiting((rec.result or {}).get("apps") or {}),
            "counts": dict(rec.source.get("counts") or {})}
