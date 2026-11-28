"""One recoverable commit record for a cycle's forecast, model, audit and cache.

The individual JSON files are still written by their owning workers.  At the end
of an audited cycle the supervisor stages all of them, plus a self-contained
commit record, through :func:`innpred.util.atomic_batch`.  A crash between
renames is completed on the next start, and ``--verify`` / ``--repair`` compare
or restore every projection from the record.  The SQLite archive remains a
separate durable store; this record makes the *combination* observable.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .cache import MarketCache
from .config import Config
from .util import atomic_batch, atomic_json, read_json, recover_batch, signature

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


def commit_cycle(config: Config, cycle_id: str) -> dict:
    """Write an atomic commit record and re-commit the projections with it."""
    recover_batch(pending_manifest(config))
    documents: dict[str, dict] = {}
    for name, path in _targets(config).items():
        value = _read_document(path)
        if value is not None:
            documents[name] = value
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
    updates = {path: documents[name] for name, path in _targets(config).items() if name in documents}
    updates[_commit_file(config)] = record
    report = atomic_batch(updates, pending_manifest(config))
    return {"cycle_id": cycle_id, "commit": report["status"],
            "files": sorted(str(path) for path in updates), "market_archived": market is not None}


def verify_cycle_commit(config: Config) -> dict:
    """Report whether every projection still matches the committed record."""
    try:
        record = read_json(_commit_file(config))
    except FileNotFoundError:
        return {"status": "missing", "cycle_id": None, "mismatched": []}
    except (ValueError, OSError):
        return {"status": "invalid", "cycle_id": None, "mismatched": []}
    if record.get("version") != COMMIT_VERSION:
        return {"status": "invalid", "cycle_id": record.get("cycle_id"), "mismatched": []}
    mismatched = []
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
            except (ValueError, OSError):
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
        record = read_json(_commit_file(config))
    except (FileNotFoundError, ValueError, OSError):
        return {"status": "invalid", "cycle_id": None, "mismatched": []}
    restored = []
    for name in report["mismatched"]:
        if name == "market":
            if record.get("market") is not None and config.market_cache_file is not None:
                with MarketCache(config.market_cache_file) as cache:
                    cache.write_cycle(record["cycle_id"], record["market"])
                restored.append(name)
            continue
        if name in record.get("documents", {}):
            atomic_json(_targets(config)[name], record["documents"][name])
            restored.append(name)
    final = verify_cycle_commit(config)
    final["restored"] = restored
    return final
