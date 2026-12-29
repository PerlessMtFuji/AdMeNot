import json

import pytest

from admenot.engine import settings as S
from admenot.engine.paths import backups_dir, reports_dir, settings_path
from admenot.engine.paths import data_dir as data_dir_path
from admenot.engine.settings import (
    MAX_LOGO_BYTES,
    LogoError,
    ServiceInfo,
    check_logo,
    load_service,
    load_settings,
    save_service,
    save_settings,
)


@pytest.fixture(autouse=True)
def data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return tmp_path


def test_defaults_without_a_file():
    assert S.load_settings() == S.Settings()
    assert settings_path().name == "settings.json"


def test_explorer_view_persists_and_rejects_invalid_values():
    for view in ("list", "grid", None):
        S.save_settings({"explorer_view": view})
        assert S.load_settings().explorer_view == view
    for view in ("auto", True, 0, []):
        with pytest.raises(ValueError):
            S.save_settings({"explorer_view": view})


def test_explorer_peek_defaults_on_and_persists():
    assert S.load_settings().explorer_peek is True
    S.save_settings({"explorer_peek": False})
    assert S.load_settings().explorer_peek is False
    for value in (None, "tak", 0):
        with pytest.raises(ValueError):
            S.save_settings({"explorer_peek": value})


def test_save_and_load_keeps_unknown_keys():
    path = settings_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"service": {"name": "Serwis & Syn"}}), "utf-8")
    saved = S.save_settings({"mode": "expert", "lang": "en"})
    assert saved == S.Settings(lang="en", mode="expert")
    data = json.loads(path.read_text("utf-8"))
    assert data["service"] == {"name": "Serwis & Syn"} and data["mode"] == "expert"
    assert not list(path.parent.glob("*.tmp"))
    assert S.save_settings({"adb_path": None}).adb_path is None


def test_corrupted_file_gives_defaults_and_a_bad_copy():
    path = settings_path()
    path.parent.mkdir(parents=True)
    path.write_text("{nie json", "utf-8")
    assert S.load_settings() == S.Settings()
    assert (path.parent / "settings.json.bad").read_text("utf-8") == "{nie json"
    path.write_text("[1, 2]", "utf-8")
    assert S.load_settings() == S.Settings()


def test_bad_values_in_file_are_ignored_and_rejected_on_save():
    path = settings_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"lang": "de", "mode": "expert", "adb_path": ""}), "utf-8")
    assert S.load_settings() == S.Settings(mode="expert")
    with pytest.raises(ValueError):
        S.save_settings({"lang": "de"})
    with pytest.raises(ValueError):
        S.save_settings({"colour": "red"})


def test_report_pdf_dir_must_be_absolute_and_not_the_program_reports(data_dir):
    archive = data_dir / "archiwum"
    assert S.save_settings({"report_pdf_dir": str(archive)}).report_pdf_dir == str(archive)
    for bad in ("protokoly", str(reports_dir()), str(reports_dir()).upper() + "\\"):
        with pytest.raises(ValueError):
            S.save_settings({"report_pdf_dir": bad})
    assert S.save_settings({"report_pdf_dir": None}).report_pdf_dir is None


def test_backups_dir_follows_the_setting(data_dir):
    assert backups_dir() == data_dir / "AdMeNot" / "backups"
    S.save_settings({"backups_dir": str(data_dir / "kopie")})
    assert backups_dir() == data_dir / "kopie"


def test_theme_default_valid_values_and_rejection():
    assert S.load_settings().theme == "system"
    assert S.save_settings({"theme": "dark"}).theme == "dark"
    with pytest.raises(ValueError):
        S.save_settings({"theme": "blue"})
    settings_path().write_text('{"theme": "neon", "mode": "expert"}', "utf-8")
    assert S.load_settings() == S.Settings(mode="expert")


