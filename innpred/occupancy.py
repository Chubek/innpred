"""Bounded, read-only polling of an operator-written occupancy JSONL journal.

Numbered rotations (``journal.1`` newest, larger numbers older) are read oldest
first after the cursor's inode. Files deleted before they are read are
unrecoverable. Copy-truncate is detected via the offset anchor when possible;
indistinguishable rewrites cannot be detected. No cursor is persisted until
:func:`commit_cursor` is called. Oversized records are counted once in the
proposed cursor's cumulative ``oversized_lines`` diagnostic, including while
the remainder of a record is being discarded across polls.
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
            and type(cursor.get("discarding", False)) is bool
            and type(cursor.get("oversized_lines", 0)) is int
            and cursor.get("oversized_lines", 0) >= 0)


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
                *, now: datetime | None = None, max_bytes: int = _MAX_BYTES,
                max_line_bytes: int | None = None, rotation_files: int = 5
                ) -> tuple[dict | None, bool, dict | None]:
    """Return latest snapshot, any difference from baseline, and proposed cursor.

    A cursor is committed only after cycle acceptance; without a commit a poll
    deliberately replays. The total read budget is bounded across rotations.
    A partial line in the active file remains pending; an incomplete line at a
    rotated file's end is discarded because it cannot cross file boundaries.
    Missing files, malformed cursors and malformed lines do not raise.
    """
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    if max_line_bytes is None:
        max_line_bytes = max_bytes
    if type(max_line_bytes) is not int or max_line_bytes < 1:
        raise ValueError("max_line_bytes must be a positive integer")
    if type(rotation_files) is not int or not 0 <= rotation_files <= 64:
        raise ValueError("rotation_files must be between 0 and 64")
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    old = _load_cursor(Path(cursor_file))
    latest, changed = baseline, False
    path = Path(events_file)
    paths = [path.with_name(f"{path.name}.{i}") for i in range(rotation_files, 0, -1)] + [path]
    files = []
    try:
        for candidate in paths:
            try:
                stream = candidate.open("rb")
                stat = os.fstat(stream.fileno())
            except FileNotFoundError:
                continue
            except OSError:
                # Do not advance past a retained but unreadable rotation.
                return baseline, False, None
            files.append((candidate, stream, stat))
        if not files:
            return baseline, False, None
        # On first use, start with the active file; older rotations predate the
        # first observed cursor and would otherwise replay arbitrary history.
        start_index = next((index for index, (candidate, _, _) in enumerate(files)
                            if candidate == path), len(files) - 1)
        matched = False
        if old:
            for index, (_, stream, stat) in enumerate(files):
                if old["device"] == stat.st_dev and old["inode"] == stat.st_ino:
                    start_index, matched = index, True
                    break
            if not matched:
                # The cursor's file is gone. Retained rotations may still hold
                # unread later data; deletion itself is inherently unrecoverable.
                start_index = 0
        oversized = old.get("oversized_lines", 0) if old else 0
        remaining = max_bytes
        proposal = None
        for index in range(start_index, len(files)):
            candidate, stream, stat = files[index]
            offset, discarding = 0, False
            if (matched and index == start_index and old["offset"] <= stat.st_size
                    and _anchor(stream, old["offset"]) == old["anchor"]):
                offset, discarding = old["offset"], old.get("discarding", False)
            stream.seek(offset)
            while remaining:
                start = stream.tell()
                # Read one extra byte to distinguish the configured limit from
                # a valid line exactly at that limit.
                line = stream.readline(min(remaining, max_line_bytes + 1))
                if not line:
                    break
                remaining -= len(line)
                if discarding:
                    if line.endswith(b"\n"):
                        discarding = False
                    continue
                if len(line) > max_line_bytes or (not line.endswith(b"\n") and len(line) >= max_line_bytes):
                    oversized += 1
                    discarding = not line.endswith(b"\n")
                    continue
                if not line.endswith(b"\n"):
                    if candidate == path or remaining == 0:
                        stream.seek(start)
                    break
                snapshot = _event(line, now)
                if snapshot is not None:
                    latest = snapshot
                    changed |= snapshot != baseline
            offset = stream.tell()
            proposal = {"version": 1, "device": stat.st_dev, "inode": stat.st_ino,
                        "offset": offset, "anchor": _anchor(stream, offset),
                        "discarding": discarding, "oversized_lines": oversized}
            if not remaining or offset < stat.st_size:
                break
        return latest, changed, proposal
    except (OSError, ValueError, OverflowError):
        return baseline, False, None
    finally:
        for _, stream, _ in files:
            stream.close()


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
