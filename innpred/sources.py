"""Authorized feed adapters and bounded public Booking.com discovery/quotes."""
from __future__ import annotations

import json
import math
from contextlib import contextmanager
import re
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from string import Formatter
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .browser import BrowserFetch
from .config import Config
from .http import Fetch, PublicHTTP, booking_url
from .parsers import (capacity, coordinates, distance_km, offers, positive_int,
                      property_type, records, stay_dates, type_key)
from .util import horizon_dates, signature

_OFFLINE = {"file", "script"}
_PROPERTY_EXCLUSIONS = {"own_property", "duplicate", "type_mismatch", "outside_radius", "insufficient_capacity"}
_QUOTE_EXCLUSIONS = {"outside_horizon", "wrong_party_size", "wrong_currency"}
_PLACEHOLDERS = {"checkin", "checkout", "guests", "page", "offset"}
_CURRENCY = re.compile(r"[A-Z]{3}\Z")
_LOCALE_SUFFIX = re.compile(r"\.[a-z]{2,3}(?:-[a-z]{2,4})?\.html$", re.I)


def currency_code(value: object) -> str | None:
    """Normalize a three-letter currency tag without inferring or converting currencies."""
    return value.upper() if isinstance(value, str) and _CURRENCY.fullmatch(value.upper()) else None


def _string(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _identifier(record: dict) -> str:
    value = record.get("property_id") or record.get("identifier") or record.get("id")
    if isinstance(value, dict):
        value = value.get("value")
    return str(value) if type(value) is int else _string(value)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, OverflowError):
        return None


def _property_url(url: object, base: str) -> str:
    if not _string(url):
        return ""
    try:
        url = booking_url(urljoin(base, url))
        parts = urlsplit(url)
        if parts.path.startswith("/hotel/") and parts.path.rstrip("/") != "/hotel":
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        pass
    return ""


def _url_key(url: str) -> str:
    """Deduplicate Booking locale links, without coalescing arbitrary feed URL paths."""
    if not url:
        return ""
    public = _property_url(url, "")
    if public:
        path = urlsplit(public).path
        return "booking.com" + _LOCALE_SUFFIX.sub(".html", path.rstrip("/"))
    return url.split("#", 1)[0].rstrip("/")


def _quote_references(raw: dict) -> tuple[str, set[str]]:
    """Accept a provider's property ID, a property URL, or a URL used as the ID."""
    ident = _identifier({"property_id": raw.get("property_id")})
    urls = {_url_key(value) for value in (ident, _string(raw.get("property_url")), _string(raw.get("url"))) if value}
    urls.discard("")
    return ident, urls


def _read_feed(config: Config) -> dict:
    def invalid_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant {value}")

    if config.provider == "file":
        with config.provider_file.open(encoding="utf-8") as stream:
            result = json.load(stream, parse_constant=invalid_constant)
    else:
        completed = subprocess.run([sys.executable, str(config.provider_script)], cwd=config.profile.parent,
                                   capture_output=True, text=True, encoding="utf-8", timeout=config.timeout_seconds,
                                   check=False)
        if completed.returncode:
            raise ValueError(f"trusted provider script failed (exit {completed.returncode})")
        result = json.loads(completed.stdout, parse_constant=invalid_constant)
    if not isinstance(result, dict):
        raise ValueError("authorized provider must return a JSON object")
    for name, expected in (("source", dict), ("properties", list), ("quotes", list), ("coverage", dict)):
        if name in result and not isinstance(result[name], expected):
            raise ValueError(f"authorized provider {name!r} has wrong JSON type")
    return result


def _anchor(config: Config, source: dict, fallback: dict | None = None) -> tuple[float, float] | None:
    if config.latitude is not None and config.longitude is not None:
        return coordinates({"latitude": config.latitude, "longitude": config.longitude})
    return coordinates(source) or coordinates(fallback or {})