def test_mirror_auto_is_a_boolean(tmp_path):
    path = tmp_path / "settings.json"
    assert S.load_settings(path).mirror_auto is False
    assert S.save_settings({"mirror_auto": True}, path).mirror_auto is True
    with pytest.raises(ValueError):
        S.save_settings({"mirror_auto": "yes"}, path)


def test_select_level_is_one_of_the_action_levels(tmp_path):
    path = tmp_path / "settings.json"
    assert S.load_settings(path).select_level == "silence"
    assert S.save_settings({"select_level": "remove"}, path).select_level == "remove"
    with pytest.raises(ValueError):
        S.save_settings({"select_level": "review"}, path)
    path.write_text('{"select_level": "nuke"}', "utf-8")
    assert S.load_settings(path).select_level == "silence"


@pytest.mark.parametrize(("locale_name", "lang"), [
    (("Polish_Poland", "1250"), "pl"), (("pl_PL", "UTF-8"), "pl"),
    (("en_US", "UTF-8"), "en"), ((None, None), "en"),
])
def test_system_lang(monkeypatch, locale_name, lang):
    monkeypatch.setattr(S.locale, "getlocale", lambda *a: locale_name)
    assert S.system_lang() == lang
    assert S.effective_lang(S.Settings()) == lang
    assert S.effective_lang(S.Settings(lang="pl")) == "pl"


def test_reports_dir(data_dir):
    assert reports_dir() == data_dir / "AdMeNot" / "reports"


def test_service_round_trip_keeps_other_settings(data_dir):
    S.save_settings({"lang": "en", "mode": "expert"})
    info = ServiceInfo("Serwis „Ząb” & Syn", "ul. Długa 1, Łódź", "+48 600 000 000",
                       data_dir / "logo.png")
    save_service(info)
    assert load_service() == info
    assert S.load_settings() == S.Settings(lang="en", mode="expert")
    data = json.loads(settings_path().read_text("utf-8"))
    assert data["service"]["logo"] == str(data_dir / "logo.png")
    assert not list(settings_path().parent.glob("*.tmp"))
    S.save_settings({"mode": "simple"})
    assert load_service() == info  # zapis ustawień nie rusza sekcji service


@pytest.mark.parametrize("content", ["", "{zepsuty", "[]", '{"service": "x"}',
                                     '{"service": {"name": 5, "phone": "  "}}'])
def test_missing_or_broken_settings_give_empty_service(content):
    assert load_service() == ServiceInfo()
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(content, "utf-8")
    assert load_service() == ServiceInfo()


def test_save_service_over_broken_file():
    settings_path().parent.mkdir(parents=True)
    settings_path().write_text("{zepsuty", "utf-8")
    save_service(ServiceInfo(name="X"))
    assert load_service() == ServiceInfo(name="X")


def test_check_logo(data_dir):
    png = data_dir / "logo.PNG"
    png.write_bytes(b"\x89PNG....")
    assert check_logo(png) == png.resolve()
    for path, content, key in [
        (data_dir / "nie-ma.png", None, "missing"),
        (data_dir / "logo.gif", b"GIF89a", "type"),
        (data_dir / "big.png", b"0" * (MAX_LOGO_BYTES + 1), "size"),
    ]:
        if content is not None:
            path.write_bytes(content)
        with pytest.raises(LogoError) as exc:
            check_logo(path)
        assert exc.value.key == key


def test_apk_cache_settings_defaults_and_validation():
    assert S.load_settings().apk_cache_limit_gb == 10
    assert S.load_settings().apk_cache_clear_after_repair is False
    saved = S.save_settings({"apk_cache_limit_gb": 3, "apk_cache_clear_after_repair": True})
    assert (saved.apk_cache_limit_gb, saved.apk_cache_clear_after_repair) == (3, True)
    for bad in (0, -5, 2.5, "10", True, None):
        with pytest.raises(ValueError):
            S.save_settings({"apk_cache_limit_gb": bad})
    with pytest.raises(ValueError):
        S.save_settings({"apk_cache_clear_after_repair": "yes"})


