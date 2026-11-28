"""Process-safe, bounded diagnostic event log on a shared mmap file."""
from __future__ import annotations

import fcntl
import json
import mmap
import os
import stat
import struct
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .journal import EventJournal, redact

_MAGIC = b"INNPRED\0"
_VERSION = 1
_HEADER = struct.Struct("!8sIII4xQ")  # magic, version, number of slots, slot size, sequence
_SEQUENCE = struct.Struct("!Q")
_SLOT = struct.Struct("!QII")  # sequence, JSON length, CRC-32
_MIN_PAYLOAD = b'{"truncated":true}'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _encode(record: dict) -> bytes:
    return json.dumps(record, separators=(",", ":"), allow_nan=False).encode("ascii")


class Blotter:
    """Append fixed-size ring slots; read the newest valid records in order.

    When ``journal_path`` is supplied, each append is also written to a durable,
    rotating JSONL history (see :class:`innpred.journal.EventJournal`).  The ring
    remains the fast bounded window; the journal survives reboot and wraparound.
    """

    def __init__(self, directory: Path, name: str = "blotter", slots: int = 256, slot_size: int = 4096,
                 *, journal_path: Path | None = None, journal_max_bytes: int = 0,
                 journal_files: int = 0) -> None:
        if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
            raise ValueError("blotter name must be a single filename component")
        if type(slots) is not int or not 1 <= slots < 2**32:
            raise ValueError("invalid blotter slot count")
        if type(slot_size) is not int or not _SLOT.size + len(_MIN_PAYLOAD) <= slot_size < 2**32:
            raise ValueError("invalid blotter slot size")
        self.journal: EventJournal | None = None
        self.journal_errors = 0
        if journal_path is not None:
            options: dict = {}
            if journal_max_bytes:
                options["max_bytes"] = journal_max_bytes
            if journal_files:
                options["files"] = journal_files
            self.journal = EventJournal(journal_path, **options)
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self._lock_name = f"{name}.lock"
        self._map: mmap.mmap | None = None
        self._slots = slots
        self._slot_size = slot_size
        size = _HEADER.size + slots * slot_size
        try:
            info = os.fstat(self._dir_fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise PermissionError(f"blotter directory must be owned by this user with mode 0700: {directory}")
            with self._locked(fcntl.LOCK_EX):
                fd = self._open_file(f"{name}.mmap")
                try:
                    current_size = os.fstat(fd).st_size
                    if current_size == 0:
                        os.ftruncate(fd, size)
                        os.pwrite(fd, _HEADER.pack(_MAGIC, _VERSION, slots, slot_size, 0), 0)
                    elif current_size != size:
                        raise ValueError("incompatible blotter size")
                    header = os.pread(fd, _HEADER.size, 0)
                    if len(header) != _HEADER.size or _HEADER.unpack(header)[:4] != (_MAGIC, _VERSION, slots, slot_size):
                        raise ValueError("invalid or incompatible blotter header")
                    self._map = mmap.mmap(fd, size)
                finally:
                    os.close(fd)
        except BaseException:
            self.close()
            raise

    def _open_file(self, name: str) -> int:
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self._dir_fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            os.close(fd)
            raise PermissionError(f"unsafe blotter file: {name}")
        return fd

    @contextmanager
    def _locked(self, mode: int) -> Iterator[None]:
        # A separate open file description on every call also serializes threads
        # and forked children that inherited this Blotter object.
        fd = self._open_file(self._lock_name)
        try:
            fcntl.flock(fd, mode)
            yield
        finally:
            os.close(fd)  # releases the lock

    def _mapping(self) -> mmap.mmap:
        if self._map is None:
            raise ValueError("blotter is closed")
        return self._map

    def _offset(self, seq: int) -> int:
        return _HEADER.size + (seq - 1) % self._slots * self._slot_size

    def _truncate(self, record: dict, data: bytes, capacity: int) -> bytes:
        result: dict = {"truncated": True}
        for key in ("event", "cycle_id", "sender", "recipient", "topic", "status", "created_at"):
            value = record.get(key)
            if isinstance(value, str):
                candidate = {**result, key: value[:128]}
                if len(_encode(candidate)) <= capacity:
                    result = candidate
        if len(_encode(candidate := {**result, "original_bytes": len(data)})) <= capacity:
            result = candidate
        # A bounded preview can expand when escaped as a JSON string, so fit it
        # against the byte budget rather than cutting a serialized record raw.
        best = _encode(result)
        low, high = 1, capacity
        while low <= high:
            mid = (low + high) // 2
            trial = _encode({**result, "preview": data[:mid].decode("ascii")})
            if len(trial) <= capacity:
                best = trial
                low = mid + 1
            else:
                high = mid - 1
        return best

    def _write_ring(self, record: dict) -> int:
        """Serialize one record into the next ring slot; return its sequence."""
        clean = redact(record)
        data = _encode(clean)
        capacity = self._slot_size - _SLOT.size
        if len(data) > capacity:
            data = self._truncate(clean, data, capacity)
        mapping = self._mapping()
        with self._locked(fcntl.LOCK_EX):
            seq = _SEQUENCE.unpack_from(mapping, _HEADER.size - _SEQUENCE.size)[0] + 1
            if seq >= 2**64:
                raise OverflowError("blotter sequence exhausted")
            offset = self._offset(seq)
            slot = (_SLOT.pack(seq, len(data), zlib.crc32(data)) + data).ljust(self._slot_size, b"\0")
            mapping[offset : offset + self._slot_size] = slot
            _SEQUENCE.pack_into(mapping, _HEADER.size - _SEQUENCE.size, seq)
            return seq

    def append(self, record: dict) -> int:
        """Append a record without modifying its input; return its sequence number."""
        if not isinstance(record, dict):
            raise TypeError("blotter record must be an object")
        seq = self._write_ring(record)
        if self.journal is not None:
            try:
                self.journal.append({**record, "seq": seq})
            except (OSError, ValueError, TypeError) as exc:
                # A full or unwritable journal must not abort a forecast cycle,
                # but the loss of durable history is itself visible in the ring.
                self.journal_errors += 1
                self._write_ring({"sender": "blotter", "event": "journal.write_failed",
                                  "status": "error", "created_at": _now(),
                                  "detail": {"error": str(exc)[:200], "seq": seq}})
        return seq

    def read(self, limit: int = 100) -> list[dict]:
        """Read up to limit valid records, oldest first within that window."""
        if type(limit) is not int or limit < 0:
            raise ValueError("blotter read limit must be a nonnegative integer")
        mapping = self._mapping()
        records = []
        with self._locked(fcntl.LOCK_SH):
            seq = _SEQUENCE.unpack_from(mapping, _HEADER.size - _SEQUENCE.size)[0]
            for expected in range(seq, max(0, seq - self._slots), -1):
                if len(records) >= limit:
                    break
                offset = self._offset(expected)
                slot_seq, length, checksum = _SLOT.unpack_from(mapping, offset)
                if slot_seq != expected or not 0 < length <= self._slot_size - _SLOT.size:
                    continue
                start = offset + _SLOT.size
                data = mapping[start : start + length]
                if zlib.crc32(data) != checksum:
                    continue
                try:
                    event = json.loads(data)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict):
                    records.append(event)
        return records[::-1]

    def clear(self) -> None:
        """Discard all records and reset the sequence."""
        mapping = self._mapping()
        with self._locked(fcntl.LOCK_EX):
            _SEQUENCE.pack_into(mapping, _HEADER.size - _SEQUENCE.size, 0)
            zeros = bytes(65536)
            for offset in range(_HEADER.size, len(mapping), len(zeros)):
                end = min(offset + len(zeros), len(mapping))
                mapping[offset:end] = zeros[:end - offset]

    def close(self) -> None:
        """Release this process's mapping; the ring remains on disk."""
        if self._map is not None:
            self._map.close()
            self._map = None
        if self._dir_fd >= 0:
            os.close(self._dir_fd)
            self._dir_fd = -1
