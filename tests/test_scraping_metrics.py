"""Offline acquisition integration, durable replay, scheduling and observability."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conftest import write_json, write_profile
from innpred.blotter import Blotter
from innpred.cache import MarketCache
from innpred.config import load
from innpred.http import FetchResult
from innpred.messaging import Envelope
from innpred.sources import discover, fetch_quotes
from innpred.workers import _fresh_market, _stage


def _profile(tmp_path: Path, *, booking: bool = False):
    source = {"provider": "booking_page" if booking else "file", "property_type": "Hotel",
              "latitude": 40.73, "longitude": -73.99, "currency": "USD", "max_guests": 4}
    if booking:
        source.update(url="https://www.booking.com/hotel/us/own.html", respect_robots=True, authorization_confirmed=True,
                      search_url_template="https://www.booking.com/searchresults.html?checkin={checkin}&checkout={checkout}&group_adults={guests}",
                      max_requests=8, max_pages=3, request_delay_seconds=0, retry_attempts=0)
    else:
        source["provider_file"] = "feed.json"
        now = datetime.now(timezone.utc).isoformat()
        write_json(tmp_path / "feed.json", {
            "source": {"property_id": "own", "property_type": "Hotel", "latitude": 40.73, "longitude": -73.99},
            "properties": [{"property_id": "p1", "name": "Near", "url": "https://example.invalid/p1", "property_type": "Hotel",
                            "latitude": 40.731, "longitude": -73.99, "max_guests": 4}],
            "quotes": [{"property_id": "p1", "date": "2030-06-14", "guests": 2, "currency": "USD",
                        "price": 100, "available": True, "max_guests": 4, "retrieved_at": now}],
        })
    profile = write_profile(tmp_path / "profile.toml", source=source,
                            forecast={"guests": 2, "guest_counts": [2, 2], "nights": 2,
                                      "start_date": "2030-06-14"},
                            paths={"blotter_dir": "blotter"})
    return load(profile, once=True)


def _message(recipient: str, payload: dict, cycle: str = "cycle-1") -> Envelope:
    return Envelope("test", recipient, "scrape.result", payload, cycle, "message", datetime.now(timezone.utc).isoformat())


def _pipeline(config, discovery=None, quotes=None):
    horizon, guests = ["2030-06-14", "2030-06-15"], [2, 2]
    discovery = discovery if discovery is not None else discover(config)
    quotes = quotes if quotes is not None else fetch_quotes(config, discovery, horizon, guests)
    context = {"horizon": horizon, "guest_counts": guests,
               "occupancy": {"reservations": 0, "occupied_rooms": 0, "empty_rooms": 10, "guests": 0},
               "discovery": discovery, "quote_result": quotes,
               "acquisition_started_at": datetime.now(timezone.utc).isoformat()}
    return context, _stage("normalizer", config, _message("normalizer", context))[0][2]["market"]


def test_file_pipeline_transactional_replay_and_freshness(tmp_path: Path, monkeypatch):
    config = _profile(tmp_path)
    context, market = _pipeline(config)
    assert market["status"] == "partial"
    assert market["coverage"]["per_night"]["2030-06-15"]["unknown_availability"] == 1
    assert market["scraping_metrics"]["cache_misses"] == 1
    assert market["scraping_metrics"]["extraction_yield"]["quotes"] == 1
    with MarketCache(config.market_cache_file) as cache:
        assert cache.read_cycle("cycle-1") == market
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 1
    monkeypatch.setattr("innpred.market.normalize_market", lambda *args: (_ for _ in ()).throw(AssertionError("recomputed")))
    replay = _stage("normalizer", config, _message("normalizer", context))[0][2]["market"]
    assert replay == market
    hit = _fresh_market(config, context["horizon"], context["guest_counts"])
    assert hit is not None and hit[0] == "cycle-1"
    assert _fresh_market(config, context["horizon"], [1, 2]) is None
    assert _fresh_market(replace(config, radius_km=0.1), context["horizon"], context["guest_counts"]) is None
    assert _fresh_market(replace(config, observation_max_age_seconds=0), context["horizon"], context["guest_counts"]) is None


def test_policy_failure_and_rejection_metrics_are_not_hidden(tmp_path: Path):
    config = _profile(tmp_path)
    discovery = discover(config)
    quotes = fetch_quotes(config, discovery, ["2030-06-14", "2030-06-15"], [2, 2])
    quotes["errors"].append({"stage": "quotes", "code": "rate_limited", "error": "HTTP 429"})
    quotes["coverage"]["http"] = {"requests": 8, "budget": 8, "budget_exhausted": True}
    quotes["coverage"]["quotes_rejected"] = {"parser_missing_tax": 2}
    _, market = _pipeline(config, discovery, quotes)
    assert market["status"] == "partial"
    assert market["coverage"]["complete"] is False
    assert market["acquisition_policy"]["status"] == "rate_limited"
    metrics = market["scraping_metrics"]
    assert metrics["response_categories"] == {"rate_limited": 1}
    assert metrics["requests"] == metrics["request_budget"] == 8
    assert metrics["budget_exhausted"] is True
    assert metrics["parser_failures"] == metrics["rejected_quotes"] == 2
    assert _fresh_market(config, market["horizon"], market["guest_counts"]) is None


def test_rollback_leaves_no_partial_cycle(tmp_path: Path):
    config = _profile(tmp_path)
    with MarketCache(config.market_cache_file) as cache:
        try:
            cache.write_cycle("interrupted", {"quotes": [{"property_id": "missing-fields"}]})
        except ValueError:
            pass
        else:
            raise AssertionError("invalid observation accepted")
        assert cache.read_cycle("interrupted") is None
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 0


def test_live_style_discovery_budget_to_normalization_is_offline(tmp_path: Path):
    config = replace(_profile(tmp_path, booking=True), live_evidence_level="authorized_capture")
    calls = []
    own = {"@type": "Hotel", "name": "Own", "geo": {"latitude": 40.73, "longitude": -73.99}}
    competitor = {"@type": "Hotel", "name": "Near", "url": "https://www.booking.com/hotel/us/near.html",
                  "geo": {"latitude": 40.731, "longitude": -73.99}, "maxGuests": 4,
                  "offers": [{"checkin": day, "checkout": checkout, "guests": 2, "price": 100,
                              "priceCurrency": "USD", "available": True, "maxGuests": 4,
                              "price_semantics": "nightly_room", "tax_included": True, "fees_included": True}
                             for day, checkout in (("2030-06-14", "2030-06-15"), ("2030-06-15", "2030-06-16"))]}

    def fetch(url):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return FetchResult("User-agent: *\nAllow: /\nCrawl-delay: 0\n", url)
        item = own if "/own.html" in url else competitor
        return FetchResult('<script type="application/ld+json">' + json.dumps(item) + '</script>', url)

    discovery = discover(config, fetch)
    quotes = fetch_quotes(config, discovery, ["2030-06-14", "2030-06-15"], [2, 2], fetch)
    _, market = _pipeline(config, discovery, quotes)
    assert market["status"] == "ok"
    assert market["coverage"]["complete"] is False
    assert len(discovery["coverage"]["discovery_dates"]) == 2
    assert len(calls) <= config.max_requests
    assert market["scraping_metrics"]["requests"] == len(calls)
    assert market["scraping_metrics"]["request_budget"] == config.max_requests
    assert all(night["priced_properties"] == 1 for night in market["coverage"]["per_night"].values())
    http = market["coverage"]["quotes"]["http"]
    assert http["status"] == "permitted" and http["reason"] == "policy_allowed"
    assert http["authorization_confirmed"] is True
    assert http["live_evidence_level"] == "authorized_capture"
    assert http["robots_verified"] is True and http["crawl_delay"] == 0
    for night in market["scraping_metrics"]["per_night"].values():
        for key in ("status", "reason", "allowed", "authorization_confirmed", "live_evidence_level",
                    "robots_verified", "robots_rule", "robots_user_agent", "robots_matched_agents",
                    "crawl_delay", "retry_after_header", "retry_after_seconds"):
            assert night[key] == http[key]


def test_supervisor_reuses_fresh_snapshot_when_refresh_deferred(tmp_path: Path, cli_env):
    config = _profile(tmp_path, booking=True)
    now = datetime.now(timezone.utc).isoformat()
    discovery = {"source": {"provider": "booking_page", "property_type": "Hotel"},
                 "candidates": [{"property_id": "p1", "property_type": "Hotel", "distance_km": 1,
                                 "max_guests": 4, "url": "https://www.booking.com/hotel/us/p1.html"}],
                 "coverage": {"complete": False, "http": {"requests": 3, "budget": 8}},
                 "errors": [], "fetched_urls": []}
    quotes = {"quotes": [{"property_id": "p1", "date": "2030-06-14", "checkin": "2030-06-14",
                          "checkout": "2030-06-15", "guests": 2, "currency": "USD", "price": 100,
                          "available": True, "max_guests": 4, "retrieved_at": now}],
              "coverage": {"complete": False, "http": {"requests": 5, "budget": 8}},
              "errors": [], "fetched_urls": []}
    _, original = _pipeline(config, discovery, quotes)
    assert original["status"] == "partial"
    write_json(config.occupancy_file, {"reservations": 4, "occupied_rooms": 3, "empty_rooms": 7, "guests": 5})
    write_json(config.refresh_state_file, {"last_scrape_at": time.time(), "cycle_id": "seed",
                                          "refresh_interval_seconds": config.refresh_interval_seconds})
    completed = subprocess.run([sys.executable, "-m", "innpred", "--profile", str(config.profile), "--once"],
                               cwd=tmp_path, env=cli_env, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    output = json.loads(config.output_file.read_text())
    market = output["market"]
    assert output["occupancy"]["reservations"] == 4
    assert market["status"] == "partial"
    assert market["acquisition"]["source_cycle_id"] == "cycle-1"
    assert market["acquisition"]["cache_reused"] is True
    assert market["scraping_metrics"]["requests"] == 0
    assert market["scraping_metrics"]["cache_hits"] == 1
    assert market["acquisition_policy"]["status"] == "deferred"
    audit = json.loads(config.audit_file.read_text())["records"][-1]
    assert audit["scraping_metrics"]["cache_hits"] == 1
    assert audit["acquisition_policy"]["status"] == "deferred"
    with MarketCache(config.market_cache_file) as cache:
        assert cache.read_cycle(output["cycle_id"]) == market
        assert cache.connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 1
    blotter = Blotter(config.blotter_dir)
    try:
        events = blotter.read(256)
    finally:
        blotter.close()
    assert any(e.get("event") == "scraping.summary" and
               e["detail"]["metrics"]["cache_hits"] == 1 for e in events)


def test_stale_and_invalid_timestamp_cannot_be_reused(tmp_path: Path):
    config = _profile(tmp_path)
    feed = json.loads(config.provider_file.read_text())
    feed["quotes"][0]["retrieved_at"] = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    write_json(config.provider_file, feed)
    context, market = _pipeline(config)
    assert market["status"] == "insufficient_data"
    assert market["scraping_metrics"]["stale_observations"] == 1
    assert _fresh_market(config, context["horizon"], context["guest_counts"]) is None
    feed["quotes"][0]["retrieved_at"] = "2030-01-01T00:00:00"
    write_json(config.provider_file, feed)
    context["discovery"] = discover(config)
    context["quote_result"] = fetch_quotes(config, context["discovery"], context["horizon"], context["guest_counts"])
    invalid = _stage("normalizer", config, _message("normalizer", context, "cycle-invalid"))[0][2]["market"]
    assert invalid["coverage"]["rejected"]["invalid_retrieval_timestamp"] == 1
    assert invalid["status"] == "insufficient_data"