def assertion_covers(coverage: dict, config: Config, source: dict, stays: dict[str, tuple[str, int]]) -> bool:
    """Recognize only explicit authorized-provider assertions for this exact request."""
    assertion = coverage.get("provider_coverage", {})
    if config.provider not in _OFFLINE or not isinstance(assertion, dict) or assertion.get("complete") is not True:
        return False
    scope = assertion.get("scope")
    if not isinstance(scope, dict):
        return False
    days, guests = scope.get("horizon"), scope.get("guest_counts")
    if (not isinstance(days, list) or not isinstance(guests, list)
            or any(type(count) is not int for count in guests)):
        return False
    anchor = _anchor(config, source)
    kind = type_key(config.property_type or source.get("property_type"))
    currency = currency_code(config.currency)
    return (anchor is not None and anchor == (_number(scope.get("latitude")), _number(scope.get("longitude")))
            and _number(scope.get("radius_km")) == config.radius_km
            and bool(kind) and kind == type_key(scope.get("property_type"))
            and currency is not None and currency == currency_code(scope.get("currency"))
            and days == list(stays) and guests == [party for _, party in stays.values()])


def _candidate(record: dict, config: Config, anchor: tuple[float, float] | None, kind: str,
               *, source: str, base: str = "", implied_capacity: int | None = None) -> tuple[dict | None, str]:
    name = _string(record.get("name"))
    actual_type = property_type(record)
    if not kind or not actual_type:
        return None, "missing_property_type"
    if type_key(actual_type) != type_key(kind):
        return None, "type_mismatch"
    url = _property_url(record.get("url"), base) if base else _string(record.get("url"))
    ident = _identifier(record) or _url_key(url)
    if not ident or not name or (base and not url):
        return None, "missing_property_identity"
    geo = coordinates(record)
    distance = (distance_km(anchor, geo) if anchor and geo else
                _number(record.get("distance_km")) if source in _OFFLINE else None)
    if distance is None or distance < 0:
        return None, "missing_or_invalid_distance"
    if distance > config.radius_km:
        return None, "outside_radius"
    limit = capacity(record)
    if (source in _OFFLINE and limit is None
            and any(record.get(key) is not None for key in ("max_guests", "maxGuests"))):
        return None, "invalid_capacity"
    limit = limit or implied_capacity
    if limit is not None and limit < min(config.guest_counts):
        return None, "insufficient_capacity"
    return {"property_id": ident, "name": name, "url": url, "property_type": actual_type,
            "latitude": geo[0] if geo else None, "longitude": geo[1] if geo else None,
            "distance_km": distance, "max_guests": limit, "room_type": _string(record.get("room_type")),
            "source": source}, ""


def _authorized_discovery(config: Config, result: dict) -> None:
    feed = _read_feed(config)
    source = feed.get("source", {})
    kind = config.property_type or property_type(source)
    anchor = _anchor(config, source)
    source_id = _identifier(source)
    source_url = _url_key(config.url) or _url_key(_string(source.get("url")))
    result["source"].update(source, provider=config.provider, property_type=kind)
    if anchor:
        result["source"].update(latitude=anchor[0], longitude=anchor[1])
    coverage = result["coverage"]
    coverage.update(provider_coverage=feed.get("coverage", {}), feed_snapshot=signature(feed))
    id_capacities: dict[str, int] = {}
    url_capacities: dict[str, int] = {}
    for quote in feed.get("quotes", []):
        if isinstance(quote, dict) and (limit := capacity(quote)) is not None:
            ident, urls = _quote_references(quote)
            if ident:
                id_capacities[ident] = max(id_capacities.get(ident, 0), limit)
            for key in urls:
                url_capacities[key] = max(url_capacities.get(key, 0), limit)
    rejected: Counter[str] = Counter()
    seen_ids, seen_urls = set(), set()
    properties = feed.get("properties", [])
    for index, raw in enumerate(properties):
        if not isinstance(raw, dict):
            result["errors"].append({"stage": "discovery", "row": index, "error": "property must be an object"})
            continue
        ident, key = _identifier(raw), _url_key(_string(raw.get("url")))
        if (source_id and ident == source_id) or (source_url and key == source_url):
            rejected["own_property"] += 1
            continue
        candidate, reason = _candidate(raw, config, anchor, kind, source=config.provider,
                                       implied_capacity=max(id_capacities.get(ident, 0),
                                                            url_capacities.get(key, 0)) or None)
        if candidate is None:
            rejected[reason] += 1
            continue
        ident = candidate["property_id"]
        if ident in seen_ids or (key and key in seen_urls):
            rejected["duplicate"] += 1
            continue
        result["candidates"].append(candidate)
        seen_ids.add(ident)
        if key:
            seen_urls.add(key)
    if not kind:
        result["errors"].append({"stage": "discovery", "error": "no comparable property type specified"})
    coverage.update(properties_seen=len(properties), properties_rejected=dict(rejected))
    stays = requested_stays(horizon_dates(config.start_date, config.nights), list(config.guest_counts), config.max_guests)
    coverage["complete"] = (not result["errors"] and not (rejected.keys() - _PROPERTY_EXCLUSIONS)
                            and {"properties", "quotes"} <= feed.keys()
                            and assertion_covers(coverage, config, result["source"], stays))