def test_apk_cache_limit_out_of_range_in_file_falls_back_to_default():
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"apk_cache_limit_gb": 0, "apk_cache_clear_after_repair": 1}), "utf-8")
    loaded = S.load_settings()
    assert (loaded.apk_cache_limit_gb, loaded.apk_cache_clear_after_repair) == (10, False)


def _write_raw(data):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), "utf-8")
    return path


def test_file_without_schema_is_read_as_before_and_saved_with_schema():
    path = _write_raw({"mode": "expert", "custom": 1})
    assert S.load_settings().mode == "expert"
    assert "schema" not in json.loads(path.read_text("utf-8"))  # odczyt nigdy nie zapisuje
    S.save_settings({"lang": "en"})
    assert json.loads(path.read_text("utf-8")) == {
        "mode": "expert", "custom": 1, "lang": "en", "schema": len(S.MIGRATIONS)}


def test_save_service_writes_the_schema_too():
    save_service(ServiceInfo(name="Serwis"))
    assert json.loads(settings_path().read_text("utf-8"))["schema"] == len(S.MIGRATIONS)


def test_schema_is_not_a_setting():
    with pytest.raises(ValueError):
        S.save_settings({"schema": 5})


def test_newer_schema_is_read_but_never_overwritten():
    path = _write_raw({"schema": len(S.MIGRATIONS) + 1, "mode": "expert",
                       "service": {"name": "Serwis"}, "future": {"x": 1}})
    before = path.read_bytes()
    assert S.load_settings().mode == "expert"
    assert load_service().name == "Serwis"
    with pytest.raises(S.SettingsTooNew, match="nowszej wersji"):
        S.save_settings({"lang": "en"})
    with pytest.raises(S.SettingsTooNew):
        save_service(ServiceInfo(name="Inny"))
    assert path.read_bytes() == before


def test_a_v2_migration_runs_on_read_and_is_written_on_save(monkeypatch):
    def v2(data):
        data = dict(data)
        if "old_mode" in data:
            data["mode"] = data.pop("old_mode")
        return data

    monkeypatch.setattr(S, "MIGRATIONS", (*S.MIGRATIONS, v2))
    path = _write_raw({"schema": 1, "old_mode": "expert"})
    assert S.load_settings().mode == "expert"
    assert json.loads(path.read_text("utf-8")) == {"schema": 1, "old_mode": "expert"}
    S.save_settings({"lang": "pl"})
    assert json.loads(path.read_text("utf-8")) == {"schema": 2, "mode": "expert", "lang": "pl"}


def test_a_broken_schema_value_counts_as_version_0():
    path = _write_raw({"schema": "x", "mode": "expert"})
    assert S.load_settings().mode == "expert"
    S.save_settings({"lang": "pl"})
    assert json.loads(path.read_text("utf-8"))["schema"] == len(S.MIGRATIONS)


def test_update_settings_defaults_and_validation(tmp_path):
    path = tmp_path / "s.json"
    s = S.load_settings(path)
    assert (s.check_updates, s.dismissed_update, s.last_run_version) == (True, None, None)
    s = S.save_settings({"check_updates": False, "dismissed_update": "0.9.3",
                         "last_run_version": "0.9.2"}, path)
    assert (s.check_updates, s.dismissed_update, s.last_run_version) == (False, "0.9.3", "0.9.2")
    with pytest.raises(ValueError):
        S.save_settings({"check_updates": "nie"}, path)


def test_retention_defaults_to_60_days_and_never_is_remembered(tmp_path):
    path = tmp_path / "settings.json"
    assert load_settings(path).retention_days == 60  # brak klucza (nowa instalacja i aktualizacja)
    assert save_settings({"retention_days": None}, path).retention_days is None
    assert load_settings(path).retention_days is None  # „nie usuwaj” nie wraca do 60


