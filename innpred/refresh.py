"""Persistent, process-safe minimum interval between live re-scrape cycles."""
from __future__ import annotations

import fcntl
import math
import os
import re
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from .util import atomic_json, read_json


class RobotsPolicyError(ValueError):
    """A robots policy could not be verified; callers must fail closed."""


def _robots_text(value: str) -> str:
    """Normalize unreserved octets, keeping reserved octets percent-encoded."""
    def normalize(match: re.Match[str]) -> str:
        character = chr(int(match[0][1:], 16))
        if character.isascii() and (character.isalnum() or character in "-._~"):
            return character
        return match[0].upper()
    return re.sub(r"%[a-fA-F0-9]{2}", normalize,
                  quote(value, safe="!$&'()*+,;=:/?@[]%"))


class RobotsPolicy:
    """Parsed REP groups for a product token; permission is not authorization.

    Empty documents and documents containing only unknown directives are valid.
    A document with non-blank content but no `name: value` directive at all (for
    example an HTML error page served in place of robots.txt) is not a robots
    document: it is unverifiable and raises RobotsPolicyError so callers fail
    closed. Invalid UTF-8 (as signaled by a replacement character) is likewise
    unverifiable rather than silently permissive. A caller is responsible for
    bounded, host-restricted retrieval and expiration.
    """

    def __init__(self, text: str, user_agent: str):
        if not isinstance(text, str) or "\ufffd" in text:
            raise RobotsPolicyError("invalid robots.txt encoding")
        if not isinstance(user_agent, str) or not user_agent.strip():
            raise RobotsPolicyError("invalid robots user agent")
        token = user_agent.split()[0].split("/", 1)[0].lower()
        groups: list[tuple[list[str], list[tuple[str, str]]]] = []
        agents: list[str] = []
        entries: list[tuple[str, str]] = []
        seen_rules = False
        directive_seen = False
        for line in text.removeprefix("\ufeff").splitlines():
            body = line.split("#", 1)[0]
            if not body.strip():
                continue
            name, sep, value = body.partition(":")
            if not sep:
                continue
            directive_seen = True
            name, value = name.strip().lower(), value.strip()
            if name == "user-agent" and value:
                if seen_rules:
                    groups.append((agents, entries))
                    agents, entries, seen_rules = [], [], False
                agents.append(value.lower())
            elif name in {"allow", "disallow", "crawl-delay"} and agents:
                entries.append((name, value))
                seen_rules = True
        if not directive_seen:
            # Unknown directives are ignored (RFC 9309 leniency); a payload that
            # contains no directive syntax at all cannot verify any policy.
            raise RobotsPolicyError("robots.txt contains no recognizable directive")
        if agents:
            groups.append((agents, entries))
        best = -1
        self.delay = 0.0
        self.rules: list[tuple[int, bool, tuple[list[str], bool]]] = []
        self._provenance: dict[tuple[int, bool, tuple[tuple[str, ...], bool]], dict] = {}
        self.user_agent = token
        self.matched_agents: set[str] = set()
        for names, entries in groups:
            score = max((0 if name == "*" else len(name) for name in names
                         if name == "*" or name == token), default=-1)
            if score < 0 or score < best:
                continue
            if score > best:
                best, self.delay = score, 0.0
                self.rules.clear()
                self._provenance.clear()
                self.matched_agents.clear()
            matched = sorted(name for name in names if name == "*" or name == token)
            self.matched_agents.update(matched)
            for kind, value in entries:
                if kind == "crawl-delay":
                    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                        raise RobotsPolicyError("invalid robots.txt crawl-delay")
                    try:
                        delay = float(value)
                    except ValueError as exc:
                        raise RobotsPolicyError("invalid robots.txt crawl-delay") from exc
                    if not math.isfinite(delay):
                        raise RobotsPolicyError("invalid robots.txt crawl-delay")
                    self.delay = max(self.delay, delay)
                elif value:
                    if not value.startswith("/") or len(value) > 2048:
                        raise RobotsPolicyError("invalid robots.txt path rule")
                    anchored = value.endswith("$")
                    pattern = _robots_text(value[:-1] if anchored else value)
                    specificity = len(re.sub(r"%[0-9A-F]{2}", "x", pattern.replace("*", "")))
                    pieces = pattern.split("*")
                    self.rules.append((specificity, kind == "allow", (pieces, anchored)))
                    key = (specificity, kind == "allow", (tuple(pieces), anchored))
                    self._provenance.setdefault(key, {"directive": kind, "value": value,
                                                      "user_agents": matched})
        self.rules.sort(key=lambda rule: (rule[0], rule[1]), reverse=True)

    def decision(self, url: str, *, authorization_confirmed: bool | None = None,
                 retry_after_header: str | None = None,
                 retry_after_seconds: float | None = None) -> dict:
        """Return REP evidence; a robots allowance is not authorization.

        Retry-After is caller-supplied response evidence, distinct from both the
        refresh cooldown and crawl-delay. No request or waiting occurs here.
        """
        if authorization_confirmed is not None and type(authorization_confirmed) is not bool:
            raise ValueError("invalid authorization attestation")
        if retry_after_header is not None and not isinstance(retry_after_header, str):
            raise ValueError("invalid Retry-After header")
        if retry_after_seconds is not None and (isinstance(retry_after_seconds, bool)
                or not isinstance(retry_after_seconds, (int, float))
                or not math.isfinite(retry_after_seconds) or retry_after_seconds < 0):
            raise ValueError("invalid Retry-After seconds")
        parts = urlsplit(url)
        target = _robots_text((parts.path or "/") + ("?" + parts.query if parts.query else ""))
        matched_rule = None
        allowed = True
        for specificity, allow, (pieces, anchored) in self.rules:
            if not target.startswith(pieces[0]):
                continue
            if len(pieces) == 1:
                if not anchored or target == pieces[0]:
                    allowed = allow
                    matched_rule = self._provenance[(specificity, allow, (tuple(pieces), anchored))]
                    break
                continue
            position, end = len(pieces[0]), len(target)
            remaining = pieces[1:]
            if anchored:
                suffix = remaining[-1]
                if not target.endswith(suffix):
                    continue
                end -= len(suffix)
                if end < position:
                    continue
                remaining = remaining[:-1]
            for piece in remaining:
                index = target.find(piece, position, end)
                if index < 0:
                    break
                position = index + len(piece)
            else:
                allowed = allow
                matched_rule = self._provenance[(specificity, allow, (tuple(pieces), anchored))]
                break
        return {"allowed": allowed, "authorization_confirmed": authorization_confirmed,
                "robots_rule": dict(matched_rule) if matched_rule is not None else None,
                "robots_user_agent": self.user_agent,
                "robots_matched_agents": sorted(self.matched_agents),
                "crawl_delay": self.delay,
                "retry_after_header": retry_after_header,
                "retry_after_seconds": retry_after_seconds}

    def permits(self, url: str) -> bool:
        return self.decision(url)["allowed"]


