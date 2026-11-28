"""Canonical records share a transaction with the market archive."""
from __future__ import annotations

import sqlite3

import pytest

from innpred.cache import MarketCache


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
