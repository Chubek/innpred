"""Offline market integrity, provider contract and SQLite replay regressions."""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from innpred.cache import MarketCache, SCHEMA_VERSION
from innpred.config import load
from innpred.market import normalize_market
from innpred.provider import MarketProvider, get_provider, parse_timestamp
from conftest import write_json, write_profile


@pytest.fixture
def setup_market(tmp_path):
    write_json(tmp_path / "feed.json", {})
    path = write_profile(tmp_path / "profile.toml", source={"provider": "file", "provider_file": "feed.json",
                         "property_type": "Hotel", "currency": "USD"},
                         forecast={"nights": 2, "guests": 2, "guest_counts": [2, 2], "start_date": "2030-01-01"})
    config = load(path)
    discovery = {"source": {"property_type": "Hotel"}, "candidates": [
        {"property_id": p, "property_type": "Hotel", "distance_km": 1.0,
         "max_guests": 4, "url": "", "room_type": ""} for p in ("a", "b", "c")],
        "coverage": {}, "errors": [], "fetched_urls": []}
    result = {"quotes": [], "coverage": {"per_night": {"2030-01-02": {"budget_omissions": 2, "request_failures": 1}}},
              "errors": [], "fetched_urls": []}
    return config, discovery, result


def quote(ident="a", day="2030-01-01", **extra):
    return {"property_id": ident, "date": day, "guests": 2, "currency": "USD", "price": 100,
            "available": True, "max_guests": 4, "retrieved_at": datetime.now(timezone.utc).isoformat(), **extra}


def normalize(config, discovery, result):
    return normalize_market(discovery, result, config, ["2030-01-01", "2030-01-02"], [2, 2], {})


@pytest.mark.parametrize("value", ["", "2030-01-01", "2030-01-01T01:00:00", "nonsense", " 2030-01-01T00:00:00Z"])
def test_rejects_invalid_timestamps(value):
    with pytest.raises(ValueError):
        parse_timestamp(value)


def test_timestamp_offsets():
    assert parse_timestamp("2030-01-01T01:00:00+01:00") == parse_timestamp("2030-01-01T00:00:00Z")


def test_stale_and_missing_coverage_are_not_unavailable(setup_market):
    config, discovery, result = setup_market
    old = (datetime.now(timezone.utc) - timedelta(seconds=100)).isoformat()
    result["quotes"] = [quote(), quote("b", retrieved_at=old), quote("c", available=False, price=None),
                        quote("a", day="2030-01-02", available=None)]
    market = normalize(replace(config, observation_max_age_seconds=60), discovery, result)
    first, second = (market["coverage"]["per_night"][day] for day in ("2030-01-01", "2030-01-02"))
    assert market["nights"][0]["count"] == 1
    assert first["stale_observations"] == 1 and first["unavailable_properties"] == 1
    assert first["unknown_availability"] == 1 and first["missing_properties"] == 0
    assert second["unknown_availability"] == 3 and second["missing_properties"] == 2
    assert second["budget_omissions"] == 2 and second["request_failures"] == 1
    assert market["coverage"]["rejected"]["stale_observation"] == 1


def test_normalized_nightly_policy_evidence_and_unknown_availability(setup_market):
    config, discovery, result = setup_market
    evidence = {"status": "rate_limited", "reason": "rate_limited", "allowed": False,
                "authorization_confirmed": True, "live_evidence_level": "live_verified",
                "robots_verified": True, "robots_rule": {"directive": "allow", "path": "/"},
                "robots_user_agent": "*", "robots_matched_agents": ["*"], "crawl_delay": 3,
                "retry_after_header": "120", "retry_after_seconds": 120}
    result["coverage"]["http"] = {**evidence, "requests": 3, "next_request_at": 123}
    for day in ("2030-01-01", "2030-01-02"):
        result["coverage"]["per_night"].setdefault(day, {}).update(evidence)
    market = normalize(config, discovery, result)
    assert market["coverage"]["quotes"]["http"] == {**evidence, "requests": 3}
    for night in market["coverage"]["per_night"].values():
        assert {key: night[key] for key in evidence} == evidence
        assert night["unknown_availability"] == 3
        assert night["unavailable_properties"] == 0


def test_invalid_future_currency_and_rate_plan(setup_market):
    config, discovery, result = setup_market
    result["quotes"] = [quote(retrieved_at="2026-01-01T00:00:00"),
                        quote("b", currency="EUR"),
                        quote("c", retrieved_at="2999-01-01T00:00:00Z"),
                        quote("a", rate_plan="standard"), quote("a", rate_plan="breakfast")]
    market = normalize(config, discovery, result)
    assert market["status"] == "insufficient_data"
    rejected = market["coverage"]["rejected"]
    assert rejected["invalid_retrieval_timestamp"] == 1
    assert rejected["future_retrieval_timestamp"] == 1
    assert rejected["wrong_currency"] == 1
    assert rejected["incomparable_rate_plans"] == 2


def conversion(origin="EUR", target="USD", **extra):
    return {"from": origin, "to": target, "rate": 1.25,
            "as_of": datetime.now(timezone.utc).isoformat(), "source": "operator feed", **extra}


def test_explicit_conversion_provenance_and_archive_key(tmp_path, setup_market):
    config, discovery, result = setup_market
    result["quotes"] = [quote(currency="EUR", price=80)]
    config = replace(config, convert_currencies=True, currency_conversions=(conversion(),))
    market = normalize(config, discovery, result)
    converted = market["quotes"][0]
    assert (converted["currency"], converted["price"], converted["converted"]) == ("USD", 100, True)
    assert market["coverage"]["currencies_seen"] == ["EUR"]
    assert (converted["original_amount"], converted["original_currency"], converted["conversion_rate"],
            converted["conversion_as_of"], converted["conversion_source"]) == (
                80, "EUR", 1.25, config.currency_conversions[0]["as_of"], "operator feed")
    with MarketCache(tmp_path / "conversion.db") as cache:
        cache.write_cycle("first", market)
        changed = {**market, "quotes": [{**converted, "conversion_source": "other declaration"}]}
        cache.write_cycle("second", changed)
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 2
        assert cache.read_cycle("first")["quotes"][0] == converted