@dataclass(frozen=True)
class AcquisitionPolicyState:
    """Serializable decision for supervisors and audit output."""
    status: str
    reason: str
    retry_after: float = 0.0
    authorization_confirmed: bool | None = None
    recovery_source: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"permitted", "deferred", "rate_limited", "blocked",
                               "unauthorized", "disabled"}:
            raise ValueError("invalid acquisition policy status")
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("acquisition policy reason is required")
        if (isinstance(self.retry_after, bool) or not isinstance(self.retry_after, (int, float))
                or not math.isfinite(self.retry_after) or self.retry_after < 0):
            raise ValueError("invalid acquisition policy retry_after")
        if self.authorization_confirmed is not None and type(self.authorization_confirmed) is not bool:
            raise ValueError("invalid authorization attestation")
        if self.recovery_source not in {None, "state", "lock_marker", "archive"}:
            raise ValueError("invalid recovery source")

    @property
    def allowed(self) -> bool:
        return self.status == "permitted"

    def as_dict(self) -> dict:
        result = {"status": self.status, "reason": self.reason, "retry_after": self.retry_after,
                  "allowed": self.allowed}
        if self.authorization_confirmed is not None:
            result["authorization_confirmed"] = self.authorization_confirmed
        if self.recovery_source is not None:
            result["recovery_source"] = self.recovery_source
        return result