def _search_urls(config: Config, checkin: str, checkout: str, guests: int) -> list[str]:
    template = config.search_url_template
    if not template:
        return []
    parsed = list(Formatter().parse(template))
    fields = {name for _, name, _, _ in parsed if name is not None}
    if (not {"checkin", "checkout", "guests"} <= fields or not fields <= _PLACEHOLDERS
            or any(conversion or spec for _, _, spec, conversion in parsed)):
        raise ValueError("search_url_template requires checkin, checkout and guests; only page and offset are optional")
    if config.search_pages > 1 and not fields.intersection({"page", "offset"}):
        raise ValueError("search pagination requires {page} or {offset}")
    page_limit = min(config.search_pages, config.max_pages, config.max_requests)
    return list(dict.fromkeys(booking_url(template.format(checkin=checkin, checkout=checkout, guests=guests,
                                                        page=index + 1, offset=index * 25))
                              for index in range(page_limit)))


def _page(client: PublicHTTP, url: str, errors: list[dict], stage: str) -> tuple[list[dict], str]:
    try:
        html, effective = client.get(url)
        found, _ = records(html)
        return found, effective
    except (OSError, ValueError) as exc:
        errors.append({"stage": stage, "url": url, "error": str(exc)})
        return [], url


def _http_coverage(client: PublicHTTP) -> dict:
    return {"requests": client.request_count, "budget": client.config.max_requests,
            "budget_exhausted": client.request_count >= client.config.max_requests,
            "blocked": client.blocked, "next_request_at": client.wait_until}


@contextmanager
def _http_client(config: Config, fetch: Fetch | None, *, used: int = 0,
                 wait_until: float = 0.0, blocked: bool = False):
    """Choose urllib or the optional embedded browser, preserving policy checks."""
    if fetch is not None:
        client = PublicHTTP(config, fetch, used=used, wait_until=wait_until)
        client.blocked = blocked
        yield client
        return
    if config.fetch_mode == "browser":
        with BrowserFetch(config) as browser:
            client = PublicHTTP(config, browser, used=used, wait_until=wait_until)
            client.blocked = blocked
            yield client
        return
    client = PublicHTTP(config, None, used=used, wait_until=wait_until)
    client.blocked = blocked
    yield client


def _match_detail(items: list[dict], url: str) -> dict | None:
    # Only use an unlabeled record on a property page if it is unambiguous.
    target = _url_key(url)
    matches = [item for item in items if property_type(item) and not item.get("_card")]
    explicit = [item for item in matches if _url_key(_property_url(item.get("url"), url)) == target]
    unlabeled = [item for item in matches if not item.get("url")]
    return next(iter(explicit), unlabeled[0] if len(matches) == len(unlabeled) == 1 else None)


def _booking_discovery(config: Config, result: dict, fetch: Fetch | None) -> None:
    with _http_client(config, fetch) as client:
        _booking_discovery_client(config, result, client)


