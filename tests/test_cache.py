"""Canonical records share a transaction with the market archive."""
from __future__ import annotations

import sqlite3

import pytest

from innpred.cache import MarketCache


def test_projection_restore_keeps_other_cycles_and_unreferenced_observations(tmp_path):
    quote = {"property_id": "p", "checkin": "2030-01-01", "checkout": "2030-01-02",
             "guests": 2, "currency": "USD", "retrieved_at": "2029-12-01T00:00:00Z", "price": 20}
    snapshot = {"quotes": [quote], "coverage": {"per_night": {"2030-01-01": {"priced": 1}}}}
    with MarketCache(tmp_path / "archive.db") as cache:
        cache.write_cycle("c1", snapshot)
        cache.write_cycle("c2", snapshot)
        cache.connection.execute("UPDATE coverage SET record_json='{}' WHERE cycle_id='c1'")
        cache.connection.commit()
        assert not cache.cycle_projection_matches("c1", snapshot)
        assert cache.cycle_projection_matches("c2", snapshot)
        cache.restore_cycle_projection("c1", {"quotes": [], "coverage": {"per_night": {}}})
        assert cache.cycle_projection_matches("c2", snapshot)
        cache.restore_cycle_projection("c1", snapshot)
        assert cache.cycle_projection_matches("c1", snapshot)
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 1


def test_canonical_transaction_rollback_replay_and_prune(tmp_path):
    with MarketCache(tmp_path / "canonical.db") as cache:
        cache.connection.execute("CREATE TRIGGER reject_record BEFORE INSERT ON canonical_outputs BEGIN SELECT RAISE(ABORT, 'injected'); END")
        cache.connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            cache.write_canonical("c1", {"quotes": []}, {"cycle_id": "c1"})
        assert cache.read_cycle("c1") is None
        cache.connection.execute("DROP TRIGGER reject_record")
        cache.connection.commit()
        assert cache.write_canonical("c1", {"quotes": []}, {"cycle_id": "c1"})
        assert not cache.write_canonical("c1", {"quotes": []}, {"cycle_id": "c1"})
        with pytest.raises(ValueError, match="conflicting canonical"):
            cache.write_canonical("c1", {"quotes": []}, {"cycle_id": "other"})
        assert cache.read_canonical() == {"cycle_id": "c1"}
        cache.connection.execute("UPDATE cycles SET created_at='2000-01-01T00:00:00+00:00'")
        cache.connection.commit()
        assert cache.prune(86400)["removed_cycles"] == 1
        assert cache.read_canonical() is None
