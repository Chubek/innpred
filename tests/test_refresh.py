"""Persistent live-refresh floor and supervisor deferral."""
from __future__ import annotations

import json
import multiprocessing
import subprocess
import sys
import time
from pathlib import Path

import pytest

from innpred.config import load
from innpred.refresh import (AcquisitionPolicyState, RefreshDecision, RefreshGate,
                             RobotsPolicy, RobotsPolicyError)
from innpred.util import read_json

from conftest import write_json, write_profile


def _booking_profile(tmp_path: Path, schedule: dict | None = None,
                     paths: dict | None = None) -> Path:
    return write_profile(
        tmp_path / "live.toml",
        source={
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
        },
        forecast={"guests": 2, "nights": 2},
        schedule=schedule,
        paths=paths,
    )


def _claim_in_process(path: str, cycle: str, barrier, results) -> None:
    gate = RefreshGate(Path(path), 1800, clock=lambda: 1000.0)
    barrier.wait()
    result = gate.claim(cycle)
    results.put((result.allowed, result.reason))


def test_refresh_gate_concurrent_processes(tmp_path: Path):
    ctx = multiprocessing.get_context("fork")
    barrier, results = ctx.Barrier(4), ctx.Queue()
    processes = [ctx.Process(target=_claim_in_process,
                             args=(str(tmp_path / "state.json"), str(i), barrier, results))
                 for i in range(4)]
    for process in processes:
        process.start()
    outcomes = [results.get(timeout=10) for _ in processes]
    for process in processes:
        process.join(timeout=10)
        assert process.exitcode == 0
    assert sum(allowed for allowed, _ in outcomes) == 1
    assert sorted(reason for _, reason in outcomes) == ["cooldown"] * 3 + ["first_run"]


def test_refresh_gate_enforces_minimum(tmp_path: Path):
    clock = [1000.0]
    gate = RefreshGate(tmp_path / "state" / "refresh.json", 1800, clock=lambda: clock[0])
    assert gate.due().reason == "first_run"
    assert gate.due().reason == "first_run"
    first = gate.claim("cycle-a")
    assert first.allowed
    assert first.last_scrape_at == 1000.0
    state = read_json(tmp_path / "state" / "refresh.json")
    assert state["cycle_id"] == "cycle-a"
    assert state["refresh_interval_seconds"] == 1800
    assert gate.claim("cycle-a").reason == "already_claimed"

    clock[0] += 1799.0
    deferred = gate.due()
    assert not deferred.allowed
    assert deferred.reason == "cooldown"
    assert deferred.retry_after == pytest.approx(1.0)

    clock[0] += 1.0
    assert gate.due().allowed
    assert gate.claim("cycle-b").allowed


def test_refresh_gate_invalid_state_and_clock_rollback(tmp_path: Path):
    path = tmp_path / "refresh.json"
    path.write_text("not json\n", encoding="utf-8")
    clock = [2000.0]
    gate = RefreshGate(path, 1800, clock=lambda: clock[0])
    assert gate.due().reason == "invalid_state"
    assert not gate.claim("cycle-a").allowed
    write_json(path, {"last_scrape_at": 2000, "cycle_id": "cycle-a"})
    clock[0] = 1000.0
    rollback = gate.claim("cycle-b")
    assert not rollback.allowed
    assert rollback.reason == "clock_rollback"
    assert rollback.retry_after == 2800
    assert gate.claim("cycle-a").reason == "clock_rollback"
    path.unlink()
    assert gate.claim("cycle-c").reason == "missing_state"
    with pytest.raises(ValueError):
        RefreshGate(tmp_path / "zero.json", 0)


