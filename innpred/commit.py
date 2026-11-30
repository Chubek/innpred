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


def _valid_record(record: object, *, canonical: bool = False) -> bool:
    """Check the self-contained record before trusting it as a repair source."""
    if not isinstance(record, dict) or record.get("version") != COMMIT_VERSION:
        return False
    if not isinstance(record.get("cycle_id"), str) or not record["cycle_id"].strip():
        return False
    documents, digests = record.get("documents"), record.get("digests")
    names = {name for name, _ in _FILES}
    if (not isinstance(documents, dict) or not isinstance(digests, dict)
            or set(documents) != set(digests) or not set(documents) <= names
            or (canonical and set(documents) != names)):
        return False
    try:
        if any(not isinstance(value, dict) or signature(value) != digests[name]
               for name, value in documents.items()):
            return False
        market = record.get("market")
        return ((market is None and record.get("market_digest") is None and not canonical)
                or (isinstance(market, dict) and signature(market) == record.get("market_digest")))
    except (TypeError, ValueError):
        return False


def _canonical_row(config: Config) -> tuple[str, object] | None:
    path = _canonical_path(config)
    if path is None or not Path(path).is_file():
        return None
    with MarketCache(path) as cache:
        row = cache.connection.execute(
            "SELECT cycle_id, record_json FROM canonical_outputs ORDER BY rowid DESC LIMIT 1").fetchone()
    if row is None:
        return None
    import json
    try:
        return row[0], json.loads(row[1])
    except (ValueError, TypeError):
        return row[0], None


def _authority(config: Config) -> tuple[dict | None, list[str], str | None]:
    """Prefer a valid canonical row; use a matching commit copy only if damaged.

    If both copies are valid but disagree, neither can safely adjudicate the
    other: report a conflict rather than silently overwriting either one.
    """
    canonical = _canonical_path(config) is not None
    projection = _read(_commit_file(config))
    if not canonical:
        if projection is None:
            return None, [], "invalid" if _commit_file(config).exists() else "missing"
        return (projection, [], None) if _valid_record(projection) else (None, [], "invalid")
    row = _canonical_row(config)
    if row is None:
        # With no newer row to contradict it, the validated latest commit copy
        # identifies the missing row. A newer canonical row always wins below.
        if _valid_record(projection, canonical=True):
            return projection, ["canonical"], None
        return None, [], "missing"
    cycle_id, record = row
    row_valid = _valid_record(record, canonical=True) and record["cycle_id"] == cycle_id
    copy_valid = (_valid_record(projection, canonical=True)
                  and projection["cycle_id"] == cycle_id)
    if row_valid:
        if copy_valid and record != projection:
            return None, ["canonical", "commit"], "conflict"
        # A valid newer canonical row and an older JSON copy is a normal crash
        # between the SQLite commit and the projection batch.
        if (_valid_record(projection, canonical=True) and projection["cycle_id"] != cycle_id
                and isinstance(projection.get("committed_at"), str)
                and isinstance(record.get("committed_at"), str)
                and projection["committed_at"] > record["committed_at"]):
            return None, ["canonical", "commit"], "conflict"
        return record, ([] if projection == record else ["commit"]), None
    if copy_valid:
        return projection, ["canonical"], None
    return None, ["canonical"], "invalid"


def verify_cycle_commit(config: Config) -> dict:
    """Check the canonical row, archived snapshot and all JSON projections."""
    try:
        record, mismatched, error = _authority(config)
        if error:
            return {"status": error, "cycle_id": None, "mismatched": mismatched}
        assert record is not None
        canonical_path = _canonical_path(config)
        if canonical_path is not None:
            if not Path(canonical_path).is_file():
                mismatched.append("canonical_market")
            else:
                with MarketCache(canonical_path) as cache:
                    if not cache.cycle_projection_matches(record["cycle_id"], record["market"]):
                        mismatched.append("canonical_market")
        documents, digests = record["documents"], record["digests"]
        for name, path in _targets(config).items():
            actual = _read(path)
            if name not in documents:
                if actual is not None:
                    mismatched.append(name)
            elif actual is None or signature(actual) != digests[name]:
                mismatched.append(name)
        if record["market"] is not None:
            if config.market_cache_file is None or not Path(config.market_cache_file).is_file():
                mismatched.append("market")
            else:
                with MarketCache(config.market_cache_file) as cache:
                    if not cache.cycle_projection_matches(record["cycle_id"], record["market"]):
                        mismatched.append("market")
        return {"status": "drift" if mismatched else "ok", "cycle_id": record["cycle_id"],
                "mismatched": mismatched, "committed_at": record.get("committed_at")}
    except (KeyError, TypeError, ValueError, OSError, sqlite3.DatabaseError):
        return {"status": "invalid", "cycle_id": None, "mismatched": []}


def repair_cycle_commit(config: Config) -> dict:
    """Rebuild drift from one validated record; refuse ambiguous authorities.

    SQLite updates, cache updates, the recoverable JSON batch, cursor commits
    and worker side effects remain separate transactions. Readers can observe
    intermediate generations or a crash can require another repair.
    """
    report = verify_cycle_commit(config)
    if report["status"] not in {"ok", "drift"}:
        return report
    try:
        record, _, error = _authority(config)
        if error or record is None:
            return {"status": error or "invalid", "cycle_id": None, "mismatched": []}
        restored = []
        if "canonical" in report["mismatched"]:
            with MarketCache(_canonical_path(config)) as cache:
                cache.restore_canonical_record(record["cycle_id"], record)
            restored.append("canonical")
        if "canonical_market" in report["mismatched"]:
            with MarketCache(_canonical_path(config)) as cache:
                cache.restore_cycle_projection(record["cycle_id"], record["market"], canonical_record=record)
            restored.append("canonical_market")
        if "market" in report["mismatched"] and config.market_cache_file is not None:
            with MarketCache(config.market_cache_file) as cache:
                # The canonical and market paths may identify the same database.
                same = (_canonical_path(config) is not None
                        and Path(config.market_cache_file).resolve() == Path(_canonical_path(config)).resolve())
                cache.restore_cycle_projection(record["cycle_id"], record["market"],
                                               canonical_record=record if same else None)
            restored.append("market")
        updates = {}
        for name in report["mismatched"]:
            if name == "commit":
                updates[_commit_file(config)] = record
                restored.append(name)
            elif name in record["documents"]:
                updates[_targets(config)[name]] = record["documents"][name]
                restored.append(name)
        if updates:
            atomic_batch(updates, pending_manifest(config))
        final = verify_cycle_commit(config)
        final["restored"] = restored
        return final
    except (KeyError, TypeError, ValueError, OSError, sqlite3.DatabaseError):
        return {"status": "invalid", "cycle_id": record.get("cycle_id") if record else None,
                "mismatched": report["mismatched"], "restored": restored}
