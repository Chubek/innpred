"""Crash-recoverable multi-file commits for forecast, model, audit and cache."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
import subprocess
import sys
from pathlib import Path

import pytest

import innpred.util as util
from innpred.cache import MarketCache
from innpred.commit import (_retain, commit_cycle, pending_manifest, repair_cycle_commit,
                            verify_cycle_commit)
from innpred.journal import EventJournal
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


def test_canonical_commit_repairs_missing_and_corrupt_projections(tmp_path: Path):
    config = replace(_config(tmp_path), canonical_output_db=tmp_path / "canonical.sqlite")
    snapshot = {"quotes": [], "coverage": {"per_night": {}}}
    with MarketCache(config.market_cache_file) as cache:
        cache.write_cycle("c1", snapshot)
    commit_cycle(config, "c1")
    with MarketCache(config.canonical_output_db) as cache:
        record = cache.read_canonical("c1")
        assert record["market"] == cache.read_cycle("c1") == snapshot
        assert set(record["documents"]) == {"forecast", "model", "audit"}
    config.cycle_commit_file.unlink()
    config.output_file.unlink()
    config.model_file.write_text("{}", encoding="utf-8")
    drift = verify_cycle_commit(config)
    assert set(drift["mismatched"]) == {"commit", "forecast", "model"}
    assert repair_cycle_commit(config)["status"] == "ok"
    assert read_json(config.output_file)["status"] == "ok"
    with MarketCache(config.market_cache_file) as cache:
        cache.connection.execute("UPDATE cycles SET snapshot_json='{}' WHERE cycle_id='c1'")
        cache.connection.commit()
    assert "market" in verify_cycle_commit(config)["mismatched"]
    assert repair_cycle_commit(config)["status"] == "ok"
    assert commit_cycle(config, "c1")["commit"] == "committed"


def test_all_projection_and_canonical_row_drift_repaired_from_one_record(tmp_path: Path):
    config = replace(_config(tmp_path), canonical_output_db=tmp_path / "canonical.sqlite")
    snapshot = {"quotes": [], "coverage": {"per_night": {"2030-01-01": {"priced": 1}}}}
    with MarketCache(config.market_cache_file) as cache:
        cache.write_cycle("c1", snapshot)
    commit_cycle(config, "c1")
    for path in (config.output_file, config.model_file, config.audit_file):
        write_json_file(path, {"tampered": True})
    with MarketCache(config.market_cache_file) as cache:
        cache.connection.execute("UPDATE cycles SET snapshot_hash='bad' WHERE cycle_id='c1'")
        cache.connection.commit()
    with MarketCache(config.canonical_output_db) as cache:
        cache.connection.execute("UPDATE canonical_outputs SET record_json='{}' WHERE cycle_id='c1'")
        cache.connection.execute("UPDATE cycles SET snapshot_json='{}' WHERE cycle_id='c1'")
        cache.connection.commit()
    drift = verify_cycle_commit(config)
    assert set(drift["mismatched"]) == {"canonical", "canonical_market", "market", "forecast", "model", "audit"}
    repaired = repair_cycle_commit(config)
    assert repaired["status"] == "ok"
    assert set(repaired["restored"]) == set(drift["mismatched"])
    assert read_json(config.audit_file)["records"][0]["cycle_id"] == "c1"
    with MarketCache(config.canonical_output_db) as cache:
        assert cache.read_canonical("c1") == read_json(config.cycle_commit_file)
        assert cache.cycle_projection_matches("c1", snapshot)


def test_missing_canonical_row_and_database_recovered(tmp_path: Path):
    config = replace(_config(tmp_path), canonical_output_db=tmp_path / "canonical.sqlite")
    snapshot = {"quotes": [], "coverage": {"per_night": {}}}
    with MarketCache(config.market_cache_file) as cache:
        cache.write_cycle("c1", snapshot)
    commit_cycle(config, "c1")
    with MarketCache(config.canonical_output_db) as cache:
        cache.connection.execute("DELETE FROM canonical_outputs WHERE cycle_id='c1'")
        cache.connection.commit()
    assert "canonical" in verify_cycle_commit(config)["mismatched"]
    assert repair_cycle_commit(config)["status"] == "ok"
    config.canonical_output_db.unlink()
    assert set(verify_cycle_commit(config)["mismatched"]) == {"canonical", "canonical_market"}
    assert repair_cycle_commit(config)["status"] == "ok"


def test_divergent_valid_canonical_and_commit_fail_closed(tmp_path: Path):
    from innpred.util import signature
    config = replace(_config(tmp_path), canonical_output_db=tmp_path / "canonical.sqlite")
    with MarketCache(config.market_cache_file) as cache:
        cache.write_cycle("c1", {"quotes": []})
    commit_cycle(config, "c1")
    copy = read_json(config.cycle_commit_file)
    copy["documents"]["model"]["method"] = "different"
    copy["digests"]["model"] = signature(copy["documents"]["model"])
    write_json_file(config.cycle_commit_file, copy)
    assert verify_cycle_commit(config)["status"] == "conflict"
    assert repair_cycle_commit(config)["status"] == "conflict"
    assert read_json(config.cycle_commit_file) == copy


def test_interrupted_batch_preserves_staged_recovery_data(tmp_path: Path, monkeypatch):
    manifest = tmp_path / "pending.json"
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    original = util.os.replace
    def interrupt(source, target):
        if Path(target) == second:
            raise OSError("injected interruption")
        return original(source, target)
    monkeypatch.setattr(util.os, "replace", interrupt)
    with pytest.raises(OSError, match="injected"):
        atomic_batch({first: {"n": 1}, second: {"n": 2}}, manifest)
    monkeypatch.setattr(util.os, "replace", original)
    assert recover_batch(manifest)["status"] == "committed"
    assert read_json(first) == {"n": 1} and read_json(second) == {"n": 2}


def test_retention_conservative_dates_and_rotated_backups(tmp_path: Path):
    config = replace(_config(tmp_path), audit_retention_days=10,
                     event_journal_retention_days=10, audit_backup_dir=tmp_path / "backups",
                     event_journal_files=2)
    audit = {"records": [{"recorded_at": "2020-01-01T00:00:00Z"},
                         {"recorded_at": "not-a-date"}, {"recorded_at": "2030-01-01T00:00:00Z"}]}
    write_json_file(config.audit_file, audit)
    journal = EventJournal(config.event_journal_file, files=2)
    journal.append({"created_at": "2020-01-01T00:00:00Z", "event": "old"})
    journal.append({"created_at": "bad", "event": "unknown"})
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    _retain(replace(config, audit_retention_days=0, event_journal_retention_days=0), now=now)
    assert read_json(config.audit_file) == audit
    _retain(config, now=now)
    assert len(read_json(config.audit_file)["records"]) == 2
    assert [row["event"] for row in journal.read()] == ["unknown"]
    for _ in range(3):
        write_json_file(config.audit_file, audit)
        _retain(config, now=now)
    backups = list(config.audit_backup_dir.glob("audit.json-*"))
    assert len(backups) == 2
    assert read_json(next(path for path in backups if path.suffix == ".1")) == audit
    assert len(list(config.audit_backup_dir.glob("events.jsonl-*"))) == 1
    journal.append({"created_at": "2020-01-01T00:00:00Z", "event": "rotated"})
    with journal._locked():
        journal._rotate()
    _retain(config, now=now)
    assert [row["event"] for row in journal.read()] == ["unknown"]
    assert len(list(config.audit_backup_dir.glob("events.jsonl.1-*"))) == 1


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
