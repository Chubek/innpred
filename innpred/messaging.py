"""JSON-addressed envelopes and a plain multiprocessing router."""
from __future__ import annotations

import json
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Event
from pathlib import Path
from queue import Empty
from uuid import uuid4

from .blotter import Blotter
from .util import signature

_DEDUP_LIMIT = 8192


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Envelope:
    sender: str
    recipient: str
    topic: str
    payload: dict
    cycle_id: str
    message_id: str
    created_at: str
    attempt: int = 1

    def __post_init__(self) -> None:
        for name in ("sender", "recipient", "topic", "cycle_id", "message_id", "created_at"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a nonempty string")
        if not isinstance(self.payload, dict):
            raise ValueError("payload must be an object")
        if type(self.attempt) is not int or self.attempt < 1:
            raise ValueError("attempt must be a positive integer")

    def to_dict(self) -> dict:
        """Return the fields carried across the queue."""
        return {
            "sender": self.sender, "recipient": self.recipient, "topic": self.topic,
            "payload": self.payload, "cycle_id": self.cycle_id, "message_id": self.message_id,
            "created_at": self.created_at, "attempt": self.attempt,
        }

    @classmethod
    def from_dict(cls, value: dict) -> Envelope:
        """Validate and decode an addressed message."""
        if not isinstance(value, dict):
            raise ValueError("envelope must be an object")
        try:
            return cls(**value)
        except TypeError as exc:
            raise ValueError("invalid envelope fields") from exc


class BusClient:
    """Use only the shared ingress and this sender's addressed inbox."""

    def __init__(self, sender: str, ingress: Queue, inbox: Queue, blotter: Blotter) -> None:
        self.sender = sender
        self._ingress = ingress
        self._inbox = inbox
        self._blotter = blotter

    def send(
        self, recipient: str, topic: str, payload: dict, cycle_id: str = "-", correlation_id: str | None = None,
    ) -> str:
        """Queue an addressed message and return its stable ID for a cycle.

        Independent control messages without a cycle or correlation get unique
        IDs. Retries can carry a new positive `payload['attempt']` or correlation.
        """
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        if correlation_id is not None and (not isinstance(correlation_id, str) or not correlation_id.strip()):
            raise ValueError("correlation_id must be a nonempty string")
        # Copy before Queue's feeder thread serializes, and require finite JSON.
        body = json.loads(json.dumps(payload, allow_nan=False))
        attempt = body.get("attempt", 1)
        if cycle_id == "-" and correlation_id is None:
            message_id = uuid4().hex
        else:
            message_id = signature({"sender": self.sender, "recipient": recipient, "topic": topic,
                                    "cycle_id": cycle_id, "correlation_id": correlation_id, "payload": body})
        envelope = Envelope(self.sender, recipient, topic, body, cycle_id, message_id, _now(), attempt)
        self._ingress.put(envelope.to_dict())
        self.note("message.sent", cycle_id, detail=_message_detail(envelope))
        return message_id

    def receive(self, timeout: float = 0.25) -> Envelope | None:
        """Wait for an addressed message; return None on timeout or invalid input."""
        try:
            raw = self._inbox.get(timeout=timeout)
        except Empty:
            return None
        try:
            envelope = Envelope.from_dict(raw)
        except ValueError:
            self.note("message.invalid", status="error")
            return None
        if envelope.recipient != self.sender:
            self.note("message.wrong_recipient", envelope.cycle_id, status="error", detail=_message_detail(envelope))
            return None
        self.note("message.received", envelope.cycle_id, detail=_message_detail(envelope))
        return envelope

    def note(self, event: str, cycle_id: str = "-", status: str = "ok", detail: dict | None = None) -> None:
        """Append one local diagnostic event to the shared ring."""
        _note(self._blotter, self.sender, event, cycle_id, status, detail)

    def close(self) -> None:
        """Close this client's blotter; leave queue lifetimes to the supervisor."""
        self._blotter.close()


def _note(blotter: Blotter, sender: str, event: str, cycle_id: str = "-", status: str = "ok", detail: dict | None = None) -> None:
    blotter.append({"sender": sender, "event": event, "cycle_id": cycle_id,
                    "status": status, "created_at": _now(), "detail": detail or {}})


def _message_detail(envelope: Envelope) -> dict:
    return {"sender": envelope.sender, "recipient": envelope.recipient, "topic": envelope.topic,
            "message_id": envelope.message_id, "attempt": envelope.attempt}


class DedupCache:
    """Bounded duplicate filter, optionally persisted across broker restarts.

    The in-memory form preserves the original behaviour for callers that do not
    supply a path.  With a path, routed message IDs live in SQLite so that a
    restarted broker does not forward a replayed message a second time.  This
    suppresses duplicates; it does not turn multiprocessing queues into a
    durable, exactly-once transport.
    """

    def __init__(self, path: Path | None = None, limit: int = _DEDUP_LIMIT):
        if type(limit) is not int or limit < 1:
            raise ValueError("dedup limit must be a positive integer")
        self.limit = limit
        self.connection: sqlite3.Connection | None = None
        self.seen: set[str] = set()
        self.recent: deque[str] = deque()
        if path is not None:
            try:
                path = Path(path).expanduser().resolve()
                path.parent.mkdir(parents=True, exist_ok=True)
                connection = sqlite3.connect(str(path), timeout=30)
                connection.execute("PRAGMA busy_timeout=30000")
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS routed (message_id TEXT PRIMARY KEY, routed_at REAL NOT NULL)")
                connection.commit()
                self.connection = connection
                self.prune()
            except (sqlite3.DatabaseError, OSError):
                # An unreadable dedup file must not kill the broker; duplicate
                # suppression degrades to the in-memory window for this run.
                if self.connection is not None:
                    self.connection.close()
                self.connection = None

    def __contains__(self, message_id: str) -> bool:
        if self.connection is None:
            return message_id in self.seen
        row = self.connection.execute("SELECT 1 FROM routed WHERE message_id=?", (message_id,)).fetchone()
        return row is not None

    def add(self, message_id: str, moment: float) -> None:
        if self.connection is None:
            if len(self.recent) == self.limit:
                self.seen.remove(self.recent.popleft())
            self.recent.append(message_id)
            self.seen.add(message_id)
            return
        with self.connection:
            self.connection.execute("INSERT OR REPLACE INTO routed VALUES (?,?)", (message_id, moment))
        self.prune()

    def prune(self) -> None:
        """Keep the newest ``limit`` IDs; the bound is on stored history, not time."""
        if self.connection is None:
            return
        with self.connection:
            self.connection.execute(
                "DELETE FROM routed WHERE message_id IN ("
                "SELECT message_id FROM routed ORDER BY routed_at DESC, message_id DESC LIMIT -1 OFFSET ?)",
                (self.limit,))

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None


def broker_main(ingress: Queue, inboxes: dict[str, Queue], blotter_dir: Path, stop_event: Event,
                *, journal_path: Path | None = None, journal_max_bytes: int = 0,
                journal_files: int = 0, dedup_path: Path | None = None) -> None:
    """Route solely by recipient and log routing outcomes; drain on stop."""
    blotter = Blotter(blotter_dir, journal_path=journal_path, journal_max_bytes=journal_max_bytes,
                      journal_files=journal_files)
    seen = DedupCache(dedup_path)
    try:
        _note(blotter, "broker", "broker.started")
        while True:
            try:
                raw = ingress.get(timeout=0.25)
            except Empty:
                if stop_event.is_set():
                    break
                continue
            try:
                message = Envelope.from_dict(raw)
            except ValueError:
                _note(blotter, "broker", "broker.invalid", status="error")
                continue
            detail = _message_detail(message)
            target = inboxes.get(message.recipient)
            if target is None:
                _note(blotter, "broker", "broker.unknown_recipient", message.cycle_id, "error", detail)
            elif message.message_id in seen:
                _note(blotter, "broker", "broker.duplicate", message.cycle_id, "skipped", detail)
            else:
                target.put(message.to_dict())
                seen.add(message.message_id, time.time())
                _note(blotter, "broker", "broker.routed", message.cycle_id, detail=detail)
        _note(blotter, "broker", "broker.stopped")
    finally:
        seen.close()
        blotter.close()