def _booking_discovery_client(config: Config, result: dict, client: PublicHTTP) -> None:
    errors = result["errors"]
    source_url = booking_url(config.url)
    found, effective = _page(client, source_url, errors, "source_page")
    if client.blocked:
        result["coverage"].update(complete=False, http=_http_coverage(client),
                                   search_pages_planned=0, properties_seen=0,
                                   properties_rejected={})
        result["fetched_urls"] = client.fetched_urls
        return
    own = _match_detail(found, effective) or {}
    kind = config.property_type or property_type(own)
    anchor = _anchor(config, {}, own)
    own_id = _identifier(own)
    own_urls = {_url_key(source_url), _url_key(effective), _url_key(_property_url(own.get("url"), effective))}
    own_urls.discard("")
    result["source"].update(url=source_url, property_id=own_id or None, name=_string(own.get("name")),
                            property_type=kind, latitude=anchor[0] if anchor else None, longitude=anchor[1] if anchor else None)
    if not kind or not anchor:
        errors.append({"stage": "discovery", "error": "configure source type and coordinates or expose them on the property page"})
    if not config.search_url_template:
        errors.append({"stage": "search", "error": "no explicit search_url_template; property pages are not inventory listings"})
    day = config.start_date or date.today()
    checkin, checkout = day.isoformat(), (day + timedelta(days=1)).isoformat()
    guests = config.guest_counts[0]
    coverage = result["coverage"]
    coverage.update(complete=False, search_checkin=checkin, search_checkout=checkout, search_guests=guests,
                    search_pages_requested=0, search_pages_fetched=0, property_pages_requested=0)
    try:
        urls = _search_urls(config, checkin, checkout, guests)
    except ValueError as exc:
        errors.append({"stage": "search", "error": str(exc)})
        urls = []
    coverage["search_pages_planned"] = len(urls)
    pending: dict[str, list[tuple[dict, str]]] = {}
    rejected: Counter[str] = Counter()
    for url in urls if kind and anchor and not client.blocked else ():
        if client.request_count >= config.max_requests:
            break
        coverage["search_pages_requested"] += 1
        before = len(errors)
        items, effective = _page(client, url, errors, "search")
        if len(errors) == before:
            coverage["search_pages_fetched"] += 1
        for raw in items:
            public = _property_url(raw.get("url") or raw.get("@id"), effective)
            key = _url_key(public)
            if not key:
                rejected["missing_public_property_url"] += 1
                continue
            if key in own_urls or (own_id and _identifier(raw) == own_id):
                rejected["own_property"] += 1
                continue
            pending.setdefault(key, []).append((dict(raw, url=public), public))
        if client.blocked or client.request_count >= config.max_requests:
            break
    seen_ids = set()
    for variants in pending.values():
        candidate = None
        reasons = []
        for raw, public in variants:
            candidate, reason = _candidate(raw, config, anchor, kind, source="booking_page", base=public)
            if candidate:
                break
            reasons.append(reason)
        if candidate is None and not any(reason in {"outside_radius", "insufficient_capacity"} for reason in reasons):
            # Card-only results need independent metadata before admission.
            if (coverage["search_pages_requested"] + coverage["property_pages_requested"] >= config.max_pages or client.blocked
                    or client.request_count >= config.max_requests):
                rejected["unverified_property"] += 1
                continue
            detail_url = variants[0][1]
            coverage["property_pages_requested"] += 1
            detail, effective = _page(client, detail_url, errors, "property_detail")
            raw = _match_detail(detail, effective)
            if raw and _url_key(effective) not in own_urls and not (own_id and _identifier(raw) == own_id):
                candidate, reason = _candidate(dict(raw, url=effective), config, anchor, kind,
                                               source="booking_page", base=effective)
                reasons.append(reason)
        if candidate is None:
            rejected[reasons[-1] if reasons else "unverified_property"] += 1
            continue
        identity = candidate["property_id"], _url_key(candidate["url"])
        if any(key in seen_ids for key in identity):
            rejected["duplicate"] += 1
            continue
        seen_ids.update(identity)
        result["candidates"].append(candidate)
    coverage.update(properties_seen=len(pending), properties_rejected=dict(rejected), http=_http_coverage(client))
    result["fetched_urls"] = client.fetched_urls


