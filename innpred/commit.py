"""One recoverable commit record for a cycle's forecast, model, audit and cache.

Workers write JSON files independently. With canonical_output_db configured,
the market snapshot and output record commit together in that SQLite database;
the JSON files and commit record are recoverable projections, not part of the
SQLite transaction. Without it the legacy commit record remains authoritative.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .cache import MarketCache
from .config import Config
from .util import _fsync_dir, atomic_batch, atomic_json, read_json, recover_batch, signature

COMMIT_VERSION = 1
_FILES = (("forecast", "output_file"), ("model", "model_file"), ("audit", "audit_file"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _commit_file(config: Config) -> Path:
    return config.cycle_commit_file or config.audit_file.with_name("cycle-commit.json")


def pending_manifest(config: Config) -> Path:
    """Path of the write-ahead manifest for the current cycle commit."""
    path = _commit_file(config)
    return path.with_name(path.name + ".pending.json")


def _targets(config: Config) -> dict[str, Path]:
    return {name: getattr(config, attribute) for name, attribute in _FILES}


def _read(path: Path) -> dict | None:
    try:
        return read_json(path)
    except (FileNotFoundError, ValueError, OSError):
        return None


def _read_document(path: Path) -> dict | None:
    """Missing projections are allowed; a malformed one must fail the commit."""
    try:
        return read_json(path)
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        raise


def _expired(value: object, cutoff: datetime) -> bool:
    if not isinstance(value, str):
        return False
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.tzinfo is not None and stamp.utcoffset() is not None and stamp < cutoff
    except (ValueError, OverflowError):
        return False


def _backup(path: Path, directory: Path, generations: int) -> None:
    """Keep at most generations pre-prune copies, newest in .1."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Include a path digest so identically named sources cannot overwrite each other.
    prefix = path.name + "-" + signature({"path": str(path.resolve())})[:12]
    fd, temporary = tempfile.mkstemp(prefix=".innpred-backup-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(path.read_bytes())
            stream.flush()
            os.fsync(stream.fileno())
        for index in range(generations, 1, -1):
            older = directory / f"{prefix}.{index - 1}"
            if older.exists():
                os.replace(older, directory / f"{prefix}.{index}")
        os.replace(temporary, directory / f"{prefix}.1")
        _fsync_dir(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _replace_bytes(path: Path, content: bytes) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".innpred-retain-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_dir(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _retain(config: Config, *, now: datetime | None = None, audit_enabled: bool = True, journal: bool = True) -> None:
    """Prune dated records, keeping unknown dates.

    Zero days disables pruning. Before any removal, configured backup_dir holds
    up to event_journal_files pre-prune copies per source. Journal maintenance
    shares EventJournal's lock with append/rotation; no independent file group
    is claimed to be transactional. Size rotation remains separately bounded.
    """
    moment = now or datetime.now(timezone.utc)
    backup_dir = getattr(config, "audit_backup_dir", None)
    generations = getattr(config, "event_journal_files", 5)
    audit_days = getattr(config, "audit_retention_days", 0) if audit_enabled else 0
    if audit_days and config.audit_file.is_file():
        audit = _read_document(config.audit_file)
        if audit is not None and isinstance(audit.get("records"), list):
            cutoff = moment - timedelta(days=audit_days)
            records = [row for row in audit["records"] if not isinstance(row, dict)
                       or not _expired(row.get("recorded_at"), cutoff)]
            if len(records) != len(audit["records"]):
                if backup_dir is not None:
                    _backup(config.audit_file, Path(backup_dir), generations)
                atomic_json(config.audit_file, {**audit, "records": records})
    journal_days = getattr(config, "event_journal_retention_days", 0) if journal else 0
    journal_path = getattr(config, "event_journal_file", None)
    if journal_days and journal_path is not None:
        import json
        from .journal import EventJournal
        journal = EventJournal(journal_path, max_bytes=config.event_journal_max_bytes, files=generations)
        cutoff = moment - timedelta(days=journal_days)
        with journal._locked():
            for path in (*journal.rotated_paths(), journal.path):
                if not path.is_file():
                    continue
                fd = journal._open(path, append=False)
                try:
                    with os.fdopen(os.dup(fd), "rb") as stream:
                        lines = stream.readlines()
                finally:
                    os.close(fd)
                kept = []
                for line in lines:
                    try:
                        value = json.loads(line)
                    except (ValueError, UnicodeError, RecursionError):
                        kept.append(line)
                        continue
                    if not isinstance(value, dict) or not _expired(value.get("created_at"), cutoff):
                        kept.append(line)
                if len(kept) != len(lines):
                    if backup_dir is not None:
                        _backup(path, Path(backup_dir), generations)
                    _replace_bytes(path, b"".join(kept))


def _canonical_path(config: Config) -> Path | None:
    return getattr(config, "canonical_output_db", None)


def _canonical(config: Config) -> dict | None:
    path = _canonical_path(config)
    if path is None or not Path(path).is_file():
        return None
    with MarketCache(path) as cache:
        return cache.read_canonical()


def commit_cycle(config: Config, cycle_id: str) -> dict:
    """Commit the canonical transaction first, then its JSON projections."""
    recover_batch(pending_manifest(config))
    _retain(config, journal=False)
    documents: dict[str, dict] = {}
    for name, path in _targets(config).items():
        value = _read_document(path)
        if value is not None:
            documents[name] = value
    if _canonical_path(config) is not None and set(documents) != {name for name, _ in _FILES}:
        raise ValueError("canonical output requires forecast, model and audit documents")
    market = None
    if config.market_cache_file is not None and Path(config.market_cache_file).is_file():
        try:
            with MarketCache(config.market_cache_file) as cache:
                market = cache.read_cycle(cycle_id)
        except (ValueError, OSError):
            market = None
    record = {
        "version": COMMIT_VERSION, "cycle_id": cycle_id, "committed_at": _now(),
        "documents": documents, "market": market,
        "digests": {name: signature(value) for name, value in documents.items()},
        "market_digest": signature(market) if market is not None else None,
    }
    canonical_path = _canonical_path(config)
    if canonical_path is not None:
        if market is None:
            raise ValueError("canonical output requires an archived market snapshot")
        with MarketCache(canonical_path) as cache:
            previous = cache.read_canonical(cycle_id)
            if previous is not None:
                # A retry after the database commit reuses the authoritative record.
                if previous.get("documents") != documents or previous.get("market") != market:
                    raise ValueError("conflicting canonical replay for existing cycle")
                record = previous
            else:
                cache.write_canonical(cycle_id, market, record)
    updates = {path: record["documents"][name] for name, path in _targets(config).items() if name in record["documents"]}
    updates[_commit_file(config)] = record
    report = atomic_batch(updates, pending_manifest(config))
    _retain(config, audit_enabled=False)
    return {"cycle_id": cycle_id, "commit": report["status"],
            "files": sorted(str(path) for path in updates), "market_archived": market is not None}


def verify_cycle_commit(config: Config) -> dict:
    """Report whether every projection still matches the committed record."""
    try:
        record = _canonical(config) if _canonical_path(config) is not None else read_json(_commit_file(config))
    except FileNotFoundError:
        return {"status": "missing", "cycle_id": None, "mismatched": []}
    except (ValueError, OSError, sqlite3.DatabaseError):
        return {"status": "invalid", "cycle_id": None, "mismatched": []}
    if record is None:
        return {"status": "missing", "cycle_id": None, "mismatched": []}
    if record.get("version") != COMMIT_VERSION:
        return {"status": "invalid", "cycle_id": record.get("cycle_id"), "mismatched": []}
    mismatched = []
    if _canonical_path(config) is not None:
        if _read(_commit_file(config)) != record:
            mismatched.append("commit")
        documents = record.get("documents")
        if (not isinstance(documents, dict) or set(documents) != {name for name, _ in _FILES}
                or not isinstance(record.get("digests"), dict)
                or any(not isinstance(value, dict) or signature(value) != record["digests"].get(name)
                       for name, value in documents.items())
                or not isinstance(record.get("market"), dict)
                or signature(record["market"]) != record.get("market_digest")):
            return {"status": "invalid", "cycle_id": record.get("cycle_id"), "mismatched": []}
        try:
            with MarketCache(_canonical_path(config)) as cache:
                canonical_market = cache.read_cycle(record["cycle_id"])
            if canonical_market is None or signature(canonical_market) != record.get("market_digest"):
                mismatched.append("canonical_market")
        except (KeyError, ValueError, OSError, sqlite3.DatabaseError):
            return {"status": "invalid", "cycle_id": record.get("cycle_id"), "mismatched": []}
    documents = record.get("documents", {})
    digests = record.get("digests", {})
    for name, path in _targets(config).items():
        if name not in documents:
            if _read(path) is not None:
                mismatched.append(name)
            continue
        actual = _read(path)
        if actual is None or signature(actual) != digests.get(name):
            mismatched.append(name)
    if record.get("market_digest") is not None:
        market = None
        if config.market_cache_file is not None and Path(config.market_cache_file).is_file():
            try:
                with MarketCache(config.market_cache_file) as cache:
                    market = cache.read_cycle(record["cycle_id"])
            except (ValueError, OSError, sqlite3.DatabaseError):
                market = None
        if market is None or signature(market) != record["market_digest"]:
            mismatched.append("market")
    return {"status": "drift" if mismatched else "ok", "cycle_id": record["cycle_id"],
            "mismatched": mismatched, "committed_at": record.get("committed_at")}


def repair_cycle_commit(config: Config) -> dict:
    """Restore drifted JSON projections and the archived market snapshot."""
    report = verify_cycle_commit(config)
    if report["status"] in {"missing", "invalid"}:
        return report
    try:
        record = _canonical(config) if _canonical_path(config) is not None else read_json(_commit_file(config))
        if record is None:
            raise ValueError("missing canonical record")
    except (FileNotFoundError, ValueError, OSError, sqlite3.DatabaseError):
        return {"status": "invalid", "cycle_id": None, "mismatched": []}
    restored = []
    for name in report["mismatched"]:
        if name == "commit":
            atomic_json(_commit_file(config), record)
            restored.append(name)
            continue
        if name == "canonical_market":
            continue  # Never rewrite a corrupt canonical database from a projection.
        if name == "market":
            if record.get("market") is not None and config.market_cache_file is not None:
                with MarketCache(config.market_cache_file) as cache:
                    try:
                        if _canonical_path(config) is None:
                            cache.write_cycle(record["cycle_id"], record["market"])
                        else:
                            cache.restore_cycle_projection(record["cycle_id"], record["market"])
                    except ValueError:
                        continue
                restored.append(name)
            continue
        if name in record.get("documents", {}):
            atomic_json(_targets(config)[name], record["documents"][name])
            restored.append(name)
    final = verify_cycle_commit(config)
    final["restored"] = restored
    return final
