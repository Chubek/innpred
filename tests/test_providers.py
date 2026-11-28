"""Authorized file/script feeds, bookings pages, URL templates and robots fail-closed."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from innpred.config import load
from innpred.market import normalize_market
from innpred.sources import discover, fetch_quotes

from conftest import write_json, write_profile


def _jsonld(value: dict) -> str:
    return '<script type="application/ld+json">' + json.dumps(value) + "</script>"


def _offline_feed() -> dict:
    return {
        "source": {"name": "Fixture", "property_id": "own", "property_type": "Hotel",
                   "latitude": 40.7300, "longitude": -73.9900},
        "coverage": {"complete": False, "note": "fixture"},
        "properties": [
            {"property_id": "own", "name": "Own", "property_type": "Hotel",
             "latitude": 40.7300, "longitude": -73.9900, "max_guests": 4},
            {"property_id": "p1", "name": "One", "url": "https://example.invalid/one",
             "property_type": "Hotel", "latitude": 40.7310, "longitude": -73.9900, "max_guests": 4},
            {"property_id": "p2", "name": "Two", "url": "https://example.invalid/two",
             "property_type": "hotel", "latitude": 40.7320, "longitude": -73.9900, "max_guests": 4},
            {"property_id": "p3", "name": "Hostel", "property_type": "Hostel",
             "latitude": 40.7310, "longitude": -73.9900, "max_guests": 4},
            {"property_id": "p4", "name": "Far", "property_type": "Hotel",
             "latitude": 41.0000, "longitude": -73.9900, "max_guests": 4},
            {"property_id": "p5", "name": "Tiny", "property_type": "Hotel",
             "latitude": 40.7330, "longitude": -73.9900, "max_guests": 1},
            {"property_id": "p6", "name": "No location", "property_type": "Hotel", "max_guests": 4},
        ],
        "quotes": [
            {"property_id": "p1", "date": "2030-06-14", "guests": 2, "currency": "USD",
             "price": 100.0, "available": True, "max_guests": 4, "room_type": "Standard"},
            {"property_id": "p2", "date": "2030-06-14", "guests": 2, "currency": "USD",
             "price": 200.0, "available": True, "max_guests": 4, "room_type": "Standard"},
            {"property_id": "p5", "date": "2030-06-14", "guests": 2, "currency": "USD",
             "price": 50.0, "available": True, "max_guests": 1},
            {"property_id": "p1", "date": "2030-06-14", "guests": 2, "currency": "USD",
             "price": 60.0, "available": True, "max_guests": 1},
            {"property_id": "p1", "date": "2030-06-14", "guests": 2, "currency": "USD",
             "price": 70.0, "available": True, "max_guests": "many"},
            {"property_id": "p3", "date": "2030-06-14", "guests": 2, "currency": "USD",
             "price": 10.0, "available": True, "max_guests": 4},
            {"property_id": "p4", "date": "2030-06-14", "guests": 2, "currency": "USD",
             "price": 10.0, "available": True, "max_guests": 4},
            {"property_id": "p1", "date": "2030-06-15", "guests": 3, "currency": "USD",
             "price": 150.0, "available": True, "max_guests": 4},
            {"property_id": "p2", "date": "2030-06-15", "guests": 3, "currency": "EUR",
             "price": 180.0, "available": True, "max_guests": 4},
            {"property_id": "p1", "date": "2030-06-15", "guests": 2, "currency": "USD",
             "price": 120.0, "available": True, "max_guests": 4},
            {"property_id": "p2", "date": "2030-06-30", "guests": 3, "currency": "USD",
             "price": 180.0, "available": True, "max_guests": 4},
            {"property_id": "p1", "checkin": "2030-06-15", "checkout": "2030-06-17",
             "guests": 3, "currency": "USD", "price": 150.0, "available": True, "max_guests": 4},
            {"property_id": "p2", "date": "2030-06-15", "guests": 3, "currency": "USD",
             "price": 180.0, "max_guests": 4},
            {"property_id": "p1", "date": "2030-06-15", "guests": 3, "currency": "USD",
             "price": 140.0, "max_guests": 4},
        ],
    }


def _file_profile(tmp_path: Path, feed: dict) -> Path:
    write_json(tmp_path / "feed.json", feed)
    return write_profile(
        tmp_path / "profile.toml",
        source={"provider": "file", "provider_file": "feed.json", "property_type": "Hotel",
                "latitude": 40.73, "longitude": -73.99, "radius_km": 5.0, "currency": "USD",
                "max_guests": 4},
        forecast={"guests": 2, "guest_counts": [2, 3], "nights": 2, "start_date": "2030-06-14"},
        paths={"blotter_dir": "blotter"},
    )


def test_file_provider_and_market_filters_without_network(tmp_path: Path):
    config = load(_file_profile(tmp_path, _offline_feed()))

    def forbidden_fetch(url: str):
        raise AssertionError(f"file provider attempted network access: {url}")

    discovery = discover(config, forbidden_fetch)
    assert not discovery["errors"]
    assert {candidate["property_id"] for candidate in discovery["candidates"]} == {"p1", "p2"}
    assert discovery["fetched_urls"] == []
    assert discovery["coverage"]["properties_rejected"]["own_property"] == 1
    assert discovery["coverage"]["properties_rejected"]["type_mismatch"] == 1
    assert discovery["coverage"]["properties_rejected"]["outside_radius"] == 1
    assert discovery["coverage"]["properties_rejected"]["insufficient_capacity"] == 1
    discovery["candidates"].extend([
        {"property_id": "bad-type", "property_type": "Hostel", "distance_km": 1.0,
         "max_guests": 4, "url": ""},
        {"property_id": "bad-distance", "property_type": "Hotel", "distance_km": "1",
         "max_guests": 4, "url": ""},
    ])

    horizon = ["2030-06-14", "2030-06-15"]
    quotes = fetch_quotes(config, discovery, horizon, [2, 3], forbidden_fetch)
    assert quotes["fetched_urls"] == []
    assert quotes["coverage"]["duplicate_quotes"] == 0
    quote_rejections = quotes["coverage"]["quotes_rejected"]
    for reason in ("insufficient_or_unknown_capacity", "invalid_capacity", "wrong_currency",
                   "wrong_party_size", "outside_horizon", "missing_or_invalid_stay",
                   "missing_or_invalid_availability"):
        assert quote_rejections.get(reason, 0) > 0, reason
    quotes["quotes"].append({"property_id": "unknown", "date": "2030-06-14", "guests": 2,
                             "currency": "USD", "price": 1.0, "available": True})
    market = normalize_market(discovery, quotes, config, horizon, [2, 3], {})
    assert market["status"] == "ok"
    assert market["currency"] == "USD"
    assert [night["count"] for night in market["nights"]] == [2, 1]
    assert market["nights"][0]["median"] == 150.0
    assert market["nights"][1]["median"] == 150.0
    rejected = market["coverage"]["rejected"]
    assert rejected["invalid_candidate"] == 2
    assert rejected["not_a_comparable_property"] == 1
    assert market["coverage"]["fetched_urls"] == []


def test_script_provider_with_injected_fetch_never_used(tmp_path: Path):
    feed = _offline_feed()
    script = tmp_path / "provider.py"
    script.write_text("import json\nprint(json.dumps(" + repr(feed) + "))\n", encoding="utf-8")
    profile = write_profile(
        tmp_path / "profile.toml",
        source={"provider": "script", "provider_script": "provider.py", "property_type": "Hotel",
                "latitude": 40.73, "longitude": -73.99, "radius_km": 5.0, "currency": "USD"},
        forecast={"guests": 2, "guest_counts": [2], "nights": 1, "start_date": "2030-06-14"},
        paths={"blotter_dir": "blotter"},
    )
    config = load(profile)

    def forbidden_fetch(url: str):
        raise AssertionError(f"script provider attempted network access: {url}")

    discovery = discover(config, forbidden_fetch)
    assert {candidate["property_id"] for candidate in discovery["candidates"]} == {"p1", "p2"}
    assert discovery["fetched_urls"] == []

    script.write_text("raise SystemExit(3)\n", encoding="utf-8")
    failed = discover(config, forbidden_fetch)
    assert failed["candidates"] == []
    assert any("provider script failed" in item["error"] for item in failed["errors"])


def _booking_profile(tmp_path: Path, *, search_pages: int = 2) -> Path:
    template = ("https://www.booking.com/searchresults.html?ss=Test&checkin={checkin}"
                "&checkout={checkout}&group_adults={guests}&offset={offset}")
    return write_profile(
        tmp_path / "live.toml",
        source={"provider": "booking_page", "url": "https://www.booking.com/hotel/us/own.html",
                "search_url_template": template, "search_pages": search_pages, "max_pages": 10,
                "max_requests": 30, "request_delay_seconds": 0, "retry_attempts": 0,
                "timeout_seconds": 2, "respect_robots": True, "property_type": "Hotel",
                "latitude": 40.73, "longitude": -73.99, "radius_km": 5.0, "currency": "USD",
                "max_guests": 4, "user_agent": "innpred-test/1.0"},
        forecast={"guests": 2, "guest_counts": [2, 3], "nights": 2, "start_date": "2030-06-14"},
        paths={"blotter_dir": "blotter"},
    )


def _booking_pages() -> tuple[str, str]:
    own = _jsonld({"@context": "https://schema.org", "@type": "Hotel", "name": "Own Property",
                   "geo": {"latitude": 40.73, "longitude": -73.99}})
    near_one = {
        "@context": "https://schema.org", "@type": "Hotel", "name": "Near One",
        "url": "https://www.booking.com/hotel/us/near-one.html",
        "geo": {"latitude": 40.731, "longitude": -73.99}, "maxGuests": 4,
        "offers": [
            {"checkin": "2030-06-14", "checkout": "2030-06-15", "guests": 2,
             "price": 100.0, "priceCurrency": "USD", "available": True, "maxGuests": 4},
            {"checkin": "2030-06-15", "checkout": "2030-06-16", "guests": 3,
             "price": 150.0, "priceCurrency": "USD", "available": True, "maxGuests": 4},
        ],
    }
    near_two = {
        "@context": "https://schema.org", "@type": "Hotel", "name": "Near Two",
        "url": "https://www.booking.com/hotel/us/near-two.html",
        "geo": {"latitude": 40.732, "longitude": -73.99}, "maxGuests": 2,
        "offers": {"checkin": "2030-06-14", "checkout": "2030-06-15", "guests": 2,
                   "price": 200.0, "priceCurrency": "USD", "available": True, "maxGuests": 2},
    }
    far = {"@context": "https://schema.org", "@type": "Hostel", "name": "Wrong Type",
           "url": "https://www.booking.com/hotel/us/wrong.html",
           "geo": {"latitude": 40.731, "longitude": -73.99}, "maxGuests": 4}
    search = _jsonld({"@context": "https://schema.org", "@type": "ItemList",
                      "itemListElement": [near_one, near_two, far]})
    return own, search


def test_booking_discovery_and_quotes_with_injected_fetch(tmp_path: Path):
    config = load(_booking_profile(tmp_path))
    own, search = _booking_pages()
    requested: list[str] = []

    def fetch(url: str) -> str:
        requested.append(url)
        if url == "https://www.booking.com/robots.txt":
            return "User-agent: *\nAllow: /\nCrawl-delay: 0\n"
        if url == "https://www.booking.com/hotel/us/own.html":
            return own
        if url.startswith("https://www.booking.com/searchresults.html"):
            return search
        if url == "https://www.booking.com/hotel/us/wrong.html":
            return _jsonld({"@context": "https://schema.org", "@type": "Hostel",
                            "name": "Wrong Type", "url": url,
                            "geo": {"latitude": 40.731, "longitude": -73.99}, "maxGuests": 4})
        raise AssertionError(f"unexpected URL requested: {url}")

    discovery = discover(config, fetch)
    assert not discovery["errors"], discovery["errors"]
    assert {candidate["property_id"] for candidate in discovery["candidates"]} == {
        "booking.com/hotel/us/near-one.html",
        "booking.com/hotel/us/near-two.html",
    }
    assert discovery["coverage"]["properties_rejected"]["type_mismatch"] == 1
    search_urls = [url for url in discovery["fetched_urls"] if "searchresults" in url]
    assert len(search_urls) == 2
    assert "checkin=2030-06-14" in search_urls[0]
    assert "checkout=2030-06-15" in search_urls[0]
    assert "group_adults=2" in search_urls[0]
    assert "offset=0" in search_urls[0]
    assert "offset=25" in search_urls[1]
    assert discovery["fetched_urls"][0] == "https://www.booking.com/robots.txt"

    quotes = fetch_quotes(config, discovery, ["2030-06-14", "2030-06-15"], [2, 3], fetch)
    assert not quotes["errors"], quotes["errors"]
    assert quotes["coverage"]["quote_count"] == 3
    assert quotes["coverage"]["nights_priced"] == 2
    market = normalize_market(discovery, quotes, config, ["2030-06-14", "2030-06-15"], [2, 3], {})
    assert market["status"] == "ok"
    assert [night["count"] for night in market["nights"]] == [2, 1]
    # Quote requests rendered the same explicit checkin/checkout/guest template.
    quote_search_urls = [url for url in quotes["fetched_urls"] if "searchresults" in url]
    assert any("checkin=2030-06-15" in url and "group_adults=3" in url for url in quote_search_urls)


def test_aws_waf_challenge_is_reported_and_stops(tmp_path: Path):
    config = load(_booking_profile(tmp_path))
    challenge = (
        '<html><head><title></title><script>'
        "window.awsWafCookieDomainList = ['booking.com'];</script>"
        '<script src="https://www.booking.com/__challenge_test/challenge.js"></script>'
        '</head><body><div id="challenge-container"></div>'
        "<noscript>In order to continue, we need to verify that you're not a robot.</noscript>"
        '</body></html>'
    )
    requested: list[str] = []

    def fetch(url: str) -> str:
        requested.append(url)
        if url == "https://www.booking.com/robots.txt":
            return "User-agent: *\nAllow: /\nCrawl-delay: 0\n"
        if url == "https://www.booking.com/hotel/us/own.html":
            return challenge
        raise AssertionError(f"requested after challenge: {url}")

    result = discover(config, fetch)
    assert result["candidates"] == []
    assert result["errors"]
    assert result["errors"][0]["stage"] == "source_page"
    assert "access challenge" in result["errors"][0]["error"]
    assert result["coverage"]["http"]["blocked"] is True
    assert requested == ["https://www.booking.com/robots.txt",
                         "https://www.booking.com/hotel/us/own.html"]
    assert result["fetched_urls"] == requested


@pytest.mark.parametrize("robots", ["disallow", "unavailable", "invalid"])
def test_robots_failure_is_fail_closed(tmp_path: Path, robots: str):
    config = load(_booking_profile(tmp_path))
    requested: list[str] = []

    def fetch(url: str) -> str:
        requested.append(url)
        if url == "https://www.booking.com/robots.txt":
            if robots == "disallow":
                return "User-agent: *\nDisallow: /\n"
            if robots == "invalid":
                return "this is not a robots file\n"
            raise OSError("robots unavailable")
        raise AssertionError(f"page fetched despite robots failure: {url}")

    result = discover(config, fetch)
    assert result["candidates"] == []
    assert result["errors"]
    assert all(url == "https://www.booking.com/robots.txt" for url in requested)