def discover(config: Config, fetch: Fetch | None = None) -> dict:
    """Find nearby same-type candidates; public pages do not assert exhaustiveness."""
    result = {"source": {"provider": config.provider, "url": config.url}, "candidates": [],
              "coverage": {"complete": False}, "errors": [], "fetched_urls": []}
    try:
        if config.provider in _OFFLINE:
            _authorized_discovery(config, result)
        elif config.provider == "booking_page":
            _booking_discovery(config, result, fetch)
        else:
            raise ValueError(f"unsupported provider {config.provider!r}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result["errors"].append({"stage": "discovery", "error": str(exc)})
    result["coverage"]["candidate_count"] = len(result["candidates"])
    if result["errors"]:
        result["coverage"]["complete"] = False
    return result


def requested_stays(horizon: list[str], guest_counts: list[int], max_guests: int) -> dict[str, tuple[str, int]]:
    """Validate one positive guest count per unique ISO stay date."""
    if not horizon or len(horizon) != len(guest_counts):
        raise ValueError("horizon and guest_counts must be equally sized and non-empty")
    stays = {}
    for day, guests in zip(horizon, guest_counts, strict=True):
        dates = stay_dates({"date": day})
        if (dates is None or dates[0] in stays or type(guests) is not int or not 1 <= guests <= max_guests):
            raise ValueError("invalid or duplicate horizon date, or guest count outside configured range")
        stays[dates[0]] = (dates[1], guests)
    return stays


def comparable_quote(raw: dict, candidate: dict, stays: dict[str, tuple[str, int]], currency: str | None,
                     *, public: bool = False, retrieved_at: str = "") -> tuple[dict | None, str]:
    """Check explicit stay dates, declared availability, party fit, price, and currency."""
    dates = stay_dates(raw)
    if not dates:
        return None, "missing_or_invalid_stay"
    checkin, checkout = dates
    if checkin not in stays:
        return None, "outside_horizon"
    expected_checkout, guests = stays[checkin]
    if checkout != expected_checkout:
        return None, "wrong_checkout"
    party = positive_int(raw.get("guests", raw.get("guest_count", raw.get("numberOfGuests"))))
    if party is None:
        return None, "missing_or_invalid_party_size"
    if party != guests:
        return None, "wrong_party_size"
    declared_capacity = capacity(raw)
    if declared_capacity is None and any(raw.get(key) is not None for key in ("max_guests", "maxGuests")):
        return None, "invalid_capacity"
    limit = declared_capacity or candidate.get("max_guests") or (party if public else None)
    property_limit = candidate.get("max_guests")
    if (type(limit) is not int or limit < guests or
            (property_limit is not None and (type(property_limit) is not int or property_limit < guests))):
        return None, "insufficient_or_unknown_capacity"
    code = currency_code(raw.get("currency", raw.get("priceCurrency")))
    if not code:
        return None, "missing_or_invalid_currency"
    if currency and code != currency:
        return None, "wrong_currency"
    available = raw.get("available")
    if public and available is None and isinstance(raw.get("availability"), str):
        status = raw["availability"].rsplit("/", 1)[-1].rsplit(":", 1)[-1].casefold()
        if status in {"instock", "limitedavailability", "soldout", "outofstock"}:
            available = status in {"instock", "limitedavailability"}
    if type(available) is not bool:
        return None, "missing_or_invalid_availability"
    raw_price = raw.get("price", raw.get("nightlyPrice"))
    price = _number(raw_price) if available else None
    if available and raw_price is not None and (price is None or price <= 0):
        return None, "invalid_price"
    raw_url = raw.get("url")
    url = (_property_url(raw_url, candidate["url"]) or candidate["url"]) if public else (_string(raw_url) or candidate["url"])
    return {"property_id": candidate["property_id"], "date": checkin, "checkin": checkin, "checkout": checkout,
            "currency": code, "price": price, "available": available, "max_guests": limit, "guests": party,
            "room_type": _string(raw.get("room_type", raw.get("roomType"))) or candidate.get("room_type", ""),
            "url": url, "retrieved_at": _string(raw.get("retrieved_at")) or retrieved_at}, ""


def quote_key(quote: dict) -> tuple:
    """Identify equivalent observations regardless of retrieval timestamp or tracking URL."""
    return tuple(quote[key] for key in ("property_id", "date", "guests", "currency", "available", "price",
                                       "max_guests", "room_type"))


def _authorized_quotes(config: Config, discovery: dict, result: dict, stays: dict[str, tuple[str, int]], stamp: str) -> None:
    feed = _read_feed(config)
    by_id = {candidate["property_id"]: candidate for candidate in discovery["candidates"]}
    by_url = {_url_key(candidate["url"]): candidate for candidate in by_id.values() if candidate["url"]}
    aliases: dict[str, set[str]] = {}
    for raw in feed.get("properties", []):
        if isinstance(raw, dict) and (ident := _identifier(raw)):
            match = by_url.get(_url_key(_string(raw.get("url"))))
            if match:
                aliases.setdefault(ident, set()).add(match["property_id"])
    coverage = result["coverage"]
    earlier = discovery["coverage"]
    coverage.update(provider_coverage=feed.get("coverage", {}), feed_snapshot=signature(feed))
    rejected: Counter[str] = Counter()
    raw_quotes = feed.get("quotes", [])
    for index, raw in enumerate(raw_quotes):
        if not isinstance(raw, dict):
            result["errors"].append({"stage": "quotes", "row": index, "error": "quote must be an object"})
            continue
        ident, urls = _quote_references(raw)
        matches = aliases.get(ident, set()).union(by_url[key]["property_id"] for key in urls if key in by_url)
        if ident in by_id:
            matches.add(ident)
        if len(matches) != 1:
            rejected["ambiguous_property_reference" if matches else "not_a_comparable_property"] += 1
            continue
        candidate = by_id[next(iter(matches))]
        quote, reason = comparable_quote(raw, candidate, stays, currency_code(config.currency), retrieved_at=stamp)
        if quote is None:
            rejected[reason] += 1
        else:
            result["quotes"].append(quote)
    unpriced = sum(quote["available"] and quote["price"] is None for quote in result["quotes"])
    coverage.update(quotes_seen=len(raw_quotes), quotes_rejected=dict(rejected), available_without_price=unpriced,
                    same_feed_snapshot=coverage["feed_snapshot"] == earlier.get("feed_snapshot"))
    coverage["complete"] = (earlier.get("complete") is True and coverage["same_feed_snapshot"]
                            and not result["errors"] and not unpriced and not (rejected.keys() - _QUOTE_EXCLUSIONS)
                            and assertion_covers(coverage, config, discovery["source"], stays))


def _dated_property_url(url: str, checkin: str, checkout: str, guests: int, currency: str | None) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query.update(checkin=checkin, checkout=checkout, group_adults=guests, group_children=0, no_rooms=1)
    if currency:
        query["selected_currency"] = currency
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _booking_quotes(config: Config, discovery: dict, result: dict, stays: dict[str, tuple[str, int]],
                    stamp: str, fetch: Fetch | None) -> None:
    previous = discovery.get("coverage", {}).get("http", {})
    with _http_client(config, fetch, used=previous.get("requests", 0),
                      wait_until=previous.get("next_request_at", 0.0),
                      blocked=previous.get("blocked") is True) as client:
        _booking_quotes_client(config, discovery, result, stays, stamp, client)


def _booking_quotes_client(config: Config, discovery: dict, result: dict,
                           stays: dict[str, tuple[str, int]], stamp: str,
                           client: PublicHTTP) -> None:
    candidates = {candidate["property_id"]: candidate for candidate in discovery["candidates"]}
    by_url = {_url_key(candidate["url"]): candidate for candidate in candidates.values()}
    rejected: Counter[str] = Counter()
    coverage = result["coverage"]
    errors = result["errors"]
    currency = currency_code(config.currency)
    per_night = coverage["per_night"] = {}

    def harvest(item: dict, candidate: dict, day: str, priced: set[str]) -> None:
        if property_type(item) and type_key(property_type(item)) != type_key(candidate["property_type"]):
            rejected["type_mismatch"] += 1
            return
        for raw in offers(item):
            quote, reason = comparable_quote(raw, candidate, {day: stays[day]}, currency,
                                             public=True, retrieved_at=stamp)
            if quote is None:
                rejected[reason] += 1
            else:
                result["quotes"].append(quote)
                if quote["available"] and quote["price"] is not None:
                    priced.add(quote["property_id"])

    for day, (checkout, guests) in stays.items():
        night = per_night[day] = {"search_pages_requested": 0, "search_pages_fetched": 0,
                                 "property_pages_requested": 0, "priced_properties": 0}
        if not candidates or client.blocked or client.request_count >= config.max_requests:
            continue
        priced: set[str] = set()
        try:
            urls = _search_urls(config, day, checkout, guests)
        except ValueError as exc:
            errors.append({"stage": "quote_search", "date": day, "error": str(exc)})
            urls = []
        for url in urls:
            night["search_pages_requested"] += 1
            before = len(errors)
            items, effective = _page(client, url, errors, "quote_search")
            if len(errors) == before:
                night["search_pages_fetched"] += 1
            for item in items:
                public = _property_url(item.get("url") or item.get("@id"), effective)
                candidate = by_url.get(_url_key(public)) if public else candidates.get(_identifier(item))
                if candidate:
                    harvest(item, candidate, day, priced)
            if client.blocked or client.request_count >= config.max_requests:
                break
        for ident, candidate in candidates.items():
            if (night["search_pages_requested"] + night["property_pages_requested"] >= config.max_pages or client.blocked
                    or client.request_count >= config.max_requests):
                break
            if ident in priced or (candidate.get("max_guests") is not None and candidate["max_guests"] < guests):
                continue
            url = _dated_property_url(candidate["url"], day, checkout, guests, currency)
            night["property_pages_requested"] += 1
            items, effective = _page(client, url, errors, "quote_property_page")
            if _url_key(effective) != _url_key(candidate["url"]):
                rejected["unexpected_property_redirect"] += 1
                continue
            item = _match_detail(items, effective)
            if item:
                harvest(item, candidate, day, priced)
        night["priced_properties"] = len(priced)
    coverage.update(complete=False, http=_http_coverage(client), quotes_rejected=dict(rejected))
    result["fetched_urls"] = client.fetched_urls


def fetch_quotes(config: Config, discovery: dict, horizon: list[str], guest_counts: list[int],
                 fetch: Fetch | None = None) -> dict:
    """Obtain nightly offers with a distinct date/party request for each live night."""
    stays = requested_stays(horizon, guest_counts, config.max_guests)
    result = {"quotes": [], "errors": [], "coverage": {"complete": False}, "fetched_urls": []}
    stamp = datetime.now(timezone.utc).isoformat()
    try:
        if config.provider in _OFFLINE:
            _authorized_quotes(config, discovery, result, stays, stamp)
        elif config.provider == "booking_page":
            _booking_quotes(config, discovery, result, stays, stamp, fetch)
        else:
            raise ValueError(f"unsupported provider {config.provider!r}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result["errors"].append({"stage": "quotes", "error": str(exc)})
    unique = {quote_key(quote): quote for quote in result["quotes"]}
    result["coverage"].update(quote_count=len(unique), duplicate_quotes=len(result["quotes"]) - len(unique),
                              nights_requested=len(stays),
                              nights_priced=len({q["date"] for q in unique.values() if q["available"] and q["price"] is not None}))
    result["quotes"] = list(unique.values())
    if result["errors"]:
        result["coverage"]["complete"] = False
    return result