def test_robots_selection_precedence_and_encoding():
    policy = RobotsPolicy("""User-agent: *
Disallow: /
User-agent: innpred
Disallow: /private*
Allow: /private/public$
Disallow: /caf%C3%A9
Disallow: /encoded%2Fpart
User-agent: innpred
Allow: /private/open
Disallow:
""", "InnPRED/1.0 contact")
    assert policy.permits("https://booking.com/home")
    assert not policy.permits("https://booking.com/private/a")
    assert policy.permits("https://booking.com/private/public")
    assert not policy.permits("https://booking.com/private/public?x=1")
    assert policy.permits("https://booking.com/private/open/1")
    assert not policy.permits("https://booking.com/café")
    assert not policy.permits("https://booking.com/encoded%2fpart")
    assert policy.permits("https://booking.com/encoded/part")
    assert RobotsPolicy("User-agent: *\nDisallow: /x\nAllow: /x", "agent").permits("https://booking.com/x")
    assert RobotsPolicy("Sitemap: https://booking.com/map\n", "agent").permits("https://booking.com/x")
    with pytest.raises(RobotsPolicyError):
        RobotsPolicy("User-agent: *\nDisallow: bad", "agent")
    with pytest.raises(RobotsPolicyError):
        RobotsPolicy("\ufffd", "agent")


def test_robots_decision_evidence_and_default_rule():
    policy = RobotsPolicy("User-agent: *\nDisallow: /\n"
                         "User-agent: innpred\nDisallow: /private*\n"
                         "Allow: /private/public$\nCrawl-delay: 2.5\n", "InnPRED/1.0")
    denied = policy.decision("https://booking.com/private/a", authorization_confirmed=False,
                             retry_after_header="120", retry_after_seconds=120)
    assert denied == {"allowed": False, "authorization_confirmed": False,
                      "robots_rule": {"directive": "disallow", "value": "/private*",
                                      "user_agents": ["innpred"]},
                      "robots_user_agent": "innpred", "robots_matched_agents": ["innpred"],
                      "crawl_delay": 2.5, "retry_after_header": "120",
                      "retry_after_seconds": 120}
    allowed = policy.decision("https://booking.com/private/public", authorization_confirmed=True)
    assert allowed["allowed"] and allowed["robots_rule"]["directive"] == "allow"
    unmatched = policy.decision("https://booking.com/other")
    assert unmatched["allowed"] and unmatched["robots_rule"] is None
    assert unmatched["retry_after_header"] is None and unmatched["authorization_confirmed"] is None
    with pytest.raises(ValueError):
        policy.decision("https://booking.com/", retry_after_seconds=float("nan"))
    with pytest.raises(ValueError):
        policy.decision("https://booking.com/", authorization_confirmed=1)
    with pytest.raises(RobotsPolicyError):
        RobotsPolicy("<html>not robots</html>", "innpred")


def test_refresh_decision_recovery_evidence(tmp_path: Path):
    path = tmp_path / "refresh.json"
    gate = RefreshGate(path, 1800, clock=lambda: 1000, authorization_confirmed=True,
                       fallback_last_scrape=lambda: 950)
    first = gate.claim("a")
    assert first.recovery_source is None
    assert first.policy_state().as_dict()["authorization_confirmed"] is True
    assert gate.due().policy_state().as_dict()["recovery_source"] == "state"
    path.unlink()
    marker = gate.due()
    assert marker.recovery_source == "lock_marker" and marker.reason == "cooldown"
    assert marker.retry_after == 1800
    gate.lock_path.write_text("initialized\n", encoding="utf-8")
    archive = gate.due()
    assert archive.recovery_source == "archive" and archive.reason == "cooldown"
    assert archive.retry_after == 1750
    assert gate.due(now=900).reason == "clock_rollback"
    assert gate.due(now=900).recovery_source == "archive"
    assert gate.due(now=2750).reason == "recovered_state"
    assert gate.claim("b", now=2750).recovery_source == "archive"
    assert gate.due(now=2750).recovery_source == "state"
    path.unlink()
    latest_marker = gate.due(now=2750)
    assert latest_marker.recovery_source == "lock_marker"
    assert latest_marker.last_scrape_at == 2750 and latest_marker.retry_after == 1800
    gate.lock_path.write_text("initialized\n", encoding="utf-8")
    path.write_text("invalid", encoding="utf-8")
    broken = RefreshGate(path, 1800, fallback_last_scrape=lambda: float("nan"),
                         authorization_confirmed=False).due(now=3000)
    assert broken.reason == "invalid_state" and broken.recovery_source is None
    assert broken.policy_state().as_dict()["authorization_confirmed"] is False