@pytest.mark.parametrize("value", [None, 30, 60, 90, 180, 365])
def test_retention_days_accepts_the_offered_choices(tmp_path, value):
    path = tmp_path / "settings.json"
    assert save_settings({"retention_days": value}, path).retention_days == value


@pytest.mark.parametrize("value", [0, 7, True, "90", 90.0])
def test_retention_days_rejects_other_values(tmp_path, value):
    with pytest.raises(ValueError):
        save_settings({"retention_days": value}, tmp_path / "settings.json")


def test_apk_mode_default_roundtrip_and_validation(tmp_path):
    path = tmp_path / "settings.json"
    assert load_settings(path).apk_mode_default == "ask"
    assert save_settings({"apk_mode_default": "manual"}, path).apk_mode_default == "manual"
    with pytest.raises(ValueError):
        save_settings({"apk_mode_default": "fast"}, path)
    path.write_text('{"apk_mode_default": 3}', "utf-8")
    assert load_settings(path).apk_mode_default == "ask"  # zła wartość w pliku = domyślna


def test_new_keys_defaults(tmp_path):
    s = load_settings(tmp_path / "none.json")
    assert s.transfer_keep_days == 7
    assert s.transfer_apps_default is True
    assert s.verify_copies is False
    assert s.explorer_hidden is False
    assert s.explorer_dest_mode == "last"
    assert s.explorer_dest_fixed is None
    assert s.report_open is True
    assert s.report_compact is True
    assert s.transfers_dir is None
    assert s.transfer_roots == []


@pytest.mark.parametrize("key,value,ok", [
    ("transfer_keep_days", 3, True), ("transfer_keep_days", 7, True),
    ("transfer_keep_days", 14, True), ("transfer_keep_days", 30, True),
    ("transfer_keep_days", 5, False), ("transfer_keep_days", 0, False), ("transfer_keep_days", True, False),
    ("explorer_dest_mode", "ask", True), ("explorer_dest_mode", "other", False),
    ("explorer_dest_fixed", "relative/x", False),
    ("report_open", "yes", False), ("report_open", False, True),
    ("report_compact", None, False), ("report_compact", False, True),
    ("verify_copies", 1, False), ("explorer_hidden", True, True), ("transfer_apps_default", None, False),
])
def test_new_keys_validation(key, value, ok):
    if ok:
        assert getattr(save_settings({key: value}), key) == value
    else:
        with pytest.raises(ValueError):
            save_settings({key: value})


def test_explorer_dest_fixed_and_transfers_dir_paths(data_dir):
    fixed = str(data_dir / "pendrive")
    assert save_settings({"explorer_dest_fixed": fixed}).explorer_dest_fixed == fixed
    assert save_settings({"explorer_dest_fixed": None}).explorer_dest_fixed is None
    kopie = str(data_dir / "kopie")
    assert save_settings({"transfers_dir": kopie}).transfers_dir == kopie
    for bad in ("wzgledna/kopie", str(data_dir_path() / "transfers")):
        with pytest.raises(ValueError):
            save_settings({"transfers_dir": bad})


def test_service_new_fields_roundtrip():
    info = ServiceInfo(name="S", email="a@b.pl", nip="123", website="x.pl", technician="Jan", footer="L1\nL2")
    save_service(info)
    got = load_service()
    assert (got.email, got.nip, got.website, got.technician) == ("a@b.pl", "123", "x.pl", "Jan")
    assert got.footer == "L1\nL2"


def test_service_footer_too_long():
    save_service(ServiceInfo(footer="x" * 500))
    with pytest.raises(ValueError):
        save_service(ServiceInfo(footer="x" * 501))


def test_backup_keep_days_defaults_to_the_order_and_takes_known_periods():
    assert S.load_settings().backup_keep_days is None
    for days in (0, 7, 30, None):
        assert S.save_settings({"backup_keep_days": days}).backup_keep_days == days
    for value in (1, True, False, "7"):
        with pytest.raises(ValueError):
            S.save_settings({"backup_keep_days": value})
