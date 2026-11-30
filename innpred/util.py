"""Small stdlib helpers shared by the CLI and processes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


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
        _fsync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic_batch(updates: dict, manifest: Path) -> dict:
    """Stage several JSON files, then commit them with one recoverable manifest.

    Individual renames are not atomic as a group, but every staged file and the
    manifest are durable before the first rename.  A crash is completed by
    :func:`recover_batch` on the next run, so readers never have to guess which
    generation of the outputs belongs together.
    """
    if not isinstance(updates, dict) or not updates:
        raise ValueError("atomic batch requires at least one output")
    for target, data in updates.items():
        if not isinstance(target, (str, Path)) or not isinstance(data, dict):
            raise ValueError("atomic batch requires path -> JSON object entries")
    manifest = Path(manifest)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    recover_batch(manifest)
    transaction = uuid4().hex
    files = []
    manifest_written = False
    try:
        for target, data in updates.items():
            target = Path(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, staged = tempfile.mkstemp(prefix=f".innpred-{transaction}-", dir=target.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(data, stream, indent=2, allow_nan=False)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                Path(staged).unlink(missing_ok=True)
                raise
            digest = hashlib.sha256(Path(staged).read_bytes()).hexdigest()
            files.append({"target": str(target), "staged": staged, "sha256": digest})
        atomic_json(manifest, {"version": 1, "transaction": transaction, "files": files})
        manifest_written = True
        for entry in files:
            _fsync_dir(Path(entry["staged"]).parent)
        return recover_batch(manifest)
    except BaseException:
        # Once the manifest exists its staged files are recovery data, not
        # temporaries to discard on an interrupted rename or fsync.
        if not manifest_written and not manifest.exists():
            for entry in files:
                Path(entry["staged"]).unlink(missing_ok=True)
        raise


def recover_batch(manifest: Path) -> dict:
    """Finish or validate a previously staged multi-file commit."""
    manifest = Path(manifest)
    try:
        document = read_json(manifest)
    except FileNotFoundError:
        return {"status": "none"}
    if document.get("version") != 1 or not isinstance(document.get("files"), list):
        raise ValueError("invalid output transaction manifest")
    files = document["files"]
    renamed = 0
    for entry in files:
        target, staged = Path(entry["target"]), Path(entry["staged"])
        if staged.is_file():
            if hashlib.sha256(staged.read_bytes()).hexdigest() != entry["sha256"]:
                raise ValueError(f"staged output changed before commit: {target}")
            os.replace(staged, target)
            renamed += 1
        elif (not target.is_file()
              or hashlib.sha256(target.read_bytes()).hexdigest() != entry["sha256"]):
            raise ValueError(f"unrecoverable output transaction for {target}")
    for entry in files:
        Path(entry["staged"]).unlink(missing_ok=True)
        _fsync_dir(Path(entry["target"]).parent)
    manifest.unlink(missing_ok=True)
    _fsync_dir(manifest.parent)
    return {"status": "committed", "renamed": renamed, "files": len(files)}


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
