"""Persistent, process-safe minimum interval between live re-scrape cycles."""
from __future__ import annotations

import fcntl
import math
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .util import atomic_json, read_json


@dataclass(frozen=True)
class RefreshDecision:
    allowed: bool
    retry_after: float
    reason: str
    last_scrape_at: float | None


class RefreshGate:
    """Reserve scrapes on a wall-clock epoch timeline shared by daemon/cron runs."""

    def __init__(self, path: Path, minimum_seconds: int, *, clock: Callable[[], float] = time.time):
        if type(minimum_seconds) is not int or minimum_seconds < 1:
            raise ValueError("refresh minimum must be a positive integer")
        self.path = Path(path).expanduser().resolve()
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.minimum = float(minimum_seconds)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _locked(self):
        with self.lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _state(self) -> tuple[dict, float | None, str | None, str]:
        try:
            data = read_json(self.path)
        except (OSError, ValueError):
            return {}, None, None, "invalid_state"
        raw = data.get("last_scrape_at")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return data, None, None, "invalid_state"
        last = float(raw)
        if not math.isfinite(last) or last < 0:
            return data, None, None, "invalid_state"
        cycle = data.get("cycle_id")
        if not isinstance(cycle, str) or not cycle:
            cycle = None
        return data, last, cycle, "ok"

    def _eligible(self, now: float, last: float | None, cycle: str | None,
                  claim_id: str | None, state_reason: str) -> RefreshDecision:
        if state_reason == "invalid_state" or last is None:
            return RefreshDecision(True, 0.0, state_reason, last)
        if claim_id is not None and cycle == claim_id:
            return RefreshDecision(True, 0.0, "already_claimed", last)
        if last > now:
            # Clock moved backwards; allow one fresh reservation rather than locking forever.
            return RefreshDecision(True, 0.0, "clock_rollback", last)
        elapsed = now - last
        if elapsed >= self.minimum:
            return RefreshDecision(True, 0.0, "due", last)
        return RefreshDecision(False, self.minimum - elapsed, "cooldown", last)

    def due(self, now: float | None = None) -> RefreshDecision:
        """Check whether a new scrape is permitted without reserving it."""
        moment = self.clock() if now is None else now
        with self._locked():
            _, last, cycle, reason = self._state()
            return self._eligible(moment, last, cycle, None, reason)

    def claim(self, cycle_id: str, now: float | None = None) -> RefreshDecision:
        """Reserve one scrape, atomically recording its start time."""
        if not cycle_id:
            raise ValueError("cycle_id is required")
        moment = self.clock() if now is None else now
        with self._locked():
            _, last, cycle, reason = self._state()
            decision = self._eligible(moment, last, cycle, cycle_id, reason)
            if decision.allowed and decision.reason != "already_claimed":
                atomic_json(self.path, {
                    "last_scrape_at": moment,
                    "cycle_id": cycle_id,
                    "refresh_interval_seconds": int(self.minimum),
                    "updated_at": datetime.fromtimestamp(moment, timezone.utc).isoformat(),
                })
            return RefreshDecision(decision.allowed, decision.retry_after, decision.reason,
                                   moment if decision.allowed else last)
