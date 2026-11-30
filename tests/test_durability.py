"""Durable event history, broker duplicate state and supervisor recovery fixes."""
from __future__ import annotations

import json
import multiprocessing as mp
import time
from pathlib import Path

import pytest

from innpred.blotter import Blotter
from innpred.journal import EventJournal, redact
from innpred.messaging import DedupCache, Envelope, MessageJournal, broker_main
from innpred.runtime import _Cycle, _accept_cycle

from conftest import write_json, write_profile


def test_event_journal_rotation_keeps_bounded_history(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    journal = EventJournal(path, max_bytes=1024, files=2)
    for index in range(60):
        journal.append({"event": "tick", "index": index, "filler": "x" * 40})
    records = journal.read(limit=1000)
    assert [row["index"] for row in records] == list(range(max(0, 60 - len(records)), 60))
    assert len(records) < 60  # bounded rotation discards the oldest generation
    assert records[-1]["index"] == 59
    assert all(path.with_name(f"events.jsonl.{i}").is_file() for i in (1, 2))
    assert journal.read(limit=2) == records[-2:]
    assert journal.read(limit=0) == []


def test_journal_redacts_private_values(tmp_path: Path):
    assert redact({"guest_name": "A", "nested": [{"token": "x", "count": 2}]}) == {
        "guest_name": "[redacted]", "nested": [{"token": "[redacted]", "count": 2}]}
    journal = EventJournal(tmp_path / "events.jsonl", max_bytes=4096, files=1)
    journal.append({"event": "test", "detail": {"password": "hunter2", "cycle_id": "c1"}})
    row = journal.read(limit=1)[0]
    assert row["detail"]["password"] == "[redacted]"
    assert row["detail"]["cycle_id"] == "c1"


def test_blotter_journal_survives_ring_wraparound(tmp_path: Path):
    journal_path = tmp_path / "durable" / "events.jsonl"
    blotter = Blotter(tmp_path / "ring", slots=3, slot_size=256, journal_path=journal_path,
                      journal_max_bytes=4096, journal_files=1)
    for index in range(9):
        blotter.append({"event": "tick", "index": index, "created_at": "2026-01-01T00:00:00+00:00"})
    assert [row["index"] for row in blotter.read(limit=100)] == [6, 7, 8]
    history = blotter.journal.read(limit=100)
    assert [row["index"] for row in history] == list(range(9))
    assert [row["seq"] for row in history] == list(range(1, 10))
    blotter.close()

    # A reopened ring sees only its slots; the journal still has the full history.
    reopened = Blotter(tmp_path / "ring", slots=3, slot_size=256, journal_path=journal_path)
    assert len(reopened.read(limit=100)) == 3
    assert len(reopened.journal.read(limit=100)) >= 9
    reopened.close()


def test_journal_failure_is_visible_not_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    blotter = Blotter(tmp_path / "ring", slots=4, slot_size=256,
                      journal_path=tmp_path / "events.jsonl")
    def fail(record: dict) -> None:
        raise OSError("disk full")
    monkeypatch.setattr(blotter.journal, "append", fail)
    assert blotter.append({"event": "test"}) == 1
    assert blotter.journal_errors == 1
    assert any(row.get("event") == "journal.write_failed" for row in blotter.read(limit=10))
    blotter.close()


def test_restored_cycle_replays_from_durable_stage_checkpoint(tmp_path: Path):
    checkpoint = tmp_path / "cycle-state.json.stage.json"
    stage = {"cycle_id": "c1", "recipient": "scraper", "topic": "discovery.result",
             "payload": {"horizon": ["2030-06-14"], "occupancy": {}}}
    write_json(checkpoint, stage)

    class Bus:
        def __init__(self):
            self.sent = []

        def note(self, *args, **kwargs):
            pass

        def send(self, recipient, topic, payload, cycle_id):
            self.sent.append((recipient, topic, payload, cycle_id))
            return "stable-id"

    cycle = _Cycle("c1", {"occupancy": {}}, "signature")
    cycle.attempt = 1  # a restored cycle is not on its first attempt
    bus = Bus()
    cycle.start(bus, checkpoint)
    assert len(bus.sent) == 1
    recipient, topic, payload, cycle_id = bus.sent[0]
    assert (recipient, topic, cycle_id) == ("scraper", "discovery.result", "c1")
    assert payload["attempt"] == 2 and payload["_checkpoint"] == str(checkpoint)
    assert payload["horizon"] == ["2030-06-14"]


def test_occupancy_transient_reversal_triggers_with_latest_state(tmp_path: Path):
    from types import SimpleNamespace
    from innpred.workers import _occupancy_poll

    baseline = {"reservations": 2, "occupied_rooms": 2, "empty_rooms": 8, "guests": 0}
    changed = {**baseline, "occupied_rooms": 3}
    write_json(tmp_path / "occupancy.json", baseline)
    events = tmp_path / "occupancy.jsonl"
    events.write_text(json.dumps(changed) + "\n" + json.dumps(baseline) + "\n")
    config = SimpleNamespace(occupancy_file=tmp_path / "occupancy.json", logistics_script=None,
                             occupancy_events_file=events, occupancy_events_cursor_file=tmp_path / "cursor.json",
                             reservations_trigger=1, occupied_rooms_trigger=1, empty_rooms_trigger=1)
    latest, changed_event, cursor = _occupancy_poll(config, baseline)
    assert latest == baseline and changed_event and cursor["offset"] == events.stat().st_size
    assert not config.occupancy_events_cursor_file.exists()
    assert _occupancy_poll(config, baseline) == (latest, changed_event, cursor)


def test_event_cursor_advances_only_after_cycle_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace
    from innpred import commit, occupancy

    cursor_file = tmp_path / "cursor.json"
    cursor = {"version": 1, "device": 1, "inode": 2, "offset": 3, "anchor": "0" * 64}
    cycle = _Cycle("c1", {"occupancy_cursor": cursor}, "sig")
    config = SimpleNamespace(occupancy_events_cursor_file=cursor_file, cycle_state_file=tmp_path / "state.json")
    def fail(*args):
        raise OSError("commit failed")
    monkeypatch.setattr(commit, "commit_cycle", fail)
    with pytest.raises(OSError):
        _accept_cycle(config, cycle)
    assert not cursor_file.exists()
    calls = []
    monkeypatch.setattr(commit, "commit_cycle", lambda *_: calls.append("output"))
    actual = occupancy.commit_cursor
    def cursor_commit(path, value):
        assert calls == ["output"]
        calls.append("cursor")
        return actual(path, value)
    monkeypatch.setattr(occupancy, "commit_cursor", cursor_commit)
    _accept_cycle(config, cycle)
    assert calls == ["output", "cursor"]
    assert json.loads(cursor_file.read_text()) == cursor


def test_message_journal_enqueue_replay_and_recipient_ack(tmp_path: Path):
    path = tmp_path / "messages.sqlite3"
    first = Envelope("alpha", "beta", "work", {"value": 1}, "cycle", "mid", "now")
    journal = MessageJournal(path)
    assert journal.enqueue(first)
    assert not journal.enqueue(first)
    assert not journal.ack("mid", "gamma")
    journal.close()
    journal = MessageJournal(path)
    assert journal.pending() == [first]
    assert journal.ack("mid", "beta")
    assert not journal.ack("mid", "beta")
    journal.close()
    journal = MessageJournal(path)
    assert journal.pending() == []
    assert not journal.enqueue(first)  # acknowledged tombstone suppresses retries
    journal.close()


def test_journal_count_window_ack_order_and_conflicting_ids(tmp_path: Path):
    path = tmp_path / "journal.sqlite3"
    messages = [Envelope("a", "b", "work", {"n": n}, "cycle", str(n), "now") for n in range(4)]
    journal = MessageJournal(path, tombstone_limit=2)
    for message in messages:
        assert journal.enqueue(message)
    # Acknowledgement order differs from enqueue order; pending is never pruned.
    for index in (2, 0, 1):
        assert journal.ack(str(index), "b")
    assert [row.message_id for row in journal.pending()] == ["3"]
    assert not journal.enqueue(messages[0])
    assert journal.enqueue(messages[2])  # expired suppression window
    with pytest.raises(ValueError, match="conflicting envelope"):
        journal.enqueue(Envelope("a", "b", "work", {"n": 99}, "cycle", "0", "later"))
    journal.close()
    journal = MessageJournal(path, tombstone_limit=2)
    assert {row.message_id for row in journal.pending()} == {"2", "3"}
    assert journal.connection.execute("SELECT COUNT(*) FROM messages WHERE acknowledged=1").fetchone()[0] == 2
    journal.close()


def test_acceptance_recovers_cursor_without_recommitting_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace
    from innpred import commit, occupancy
    from innpred.runtime import _recover_acceptance

    state = tmp_path / "state.json"
    cursor_file = tmp_path / "cursor.json"
    cursor = {"version": 1, "device": 1, "inode": 2, "offset": 3, "anchor": "0" * 64}
    cycle = _Cycle("c1", {"occupancy_cursor": cursor, "occupancy": {}}, "sig")
    config = SimpleNamespace(cycle_state_file=state, occupancy_events_cursor_file=cursor_file,
                             cycle_commit_file=tmp_path / "commit.json", audit_file=tmp_path / "audit.json")
    monkeypatch.setattr(commit, "commit_cycle", lambda *_: write_json(config.cycle_commit_file, {"cycle_id": "c1"}))
    actual = occupancy.commit_cursor
    monkeypatch.setattr(occupancy, "commit_cursor", lambda *_: False)
    with pytest.raises(OSError, match="cursor commit"):
        _accept_cycle(config, cycle)
    assert not cursor_file.exists()
    assert state.with_name(state.name + ".accept.json").exists()
    monkeypatch.setattr(occupancy, "commit_cursor", actual)
    monkeypatch.setattr(commit, "verify_cycle_commit", lambda *_: {"status": "ok"})
    assert _recover_acceptance(config, cycle)
    assert json.loads(cursor_file.read_text()) == cursor
    assert _recover_acceptance(config, cycle)  # recovery is idempotent


def test_message_journal_replays_even_if_dedup_already_recorded(tmp_path: Path):
    ctx = mp.get_context("spawn")
    path, dedup = tmp_path / "inbox.sqlite3", tmp_path / "dedup.sqlite3"
    message = Envelope("alpha", "beta", "work", {}, "cycle", "id", "now")
    journal = MessageJournal(path)
    journal.enqueue(message)
    journal.close()
    cache = DedupCache(dedup)
    cache.add(message.message_id, 1.0)
    cache.close()
    ingress, inbox, stop = ctx.Queue(), ctx.Queue(), ctx.Event()
    broker = ctx.Process(target=broker_main, args=(ingress, {"beta": inbox}, tmp_path / "bus", stop),
                         kwargs={"dedup_path": dedup, "message_journal_file": path})
    broker.start()
    try:
        assert Envelope.from_dict(inbox.get(timeout=10)) == message
        # Duplicate ingress in this generation must not produce another delivery.
        ingress.put(message.to_dict())
        from queue import Empty
        with pytest.raises(Empty):
            inbox.get(timeout=0.5)
    finally:
        stop.set()
        broker.join(10)
        if broker.is_alive():
            broker.terminate()
            broker.join()
        for queue in (ingress, inbox):
            queue.cancel_join_thread()
            queue.close()
    assert broker.exitcode == 0
    journal = MessageJournal(path)
    assert journal.pending() == [message]  # routing alone is not acknowledgement
    journal.close()


def test_dedup_cache_persists_across_restarts(tmp_path: Path):
    path = tmp_path / "dedup.sqlite3"
    first = DedupCache(path, limit=3)
    for name in ("a", "b", "c", "d"):
        first.add(name, float(len(name)))
    assert "a" not in first and "d" in first  # bounded to the newest three
    first.close()
    restored = DedupCache(path, limit=100)
    assert all(name in restored for name in ("b", "c", "d"))
    assert "a" not in restored
    restored.close()
    memory = DedupCache()
    memory.add("x", 1.0)
    assert "x" in memory
    memory.close()


def _broker_round(directory: Path, dedup_path: Path, message_id: str, received: mp.Queue) -> None:
    ctx = mp.get_context("fork")
    ingress = ctx.Queue()
    inbox = ctx.Queue()
    stop = ctx.Event()
    broker = ctx.Process(target=broker_main,
                         args=(ingress, {"worker": inbox}, directory, stop),
                         kwargs={"dedup_path": dedup_path})
    broker.start()
    try:
        ingress.put({"sender": "supervisor", "recipient": "worker", "topic": "work",
                     "payload": {}, "cycle_id": "cycle", "message_id": message_id,
                     "created_at": "2026-01-01T00:00:00+00:00", "attempt": 1})
        try:
            received.put_nowait(inbox.get(timeout=5)["message_id"])
        except Exception:
            received.put_nowait(None)
    finally:
        stop.set()
        broker.join(8)
        if broker.is_alive():
            broker.terminate()
            broker.join(2)


def test_broker_dedup_survives_restart(tmp_path: Path):
    if "fork" not in mp.get_all_start_methods():
        pytest.skip("fork start method unavailable")
    directory = tmp_path / "bus"
    dedup = tmp_path / "dedup.sqlite3"
    ctx = mp.get_context("fork")
    received = ctx.Queue()
    for _ in range(2):
        worker = ctx.Process(target=_broker_round, args=(directory, dedup, "same-id", received))
        worker.start()
        worker.join(15)
        assert worker.exitcode == 0
    assert received.get(timeout=2) == "same-id"
    assert received.get(timeout=2) is None  # second broker suppresses the replay


def test_offline_run_writes_durable_history(tmp_path: Path, offline_examples: dict[str, Path],
                                            cli_env: dict[str, str]):
    import subprocess
    import sys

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
    completed = subprocess.run([sys.executable, "-m", "innpred", "--profile", str(profile), "--once"],
                               cwd=tmp_path, env=cli_env, capture_output=True, text=True,
                               timeout=180, check=False)
    assert completed.returncode == 0, completed.stderr
    journal = EventJournal(tmp_path / "events.jsonl")
    records = journal.read(limit=1000)
    assert any(row.get("event") == "broker.routed" for row in records)
    assert any(row.get("event") == "worker.stopped" for row in records)
    assert (tmp_path / "message-dedup.sqlite3").is_file()
    assert not (tmp_path / "cycle-state.json").exists()  # cleared after a clean cycle