def test_conversion_is_opt_in_and_never_indirect(setup_market):
    config, discovery, result = setup_market
    result["quotes"] = [quote(currency="EUR")]
    rates = (conversion(),)
    isolated = normalize(replace(config, currency_conversions=rates), discovery, result)
    assert isolated["coverage"]["rejected"] == {"wrong_currency": 1}
    indirect = (conversion(target="GBP"), conversion(origin="GBP"))
    market = normalize(replace(config, convert_currencies=True, currency_conversions=indirect), discovery, result)
    assert market["coverage"]["rejected"] == {"missing_conversion_rate": 1}
    assert not market["quotes"]


@pytest.mark.parametrize("offset, reason", [(-61, "stale_conversion_rate"), (60, "future_conversion_rate")])
def test_conversion_rate_freshness(setup_market, offset, reason):
    config, discovery, result = setup_market
    result["quotes"] = [quote(currency="EUR")]
    stamp = (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat()
    config = replace(config, convert_currencies=True, observation_max_age_seconds=60,
                     currency_conversions=(conversion(as_of=stamp),))
    market = normalize(config, discovery, result)
    assert market["coverage"]["rejected"] == {reason: 1}
    assert market["status"] == "insufficient_data"


@pytest.mark.parametrize("rates", [
    (conversion(), conversion(rate=2)),
    (conversion(), conversion(origin="USD", target="EUR")),
    (conversion(source=" "),),
    (conversion(as_of="2020-01-01"),),
    (conversion(rate=float("inf")),),
])
def test_invalid_duplicate_or_cyclic_conversion_tables_fail_closed(setup_market, rates):
    config, discovery, result = setup_market
    with pytest.raises(ValueError, match="currency conversion"):
        normalize(replace(config, convert_currencies=True, currency_conversions=rates), discovery, result)


def test_conversion_requires_declared_target(setup_market):
    config, discovery, result = setup_market
    result["quotes"] = [quote(currency="EUR"), quote("b", currency="GBP")]
    market = normalize(replace(config, currency=None, convert_currencies=True,
                               currency_conversions=(conversion(),)), discovery, result)
    assert len(market["quotes"]) == 1
    assert market["coverage"]["rejected"] == {"mixed_currency": 1}
    assert not market["quotes"][0].get("converted", False)


def test_provider_contract():
    provider = get_provider("file")
    assert isinstance(provider, MarketProvider)
    assert provider.capabilities.observation_version == 1
    assert provider.capabilities.coverage == "provider_asserted"
    with pytest.raises(ValueError):
        get_provider("private_api")


def test_cache_history_idempotence_and_conflict(tmp_path, setup_market):
    config, discovery, result = setup_market
    result["quotes"] = [quote()]
    snapshot = normalize(config, discovery, result)
    path = tmp_path / "cache.sqlite3"
    with MarketCache(path) as cache:
        assert cache.connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert cache.write_cycle("cycle-1", snapshot)
        assert not cache.write_cycle("cycle-1", snapshot)
        assert cache.read_cycle("cycle-1") == snapshot
        with pytest.raises(ValueError, match="conflicting replay"):
            cache.write_cycle("cycle-1", {**snapshot, "status": "changed"})
        assert cache.write_cycle("cycle-2", snapshot)
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 1
        assert cache.connection.execute("SELECT count(*) FROM cycle_observations").fetchone()[0] == 2
        equivalent = {**snapshot, "quotes": [{**snapshot["quotes"][0],
                      "retrieved_at": parse_timestamp(snapshot["quotes"][0]["retrieved_at"]).isoformat().replace("+00:00", "Z")}]}
        assert cache.write_cycle("cycle-equivalent", equivalent)
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 1
        changed = {**snapshot, "quotes": [{**snapshot["quotes"][0], "rate_plan": "refundable"}]}
        assert cache.write_cycle("cycle-3", changed)
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 2
    with MarketCache(path) as reopened:
        assert reopened.read_cycle("cycle-1") == snapshot


def test_cache_transaction_rollback_and_schema_guard(tmp_path, setup_market):
    config, discovery, result = setup_market
    result["quotes"] = [quote()]
    snapshot = normalize(config, discovery, result)
    snapshot["quotes"].append({"property_id": "broken"})
    path = tmp_path / "cache.sqlite3"
    with MarketCache(path) as cache:
        with pytest.raises(ValueError):
            cache.write_cycle("bad", snapshot)
        assert cache.read_cycle("bad") is None
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version=999")
    connection.close()
    with pytest.raises(ValueError, match="unsupported cache schema"):
        MarketCache(path)


def test_registry_expiry_and_older_update(tmp_path):
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    with MarketCache(tmp_path / "registry.sqlite3") as cache:
        cache.put_property({"property_id": "a", "name": "new"}, now.isoformat(), {"name": "direct"})
        cache.put_property({"property_id": "a", "name": "old"}, (now - timedelta(days=1)).isoformat())
        assert cache.get_properties(60, now=now)[0]["name"] == "new"
        assert cache.get_properties(60, now=now + timedelta(seconds=61)) == []
        assert cache.get_properties(60, now=now - timedelta(seconds=1)) == []
