"""Bounded, read-only polling of an operator-written occupancy JSONL journal.

Each complete line is either an occupancy snapshot or an object with an
``occupancy`` snapshot and optional ISO-8601 ``timestamp``. A timestamp, when
present, must be timezone-aware and not in the future. Events are applied in
file order, not timestamp order. A partial final line is left for the next
poll. A poll consumes at most ``max_bytes`` and skips oversized lines in
bounded chunks. No cursor is persisted until :func:`commit_cursor` is called.

Cursors include file identity and a digest of preceding bytes to detect common
rotation and copy-truncate cases, including regrowth beyond the old offset.
Unobserved changes in an already-rotated file cannot be recovered here.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .models import make_occupancy
from .util import atomic_json

_MAX_BYTES = 1024 * 1024
_MAX_CURSOR_BYTES = 4096
_ANCHOR_BYTES = 256


def _anchor(stream, offset: int) -> str:
    stream.seek(max(0, offset - _ANCHOR_BYTES))
    return hashlib.sha256(stream.read(min(offset, _ANCHOR_BYTES))).hexdigest()


def _valid_cursor(cursor: object) -> bool:
    return (isinstance(cursor, dict) and cursor.get("version") == 1
            and all(type(cursor.get(k)) is int and cursor[k] >= 0
                    for k in ("device", "inode", "offset"))
            and isinstance(cursor.get("anchor"), str)
            and len(cursor["anchor"]) == 64
            and type(cursor.get("discarding", False)) is bool)


def _load_cursor(path: Path) -> dict | None:
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CURSOR_BYTES + 1)
        if len(raw) > _MAX_CURSOR_BYTES:
            return None
        cursor = json.loads(raw)
        return cursor if _valid_cursor(cursor) else None
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def _event(line: bytes, now: datetime) -> dict | None:
    try:
        value = json.loads(line, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(value, dict):
            return None
        stamp = value.get("timestamp")
        if stamp is not None:
            if not isinstance(stamp, str):
                return None
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None or parsed > now:
                return None
        snapshot = value.get("occupancy", value)
        return make_occupancy(snapshot) if isinstance(snapshot, dict) else None
    except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError):
        return None


def read_events(events_file: str | Path, cursor_file: str | Path, baseline: dict | None,
                *, now: datetime | None = None, max_bytes: int = _MAX_BYTES
                ) -> tuple[dict | None, bool, dict | None]:
    """Return latest snapshot, any difference from baseline, and proposed cursor.

    The baseline is the last accepted snapshot, not the preceding event. Thus
    a change followed by a reversal remains visible. Reusing a cursor before
    committing deliberately replays the same events. Missing/unreadable files,
    malformed cursors and malformed event lines do not raise. A file identity
    change, shrinkage, or changed anchor resets the offset to zero.

    The caller must continue polling when a byte budget is exhausted; a valid
    line larger than the budget is discarded, not interpreted as a fragment.
    """
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    old = _load_cursor(Path(cursor_file))
    latest, changed = baseline, False
    try:
        with Path(events_file).open("rb") as stream:
            stat = os.fstat(stream.fileno())
            offset, discarding = 0, False
            if (old and old["device"] == stat.st_dev and old["inode"] == stat.st_ino
                    and old["offset"] <= stat.st_size
                    and _anchor(stream, old["offset"]) == old["anchor"]):
                offset, discarding = old["offset"], old.get("discarding", False)
            stream.seek(offset)
            remaining = max_bytes
            while remaining:
                start = stream.tell()
                line = stream.readline(remaining)
                if not line:
                    break
                remaining -= len(line)
                if not line.endswith(b"\n"):
                    # A fragment that fits in a fresh budget must be retried,
                    # even when this poll ran out of space before reaching EOF.
                    # A full-budget fragment is oversized and is discarded in
                    # bounded chunks until its terminating newline arrives.
                    if not discarding and len(line) < max_bytes:
                        stream.seek(start)
                    else:
                        discarding = True
                    break
                if discarding:
                    discarding = False
                    continue
                snapshot = _event(line, now)
                if snapshot is not None:
                    latest = snapshot
                    changed |= snapshot != baseline
            offset = stream.tell()
            cursor = {"version": 1, "device": stat.st_dev, "inode": stat.st_ino,
                      "offset": offset, "anchor": _anchor(stream, offset),
                      "discarding": discarding}
            return latest, changed, cursor
    except (OSError, ValueError, OverflowError):
        return baseline, False, None


def commit_cursor(cursor_file: str | Path, cursor: dict | None) -> bool:
    """Durably replace the cursor after cycle acceptance; reject invalid data.

    Returns false for invalid cursors or filesystem errors. Recommitting the
    same cursor is harmless. The caller serializes commits and must not commit
    an older cursor over a newer one.
    """
    if not _valid_cursor(cursor):
        return False
    try:
        atomic_json(Path(cursor_file), cursor)
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False