def test_policy_state_and_invalid_clock(tmp_path: Path):
    gate = RefreshGate(tmp_path / "gate.json", 1800)
    for bad in (float("nan"), -1, True):
        with pytest.raises(ValueError):
            gate.due(now=bad)
    state = RefreshDecision(False, 5, "cooldown", 123).policy_state()
    assert state.as_dict() == {"status": "deferred", "reason": "cooldown", "retry_after": 5,
                               "allowed": False}
    assert RefreshDecision(False, 0, "invalid_state", None).policy_state().status == "blocked"
    with pytest.raises(ValueError):
        AcquisitionPolicyState("unknown", "bad")


def test_policy_config_bounds_and_offline_compatibility(tmp_path: Path):
    profile = _booking_profile(tmp_path)
    cfg = load(profile)
    assert cfg.respect_robots and cfg.robots_cache_seconds == 21600
    assert cfg.market_cache_file == tmp_path / "market-cache.sqlite3"
    assert cfg.observation_max_age_seconds == 86400
    assert cfg.forecast_interval_seconds == cfg.interval_seconds
    with profile.open("a", encoding="utf-8") as stream:
        stream.write("\n[source_unused]\nx = 1\n")
    offline = tmp_path / "input.json"
    offline.write_text("{}", encoding="utf-8")
    offline_profile = write_profile(tmp_path / "offline.toml", source={"provider": "file",
                                    "provider_file": str(offline), "respect_robots": False},
                                    schedule={"forecast_interval_seconds": 60})
    assert load(offline_profile).forecast_interval_seconds == 60
    for field, value in [("respect_robots", False), ("robots_cache_seconds", 86401),
                         ("robots_max_redirects", 6), ("robots_max_bytes", 512001),
                         ("browser_max_requests", 0), ("observation_max_age_seconds", 0),
                         ("discovery_date_offsets", [0, 0]), ("discovery_date_offsets", [2])]:
        text = profile.read_text(encoding="utf-8")
        text = text.replace("[forecast]", f"{field} = {str(value).lower() if isinstance(value, bool) else value}\n\n[forecast]")
        bad = tmp_path / f"bad-{field}.toml"
        bad.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            load(bad)


def test_run_defers_once_without_starting_topology(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from innpred import runtime

    config = load(_booking_profile(tmp_path), once=True)

    class FakeGate:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.args = args

        def due(self) -> RefreshDecision:
            return RefreshDecision(False, 1800.0, "cooldown", 1000.0)

        def claim(self, *args: object, **kwargs: object) -> RefreshDecision:
            raise AssertionError("claim should not be called for a deferred once run")

    def forbidden_topology(*args: object, **kwargs: object) -> None:
        pytest.fail("topology started during a deferred refresh")

    monkeypatch.setattr(runtime, "RefreshGate", FakeGate)
    monkeypatch.setattr(runtime, "_Topology", forbidden_topology)
    assert runtime.run(config) == 0


def test_cli_once_defers_live_refresh_without_network(tmp_path: Path, cli_env: dict[str, str]):
    state = tmp_path / "refresh.json"
    write_json(state, {"last_scrape_at": time.time(), "cycle_id": "seed",
                       "refresh_interval_seconds": 1800})
    profile = _booking_profile(
        tmp_path,
        paths={"refresh_state_file": str(state), "output_file": "forecast.json",
               "audit_file": "audit.json", "model_file": "model.json",
               "blotter_dir": str(tmp_path / "blotter")},
    )
    completed = subprocess.run(
        [sys.executable, "-m", "innpred", "--profile", str(profile), "--once"],
        cwd=tmp_path, env=cli_env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "live refresh deferred" in completed.stderr
    assert not (tmp_path / "forecast.json").exists()
    # A deferral performs no acquisition, but its policy decision must remain durable
    # and auditable (directive item 40).
    audit = json.loads((tmp_path / "audit.json").read_text(encoding="utf-8"))
    records = audit["records"]
    assert len(records) == 1
    record = records[0]
    assert record["event"] == "acquisition.deferred"
    assert record["status"] == "deferred"
    assert record["acquisition_policy"]["allowed"] is False
    assert record["acquisition_policy"]["reason"] == "cooldown"
    assert not (tmp_path / "model.json").exists()
