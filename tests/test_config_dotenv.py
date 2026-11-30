"""TOML profile validation, defaults and dotenv parsing (offline)."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from innpred.config import load
from innpred.util import load_dotenv

from conftest import write_json, write_profile


def _feed(tmp_path: Path) -> Path:
    return write_json(tmp_path / "feed.json", {})


def test_profile_defaults_relative_paths_and_once(tmp_path: Path):
    _feed(tmp_path)
    profile = write_profile(
        tmp_path / "nested" / "profile.toml",
        source={"provider": "file", "provider_file": "../feed.json", "property_type": "Hotel",
                "latitude": 40.73, "longitude": -73.99, "radius_km": 2.5, "currency": "usd",
                "max_guests": 4},
        forecast={"guests": 2, "nights": 3, "guest_counts": [1, 2, 3], "start_date": "2030-01-02"},
        paths={"occupancy_file": "state/occupancy.json", "blotter_dir": "blotter"},
        model={"l2": 0.5, "min_training_rows": 4},
    )
    config = load(profile, once=True)
    root = profile.parent
    assert config.profile == profile.resolve()
    assert config.provider == "file"
    assert config.provider_file == (tmp_path / "feed.json").resolve()
    assert config.property_type == "Hotel"
    assert config.radius_km == 2.5
    assert config.currency == "USD"
    assert config.max_guests == 4
    assert config.guests == 2 and config.nights == 3
    assert config.guest_counts == (1, 2, 3)
    assert config.start_date == date(2030, 1, 2)
    assert config.occupancy_file == (root / "state" / "occupancy.json").resolve()
    assert config.output_file == (root / "forecast.json").resolve()
    assert config.audit_file == (root / "audit.json").resolve()
    assert config.model_file == (root / "model.json").resolve()
    assert config.blotter_dir == (root / "blotter").resolve()
    assert config.once is True
    assert config.l2 == 0.5 and config.min_training_rows == 4
    assert config.history_file is None


def test_booking_profile_template_and_bounds(tmp_path: Path):
    profile = write_profile(
        tmp_path / "live.toml",
        source={
            "provider": "booking_page",
            "url": "https://www.booking.com/hotel/us/own.html",
            "search_url_template": (
                "https://www.booking.com/searchresults.html?ss=Somewhere&checkin={checkin}"
                "&checkout={checkout}&group_adults={guests}&offset={offset}"
            ),
            "search_pages": 2,
            "max_pages": 5,
            "max_requests": 10,
            "property_type": "Hotel",
            "latitude": 40.0,
            "longitude": -73.0,
            "respect_robots": True,
        },
        forecast={"guests": 2, "nights": 2},
    )
    config = load(profile)
    assert config.provider == "booking_page"
    assert config.search_pages == 2
    assert config.guest_counts == (2, 2)
    # Public-page scraping may not disable robots enforcement (directive item 34).
    assert config.respect_robots is True

    disabled = write_profile(
        tmp_path / "disabled.toml",
        source={
            "provider": "booking_page",
            "url": "https://www.booking.com/hotel/us/own.html",
            "search_url_template": (
                "https://www.booking.com/searchresults.html?ss=Somewhere&checkin={checkin}"
                "&checkout={checkout}&group_adults={guests}&offset={offset}"
            ),
            "property_type": "Hotel",
            "respect_robots": False,
        },
        forecast={"guests": 2, "nights": 2},
    )
    with pytest.raises(ValueError, match="respect_robots"):
        load(disabled)


@pytest.mark.parametrize(
    "source, forecast, message",
    [
        ({"provider": "file", "property_file": "x"}, None, "provider_file"),
        ({"provider": "file", "provider_file": "missing.json", "property_type": "Hotel"},
         None, "existing regular file"),
        ({"provider": "nope"}, None, "source.provider"),
        ({"provider": "booking_page", "url": "http://www.booking.com/hotel/us/a.html",
          "search_url_template": "https://www.booking.com/s?checkin={checkin}&checkout={checkout}&group_adults={guests}"},
         None, "HTTPS booking.com"),
        ({"provider": "booking_page", "url": "https://www.booking.com/hotel/us/a.html",
          "search_url_template": "https://www.booking.com/s?checkin={checkin}&checkout={checkout}"},
         None, "requires {checkin}, {checkout}, and {guests}"),
        ({"provider": "booking_page", "url": "https://www.booking.com/hotel/us/a.html",
          "search_url_template": "https://www.booking.com/s?checkin={checkin}&checkout={checkout}&group_adults={guests}",
          "search_pages": 2},
         None, "search pagination"),
        ({"provider": "booking_page", "url": "https://www.booking.com/hotel/us/a.html",
          "search_url_template": "https://www.booking.com/s?checkin={checkin}&checkout={checkout}&group_adults={guests}",
          "max_requests": 1},
         None, "max_requests"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel",
          "latitude": 40.0}, {"guests": 2}, "provided together"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel",
          "currency": "US"}, {"guests": 2}, "currency"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel"},
         {"guests": 2, "nights": 2, "guest_counts": [2]}, "exactly forecast.nights"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel"},
         {"guests": 2, "nights": 2, "start_date": "20300102"}, "YYYY-MM-DD"),
        ({"provider": "file", "provider_file": "feed.json", "property_type": "Hotel",
          "max_guests": 1}, {"guests": 2}, "max_guests"),
    ],
)
def test_invalid_profiles(tmp_path: Path, source: dict, forecast: dict | None, message: str):
    _feed(tmp_path)
    profile = write_profile(tmp_path / "bad.toml", source=source, forecast=forecast)
    with pytest.raises(ValueError, match=message):
        load(profile)


def _new_settings_profile(tmp_path: Path, extra: str = "") -> Path:
    _feed(tmp_path)
    profile = tmp_path / "new-settings.toml"
    profile.write_text('[source]\nprovider = "file"\nprovider_file = "feed.json"\n' + extra,
                       encoding="utf-8")
    return profile


def test_new_settings_defaults_and_explicit_values(tmp_path: Path):
    config = load(_new_settings_profile(tmp_path, '\n[model]\nmin_training_rows = 13\n'))
    assert config.authorization_confirmed is False and config.live_evidence_level == "synthetic_only"
    assert config.compatibility_capture_dir is None
    assert config.convert_currencies is False and config.currency_conversions == ()
    assert config.occupancy_events_file is None and config.occupancy_events_cursor_file is None
    assert config.message_journal_file is None and config.canonical_output_db is None
    assert config.hook_allowed_site_packages == () and config.hook_network is False and config.hook_uid is None
    assert config.audit_backup_dir is None and config.audit_retention_days == 0
    assert config.event_journal_retention_days == 0
    assert config.backtest_folds == 5 and config.backtest_min_training_rows == 13
    assert config.coverage_strategy == config.budget_strategy == "coverage_first"
    assert config.message_journal_tombstone_limit == 8192
    assert config.occupancy_events_rotation_files == 5
    assert config.occupancy_events_max_line_bytes == 1048576

    config = load(_new_settings_profile(tmp_path, '''
authorization_confirmed = true
compatibility_capture_dir = "captures"
live_evidence_level = "authorized_capture"
convert_currencies = true
currency_conversions = [{from = "eur", to = "usd", rate = 1.1, as_of = 2030-01-01T00:00:00Z, source = "operator"}]
coverage_strategy = "horizon_fair"
hook_allowed_site_packages = ["example", "other.submodule"]
hook_network = true
hook_uid = 1000
[paths]
occupancy_events_file = "events.jsonl"
occupancy_events_cursor_file = "cursor.json"
message_journal_file = "messages.sqlite3"
message_journal_tombstone_limit = 10
occupancy_events_rotation_files = 3
occupancy_events_max_line_bytes = 2048
audit_backup_dir = "backups"
audit_retention_days = 3
event_journal_retention_days = 4
canonical_output_db = "canonical.sqlite3"
[model]
backtest_folds = 3
backtest_min_training_rows = 10
'''))
    assert config.authorization_confirmed and config.live_evidence_level == "authorized_capture"
    assert config.compatibility_capture_dir == (tmp_path / "captures").resolve()
    assert config.convert_currencies and config.currency_conversions == ({
        "from": "EUR", "to": "USD", "rate": 1.1, "as_of": "2030-01-01T00:00:00+00:00", "source": "operator"},)
    assert config.coverage_strategy == config.budget_strategy == "horizon_fair"
    assert config.hook_allowed_site_packages == ("example", "other.submodule")
    assert config.hook_network and config.hook_uid == 1000
    for attr, filename in (("occupancy_events_file", "events.jsonl"),
                           ("occupancy_events_cursor_file", "cursor.json"),
                           ("message_journal_file", "messages.sqlite3"),
                           ("audit_backup_dir", "backups"), ("canonical_output_db", "canonical.sqlite3")):
        assert getattr(config, attr) == (tmp_path / filename).resolve()
    assert (config.message_journal_tombstone_limit, config.occupancy_events_rotation_files,
            config.occupancy_events_max_line_bytes) == (10, 3, 2048)
    assert (config.audit_retention_days, config.event_journal_retention_days) == (3, 4)
    assert (config.backtest_folds, config.backtest_min_training_rows) == (3, 10)


@pytest.mark.parametrize("extra, message", [
    ('authorization_confirmed = "true"', "authorization_confirmed"),
    ('compatibility_capture_dir = 12', "compatibility_capture_dir"),
    ('compatibility_capture_dir = ""', "compatibility_capture_dir"),
    ('live_evidence_level = "verified"', "live_evidence_level"),
    ('convert_currencies = 1', "convert_currencies"),
    ('currency_conversions = "bad"', "currency_conversions"),
    ('currency_conversions = [{from="USD", to="EUR", rate=0, as_of="2030-01-01T00:00:00Z", source="x"}]', "rate"),
    ('currency_conversions = [{from="USD", to="USD", rate=1, as_of="2030-01-01T00:00:00Z", source="x"}]', "currencies"),
    ('currency_conversions = [{from="USD", to="EUR", rate=1, as_of="2030-01-01", source="x"}]', "as_of"),
    ('currency_conversions = [{from="USD", to="EUR", rate=1, as_of="2030-01-01T00:00:00Z", source=""}]', "source"),
    ('currency_conversions = [{from="USD", to="EUR", rate=1, as_of="2030-01-01T00:00:00Z", source="x", extra=1}]', "exactly"),
    ('currency_conversions = [{from="USD", to="EUR", rate=1, as_of="2030-01-01T00:00:00Z", source="x"}, {from="usd", to="eur", rate=2, as_of="2030-01-01T00:00:00Z", source="x"}]', "duplicate"),
    ('currency_conversions = [{from="USD", to="EUR", rate=1, as_of="2030-01-01T00:00:00Z", source="x"}, {from="EUR", to="USD", rate=2, as_of="2030-01-01T00:00:00Z", source="x"}]', "cyclic"),
    ('coverage_strategy = "unknown"', "coverage_strategy"),
    ('coverage_strategy = "balanced"\nbudget_strategy = "coverage_first"', "must agree"),
    ('hook_allowed_site_packages = ["bad-name"]', "hook_allowed_site_packages"),
    ('hook_allowed_site_packages = ["foo", "foo"]', "duplicates"),
    ('hook_network = "yes"', "hook_network"),
    ('hook_uid = -1', "hook_uid"),
    ('hook_uid = true', "hook_uid"),
    ('[paths]\noccupancy_events_file = 2', "occupancy_events_file"),
    ('[paths]\noccupancy_events_cursor_file = false', "occupancy_events_cursor_file"),
    ('[paths]\noccupancy_events_cursor_file = ""', "occupancy_events_cursor_file"),
    ('[paths]\nmessage_journal_file = 3', "message_journal_file"),
    ('[paths]\nmessage_journal_tombstone_limit = 0', "message_journal_tombstone_limit"),
    ('[paths]\nmessage_journal_tombstone_limit = 1000001', "message_journal_tombstone_limit"),
    ('[paths]\nmessage_journal_tombstone_limit = true', "message_journal_tombstone_limit"),
    ('[paths]\noccupancy_events_rotation_files = -1', "occupancy_events_rotation_files"),
    ('[paths]\noccupancy_events_rotation_files = 65', "occupancy_events_rotation_files"),
    ('[paths]\noccupancy_events_rotation_files = true', "occupancy_events_rotation_files"),
    ('[paths]\noccupancy_events_max_line_bytes = 0', "occupancy_events_max_line_bytes"),
    ('[paths]\noccupancy_events_max_line_bytes = 16777217', "occupancy_events_max_line_bytes"),
    ('[paths]\noccupancy_events_max_line_bytes = false', "occupancy_events_max_line_bytes"),
    ('[paths]\ncanonical_output_db = []', "canonical_output_db"),
    ('[paths]\naudit_backup_dir = 3', "audit_backup_dir"),
    ('[paths]\naudit_retention_days = -1', "audit_retention_days"),
    ('[paths]\nevent_journal_retention_days = -1', "event_journal_retention_days"),
    ('[model]\nbacktest_folds = 0', "backtest_folds"),
    ('[model]\nbacktest_min_training_rows = -1', "backtest_min_training_rows"),
])
def test_new_settings_reject_invalid_values(tmp_path: Path, extra: str, message: str):
    with pytest.raises(ValueError, match=message):
        load(_new_settings_profile(tmp_path, extra + "\n"))


def test_hook_settings_reach_both_real_call_sites(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from innpred import hooks
    from innpred.sources import _read_feed
    from innpred.workers import _read_occupancy

    script = tmp_path / "hook.py"
    script.write_text(
        "import json, os, socket\n"
        "s = socket.socket()\ns.close()\n"
        "open('allowed/result', 'w').write(os.environ['INNPRED_HOOK_TEST'])\n"
        "print(json.dumps({'reservations': 2, 'occupied_rooms': 1, 'empty_rooms': 3, "
        "'source': {}, 'properties': [], 'quotes': [], 'coverage': {}}))\n")
    (tmp_path / "allowed").mkdir()
    monkeypatch.setenv("INNPRED_HOOK_TEST", "forwarded")
    profile = write_profile(
        tmp_path / "hooks.toml",
        source={"provider": "script", "provider_script": "hook.py", "hook_sandbox": False,
                "hook_allowed_site_packages": ["custom_package"], "hook_network": True},
        paths={"logistics_script": "hook.py", "hook_writable_paths": ["allowed"]},
    )
    config = load(profile)
    # Real interpreter invocation exercises both actual call sites. Unsandboxed
    # hooks inherit this environment; sandboxed hooks do not.
    assert _read_occupancy(config)["reservations"] == 2
    assert (tmp_path / "allowed/result").read_text() == "forwarded"
    (tmp_path / "allowed/result").unlink()
    assert _read_feed(config)["quotes"] == []
    assert (tmp_path / "allowed/result").read_text() == "forwarded"

    # Now exercise each forwarded containment option through the real runner.
    script.write_text("import json, socket\ns = socket.socket()\ns.close()\n"
                      "open('allowed/result', 'w').write('ok')\n"
                      "print(json.dumps({'reservations': 2, 'occupied_rooms': 1, 'empty_rooms': 3, "
                      "'source': {}, 'properties': [], 'quotes': [], 'coverage': {}}))\n")
    sandbox = replace(config, hook_sandbox=True)
    assert _read_occupancy(sandbox)["reservations"] == 2
    assert _read_feed(sandbox)["quotes"] == []
    from innpred.hooks import HookError
    site_dir = tmp_path / "site-packages"
    site_dir.mkdir()
    (site_dir / "custom_package.py").write_text("value = 42\n")
    monkeypatch.setattr(hooks.site, "getsitepackages", lambda: [str(site_dir)])
    monkeypatch.setattr(hooks.site, "getusersitepackages", lambda: str(site_dir))
    script.write_text("import json, custom_package\n"
                      "print(json.dumps({'reservations': custom_package.value, 'occupied_rooms': 1, "
                      "'empty_rooms': 3, 'source': {}, 'properties': [], 'quotes': [], 'coverage': {}}))\n")
    assert _read_occupancy(sandbox)["reservations"] == 42
    assert _read_feed(sandbox)["reservations"] == 42
    for call in (_read_occupancy, _read_feed):
        with pytest.raises(HookError, match="No module named"):
            call(replace(sandbox, hook_allowed_site_packages=()))

    script.write_text("import json, socket\ns = socket.socket()\ns.close()\n"
                      "open('allowed/result', 'w').write('ok')\n"
                      "print(json.dumps({'reservations': 2, 'occupied_rooms': 1, 'empty_rooms': 3, "
                      "'source': {}, 'properties': [], 'quotes': [], 'coverage': {}}))\n")
    for call in (_read_occupancy, _read_feed):
        with pytest.raises(HookError, match="disabled"):
            call(replace(sandbox, hook_network=False))
        with pytest.raises(HookError, match="write outside allowed paths"):
            call(replace(sandbox, hook_writable_paths=()))
        # UID combined with the unsandboxed mode must fail closed rather than
        # being silently dropped at either call site (no privilege change).
        with pytest.raises(HookError, match="uid requires hook sandbox"):
            call(replace(config, hook_uid=1234))


def test_archive_key_includes_each_normalized_conversion_provenance_field(tmp_path: Path):
    from innpred.cache import MarketCache
    from innpred.market import normalize_market
    from innpred.sources import discover, fetch_quotes

    now = datetime.now(timezone.utc).isoformat()
    feed = {
        "source": {"property_id": "own", "property_type": "Hotel", "latitude": 40.0, "longitude": -73.0},
        "properties": [{"property_id": "p1", "name": "One", "property_type": "Hotel",
                        "latitude": 40.0, "longitude": -73.0, "max_guests": 2}],
        "quotes": [{"property_id": "p1", "date": "2030-01-01", "guests": 2, "currency": "EUR",
                    "price": 100, "available": True, "max_guests": 2, "retrieved_at": now}],
    }
    write_json(tmp_path / "feed.json", feed)
    profile = write_profile(tmp_path / "conversion.toml",
        source={"provider": "file", "provider_file": "feed.json", "property_type": "Hotel", "currency": "USD",
                "latitude": 40.0, "longitude": -73.0},
        forecast={"start_date": "2030-01-01", "nights": 1, "guests": 2})
    config = replace(load(profile), convert_currencies=True, currency_conversions=({
        "from": "EUR", "to": "USD", "rate": 1.2, "as_of": now, "source": "rate-source"},))
    discovery = discover(config)
    result = fetch_quotes(config, discovery, ["2030-01-01"], [2])
    market = normalize_market(discovery, result, config, ["2030-01-01"], [2], {})
    assert len(market["quotes"]) == 1
    quote = market["quotes"][0]
    assert quote["converted"] is True and quote["original_currency"] == "EUR"
    assert quote["original_amount"] == 100 and quote["conversion_rate"] == 1.2
    assert quote["conversion_as_of"] == now and quote["conversion_source"] == "rate-source"
    # Keep the converted amount/identity fixed: each altered field must yield a
    # distinct archive observation, even if all other semantic fields coincide.
    variants = [{}, {"converted": False}, {"original_amount": 101}, {"original_currency": "GBP"},
                {"conversion_rate": 1.3}, {"conversion_as_of": "2020-01-01T00:00:00+00:00"},
                {"conversion_source": "other"}]
    with MarketCache(tmp_path / "archive.sqlite3") as cache:
        cache.write_cycle("cycle", {"quotes": [{**quote, **variant} for variant in variants]})
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == len(variants)
        assert cache.connection.execute("SELECT count(*) FROM cycle_observations").fetchone()[0] == len(variants)


def test_live_discovery_diagnostics_include_attestation_and_evidence(tmp_path: Path):
    from innpred.sources import discover

    profile = write_profile(tmp_path / "live.toml", source=_booking_source(
        authorization_confirmed=False, live_evidence_level="authorized_capture"))
    config = load(profile)
    calls = []
    result = discover(config, lambda url: calls.append(url))
    assert calls == []
    assert result["errors"][0]["code"] == "authorization_required"
    evidence = result["coverage"]["http"]
    assert evidence["authorization_confirmed"] is False
    assert evidence["live_evidence_level"] == "authorized_capture"


def test_supervisor_passes_attestation_to_refresh_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from innpred import runtime
    from innpred.refresh import RefreshGate

    profile = write_profile(tmp_path / "gate.toml", source=_booking_source(authorization_confirmed=True),
                            paths={"blotter_dir": "blotter"})
    config = load(profile)
    seen = []

    class ObservedGate(RefreshGate):
        def __init__(self, path, minimum_seconds, *, authorization_confirmed=None, **kwargs):
            super().__init__(path, minimum_seconds, authorization_confirmed=authorization_confirmed, **kwargs)
            seen.append(self)

    def stop_before_workers(config, stop_deadline, gate):
        assert gate is seen[0]
        assert gate.due(now=1000).policy_state().as_dict()["authorization_confirmed"] is True
        return 0

    monkeypatch.setattr(runtime, "RefreshGate", ObservedGate)
    monkeypatch.setattr(runtime, "_supervise", stop_before_workers)
    assert runtime.run(config) == 0
    assert len(seen) == 1


def test_dotenv_literal_values_and_no_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeff# leading comment\n"
        "INNPRED_TEST_A=plain\n"
        "INNPRED_TEST_B='quoted value'\n"
        "INNPRED_TEST_C=\"double # kept\" # trailing comment\n"
        "INNPRED_TEST_D=value # comment\n"
        "BAD-LINE=x\n"
        "1INVALID=x\n"
        "INNPRED_TEST_E=with\0null\n"
        "INNPRED_TEST_F='unterminated\n",
        encoding="utf-8",
    )
    for key in ("A", "B", "C", "D", "E", "F"):
        monkeypatch.delenv(f"INNPRED_TEST_{key}", raising=False)
    values = load_dotenv(env_file)
    assert values == {
        "INNPRED_TEST_A": "plain",
        "INNPRED_TEST_B": "quoted value",
        "INNPRED_TEST_C": "double # kept",
        "INNPRED_TEST_D": "value",
    }
    assert all(os.environ[key] == value for key, value in values.items())

    monkeypatch.setenv("INNPRED_TEST_A", "preset")
    env_file.write_text("INNPRED_TEST_A=replacement\nINNPRED_TEST_G=new\n", encoding="utf-8")
    again = load_dotenv(env_file)
    assert again["INNPRED_TEST_A"] == "replacement"
    assert os.environ["INNPRED_TEST_A"] == "preset"
    assert os.environ["INNPRED_TEST_G"] == "new"
    monkeypatch.delenv("INNPRED_TEST_G", raising=False)


def test_dotenv_missing_file_is_empty(tmp_path: Path):
    assert load_dotenv(tmp_path / "absent.env") == {}


def _booking_source(**overrides: object) -> dict:
    source = {
        "provider": "booking_page",
        "url": "https://www.booking.com/hotel/us/own.html",
        "search_url_template": (
            "https://www.booking.com/searchresults.html?ss=Test&checkin={checkin}"
            "&checkout={checkout}&group_adults={guests}&offset={offset}"
        ),
        "search_pages": 2,
        "property_type": "Hotel",
        "latitude": 40.73,
        "longitude": -73.99,
    }
    source.update(overrides)
    return source


def test_browser_transport_and_refresh_floor(tmp_path: Path):
    profile = write_profile(
        tmp_path / "browser.toml",
        source=_booking_source(fetch_mode="browser", browser_wait_until="load"),
        forecast={"guests": 2, "nights": 2},
        schedule={"interval_seconds": 3600, "refresh_interval_seconds": 1800, "poll_seconds": 5},
        paths={"refresh_state_file": "state/refresh.json"},
    )
    config = load(profile)
    assert config.fetch_mode == "browser"
    assert config.browser_wait_until == "load"
    assert config.respect_robots is True
    assert config.interval_seconds == 3600
    assert config.refresh_interval_seconds == 1800
    assert config.refresh_state_file == (tmp_path / "state/refresh.json").resolve()

    plain = write_profile(tmp_path / "plain.toml", source=_booking_source(),
                          forecast={"guests": 2, "nights": 2},
                          schedule={"interval_seconds": 2400})
    assert load(plain).refresh_interval_seconds == 2400


@pytest.mark.parametrize(
    "source, schedule, message",
    [
        (_booking_source(), {"interval_seconds": 60}, "schedule.interval_seconds"),
        (_booking_source(), {"refresh_interval_seconds": 1799}, "schedule.refresh_interval_seconds"),
        (_booking_source(fetch_mode="bogus"), None, "source.fetch_mode"),
        (_booking_source(fetch_mode="browser", browser_wait_until="bogus"), None,
         "source.browser_wait_until"),
        (_booking_source(fetch_mode="browser", respect_robots=False), None, "not a robots bypass"),
    ],
)
def test_browser_and_refresh_validation(tmp_path: Path, source: dict, schedule: dict | None,
                                        message: str):
    profile = write_profile(tmp_path / "bad.toml", source=source,
                            forecast={"guests": 2, "nights": 2}, schedule=schedule)
    with pytest.raises(ValueError, match=message):
        load(profile)
