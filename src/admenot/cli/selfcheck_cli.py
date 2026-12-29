"""`admenot selfcheck`: czy program ma wszystkie swoje pliki (spec wydania §5).

Bez telefonu sprawdza to, co spakowany program musi zabrać ze sobą — każdy element przez tę
samą ścieżkę kodu, której używa skan (próba pakowania: brak danych androguarda psuł analizę
manifestu po cichu). Kod 0 = wszystko OK, 1 = czegoś brakuje.
"""

from __future__ import annotations

import difflib
import importlib
import importlib.util
import re
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from admenot import __version__
from admenot.app import main as app_main
from admenot.engine import paths
from admenot.engine.allowlist.trust import load_default_trust_list, load_protected_list
from admenot.engine.apk.iocs import load_default_iocs
from admenot.engine.apk.sdks import load_default_ad_sdks
from admenot.engine.browsers.known import known_browsers
from admenot.engine.phones.build import DB_NAME
from admenot.engine.rules.engine import load_default_ruleset
from admenot.engine.tools import tools_dir
from admenot.net import client, update

STATUS = {"pl": ("OK", "BRAK", "UWAGA"), "en": ("OK", "MISSING", "WARNING")}
HEALTH = "/api/v1/health"
SERVER = {"pl": "serwer", "en": "server"}
UPDATES = {"pl": "aktualizacje", "en": "updates"}
UPDATE_TEXT = {
    "pl": {"current": "aktualna ({version})", "available": "dostępna {version}",
           "retired": "wycofana (min {version})", "none": "brak manifestu"},
    "en": {"current": "up to date ({version})", "available": "available {version}",
           "retired": "withdrawn (min {version})", "none": "no manifest"},
}


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""
    warn: bool = False  # działa, ale wymaga uwagi (np. wycofana wersja) — kod wyjścia 1


def _file(path: Path) -> None:
    if not path.is_file():
        raise FileNotFoundError(str(path))


def _phones_db() -> None:
    db = paths.assets_dir() / DB_NAME
    _file(db)
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as con:
        con.execute("SELECT count(*) FROM meta").fetchone()


def androguard_resources() -> Path:
    spec = importlib.util.find_spec("androguard.core.resources")
    return Path(next(iter(spec.submodule_search_locations)))


def _androguard() -> None:
    _file(androguard_resources() / "public.xml")
    public = importlib.import_module("androguard.core.resources.public")  # ta sama ścieżka co analiza manifestu
    if not public.SYSTEM_RESOURCES["attributes"]["forward"]:
        raise ValueError("public.xml: brak atrybutów")


def _data_dir_writable() -> None:
    directory = paths.data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=directory):
        pass  # plik znika po zamknięciu


CHECKS: tuple[tuple[str, Callable[[], object]], ...] = (
    ("rules.yaml", load_default_ruleset),
    ("ad_sdks.yaml", load_default_ad_sdks),
    ("iocs.yaml", load_default_iocs),
    ("trusted.yaml", load_default_trust_list),
    ("protected.yaml", load_protected_list),
    ("browsers.yaml", known_browsers),
    ("adb.exe", lambda: _file(tools_dir() / "adb.exe")),
    ("scrcpy.exe", lambda: _file(tools_dir() / "scrcpy.exe")),
    ("scrcpy-server", lambda: _file(tools_dir() / "scrcpy-server")),
    ("SDL3.dll", lambda: _file(tools_dir() / "SDL3.dll")),  # DLL-e scrcpy zostają przy scrcpy.exe
    ("phones.db", _phones_db),
    ("silhouette.svg", lambda: _file(paths.PACKAGE_ASSETS / "silhouette.svg")),
    ("app/web/index.html", lambda: _file(app_main.WEB_DIR / "index.html")),
    ("admenot.ico", lambda: _file(paths.PACKAGE_ASSETS / "icon" / "admenot.ico")),
    ("androguard public.xml", _androguard),
    ("katalog danych", _data_dir_writable),
)


