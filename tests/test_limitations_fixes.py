"""Regression tests for the engineering limitations documented in docs/limitations.md."""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from innpred.browser import BrowserFetch
from innpred.cache import MarketCache
from innpred.config import load
from innpred.hooks import HookError, run_hook
from innpred.http import ChallengeError
from innpred.market import normalize_market
from innpred.refresh import RefreshGate
from innpred.runtime import (_Cycle, _clear_state, _load_state, _restore_cycle,
                             _save_state, _supervisor_lock)
from innpred.sources import discover, fetch_quotes

from conftest import write_json, write_profile


def _profile(tmp_path: Path, quotes: list[dict], **source_extra):
    feed = {
        "source": {"property_id": "own", "property_type": "Hotel",
                   "latitude": 40.73, "longitude": -73.99},
        "properties": [{"property_id": "p1", "name": "P1", "property_type": "Hotel",
                        "latitude": 40.7301, "longitude": -73.99, "max_guests": 4,
                        "url": "https://www.booking.com/hotel/us/p1.html"}],
        "quotes": quotes,
        "coverage": {},
    }
    write_json(tmp_path / "market.json", feed)
    source = {"provider": "file", "provider_file": "market.json", "property_type": "Hotel",
              "latitude": 40.73, "longitude": -73.99, "radius_km": 5.0, "currency": "USD",
              "max_guests": 30, **source_extra}
    return load(write_profile(tmp_path / "profile.toml", source=source,
                              forecast={"guests": 2, "guest_counts": [2], "nights": 1,
                                        "start_date": "2030-06-14"}))


def _quote(**extra):
    return {"property_id": "p1", "date": "2030-06-14", "guests": 2, "currency": "USD",
            "price": 100.0, "available": True, "max_guests": 4, **extra}


def _market(config, quotes_result, horizon=None):
    horizon = horizon or ["2030-06-14"]
    discovery = discover(config)
    return normalize_market(discovery, quotes_result, config, horizon, [2], {})


def test_ingestion_stamp_is_never_labelled_a_source_observation(tmp_path: Path):
    config = _profile(tmp_path, [_quote()])
    quotes = fetch_quotes(config, discover(config), ["2030-06-14"], [2])
    quote = quotes["quotes"][0]
    assert quote["timestamp_source"] == "innpred_ingestion"
    assert quote["timestamp_is_observation"] is False
    assert quote["observed_at"] is None
    assert quote["ingested_at"] and quote["retrieved_at"] == quote["ingested_at"]
    market = _market(config, quotes)
    assert market["quotes"][0]["timestamp_is_observation"] is False


def test_operator_can_require_source_timestamps(tmp_path: Path):
    config = _profile(tmp_path, [_quote()], require_quote_timestamp=True)
    quotes = fetch_quotes(config, discover(config), ["2030-06-14"], [2])
    assert quotes["quotes"] == []
    assert quotes["coverage"]["quotes_rejected"]["missing_source_timestamp"] == 1


def test_observed_at_governs_freshness_not_ingestion(tmp_path: Path):
    recent = datetime.now(timezone.utc).isoformat()
    config = _profile(tmp_path, [_quote(observed_at=recent, retrieved_at=recent)])
    quotes = fetch_quotes(config, discover(config), ["2030-06-14"], [2])
    quote = quotes["quotes"][0]
    assert quote["timestamp_source"] == "provider_observation"
    assert quote["retrieved_at"] == recent and quote["timestamp_is_observation"] is True

    stale = "2020-01-01T00:00:00+00:00"
    old_config = _profile(tmp_path, [_quote(observed_at=stale, retrieved_at=recent)])
    old_quotes = fetch_quotes(old_config, discover(old_config), ["2030-06-14"], [2])
    assert old_quotes["quotes"][0]["retrieved_at"] == stale
    strict = replace(old_config, observation_max_age_seconds=1)
    market = _market(strict, old_quotes)
    assert market["status"] == "insufficient_data"
    assert market["coverage"]["rejected"]["stale_observation"] == 1


def test_invalid_observed_at_is_rejected(tmp_path: Path):
    config = _profile(tmp_path, [_quote(observed_at="yesterday")])
    quotes = fetch_quotes(config, discover(config), ["2030-06-14"], [2])
    assert quotes["coverage"]["quotes_rejected"]["invalid_source_timestamp"] == 1


