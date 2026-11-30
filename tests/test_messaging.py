"""Envelope validation, point-to-point routing and broker duplicate suppression."""
from __future__ import annotations

import multiprocessing as mp
import time
from pathlib import Path

import pytest

from innpred.blotter import Blotter
from innpred.messaging import BusClient, Envelope, broker_main


def _wait_until(predicate, timeout: float = 8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("condition was not met before timeout")


def _events(blotter: Blotter) -> list[dict]:
    return blotter.read(limit=1000)


def test_envelope_round_trip_and_validation():
    envelope = Envelope("a", "b", "topic", {"value": 1}, "cycle", "mid", "2026-01-01T00:00:00+00:00")
    assert Envelope.from_dict(envelope.to_dict()) == envelope
    with pytest.raises(ValueError):
        Envelope("", "b", "topic", {}, "cycle", "mid", "now")
    with pytest.raises(ValueError):
        Envelope("a", "b", "topic", [], "cycle", "mid", "now")
    with pytest.raises(ValueError):
        Envelope("a", "b", "topic", {}, "cycle", "mid", "now", attempt=0)
    with pytest.raises(ValueError):
        Envelope.from_dict({"sender": "a"})
    with pytest.raises(ValueError):
        Envelope.from_dict("not-an-envelope")


def test_stable_send_retry_reports_repeated_work(tmp_path: Path):
    from queue import Queue

    blotter = Blotter(tmp_path / "ring")
    ingress, inbox = Queue(), Queue()
    client = BusClient("a", ingress, inbox, blotter, tmp_path / "messages.sqlite3", tombstone_limit=2)
    first = client.send("b", "work", {"value": 1}, "cycle")
    assert client.send("b", "work", {"value": 1}, "cycle") == first
    assert any(row.get("event") == "message.repeated" and row.get("status") == "retry"
               for row in blotter.read(limit=100))
    assert client._journal.connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    client.close()


def test_broker_routes_one_to_one_and_suppresses_duplicates(tmp_path: Path):
    if "fork" not in mp.get_all_start_methods():
        pytest.skip("fork start method unavailable")
    directory = tmp_path / "bus"
    context = mp.get_context("fork")
    ingress = context.Queue()
    inboxes = {name: context.Queue() for name in ("alpha", "beta", "gamma")}
    stop = context.Event()
    broker = context.Process(target=broker_main, args=(ingress, inboxes, directory, stop))
    broker.start()
    blotters: list[Blotter] = []
    try:
        reader = Blotter(directory)
        blotters.append(reader)
        _wait_until(lambda: any(row.get("event") == "broker.started" for row in _events(reader)))

        alpha_blotter, beta_blotter, gamma_blotter = (Blotter(directory) for _ in range(3))
        blotters.extend([alpha_blotter, beta_blotter, gamma_blotter])
        alpha = BusClient("alpha", ingress, inboxes["alpha"], alpha_blotter)
        beta = BusClient("beta", ingress, inboxes["beta"], beta_blotter)
        gamma = BusClient("gamma", ingress, inboxes["gamma"], gamma_blotter)

        message_id = alpha.send("beta", "work", {"value": 7}, cycle_id="cycle-1")
        received = beta.receive(timeout=8)
        assert received is not None
        assert received.sender == "alpha" and received.recipient == "beta"
        assert received.topic == "work" and received.payload == {"value": 7}
        assert received.message_id == message_id and received.cycle_id == "cycle-1"
        assert gamma.receive(timeout=0.2) is None
        assert alpha.receive(timeout=0.1) is None

        alpha.send("missing", "work", {"value": 8}, cycle_id="cycle-2")
        _wait_until(lambda: any(row.get("event") == "broker.unknown_recipient" for row in _events(reader)))

        first = alpha.send("beta", "dup", {"value": 9}, cycle_id="cycle-3", correlation_id="same")
        second = alpha.send("beta", "dup", {"value": 9}, cycle_id="cycle-3", correlation_id="same")
        assert first == second
        assert beta.receive(timeout=8) is not None
        assert beta.receive(timeout=0.3) is None
        _wait_until(lambda: any(row.get("event") == "broker.duplicate" for row in _events(reader)))

        topics = [(row.get("event"), row.get("detail", {}).get("recipient")) for row in _events(reader)]
        assert ("broker.routed", "beta") in topics
        assert ("broker.unknown_recipient", "missing") in topics
        assert all(recipient != "gamma" for event, recipient in topics if event == "broker.routed")
    finally:
        stop.set()
        broker.join(8)
        if broker.is_alive():
            broker.terminate()
            broker.join(2)
        for blotter in blotters:
            try:
                blotter.close()
            except Exception:
                pass
        for queue in (ingress, *inboxes.values()):
            queue.cancel_join_thread()
            queue.close()
    assert broker.exitcode == 0
