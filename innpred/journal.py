"""Durable, size-bounded JSONL companion to the volatile mmap blotter.

The ring is a fast, fixed-size diagnostic window.  This journal is its
persistent history: every appended record is also written to a rotating file
outside ``/dev/shm`` so that a reboot or ring wraparound does not erase the
only copy of an event.  It is an append-only log, not a queue and not a
transaction log; a record may be replayed, and a partial final line is
ignored on read.
"""
from __future__ import annotations

import fcntl
import json
import os
import stat
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_FILES = 5
_SENSITIVE = frozenset({
    "password", "passwd", "secret", "token", "access_token", "refresh_token", "api_key",
    "authorization", "cookie", "set_cookie", "session", "session_id", "credit_card",
    "guest_id", "guest_name", "guest_email", "email", "phone", "passport",
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact(value: object, *, depth: int = 0) -> object:
    """Replace values of evidently private keys, bounded in depth and breadth."""
    if depth > 8:
        return "[redacted]"
    if isinstance(value, dict):
        result: dict = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 256:
                result["..."] = "[redacted]"
                break
            name = str(key).casefold()
            result[str(key)] = ("[redacted]" if name in _SENSITIVE or any(
                part in name for part in ("password", "passport", "secret", "token")) else redact(item, depth=depth + 1))
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item, depth=depth + 1) for item in list(value)[:256]]
    return value


def encode(record: dict) -> bytes:
    """Serialize one compact JSON line with a bounded nonstandard-constant check."""
    return json.dumps(record, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"


class EventJournal:
    """Append JSONL records under a private lock, rotating by byte size."""

    def __init__(self, path: str | Path, *, max_bytes: int = DEFAULT_MAX_BYTES, files: int = DEFAULT_FILES):
        if type(max_bytes) is not int or max_bytes < 1024:
            raise ValueError("event journal max_bytes must be an integer >= 1024")
        if type(files) is not int or not 1 <= files <= 64:
            raise ValueError("event journal file count must be between 1 and 64")
        self.path = Path(path).expanduser().resolve()
        self.max_bytes = max_bytes
        self.files = files
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _open(self, name: Path, *, append: bool) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | (os.O_APPEND if append else 0)
        fd = os.open(name, flags, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            os.close(fd)
            raise PermissionError(f"unsafe event journal file: {name}")
        return fd

    @contextmanager
    def _locked(self) -> Iterator[None]:
        fd = self._open(self.lock_path, append=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def rotated_paths(self) -> list[Path]:
        """Historical files, oldest first; the active file is not included."""
        return [self.path.with_name(f"{self.path.name}.{index}") for index in range(self.files, 0, -1)]

    def _rotate(self) -> None:
        # Oldest generation first: remove .N, shift .(N-1) -> .N, ..., .1 -> .2.
        for path in self.rotated_paths():
            index = int(path.suffix[1:])
            if index == self.files:
                path.unlink(missing_ok=True)
            elif path.exists():
                os.replace(path, self.path.with_name(f"{self.path.name}.{index + 1}"))
        if self.path.exists():
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))

    def append(self, record: dict) -> None:
        """Append one record; oversized records are replaced by a bounded marker."""
        if not isinstance(record, dict):
            raise TypeError("event journal record must be an object")
        data = encode(redact(record))
        if len(data) > self.max_bytes:
            data = encode({"truncated": True, "original_bytes": len(data), "created_at": _now()})
        with self._locked():
            fd = self._open(self.path, append=True)
            try:
                if os.fstat(fd).st_size + len(data) > self.max_bytes:
                    os.close(fd)
                    fd = -1
                    self._rotate()
                    fd = self._open(self.path, append=True)
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                if fd >= 0:
                    os.close(fd)

    def read(self, limit: int = 100) -> list[dict]:
        """Return the newest valid records, oldest first within that window."""
        if type(limit) is not int or limit < 0:
            raise ValueError("event journal read limit must be a nonnegative integer")
        if limit == 0:
            return []
        recent: deque[dict] = deque(maxlen=limit)
        with self._locked():
            for path in (*self.rotated_paths(), self.path):
                if not path.is_file():
                    continue
                fd = self._open(path, append=False)
                try:
                    with os.fdopen(os.dup(fd), "rb") as stream:
                        for line in stream:
                            try:
                                value = json.loads(line)
                            except (ValueError, UnicodeError, RecursionError):
                                continue  # truncated or corrupt final line
                            if isinstance(value, dict):
                                recent.append(value)
                finally:
                    os.close(fd)
        return list(recent)
