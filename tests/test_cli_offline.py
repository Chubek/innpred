"""Subprocess CLI end-to-end with authorized fixture data and no network."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from innpred.blotter import Blotter
from innpred.messaging import MessageJournal
from innpred.util import read_json
from innpred.workers import WORKERS

from conftest import write_profile


def _offline_profile(tmp_path: Path) -> Path:
    return write_profile(
        tmp_path / "profile.toml",
        source={"provider": "file", "provider_file": "market.json", "property_type": "Hotel",
                "latitude": 40.7300, "longitude": -73.9900, "radius_km": 5.0,
                "currency": "USD", "max_guests": 30},
        forecast={"guests": 2, "guest_counts": [1, 2, 3, 2], "nights": 4,
                  "start_date": "2030-06-14"},
        schedule={"interval_seconds": 3600, "poll_seconds": 5},
        paths={"occupancy_file": "occupancy.json", "output_file": "forecast.json",
               "audit_file": "audit.json", "model_file": "model.json",
               "blotter_dir": str(tmp_path / "blotter")},
        model={"history_file": "history.json", "l2": 1.0, "min_training_rows": 8},
        triggers={"reservations": 1, "occupied_rooms": 1, "empty_rooms": 1},
    )


def _run(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "innpred", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=180, check=False)


def test_offline_events_and_durable_messages_commit_after_cycle(
    tmp_path: Path, offline_examples: dict[str, Path], cli_env: dict[str, str],
):
    profile = _offline_profile(tmp_path)
    # Add keys to the existing paths section without changing the profile writer.
    text = profile.read_text(encoding="utf-8")
    text = text.replace("[paths]\n", '[paths]\noccupancy_events_file = "occupancy-events.jsonl"\n'
                        'occupancy_events_cursor_file = "occupancy-cursor.json"\n'
                        'message_journal_file = "messages.sqlite3"\n')
    profile.write_text(text, encoding="utf-8")
    baseline = read_json(tmp_path / "occupancy.json")
    changed = {**baseline, "occupied_rooms": baseline["occupied_rooms"] + 1}
    journal_file = tmp_path / "occupancy-events.jsonl"
    journal_file.write_text(json.dumps(changed) + "\n" + json.dumps(baseline) + "\n", encoding="utf-8")
    result = _run(["--profile", str(profile), "--once"], tmp_path, cli_env)
    assert result.returncode == 0, result.stderr
    assert read_json(tmp_path / "forecast.json")["occupancy"] == {**baseline, "guests": baseline.get("guests", 0)}
    assert read_json(tmp_path / "occupancy-cursor.json")["offset"] == journal_file.stat().st_size
    journal = MessageJournal(tmp_path / "messages.sqlite3")
    assert not journal.pending()
    assert journal.connection.execute("SELECT count(*) FROM messages WHERE acknowledged=1").fetchone()[0] > 0
    journal.close()


def test_cli_help_and_configuration_errors(tmp_path: Path, cli_env: dict[str, str]):
    help_result = _run(["--help"], tmp_path, cli_env)
    assert help_result.returncode == 0
    assert "--profile" in help_result.stdout and "--once" in help_result.stdout

    missing = _run(["--once"], tmp_path, cli_env)
    assert missing.returncode == 2
    assert "--profile" in missing.stderr

    nonexistent = _run(["--profile", str(tmp_path / "absent.toml"), "--once"], tmp_path, cli_env)
    assert nonexistent.returncode == 2


def test_offline_cli_once_writes_forecast_audit_model_and_worker_blotter(
    tmp_path: Path, offline_examples: dict[str, Path], cli_env: dict[str, str],
):
    profile = _offline_profile(tmp_path)
    completed = _run(["--profile", str(profile), "--once"], tmp_path, cli_env)
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""

    forecast = read_json(tmp_path / "forecast.json")
    audit = read_json(tmp_path / "audit.json")
    model = read_json(tmp_path / "model.json")
    assert forecast["status"] == "ok"
    assert forecast["currency"] == "USD"
    assert len(forecast["trace"]) == 4
    assert all(row["price"] and row["price"] > 0 for row in forecast["trace"])
    assert forecast["market"]["coverage"]["fetched_urls"] == []
    assert "booking.com" not in json.dumps(forecast)

    assert model["method"] == "ridge"
    assert model["training_rows"] == 12
    assert model["cycle_id"] == forecast["cycle_id"]
    assert len(model["weights"]) == 10

    records = audit["records"]
    completed_records = [row for row in records if row.get("event") == "cycle.done"]
    assert completed_records
    latest = completed_records[-1]
    assert latest["cycle_id"] == forecast["cycle_id"]
    assert latest["status"] == "ok"
    assert latest["forecast_nights"] == 4
    assert latest["model_file"] == str((tmp_path / "model.json").resolve())
    assert {row.get("sender") for row in records} >= {"publisher"}

    blotter = Blotter(tmp_path / "blotter")
    events = blotter.read(limit=2000)
    blotter.close()
    senders = {row.get("sender") for row in events}
    assert set(WORKERS) <= senders
    assert len(WORKERS) == 8
    assert "broker" in senders and "supervisor" in senders
    assert any(row.get("event") == "broker.routed" for row in events)
    assert any(row.get("event") == "worker.stopped" for row in events)
    assert not any("http" in json.dumps(row).lower() and "booking.com" in json.dumps(row).lower()
                   for row in events)