def test_hook_sandbox_blocks_network_writes_and_processes(tmp_path: Path):
    script = tmp_path / "ok.py"
    script.write_text("import json\nprint(json.dumps({'reservations': 1}))\n", encoding="utf-8")
    assert json.loads(run_hook(script, cwd=tmp_path, timeout=10))["reservations"] == 1

    cases = {
        "network.py": "import urllib.request\nurllib.request.urlopen('http://127.0.0.1:9/')\n",
        "write.py": "open('escape.txt', 'w').write('private')\n",
        "spawn.py": "import subprocess\nsubprocess.run(['echo', 'hi'])\n",
    }
    for name, body in cases.items():
        target = tmp_path / name
        target.write_text(body, encoding="utf-8")
        with pytest.raises(HookError, match="failed"):
            run_hook(target, cwd=tmp_path, timeout=10)
    assert not (tmp_path / "escape.txt").exists()

    loop = tmp_path / "loop.py"
    loop.write_text("while True:\n    pass\n", encoding="utf-8")
    with pytest.raises(HookError, match="exceeded"):
        run_hook(loop, cwd=tmp_path, timeout=1)


def test_hook_sandbox_opt_out_and_profile_setting(tmp_path: Path):
    script = tmp_path / "writer.py"
    script.write_text("open('allowed.txt', 'w').write('ok')\nprint('{}')\n", encoding="utf-8")
    assert run_hook(script, cwd=tmp_path, timeout=10, sandbox=False) == "{}\n"
    assert (tmp_path / "allowed.txt").read_text() == "ok"

    profile = write_profile(tmp_path / "profile.toml",
                            source={"provider": "file", "provider_file": "market.json",
                                    "hook_sandbox": False},
                            paths={"blotter_dir": "blotter"})
    (tmp_path / "market.json").write_text("{}", encoding="utf-8")
    assert load(profile).hook_sandbox is False
    assert load(write_profile(tmp_path / "default.toml",
                              source={"provider": "file", "provider_file": "market.json"})).hook_sandbox


def test_networked_provider_hook_is_stopped_by_the_sandbox(tmp_path: Path):
    (tmp_path / "hook.py").write_text(
        "import urllib.request\nprint(urllib.request.urlopen('http://127.0.0.1:9/').read())\n",
        encoding="utf-8")
    profile = write_profile(tmp_path / "profile.toml",
                            source={"provider": "script", "provider_script": "hook.py",
                                    "property_type": "Hotel", "latitude": 40.73, "longitude": -73.99},
                            forecast={"guests": 2, "nights": 1, "start_date": "2030-06-14"},
                            paths={"blotter_dir": "blotter"})
    config = load(profile)
    result = discover(config)
    assert result["candidates"] == []
    assert any("disabled" in item["error"] for item in result["errors"])


def _snapshot(stamp: str) -> dict:
    return {"status": "ok", "quotes": [{"property_id": "p1", "checkin": "2030-06-14",
            "checkout": "2030-06-15", "guests": 2, "currency": "USD", "retrieved_at": stamp,
            "available": True, "price": 100.0}], "coverage": {"per_night": {}}}


def test_cache_retention_prunes_whole_cycles(tmp_path: Path):
    path = tmp_path / "cache.sqlite3"
    stamp = datetime.now(timezone.utc).isoformat()
    now = datetime.now(timezone.utc)
    with MarketCache(path) as cache:
        cache.write_cycle("old", _snapshot(stamp))
        cache.write_cycle("new", _snapshot(stamp))
        cache.connection.execute("UPDATE cycles SET created_at=? WHERE cycle_id='old'",
                                 ((now - timedelta(days=10)).isoformat(),))
        cache.connection.commit()
        report = cache.prune(86400, now=now)
        assert report["removed_cycles"] == 1
        assert cache.read_cycle("old") is None and cache.read_cycle("new") is not None
        assert cache.connection.execute("SELECT count(*) FROM cycle_observations").fetchone()[0] == 1
        with pytest.raises(ValueError):
            cache.prune(0)
    profile = write_profile(tmp_path / "retention.toml",
                            source={"provider": "file", "provider_file": "market.json"},
                            paths={"market_cache_retention_days": 30})
    (tmp_path / "market.json").write_text("{}", encoding="utf-8")
    assert load(profile).market_cache_retention_days == 30


