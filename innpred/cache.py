"""Transactional SQLite archive of versioned market snapshots and registry metadata.

A cycle ID is immutable: identical replay is a no-op and conflicting replay is
an error. Snapshots and all derived rows commit together, so readers never see a
partially written cycle. Each process should open its own MarketCache instance.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .provider import OBSERVATION_VERSION, parse_timestamp

SCHEMA_VERSION = 2


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MarketCache:
    def __init__(self, path: str | Path):
        if path is None:
            raise ValueError("cache path is required")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.path), timeout=30)
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=30000")
        try:
            self._migrate()
        except BaseException:
            self.connection.close()
            raise

    def __enter__(self) -> MarketCache:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def _migrate(self) -> None:
        # Serialize schema checks and migration across competing workers.
        con = self.connection
        con.execute("BEGIN IMMEDIATE")
        try:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError(f"unsupported cache schema version {version}")
            if version == 0:
                statements = (
                    "CREATE TABLE properties (property_id TEXT PRIMARY KEY, record_json TEXT NOT NULL, verified_at TEXT NOT NULL, provenance_json TEXT NOT NULL)",
                    "CREATE INDEX properties_verified ON properties(verified_at)",
                    "CREATE TABLE cycles (cycle_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, snapshot_hash TEXT NOT NULL, snapshot_json TEXT NOT NULL, observation_version INTEGER NOT NULL)",
                    "CREATE INDEX cycles_created ON cycles(created_at)",
                    "CREATE TABLE observations (observation_id INTEGER PRIMARY KEY, semantic_key TEXT NOT NULL UNIQUE, property_id TEXT NOT NULL, checkin TEXT NOT NULL, checkout TEXT NOT NULL, guests INTEGER NOT NULL, currency TEXT NOT NULL, retrieved_at TEXT NOT NULL, record_json TEXT NOT NULL)",
                    "CREATE INDEX observations_property_date ON observations(property_id, checkin, checkout)",
                    "CREATE INDEX observations_retrieved ON observations(retrieved_at)",
                    "CREATE TABLE cycle_observations (cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id), observation_id INTEGER NOT NULL REFERENCES observations(observation_id), PRIMARY KEY(cycle_id, observation_id))",
                    "CREATE TABLE provenance (observation_id INTEGER PRIMARY KEY REFERENCES observations(observation_id), parser_version TEXT, provenance_json TEXT NOT NULL)",
                    "CREATE TABLE coverage (cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id), stay_date TEXT NOT NULL, record_json TEXT NOT NULL, PRIMARY KEY(cycle_id, stay_date))",
                    "CREATE INDEX coverage_date ON coverage(stay_date)",
                )
                for sql in statements:
                    con.execute(sql)
                con.execute("PRAGMA user_version=1")
                version = 1
            if version == 1:
                con.execute("CREATE TABLE canonical_outputs (cycle_id TEXT PRIMARY KEY REFERENCES cycles(cycle_id), record_json TEXT NOT NULL)")
                con.execute("PRAGMA user_version=2")
                version = 2
            if version != SCHEMA_VERSION:
                raise ValueError(f"no migration for cache schema version {version}")
            con.commit()
        except BaseException:
            con.rollback()
            raise

    def write_cycle(self, cycle_id: str, snapshot: dict) -> bool:
        """Atomically archive a complete snapshot; return False for identical replay."""
        if not isinstance(cycle_id, str) or not cycle_id.strip():
            raise ValueError("cycle_id must be a nonempty string")
        if not isinstance(snapshot, dict):
            raise ValueError("snapshot must be an object")
        con = self.connection
        con.execute("BEGIN IMMEDIATE")
        try:
            inserted = self._write_cycle(cycle_id, snapshot)
            con.commit()
            return inserted
        except BaseException:
            con.rollback()
            raise

    def _write_cycle(self, cycle_id: str, snapshot: dict) -> bool:
        document = _json(snapshot)
        digest = hashlib.sha256(document.encode("utf-8")).hexdigest()
        con = self.connection
        previous = con.execute("SELECT snapshot_hash FROM cycles WHERE cycle_id=?", (cycle_id,)).fetchone()
        if previous:
            if previous[0] != digest:
                raise ValueError("conflicting replay for existing cycle")
            return False
        con.execute("INSERT INTO cycles VALUES (?,?,?,?,?)", (cycle_id, _now(), digest, document, OBSERVATION_VERSION))
        for quote in snapshot.get("quotes", []):
            self._insert_observation(cycle_id, quote)
        for day, coverage in snapshot.get("coverage", {}).get("per_night", {}).items():
            con.execute("INSERT INTO coverage VALUES (?,?,?)", (cycle_id, day, _json(coverage)))
        return True

    def write_canonical(self, cycle_id: str, snapshot: dict, record: dict) -> bool:
        """Commit snapshot and output record together; conflicting replays fail."""
        if not isinstance(cycle_id, str) or not cycle_id.strip():
            raise ValueError("cycle_id must be a nonempty string")
        if not isinstance(snapshot, dict) or not isinstance(record, dict):
            raise ValueError("snapshot and record must be objects")
        encoded = _json(record)
        con = self.connection
        con.execute("BEGIN IMMEDIATE")
        try:
            self._write_cycle(cycle_id, snapshot)
            previous = con.execute("SELECT record_json FROM canonical_outputs WHERE cycle_id=?", (cycle_id,)).fetchone()
            if previous:
                if previous[0] != encoded:
                    raise ValueError("conflicting canonical replay for existing cycle")
                con.commit()
                return False
            con.execute("INSERT INTO canonical_outputs VALUES (?,?)", (cycle_id, encoded))
            con.commit()
            return True
        except BaseException:
            con.rollback()
            raise

    def restore_cycle_projection(self, cycle_id: str, snapshot: dict, *, canonical_record: dict | None = None) -> None:
        """Restore one archive row and its derived rows in a single transaction.

        A canonical cycle may only be restored from its unchanged canonical
        record. Shared observations and their provenance are never deleted.
        """
        if not isinstance(cycle_id, str) or not cycle_id.strip() or not isinstance(snapshot, dict):
            raise ValueError("cycle_id and snapshot are required")
        con = self.connection
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute("SELECT record_json FROM canonical_outputs WHERE cycle_id=?", (cycle_id,)).fetchone()
            if row and (canonical_record is None or json.loads(row[0]) != canonical_record
                        or canonical_record.get("market") != snapshot):
                raise ValueError("cannot replace a canonical cycle without its authoritative record")
            con.execute("DELETE FROM cycle_observations WHERE cycle_id=?", (cycle_id,))
            con.execute("DELETE FROM coverage WHERE cycle_id=?", (cycle_id,))
            document = _json(snapshot)
            digest = hashlib.sha256(document.encode("utf-8")).hexdigest()
            if con.execute("SELECT 1 FROM cycles WHERE cycle_id=?", (cycle_id,)).fetchone():
                con.execute("UPDATE cycles SET snapshot_hash=?, snapshot_json=?, observation_version=? WHERE cycle_id=?",
                            (digest, document, OBSERVATION_VERSION, cycle_id))
            else:
                con.execute("INSERT INTO cycles VALUES (?,?,?,?,?)", (cycle_id, _now(), digest, document, OBSERVATION_VERSION))
            for quote in snapshot.get("quotes", []):
                self._insert_observation(cycle_id, quote)
            for day, coverage in snapshot.get("coverage", {}).get("per_night", {}).items():
                con.execute("INSERT INTO coverage VALUES (?,?,?)", (cycle_id, day, _json(coverage)))
            con.commit()
        except BaseException:
            con.rollback()
            raise

    def cycle_projection_matches(self, cycle_id: str, snapshot: dict) -> bool:
        """Check snapshot, stored hash, observation links and per-night coverage."""
        con = self.connection
        row = con.execute("SELECT snapshot_hash, snapshot_json, observation_version FROM cycles WHERE cycle_id=?", (cycle_id,)).fetchone()
        if row is None:
            return False
        try:
            if json.loads(row[1]) != snapshot or row[0] != _digest(snapshot) or row[2] != OBSERVATION_VERSION:
                return False
            expected_coverage = snapshot.get("coverage", {}).get("per_night", {})
            actual_coverage = {day: json.loads(value) for day, value in con.execute(
                "SELECT stay_date, record_json FROM coverage WHERE cycle_id=?", (cycle_id,))}
            if expected_coverage != actual_coverage:
                return False
            expected_keys = set()
            for quote in snapshot.get("quotes", []):
                required = ("property_id", "checkin", "checkout", "guests", "currency", "retrieved_at")
                fields = (*required, "room_type", "max_guests", "rate_plan", "refundable", "breakfast_included",
                          "tax_included", "mandatory_fees", "price_semantics", "available", "price",
                          "conversion", "converted", "original_amount", "original_currency", "conversion_rate",
                          "conversion_as_of", "conversion_source")
                key_data = {field: quote.get(field) for field in fields}
                key_data["retrieved_at"] = parse_timestamp(quote["retrieved_at"]).isoformat()
                expected_keys.add(_digest(key_data))
            actual_keys = {row[0] for row in con.execute(
                "SELECT o.semantic_key FROM observations o JOIN cycle_observations c USING(observation_id) WHERE c.cycle_id=?", (cycle_id,))}
            return expected_keys == actual_keys
        except (TypeError, ValueError, KeyError, AttributeError):
            return False

    def restore_canonical_record(self, cycle_id: str, record: dict) -> None:
        """Restore a canonical row from a caller-validated authoritative copy.

        Snapshot and record are written together if both rows are missing.
        Existing snapshots are checked or repaired separately by the caller.
        """
        if not isinstance(record, dict) or record.get("cycle_id") != cycle_id:
            raise ValueError("canonical record cycle mismatch")
        con = self.connection
        con.execute("BEGIN IMMEDIATE")
        try:
            if not con.execute("SELECT 1 FROM cycles WHERE cycle_id=?", (cycle_id,)).fetchone():
                self._write_cycle(cycle_id, record["market"])
            con.execute("INSERT INTO canonical_outputs VALUES (?,?) ON CONFLICT(cycle_id) "
                        "DO UPDATE SET record_json=excluded.record_json", (cycle_id, _json(record)))
            con.commit()
        except BaseException:
            con.rollback()
            raise

    def read_canonical(self, cycle_id: str | None = None) -> dict | None:
        """Read the requested, or most recently committed, canonical record."""
        if cycle_id is None:
            row = self.connection.execute("SELECT record_json FROM canonical_outputs ORDER BY rowid DESC LIMIT 1").fetchone()
        else:
            row = self.connection.execute("SELECT record_json FROM canonical_outputs WHERE cycle_id=?", (cycle_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _insert_observation(self, cycle_id: str, quote: dict) -> None:
        required = ("property_id", "checkin", "checkout", "guests", "currency", "retrieved_at")
        if not isinstance(quote, dict) or any(quote.get(key) in (None, "") for key in required):
            raise ValueError("observation missing semantic key fields")
        timestamp = parse_timestamp(quote["retrieved_at"]).isoformat()
        if (not isinstance(quote["property_id"], str) or not quote["property_id"].strip()
                or type(quote["guests"]) is not int or quote["guests"] < 1
                or not isinstance(quote["currency"], str) or not re.fullmatch(r"[A-Z]{3}", quote["currency"])):
            raise ValueError("invalid observation identity, party size or currency")
        # Semantic key includes stay, occupancy, currency, time and all supported
        # room/rate characteristics; differing prices/statuses are never overwritten.
        fields = (*required, "room_type", "max_guests", "rate_plan", "refundable", "breakfast_included",
                  "tax_included", "mandatory_fees", "price_semantics", "available", "price",
                  "conversion", "converted", "original_amount", "original_currency", "conversion_rate",
                  "conversion_as_of", "conversion_source")
        key_data = {field: quote.get(field) for field in fields}
        key_data["retrieved_at"] = timestamp
        key = _digest(key_data)
        con = self.connection
        con.execute("INSERT OR IGNORE INTO observations (semantic_key, property_id, checkin, checkout, guests, currency, retrieved_at, record_json) VALUES (?,?,?,?,?,?,?,?)",
                    (key, *(quote[field] for field in required[:-1]), timestamp, _json(quote)))
        row_id = con.execute("SELECT observation_id FROM observations WHERE semantic_key=?", (key,)).fetchone()[0]
        con.execute("INSERT OR IGNORE INTO cycle_observations VALUES (?,?)", (cycle_id, row_id))
        con.execute("INSERT OR IGNORE INTO provenance VALUES (?,?,?)", (row_id, quote.get("parser_version"),
                    _json({"provenance": quote.get("provenance"), "timestamp_source": quote.get("timestamp_source"),
                           "retrieved_at_source": quote.get("retrieved_at_source"),
                           "observed_at": quote.get("observed_at"), "ingested_at": quote.get("ingested_at"),
                           "timestamp_is_observation": quote.get("timestamp_is_observation")})))

    def read_cycle(self, cycle_id: str) -> dict | None:
        row = self.connection.execute("SELECT snapshot_json FROM cycles WHERE cycle_id=?", (cycle_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def put_property(self, record: dict, verified_at: str, provenance: dict | None = None) -> None:
        """Store verified registry metadata; older writes cannot replace newer ones."""
        if not isinstance(record, dict) or not isinstance(record.get("property_id"), str) or not record["property_id"]:
            raise ValueError("property requires a canonical property_id")
        stamp = parse_timestamp(verified_at).isoformat()
        with self.connection:
            self.connection.execute(
                "INSERT INTO properties VALUES (?,?,?,?) ON CONFLICT(property_id) DO UPDATE SET record_json=excluded.record_json, verified_at=excluded.verified_at, provenance_json=excluded.provenance_json WHERE excluded.verified_at >= properties.verified_at",
                (record["property_id"], _json(record), stamp, _json(provenance or {})))

    def prune(self, retention_seconds: float, *, now: datetime | None = None) -> dict:
        """Delete complete cycles older than the retention window, transactionally.

        The registry is deliberately not pruned here: its freshness is governed
        by ``registry_freshness_seconds`` at read time.  Only whole cycles and
        observations no longer referenced by any retained cycle are removed.
        """
        if (isinstance(retention_seconds, bool) or not isinstance(retention_seconds, (int, float))
                or not math.isfinite(retention_seconds) or retention_seconds <= 0):
            raise ValueError("retention_seconds must be a finite positive number")
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        cutoff = (moment.astimezone(timezone.utc) - timedelta(seconds=float(retention_seconds))).isoformat()
        con = self.connection
        con.execute("BEGIN IMMEDIATE")
        try:
            old = [row[0] for row in con.execute(
                "SELECT cycle_id FROM cycles WHERE created_at < ?", (cutoff,))]
            for cycle_id in old:
                con.execute("DELETE FROM canonical_outputs WHERE cycle_id=?", (cycle_id,))
                con.execute("DELETE FROM cycle_observations WHERE cycle_id=?", (cycle_id,))
                con.execute("DELETE FROM coverage WHERE cycle_id=?", (cycle_id,))
                con.execute("DELETE FROM cycles WHERE cycle_id=?", (cycle_id,))
            con.execute("DELETE FROM provenance WHERE observation_id NOT IN "
                        "(SELECT observation_id FROM cycle_observations)")
            removed_observations = con.execute(
                "DELETE FROM observations WHERE observation_id NOT IN "
                "(SELECT observation_id FROM cycle_observations)").rowcount
            con.commit()
        except BaseException:
            con.rollback()
            raise
        return {"cutoff": cutoff, "removed_cycles": len(old),
                "removed_observations": max(0, removed_observations)}

    def get_properties(self, max_age_seconds: float, *, now: datetime | None = None) -> list[dict]:
        """Return only metadata verified within max_age_seconds, never future records."""
        if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, (int, float)) or not 0 <= max_age_seconds < float("inf"):
            raise ValueError("max_age_seconds must be finite and nonnegative")
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        result = []
        for record, verified, provenance in self.connection.execute("SELECT record_json, verified_at, provenance_json FROM properties ORDER BY property_id"):
            age = (moment - parse_timestamp(verified)).total_seconds()
            if 0 <= age <= max_age_seconds:
                result.append({**json.loads(record), "verified_at": verified, "provenance": json.loads(provenance)})
        return result
