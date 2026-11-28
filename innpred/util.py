"""Small stdlib helpers shared by the CLI and processes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import date, timedelta
from pathlib import Path


def atomic_json(path: Path, data: dict) -> None:
    """Write a JSON object by atomic replacement, syncing file and directory."""
    if not isinstance(data, dict):
        raise TypeError("expected a JSON object")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".innpred-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        Path(name).unlink(missing_ok=True)


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON numeric constant: {value}")


def read_json(path: Path) -> dict:
    """Read one JSON object, rejecting nonstandard numeric constants."""
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def load_dotenv(path: Path) -> dict:
    """Parse literal KEY=VALUE entries; load only env keys not already set."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}
    values: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or "\0" in value:
            continue
        if value.startswith(("'", '"')):
            end = value.find(value[0], 1)
            if end < 0 or (value[end + 1 :].strip() and not value[end + 1 :].lstrip().startswith("#")):
                continue
            value = value[1:end]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        values[key] = value
    for key, value in values.items():
        os.environ.setdefault(key, value)
    return values


def horizon_dates(start: date | None, nights: int) -> list[str]:
    """Return consecutive ISO-format local calendar dates starting at start or today."""
    if type(nights) is not int or nights < 0:
        raise ValueError("nights must be a nonnegative integer")
    if start is None:
        start = date.today()
    elif type(start) is not date:
        raise TypeError("start must be a date or None")
    return [(start + timedelta(days=offset)).isoformat() for offset in range(nights)]


def signature(payload: dict) -> str:
    """Stable SHA-256 digest of an object's canonical JSON encoding."""
    if not isinstance(payload, dict):
        raise TypeError("expected a JSON object")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def clamp(value: float, low: float, high: float) -> float:
    """Bound a value to the closed interval [low, high]."""
    if low > high:
        raise ValueError("low cannot exceed high")
    return min(max(value, low), high)