def test_refresh_state_loss_is_recovered_from_lock_and_archive(tmp_path: Path):
    clock = [1000.0]
    path = tmp_path / "state.json"
    gate = RefreshGate(path, 1800, clock=lambda: clock[0])
    assert gate.claim("cycle-a").allowed
    path.unlink()  # only the state file is lost; the lock marker retains the reservation
    deferred = gate.due()
    assert not deferred.allowed and deferred.reason == "cooldown"
    assert deferred.last_scrape_at == 1000.0
    clock[0] = 2800.0
    assert gate.due().reason == "recovered_state"

    second = tmp_path / "second.json"
    second.with_name(second.name + ".lock").write_text("initialized\n", encoding="utf-8")
    clock[0] = 1500.0
    archived = RefreshGate(second, 1800, clock=lambda: clock[0],
                           fallback_last_scrape=lambda: 1000.0)
    assert archived.due().allowed is False  # still inside the floor
    clock[0] = 2900.0
    assert archived.claim("cycle-b").reason == "recovered_state"
    assert json.loads(second.read_text())["cycle_id"] == "cycle-b"


def test_supervisor_state_round_trip_and_single_owner(tmp_path: Path):
    state = tmp_path / "cycle-state.json"
    checkpoint = state.with_name(state.name + ".stage.json")
    write_json(checkpoint, {"cycle_id": "c1"})
    cycle = _Cycle("c1", {"occupancy": {"reservations": 1}}, "signature")
    _save_state(state, active=cycle, waiting=None, last_signature="signature",
                deferred_once=None, deferred_record={})
    restored = _restore_cycle(_load_state(state)["active"])
    assert restored.cycle_id == "c1" and restored.payload == cycle.payload
    assert _load_state(state)["last_signature"] == "signature"
    with _supervisor_lock(state):
        with pytest.raises(RuntimeError, match="another supervisor"):
            with _supervisor_lock(state):
                pass
    _clear_state(state, checkpoint)
    assert not state.exists() and not checkpoint.exists()
    assert _load_state(state) == {}


def test_browser_can_render_first_party_scripts_when_authorized(tmp_path: Path):
    from test_browser import FakeRequest, URL, config, fixture

    requests = [FakeRequest("https://www.booking.com/static/app.js", "script", False),
                FakeRequest("https://cdn.example/tracker.js", "script", False),
                FakeRequest("https://www.booking.com/media/a.png", "image", False)]
    page, _, _, _, factory = fixture(requests=requests)
    with BrowserFetch(config(browser_allow_scripts=True), factory) as fetch:
        assert fetch(URL).text
    assert fetch.allowed_subresources == 1 and fetch.blocked_resources == 2
    assert [action for _, action in page.routes[1:]] == ["continue", "abort", "abort"]

    challenge = FakeRequest("https://www.booking.com/__challenge_x/challenge.js", "script", False)
    _, _, _, _, factory = fixture(requests=[challenge])
    with BrowserFetch(config(browser_allow_scripts=True), factory) as fetch, pytest.raises(ChallengeError):
        fetch(URL)

    config_path = write_profile(tmp_path / "browser.toml",
                                source={"provider": "file", "provider_file": "market.json",
                                        "browser_allow_scripts": True})
    (tmp_path / "market.json").write_text("{}", encoding="utf-8")
    assert load(config_path).browser_allow_scripts is True


def test_expanding_window_backtest_is_available(tmp_path: Path, cli_env: dict[str, str]):
    profile = write_profile(tmp_path / "profile.toml",
                            source={"provider": "file", "provider_file": "market.json",
                                    "currency": "USD"},
                            model={"history_file": str(Path(__file__).resolve().parents[1]
                                                       / "examples" / "history.json")})
    (tmp_path / "market.json").write_text("{}", encoding="utf-8")
    completed = subprocess.run([sys.executable, "-m", "innpred", "--profile", str(profile), "--backtest"],
                               cwd=tmp_path, env=cli_env, capture_output=True, text=True,
                               timeout=60, check=False)
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == "ok" and report["folds"] and report["evaluated_rows"] > 0
    assert "median_mae_log_ratio" in report
    assert report["feature_provenance"]["eligible_rows"] == report["dated_rows"] == 12
    assert report["feature_provenance"]["excluded_rows"] == 0
    assert not any(report["feature_provenance_exclusions"].values())
