"""Crash-recoverable multi-file commits for forecast, model, audit and cache."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import innpred.util as util
from innpred.commit import (commit_cycle, pending_manifest, repair_cycle_commit,
                            verify_cycle_commit)
from innpred.config import load
from innpred.util import atomic_batch, read_json, recover_batch

from conftest import write_json as write_json_file
from conftest import write_profile


def _config(tmp_path: Path):
    profile = write_profile(
        tmp_path / "profile.toml",
        source={"provider": "file", "provider_file": "market.json", "currency": "USD"},
        paths={"output_file": "forecast.json", "model_file": "model.json",
               "audit_file": "audit.json", "blotter_dir": str(tmp_path / "blotter")},
    )
    (tmp_path / "market.json").write_text("{}", encoding="utf-8")
    write_json_file(tmp_path / "forecast.json", {"cycle_id": "c1", "status": "ok"})
    write_json_file(tmp_path / "model.json", {"cycle_id": "c1", "method": "ridge"})
    write_json_file(tmp_path / "audit.json", {"records": [{"cycle_id": "c1", "event": "cycle.done"}]})
    return load(profile)


def test_atomic_batch_commits_and_recovers_interrupted_transaction(tmp_path: Path):
    manifest = tmp_path / "commit.pending.json"
    forecast, model = tmp_path / "forecast.json", tmp_path / "model.json"
    updates = {forecast: {"cycle_id": "c1"}, model: {"cycle_id": "c1"}}
    report = atomic_batch(updates, manifest)
    assert report["status"] == "committed" and report["renamed"] == 2
    assert read_json(forecast) == {"cycle_id": "c1"} and not manifest.exists()

    # Simulate a crash after staging but before the renames.
    original = util.recover_batch
    util.recover_batch = lambda _path: {"status": "none"}
    try:
        atomic_batch({forecast: {"cycle_id": "c2"}, model: {"cycle_id": "c2"}}, manifest)
    finally:
        util.recover_batch = original
    assert manifest.exists() and read_json(forecast) == {"cycle_id": "c1"}
    recovered = recover_batch(manifest)
    assert recovered["status"] == "committed" and recovered["renamed"] == 2
    assert read_json(forecast) == {"cycle_id": "c2"} and read_json(model) == {"cycle_id": "c2"}
    assert not manifest.exists()
    with pytest.raises(ValueError):
        atomic_batch({}, manifest)


def test_cycle_commit_verify_and_repair(tmp_path: Path):
    config = _config(tmp_path)
    report = commit_cycle(config, "c1")
    assert report["commit"] == "committed" and report["market_archived"] is False
    record = read_json(config.cycle_commit_file)
    assert record["cycle_id"] == "c1" and record["documents"]["forecast"]["status"] == "ok"
    assert verify_cycle_commit(config)["status"] == "ok"

    write_json_file(tmp_path / "forecast.json", {"cycle_id": "c1", "status": "tampered"})
    drift = verify_cycle_commit(config)
    assert drift["status"] == "drift" and "forecast" in drift["mismatched"]
    repaired = repair_cycle_commit(config)
    assert repaired["status"] == "ok" and "forecast" in repaired["restored"]
    assert read_json(tmp_path / "forecast.json")["status"] == "ok"
    assert not pending_manifest(config).exists()


def test_cli_verify_and_repair_after_offline_cycle(tmp_path: Path, offline_examples: dict[str, Path],
                                                   cli_env: dict[str, str]):
    profile = write_profile(
        tmp_path / "profile.toml",
        source={"provider": "file", "provider_file": "market.json", "property_type": "Hotel",
                "latitude": 40.73, "longitude": -73.99, "radius_km": 5.0, "currency": "USD"},
        forecast={"guests": 2, "guest_counts": [1, 2, 3, 2], "nights": 4, "start_date": "2030-06-14"},
        paths={"occupancy_file": "occupancy.json", "output_file": "forecast.json",
               "audit_file": "audit.json", "model_file": "model.json",
               "blotter_dir": str(tmp_path / "blotter")},
        model={"history_file": "history.json", "min_training_rows": 8},
    )

    def run(*flags: str):
        return subprocess.run([sys.executable, "-m", "innpred", "--profile", str(profile), *flags],
                              cwd=tmp_path, env=cli_env, capture_output=True, text=True,
                              timeout=180, check=False)

    assert run("--once").returncode == 0
    verified = run("--verify")
    assert verified.returncode == 0, verified.stderr
    assert json.loads(verified.stdout)["status"] == "ok"
    model_path = tmp_path / "model.json"
    model_path.write_text(json.dumps({"method": "tampered"}), encoding="utf-8")
    drift = run("--verify")
    assert drift.returncode == 1
    assert "model" in json.loads(drift.stdout)["mismatched"]
    repaired = run("--repair")
    assert repaired.returncode == 0, repaired.stderr
    report = json.loads(repaired.stdout)
    assert report["status"] == "ok" and "model" in report["restored"]
    assert read_json(model_path)["method"] == "ridge"