def run_checks() -> list[Check]:
    results = []
    for name, check in CHECKS:
        try:
            check()
        except Exception as exc:  # noqa: BLE001 — każdy błąd oznacza brak tego elementu
            results.append(Check(name, False, f"{type(exc).__name__}: {exc}"))
        else:
            results.append(Check(name, True))
    return results


def server_check(lang: str) -> Check:
    """`--online`: czy serwer odpowiada (spec backendu §4.2) — jedyne połączenie w tym kroku."""
    try:
        reply = client.get_json(HEALTH)
    except client.BackendError as exc:
        return Check(SERVER[lang], False, str(exc))
    if reply.get("ok") is not True:
        return Check(SERVER[lang], False, "ok != true")
    return Check(SERVER[lang], True)


def update_check(lang: str) -> Check:
    """`--online`: manifest aktualizacji z serwera (spec aktualizacji §9); niczego nie zapisuje."""
    name, text = UPDATES[lang], UPDATE_TEXT[lang]
    try:
        manifest = update.fetch()
    except client.BackendError as exc:
        if exc.status == 404:  # przed pierwszym publicznym wydaniem
            return Check(name, True, text["none"])
        return Check(name, False, str(exc))
    except update.ManifestError as exc:
        return Check(name, False, str(exc))
    st = update.state(manifest)
    if st.retired:
        return Check(name, True, text["retired"].format(version=manifest.min_supported), warn=True)
    if st.available:
        return Check(name, True, text["available"].format(version=manifest.latest))
    return Check(name, True, text["current"].format(version=__version__))


def _print_checks(results: list[Check], lang: str) -> int:
    ok_word, missing_word, warn_word = STATUS[lang]
    for r in results:
        word = warn_word if r.warn else ok_word if r.ok else missing_word
        detail = f" — {r.detail}" if r.detail else ""
        print(f"{word:<7} {r.name}{detail}")  # kolumna 7 znaków: „MISSING” i „WARNING” mieszczą się bez obcinania
    return 0 if all(r.ok and not r.warn for r in results) else 1


def cmd_selfcheck(lang: str, online: bool = False) -> int:
    results = run_checks()
    if online:
        results += [server_check(lang), update_check(lang)]
    return _print_checks(results, lang)


def cmd_online(lang: str) -> int:
    return _print_checks([server_check(lang), update_check(lang)], lang)


DEVICE_MESSAGES = {
    "pl": {"same": "Skan z paczki jest taki sam jak referencyjny.",
           "differs": "Skan z paczki różni się od referencyjnego:"},
    "en": {"same": "The bundle scan matches the reference.",
           "differs": "The bundle scan differs from the reference:"},
}
# Liczby zależne od chwili skanu: czas pracy telefonu i godziny statystyk z ostrzeżenia `low_data` (cli/main.py).
UPTIME = re.compile(r"uptime \d+(?:\.\d+)? h")
STATS_HOURS = re.compile(r"(?<=\(statystyki z )\d+(?:\.\d+)?(?= h )|(?<=\()\d+(?:\.\d+)?(?= h of statistics )")


def _normalized(text: str) -> list[str]:
    return [STATS_HOURS.sub("#", UPTIME.sub("uptime ? h", line)).rstrip() for line in text.splitlines()]


def scan_diff(reference: str, actual: str) -> list[str]:
    """Linie, którymi różnią się skany (czas pracy telefonu i godziny statystyk pominięte); [] = skany równe."""
    diff = difflib.unified_diff(_normalized(reference), _normalized(actual), n=0, lineterm="")
    return [line for line in diff if line[:1] in "+-" and not line.startswith(("+++", "---"))]


def cmd_device(scan_text: str, reference: str | None, lang: str) -> int:
    print(scan_text, end="")
    if reference is None:
        return 0
    diff = scan_diff(Path(reference).read_text("utf-8"), scan_text)
    text = DEVICE_MESSAGES[lang]
    if not diff:
        print(text["same"])
        return 0
    print(text["differs"])
    for line in diff:
        print(line)
    return 1
