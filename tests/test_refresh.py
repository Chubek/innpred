"""Persistent live-refresh floor and supervisor deferral."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from innpred.config import load
from innpred.refresh import RefreshDecision, RefreshGate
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


def test_refresh_gate_enforces_minimum(tmp_path: Path):
    clock = [1000.0]
    gate = RefreshGate(tmp_path / "state" / "refresh.json", 1800, clock=lambda: clock[0])
    assert gate.due().reason == "invalid_state"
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
    assert gate.claim("cycle-a").reason == "invalid_state"
    clock[0] = 1000.0
    rollback = gate.claim("cycle-b")
    assert rollback.allowed
    assert rollback.reason == "clock_rollback"
    with pytest.raises(ValueError):
        RefreshGate(tmp_path / "zero.json", 0)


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
    assert not (tmp_path / "audit.json").exists()
