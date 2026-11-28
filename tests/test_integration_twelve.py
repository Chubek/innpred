"""Offline cross-workstream regression using only fictional example inputs."""
import json
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import EXAMPLES
from addons.mcp.operations import Operations
from innpred.config import load
from innpred.hooks import HookError, run_hook
from innpred.http import AuthorizationError, PublicHTTP
from innpred.journal import EventJournal
from innpred.messaging import MessageJournal
from innpred.sources import discover, fetch_quotes
from innpred.market import normalize_market


def test_twelve_workstreams_offline(tmp_path, cli_env):
    examples = tmp_path / "examples"
    shutil.copytree(EXAMPLES, examples)
    profile = examples / "profile-offline.toml"
    text = profile.read_text().replace('blotter_dir = "/dev/shm/innpred-offline"',
                                       'blotter_dir = "blotter"')
    text = text.replace('[paths]\n', '[paths]\noccupancy_events_file = "occupancy-events.jsonl"\n'
                        'occupancy_events_cursor_file = "occupancy-events-cursor.json"\n'
                        'message_journal_file = "message-journal.sqlite3"\n'
                        'canonical_output_db = "canonical-output.sqlite3"\n')
    profile.write_text(text)
    baseline = json.loads((examples / "occupancy.json").read_text())
    events = examples / "occupancy-events.jsonl"
    events.write_text(json.dumps({**baseline, "occupied_rooms": baseline["occupied_rooms"] + 1}) + "\n"
                      + json.dumps(baseline) + "\n")

    # A network audit hook is installed at interpreter startup in every spawned
    # Python process. Unix-domain sockets, if used internally, remain allowed.
    guard = tmp_path / "guard"
    guard.mkdir()
    (guard / "sitecustomize.py").write_text(
        "import sys\n"
        "def audit(event, args):\n"
        "    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname', 'socket.sendto'):\n"
        "        raise RuntimeError('network forbidden by integration test')\n"
        "sys.addaudithook(audit)\n")
    env = dict(cli_env)
    env["PYTHONPATH"] = str(guard) + ":" + env["PYTHONPATH"]

    def cli(flag):
        result = subprocess.run([sys.executable, "-m", "innpred", "--profile", str(profile), flag],
                                cwd=tmp_path, env=env, text=True, capture_output=True, timeout=60)
        return result

    result = cli("--once")
    assert result.returncode == 0, result.stderr
    forecast = json.loads((examples / "forecast.json").read_text())
    assert forecast["market"]["coverage"]["fetched_urls"] == []
    assert json.loads((examples / "occupancy-events-cursor.json").read_text())["offset"] == events.stat().st_size
    journal = MessageJournal(examples / "message-journal.sqlite3")
    try:
        assert journal.connection.execute("SELECT count(*) FROM messages WHERE acknowledged=1").fetchone()[0] > 0
    finally:
        journal.close()
    assert EventJournal(examples / "events.jsonl").read(limit=100)
    assert (examples / "canonical-output.sqlite3").is_file()
    assert json.loads(cli("--verify").stdout)["status"] == "ok"
    (examples / "forecast.json").write_text('{}')
    assert cli("--verify").returncode == 1
    assert json.loads(cli("--repair").stdout)["status"] == "ok"
    assert json.loads((examples / "forecast.json").read_text())["cycle_id"] == forecast["cycle_id"]
    backtest = json.loads(cli("--backtest").stdout)
    assert backtest["status"] == "ok" and backtest["residual_band"]["calibrated"] is False
    # No authorized captures were collected or constructed for this test.
    captures = cli("--verify-captures")
    assert captures.returncode == 1
    assert json.loads(captures.stdout)["authorized_captures"]["accepted"] == 0
    capture_dir = examples / "captures"
    capture_dir.mkdir()
    (capture_dir / "invalid.json").write_text('{}')
    profile.write_text(profile.read_text().replace('[source]\n',
                       '[source]\ncompatibility_capture_dir = "captures"\n'))
    captures = cli("--verify-captures")
    assert captures.returncode == 1
    assert json.loads(captures.stdout)["authorized_captures"]["rejected"] == 1

    config = load(profile)
    calls = []
    transport = PublicHTTP(replace(config, authorization_confirmed=False), lambda url: calls.append(url))
    with pytest.raises(AuthorizationError):
        transport.get("https://www.booking.com/hotel/example.html")
    assert calls == []

    discovery = discover(config)
    days, guests = ["2030-06-14", "2030-06-15", "2030-06-16", "2030-06-17"], [1, 2, 3, 2]
    quotes = fetch_quotes(config, discovery, days, guests)
    for quote in quotes["quotes"]:
        quote["currency"] = "EUR"
    market = normalize_market(discovery, quotes, config, days, guests, baseline)
    assert market["status"] == "insufficient_data" and market["quotes"] == []
    assert market["coverage"]["rejected"]["wrong_currency"] > 0
    (examples / "market.json").write_text(json.dumps({"source": discovery["source"],
                                                       "properties": [], "quotes": []}))
    result = cli("--once")
    assert result.returncode == 0, result.stderr
    empty = json.loads((examples / "forecast.json").read_text())
    assert empty["status"] == "insufficient_data"
    assert all(row.get("price") is None for row in empty["trace"])

    # MCP updates round-trip validated inline conversion tables and new keys.
    ops = Operations(profile)
    ops.profile_update({"source": {"convert_currencies": True, "currency_conversions": [
        {"from": "EUR", "to": "USD", "rate": 1.1, "as_of": "2025-01-01T00:00:00Z", "source": "test"}],
        "hook_network": False}, "model": {"backtest_folds": 2}})
    updated = load(profile)
    assert updated.convert_currencies and updated.currency_conversions[0]["source"] == "test"
    assert updated.backtest_folds == 2

    hook = examples / "denied-hook.py"
    hook.write_text("import socket\nsocket.socket()\n")
    with pytest.raises(HookError, match="disabled"):
        run_hook(hook, cwd=examples, timeout=3)
