"""Offline cross-workstream regression using only fictional example inputs."""
import json
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import EXAMPLES, write_profile
from addons.mcp.operations import Operations
from innpred.config import load
from innpred.hooks import HookError, run_hook
from innpred.http import AuthorizationError, FetchResult, PublicHTTP
from innpred.journal import EventJournal
from innpred.messaging import Envelope, MessageJournal
from innpred.occupancy import commit_cursor, read_events
from innpred.sources import discover, fetch_quotes
from innpred.market import normalize_market
from innpred.workers import _audit, _policy_from_market, _scraping_metrics, _stage


def test_twelve_workstreams_offline(tmp_path, cli_env):
    examples = tmp_path / "examples"
    examples.mkdir()
    # Copy only the tracked fictional inputs. Ignored generated outputs from
    # another run must not seed a stale cache or audit into this offline cycle.
    for name in ("occupancy.json", "market.json", "history.json",
                 "profile-offline.toml", "profile.toml"):
        shutil.copyfile(EXAMPLES / name, examples / name)
    profile = examples / "profile-offline.toml"
    text = profile.read_text().replace('blotter_dir = "/dev/shm/innpred-offline"',
                                       'blotter_dir = "blotter"')
    text = text.replace('[paths]\n', '[paths]\noccupancy_events_file = "occupancy-events.jsonl"\n'
                        'occupancy_events_cursor_file = "occupancy-events-cursor.json"\n'
                        'message_journal_file = "message-journal.sqlite3"\n'
                        'canonical_output_db = "canonical-output.sqlite3"\n')
    profile.write_text(text)
    baseline = json.loads((examples / "occupancy.json").read_text())
    baseline.setdefault("guests", 0)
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
    metrics = forecast["market"]["scraping_metrics"]
    assert metrics["live_evidence_level"] == "synthetic_only"
    assert metrics["authorization_confirmed"] is False
    assert metrics["status"] == "permitted" and metrics["reason"] == "offline_provider"
    assert all(night["live_evidence_level"] == "synthetic_only"
               and night["authorization_confirmed"] is False
               for night in metrics["per_night"].values())
    audit = json.loads((examples / "audit.json").read_text())
    # The occupancy event journal can trigger more than one accepted cycle.
    # Compare the audit record for the published forecast, not an earlier one.
    completed = next(row for row in audit["records"]
                     if row.get("event") == "cycle.done"
                     and row.get("cycle_id") == forecast["cycle_id"])
    assert completed["scraping_metrics"] == metrics
    assert completed["acquisition_policy"] == forecast["market"]["acquisition_policy"]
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
    assert backtest["feature_provenance"]["eligible_rows"] == 12
    assert backtest["feature_provenance"]["excluded_rows"] == 0
    history = json.loads((examples / "history.json").read_text())
    history["rows"][0]["occupancy_as_of"] = history["rows"][0]["decision_date"]
    (examples / "history.json").write_text(json.dumps(history))
    provenance = json.loads(cli("--backtest").stdout)
    assert provenance["feature_provenance"]["excluded_rows"] == 1
    assert provenance["feature_provenance_exclusions"]["occupancy_as_of_not_before_decision"] == 1
    # No authorized captures were collected or constructed for this test.
    captures = cli("--verify-captures")
    assert captures.returncode == 1
    assert json.loads(captures.stdout)["authorized_captures"]["accepted"] == 0
    capture_dir = examples / "captures"
    capture_dir.mkdir()
    # Constructed envelope tests validation only; it is not an actual capture.
    envelope = {"origin": "https://example.test", "authorization_tag": "operator-reference",
                "capture_time": "2025-01-01T12:00:00Z", "page_kind": "property",
                "body": '<div data-testid="property-card"><a href="/hotel/a">A</a></div>'}
    (capture_dir / "invalid.json").write_text(json.dumps(envelope))
    profile.write_text(profile.read_text().replace('[source]\n',
                       '[source]\ncompatibility_capture_dir = "captures"\n'))
    captures = cli("--verify-captures")
    assert captures.returncode == 1
    assert json.loads(captures.stdout)["authorized_captures"]["rejected"] == 1
    envelope["sanitized"] = True
    (capture_dir / "invalid.json").write_text(json.dumps(envelope))
    captures = cli("--verify-captures")
    assert captures.returncode == 0, captures.stderr
    capture_report = json.loads(captures.stdout)
    assert capture_report["authorized_captures"]["accepted"] == 1
    assert capture_report["synthetic_fixtures"]["inspected"] is False
    assert "cannot prove complete sanitization" in capture_report["evidence_note"]

    config = load(profile)
    calls = []
    transport = PublicHTTP(replace(config, authorization_confirmed=False), lambda url: calls.append(url))
    with pytest.raises(AuthorizationError):
        transport.get("https://www.booking.com/hotel/example.html")
    assert calls == []
    assert transport.policy_state()["reason"] == "authorization_required"
    assert transport.policy_state()["authorization_confirmed"] is False

    # Injected transport supplies fictional responses, never network access.
    page_profile = write_profile(examples / "page-test.toml", source={
        "provider": "booking_page", "url": "https://www.booking.com/hotel/us/own.html",
        "search_url_template": "https://www.booking.com/searchresults.html?checkin={checkin}&checkout={checkout}&group_adults={guests}",
        "property_type": "Hotel", "latitude": 40.73, "longitude": -73.99,
        "currency": "USD", "authorization_confirmed": True, "live_evidence_level": "authorized_capture",
        "max_requests": 8, "max_pages": 3, "request_delay_seconds": 0, "retry_attempts": 0},
        forecast={"guests": 2, "guest_counts": [2], "nights": 1, "start_date": "2030-06-14"})
    page_config = load(page_profile)
    def limited_fetch(url):
        if url.endswith("/robots.txt"):
            return FetchResult("User-agent: *\nAllow: /\nCrawl-delay: 0\n", url)
        return FetchResult("", url, status=429, headers={"Retry-After": "120"})
    day = "2030-06-14"
    page_discovery = discover(page_config, limited_fetch)
    page_quotes = fetch_quotes(page_config, page_discovery, [day], [2], limited_fetch)
    page_market = normalize_market(page_discovery, page_quotes, page_config, [day], [2], baseline)
    page_market["acquisition_policy"] = _policy_from_market(page_market, {})
    page_market["scraping_metrics"] = _scraping_metrics(page_market, cache_hit=False, elapsed_ms=0)
    evidence = page_market["coverage"]["per_night"][day]
    assert evidence["status"] == "rate_limited" and evidence["reason"] == "rate_limited"
    assert evidence["authorization_confirmed"] is True and evidence["robots_verified"] is True
    assert evidence["live_evidence_level"] == "authorized_capture"
    assert evidence["robots_rule"] and evidence["crawl_delay"] == 0
    assert evidence["retry_after_header"] == "120" and evidence["retry_after_seconds"] == 120
    assert page_market["scraping_metrics"]["per_night"][day]["retry_after_seconds"] == 120
    assert page_market["acquisition_policy"]["reason"] == "rate_limited"
    message = Envelope("predictor", "publisher", "forecast.ready", {
        "forecast": {"status": "partial", "trace": []}, "market": page_market,
        "occupancy": baseline, "horizon": [day], "guest_counts": [2]}, "evidence-cycle", "pub", "now")
    audit_payload = _stage("publisher", page_config, message)[0][2]
    _audit(page_config, Envelope("publisher", "auditor", "audit.record", audit_payload,
                                 "evidence-cycle", "audit", "now"))
    page_audit = json.loads(page_config.audit_file.read_text())["records"][-1]
    assert page_audit["scraping_metrics"]["per_night"][day]["retry_after_seconds"] == 120
    assert page_audit["acquisition_policy"]["robots_rule"] == evidence["robots_rule"]

    # Unread changes in a retained rotation survive a reversal in the active file.
    rotated, cursor = examples / "rotating.jsonl", examples / "rotating-cursor.json"
    line = lambda value: (json.dumps(value) + "\n").encode()
    rotated.write_bytes(line(baseline))
    assert commit_cursor(cursor, read_events(rotated, cursor, baseline)[2])
    with rotated.open("ab") as stream:
        stream.write(line({**baseline, "occupied_rooms": baseline["occupied_rooms"] + 1}))
    rotated.rename(examples / "rotating.jsonl.1")
    rotated.write_bytes(line(baseline))
    latest, changed, proposal = read_events(rotated, cursor, baseline)
    assert latest == baseline and changed
    assert proposal["inode"] == rotated.stat().st_ino
    assert read_events(rotated, cursor, baseline) == (latest, changed, proposal)
    assert commit_cursor(cursor, proposal)
    assert read_events(rotated, cursor, baseline)[1] is False

    # Count-bounded tombstones suppress recent IDs but not evicted ones.
    bounded = MessageJournal(examples / "bounded.sqlite3", tombstone_limit=1)
    try:
        one = Envelope("a", "b", "work", {}, "cycle", "one", "2025-01-01T00:00:00Z")
        two = replace(one, message_id="two")
        assert bounded.enqueue(one) and bounded.ack("one", "b")
        assert bounded.enqueue(one) is False
        assert bounded.enqueue(two) and bounded.ack("two", "b")
        assert bounded.enqueue(one) is True
        assert [message.message_id for message in bounded.pending()] == ["one"]
    finally:
        bounded.close()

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
        "hook_network": False}, "model": {"backtest_folds": 2},
        "paths": {"message_journal_tombstone_limit": 3, "occupancy_events_rotation_files": 2,
                  "occupancy_events_max_line_bytes": 2048}})
    updated = load(profile)
    assert updated.convert_currencies and updated.currency_conversions[0]["source"] == "test"
    assert updated.backtest_folds == 2
    assert (updated.message_journal_tombstone_limit, updated.occupancy_events_rotation_files,
            updated.occupancy_events_max_line_bytes) == (3, 2, 2048)
    with pytest.raises(ValueError):
        ops.profile_update({"paths": {"occupancy_events_rotation_files": 65}})
    with pytest.raises(ValueError, match="unsupported setting"):
        ops.profile_update({"paths": {"canonical_output_db": "other.sqlite3"}})

    hook = examples / "denied-hook.py"
    hook.write_text("import socket\nsocket.socket()\n")
    with pytest.raises(HookError, match="disabled"):
        run_hook(hook, cwd=examples, timeout=3)