@dataclass(frozen=True)
class RefreshDecision:
    allowed: bool
    retry_after: float
    reason: str
    last_scrape_at: float | None
    authorization_confirmed: bool | None = None
    recovery_source: str | None = None

    def policy_state(self) -> AcquisitionPolicyState:
        status = "permitted" if self.allowed else (
            "blocked" if self.reason in {"invalid_state", "missing_state", "state_error"} else "deferred")
        return AcquisitionPolicyState(status, self.reason, self.retry_after,
                                      self.authorization_confirmed, self.recovery_source)


class RefreshGate:
    """Reserve scrapes on a wall-clock epoch timeline shared by daemon/cron runs.

    Reservation history is kept in three places: the state file, the lock-file
    marker (which survives deletion of the state file alone), and optionally a
    caller-supplied durable archive.  A lost or corrupt primary state is not a
    reason to scrape again early: recovered evidence still enforces the floor.
    """

    def __init__(self, path: Path, minimum_seconds: int, *, clock: Callable[[], float] = time.time,
                 fallback_last_scrape: Callable[[], float | None] | None = None,
                 authorization_confirmed: bool | None = None):
        if authorization_confirmed is not None and type(authorization_confirmed) is not bool:
            raise ValueError("invalid authorization attestation")
        if type(minimum_seconds) is not int or minimum_seconds < 1:
            raise ValueError("refresh minimum must be a positive integer")
        self.path = Path(path).expanduser().resolve()
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.minimum = float(minimum_seconds)
        self.clock = clock
        self.fallback_last_scrape = fallback_last_scrape
        self.authorization_confirmed = authorization_confirmed
        self._recovery_source: str | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initial_state: str | None = None
        self._marker_last: float | None = None
        self._marker_cycle: str | None = None

    @staticmethod
    def _parse_marker(text: str) -> tuple[str | None, float | None, str | None]:
        """Return (state_reason, reserved_at, cycle_id) from a lock marker."""
        if text == "initialized\n" or text == "":
            return None, None, None
        parts = text.rstrip("\n").split(" ")
        if len(parts) != 3 or parts[0] != "initialized" or not re.fullmatch(r"[A-Za-z0-9._:-]+", parts[2]):
            return "state_error", None, None
        try:
            moment = float(parts[1])
        except (ValueError, OverflowError):
            return "state_error", None, None
        if not math.isfinite(moment) or moment < 0:
            return "state_error", None, None
        return None, moment, parts[2]

    @contextmanager
    def _locked(self):
        # O_APPEND would force marker rewrites to the end despite seek(0),
        # leaving an invalid marker and potentially hiding a newer reservation.
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                lock.seek(0)
                marker = lock.read()
                reason, self._marker_last, self._marker_cycle = self._parse_marker(marker)
                if marker == "":
                    # A fresh gate stays uninitialized until the first successful
                    # atomic reservation, so non-mutating due() is repeatable.
                    self._initial_state = "first_run" if not self.path.exists() else None
                    if self.path.exists():
                        lock.write("initialized\n")
                        lock.flush()
                        os.fsync(lock.fileno())
                else:
                    self._initial_state = reason
                yield lock
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _recovered(self, reason: str) -> tuple[dict, float | None, str | None, str]:
        """Conservatively rebuild a lost state from independent evidence."""
        if reason == "first_run":
            return {}, None, None, reason
        if self._marker_last is not None:
            self._recovery_source = "lock_marker"
            return {}, self._marker_last, self._marker_cycle, "recovered_state"
        if self.fallback_last_scrape is not None:
            try:
                moment = self.fallback_last_scrape()
            except (OSError, ValueError, TypeError):
                moment = None
            if isinstance(moment, (int, float)) and not isinstance(moment, bool) \
                    and math.isfinite(moment) and moment >= 0:
                self._recovery_source = "archive"
                return {}, float(moment), None, "recovered_state"
        return {}, None, None, reason

    def _state(self) -> tuple[dict, float | None, str | None, str]:
        self._recovery_source = None
        if self._initial_state == "state_error":
            return self._recovered("state_error")
        try:
            data = read_json(self.path)
        except FileNotFoundError:
            # A persisted lock marker distinguishes loss of an established state
            # from the initial, not-yet-reserved first run.
            return self._recovered(self._initial_state or "missing_state")
        except (ValueError, UnicodeError):
            return self._recovered("invalid_state")
        except OSError:
            return self._recovered("state_error")
        raw = data.get("last_scrape_at")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return self._recovered("invalid_state")
        try:
            last = float(raw)
        except (OverflowError, ValueError):
            return self._recovered("invalid_state")
        if not math.isfinite(last) or last < 0:
            return self._recovered("invalid_state")
        cycle = data.get("cycle_id")
        if not isinstance(cycle, str) or not cycle:
            cycle = None
        self._recovery_source = "state"
        return data, last, cycle, "ok"

    def _eligible(self, now: float, last: float | None, cycle: str | None,
                  claim_id: str | None, state_reason: str) -> RefreshDecision:
        if state_reason == "first_run":
            return RefreshDecision(True, 0.0, state_reason, last)
        if state_reason not in {"ok", "recovered_state"} or last is None:
            return RefreshDecision(False, 0.0, state_reason, last)
        if last > now:
            return RefreshDecision(False, last - now + self.minimum, "clock_rollback", last)
        if claim_id is not None and cycle == claim_id:
            return RefreshDecision(True, 0.0, "already_claimed", last)
        elapsed = now - last
        if elapsed >= self.minimum:
            return RefreshDecision(True, 0.0,
                                   "due" if state_reason == "ok" else "recovered_state", last)
        return RefreshDecision(False, self.minimum - elapsed, "cooldown", last)

    def _moment(self, now: float | None) -> float:
        moment = self.clock() if now is None else now
        if isinstance(moment, bool) or not isinstance(moment, (int, float)) or not math.isfinite(moment) or moment < 0:
            raise ValueError("refresh clock must be a finite nonnegative timestamp")
        return moment

    def due(self, now: float | None = None) -> RefreshDecision:
        """Check whether a new scrape is permitted without reserving it."""
        moment = self._moment(now)
        with self._locked():
            _, last, cycle, reason = self._state()
            decision = self._eligible(moment, last, cycle, None, reason)
            return RefreshDecision(decision.allowed, decision.retry_after, decision.reason,
                                   decision.last_scrape_at, self.authorization_confirmed,
                                   self._recovery_source)

    def claim(self, cycle_id: str, now: float | None = None) -> RefreshDecision:
        """Reserve one scrape, atomically recording its start time."""
        if not isinstance(cycle_id, str) or not cycle_id:
            raise ValueError("cycle_id is required")
        moment = self._moment(now)
        with self._locked() as marker:
            _, last, cycle, reason = self._state()
            decision = self._eligible(moment, last, cycle, cycle_id, reason)
            if decision.allowed and decision.reason != "already_claimed":
                atomic_json(self.path, {
                    "last_scrape_at": moment,
                    "cycle_id": cycle_id,
                    "refresh_interval_seconds": int(self.minimum),
                    "updated_at": datetime.fromtimestamp(moment, timezone.utc).isoformat(),
                })
                # The lock is already held; update the same inode rather than
                # replacing it, which would allow concurrent lock bypass.
                marker.seek(0)
                safe_cycle = cycle_id if re.fullmatch(r"[A-Za-z0-9._:-]+", cycle_id) else "-"
                marker.write(f"initialized {moment!r} {safe_cycle}\n")
                marker.truncate()
                marker.flush()
                os.fsync(marker.fileno())
            return RefreshDecision(decision.allowed, decision.retry_after, decision.reason,
                                   moment if decision.allowed else last, self.authorization_confirmed,
                                   self._recovery_source)
