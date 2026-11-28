"""JSON-addressed envelopes and a plain multiprocessing router."""
from __future__ import annotations

import json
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


def broker_main(ingress: Queue, inboxes: dict[str, Queue], blotter_dir: Path, stop_event: Event) -> None:
    """Route solely by recipient and log routing outcomes; drain on stop."""
    blotter = Blotter(blotter_dir)
    seen: set[str] = set()
    recent: deque[str] = deque()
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
                if len(recent) == _DEDUP_LIMIT:
                    seen.remove(recent.popleft())
                recent.append(message.message_id)
                seen.add(message.message_id)
                _note(blotter, "broker", "broker.routed", message.cycle_id, detail=detail)
        _note(blotter, "broker", "broker.stopped")
    finally:
        blotter.close()
