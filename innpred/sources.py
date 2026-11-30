"""Authorized feed adapters and bounded public Booking.com discovery/quotes."""
from __future__ import annotations

import json
import math
from contextlib import contextmanager
import re
import sqlite3
import subprocess
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from string import Formatter
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .browser import BrowserFetch
from .cache import MarketCache
from .config import Config
from .http import Fetch, PublicHTTP, booking_url
from .parsers import (capacity, coordinates, distance_km, offers, positive_int,
                      property_type, records, stay_dates, type_key)
from .provider import parse_timestamp
from .util import horizon_dates, signature

_OFFLINE = {"file", "script"}
_PROPERTY_EXCLUSIONS = {"own_property", "duplicate", "type_mismatch", "outside_radius", "insufficient_capacity"}
_QUOTE_EXCLUSIONS = {"outside_horizon", "wrong_party_size", "wrong_currency"}
_PLACEHOLDERS = {"checkin", "checkout", "guests", "page", "offset"}
_CURRENCY = re.compile(r"[A-Z]{3}\Z")
_LOCALE_SUFFIX = re.compile(r"\.[a-z]{2,3}(?:-[a-z]{2,4})?\.html$", re.I)

# Flat evidence schema shared with market normalization and worker diagnostics:
# status, reason, allowed, authorization_confirmed, live_evidence_level,
# robots_verified, robots_rule, robots_user_agent, robots_matched_agents,
# crawl_delay, retry_after_header, retry_after_seconds. Declarations are not proof.
POLICY_EVIDENCE_KEYS = (
    "status", "reason", "allowed", "authorization_confirmed", "live_evidence_level",
    "robots_verified", "robots_rule", "robots_user_agent", "robots_matched_agents",
    "crawl_delay", "retry_after_header", "retry_after_seconds",
)


def _offline_policy() -> dict:
    # File/script content does not establish live access, even if configured so.
    return {"status": "permitted", "reason": "offline_provider", "allowed": True,
            "authorization_confirmed": False, "live_evidence_level": "synthetic_only",
            "robots_verified": False, "robots_rule": None, "robots_user_agent": None,
            "robots_matched_agents": [], "crawl_delay": None,
            "retry_after_header": None, "retry_after_seconds": None}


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
        if config.provider_file.suffix == ".innml":
            from innml.domain import check_document

            return check_document(config.provider_file, "market").data
        with config.provider_file.open(encoding="utf-8") as stream:
            result = json.load(stream, parse_constant=invalid_constant)
    else:
        from .hooks import run_hook

        stdout = run_hook(config.provider_script, cwd=config.profile.parent,
                          timeout=config.timeout_seconds,
                          writable_paths=getattr(config, "hook_writable_paths", ()),
                          sandbox=getattr(config, "hook_sandbox", True),
                          allowed_site_packages=getattr(config, "hook_allowed_site_packages", ()),
                          network=getattr(config, "hook_network", False),
                          uid=getattr(config, "hook_uid", None),
                          label="trusted provider script")
        result = json.loads(stdout, parse_constant=invalid_constant)
    return _validate_feed_shape(result)


def _validate_feed_shape(result: object) -> dict:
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
    # A malformed explicit coordinate must not be hidden by a feed's distance.
    geo_raw = record.get("geo") if "geo" in record else record
    declared_geo = ("geo" in record or "latitude" in record or "longitude" in record)
    if declared_geo and (not isinstance(geo_raw, dict) or geo is None):
        return None, "missing_or_invalid_distance"
    distance = (distance_km(anchor, geo) if anchor and geo else
                _number(record.get("distance_km")) if source in _OFFLINE else None)
    if distance is None or not math.isfinite(distance) or distance < 0:
        return None, "missing_or_invalid_distance"
    if distance > config.radius_km:
        return None, "outside_radius"
    limit = capacity(record)
    if (limit is None
            and (any(record.get(key) is not None for key in ("max_guests", "maxGuests"))
                 or record.get("occupancy") is not None)):
        return None, "invalid_capacity"
    limit = limit or implied_capacity
    if limit is not None and limit < min(config.guest_counts):
        return None, "insufficient_capacity"
    return {"property_id": ident, "name": name, "url": url, "property_type": actual_type,
            "latitude": geo[0] if geo else None, "longitude": geo[1] if geo else None,
            "distance_km": distance, "max_guests": limit, "room_type": _string(record.get("room_type")),
            "source": source, "provenance": {
                "identity": "provider_id" if _identifier(record) else "canonical_url",
                "property_type": source, "coordinates": source if geo else "unavailable",
                "distance": "haversine" if anchor and geo else "provider_reported",
                "anchor": "configured" if config.latitude is not None and config.longitude is not None else "source_metadata",
                "capacity": source if capacity(record) is not None else ("quote" if implied_capacity else "unknown"),
            }}, ""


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
    # Conflicting ID-to-URL declarations are ambiguous, not aliases. Preflight
    # the entire feed so neither ordering nor a rejected duplicate selects one.
    id_urls: dict[str, set[str]] = {}
    url_ids: dict[str, set[str]] = {}
    for raw in properties:
        if not isinstance(raw, dict):
            continue
        ident, key = _identifier(raw), _url_key(_string(raw.get("url")))
        if ident and key:
            id_urls.setdefault(ident, set()).add(key)
            url_ids.setdefault(key, set()).add(ident)
    conflicting_ids = {ident for ident, urls in id_urls.items() if len(urls) > 1}
    conflicting_urls = {key for key, ids in url_ids.items() if len(ids) > 1}
    for index, raw in enumerate(properties):
        if not isinstance(raw, dict):
            result["errors"].append({"stage": "discovery", "row": index, "error": "property must be an object"})
            continue
        ident, key = _identifier(raw), _url_key(_string(raw.get("url")))
        if ident in conflicting_ids or key in conflicting_urls:
            rejected["identity_conflict"] += 1
            continue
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
    coverage.update(properties_seen=len(properties), properties_encountered=len(properties),
                    properties_unique=len(seen_ids), properties_verified=len(result["candidates"]),
                    properties_deduplicated=rejected["duplicate"], properties_registry_retained=0,
                    properties_geographically_excluded=rejected["outside_radius"],
                    properties_capacity_excluded=rejected["insufficient_capacity"], properties_rejected=dict(rejected))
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
        errors.append({"stage": stage, "url": url, "error": str(exc),
                       "code": getattr(exc, "code", "parsing_failure")})
        return [], url


def _http_coverage(client: PublicHTTP) -> dict:
    return {"requests": client.request_count, "budget": client.config.max_requests,
            "budget_exhausted": client.request_count >= client.config.max_requests,
            "blocked": client.blocked, "next_request_at": client.wait_until,
            "authorization_confirmed": getattr(client, "authorization_confirmed", False),
            "live_evidence_level": getattr(client, "live_evidence_level", "synthetic_only"),
            **getattr(client, "policy_state", lambda: {})()}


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
    target = _url_key(_property_url(url, url))
    if not target:
        return None
    matches = [item for item in items if property_type(item) and not item.get("_card")]
    explicit = [item for item in matches if _url_key(_property_url(item.get("url") or item.get("@id"), url)) == target]
    unlabeled = [item for item in matches if not (item.get("url") or item.get("@id"))]
    if len({_identifier(item) for item in explicit if _identifier(item)}) > 1:
        return None
    return next(iter(explicit), unlabeled[0] if len(matches) == len(unlabeled) == 1 else None)


def _discovery_offsets(config: Config) -> list[int]:
    """Bounded, evenly distributed dates; explicit offsets override the default."""
    if config.discovery_date_offsets:
        return sorted(set(offset for offset in config.discovery_date_offsets if 0 <= offset < config.nights))
    count = min(3, config.nights)
    return sorted({round(i * (config.nights - 1) / (count - 1)) for i in range(count)}) if count > 1 else [0]


def _budget_plan(config: Config) -> dict:
    # Discovery and quote workers instantiate separate clients, hence two policy
    # checks. Transport accounts for all actual retries, redirects and browser
    # activity; this plan reserves ordinary attempts, not guaranteed successes.
    policy = 2 if config.respect_robots else 0
    initial_quotes = min(config.nights, max(0, config.max_requests - policy - 1))
    spare = max(0, config.max_requests - policy - 1 - initial_quotes)
    if config.budget_strategy == "balanced" and not spare and initial_quotes > 1:
        initial_quotes -= 1
        spare = 1
    discovery = min(len(_discovery_offsets(config)), spare)
    return {"budget": config.max_requests, "policy_reserve": policy, "subject_reserve": 1,
            "initial_quote_reserve": initial_quotes, "discovery_reserve": discovery,
            "discovery_ceiling": max(0, config.max_requests - 1 - initial_quotes),
            "strategy": config.budget_strategy}


def _booking_discovery(config: Config, result: dict, fetch: Fetch | None) -> None:
    with _http_client(config, fetch) as client:
        _booking_discovery_client(config, result, client)


def _booking_discovery_client(config: Config, result: dict, client: PublicHTTP) -> None:
    errors = result["errors"]
    source_url = booking_url(config.url)
    found, effective = _page(client, source_url, errors, "source_page")
    if client.blocked or errors:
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
    coverage = result["coverage"]
    plan = _budget_plan(config)
    offsets = _discovery_offsets(config)
    coverage.update(complete=False, search_checkin=day.isoformat(),
                    search_checkout=(day + timedelta(days=1)).isoformat(), search_guests=config.guest_counts[0],
                    discovery_dates=[(day + timedelta(days=i)).isoformat() for i in offsets], budget_plan=plan,
                    search_pages_requested=0, search_pages_fetched=0, property_pages_requested=0)
    schedules = []
    try:
        for offset in offsets:
            checkin = day + timedelta(days=offset)
            schedules.append(_search_urls(config, checkin.isoformat(), (checkin + timedelta(days=1)).isoformat(),
                                          config.guest_counts[offset]))
        # Interleave pagination so one date cannot monopolize discovery.
        urls = [pages[index] for index in range(config.search_pages) for pages in schedules if index < len(pages)]
    except ValueError as exc:
        errors.append({"stage": "search", "error": str(exc)})
        urls = []
    coverage["search_pages_planned"] = len(urls)
    coverage["discovery_dates_requested"] = []
    pending: dict[str, list[tuple[dict, str]]] = {}
    rejected: Counter[str] = Counter()
    conflict_keys: set[str] = set()
    appearances = 0
    for url in urls if kind and anchor and not client.blocked else ():
        if (errors or client.request_count >= plan["discovery_ceiling"]
                or coverage["search_pages_requested"] >= config.max_pages):
            break
        coverage["search_pages_requested"] += 1
        requested_day = dict(parse_qsl(urlsplit(url).query)).get("checkin")
        if requested_day and requested_day not in coverage["discovery_dates_requested"]:
            coverage["discovery_dates_requested"].append(requested_day)
        before = len(errors)
        items, effective = _page(client, url, errors, "search")
        if len(errors) == before:
            coverage["search_pages_fetched"] += 1
        for raw in items:
            appearances += 1
            public = _property_url(raw.get("url") or raw.get("@id"), effective)
            key = _url_key(public)
            if not key:
                rejected["missing_public_property_url"] += 1
                continue
            if key in own_urls or (own_id and _identifier(raw) == own_id):
                rejected["own_property"] += 1
                continue
            if key in pending:
                rejected["duplicate"] += 1
                existing_ids = {_identifier(item) for item, _ in pending[key] if _identifier(item)}
                if _identifier(raw) and existing_ids and _identifier(raw) not in existing_ids:
                    rejected["identity_conflict"] += 1
                    conflict_keys.add(key)
                    continue
            pending.setdefault(key, []).append((dict(raw, url=public), public))
        if client.blocked or client.request_count >= config.max_requests:
            break
    seen_ids = set()
    id_urls: dict[str, str] = {}
    for key, variants in pending.items():
        if client.blocked:
            break
        if key in conflict_keys:
            continue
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
                    or client.request_count >= plan["discovery_ceiling"]):
                rejected["unverified_property"] += 1
                continue
            detail_url = variants[0][1]
            coverage["property_pages_requested"] += 1
            detail, effective = _page(client, detail_url, errors, "property_detail")
            if _url_key(effective) != key:
                rejected["unexpected_property_redirect"] += 1
                continue
            raw = _match_detail(detail, effective)
            declared_ids = {_identifier(card) for card, _ in variants if _identifier(card)}
            if raw and _identifier(raw) and declared_ids and _identifier(raw) not in declared_ids:
                conflict_keys.add(key)
                rejected["identity_conflict"] += 1
                continue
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
            if identity[0] in id_urls and id_urls[identity[0]] != identity[1]:
                rejected["identity_conflict"] += 1
                conflict_keys.update((identity[1], id_urls[identity[0]]))
                result["candidates"] = [item for item in result["candidates"]
                                        if item["property_id"] != identity[0]]
            continue
        id_urls[identity[0]] = identity[1]
        seen_ids.update(identity)
        result["candidates"].append(candidate)
    # Fresh registry entries are re-filtered against the current anchor, category,
    # radius, and guest requirements; expired entries are never silently reused.
    registry_retained = 0
    cache_path = getattr(config, "market_cache_file", None)
    if cache_path and not client.blocked:
        try:
            with MarketCache(cache_path) as cache:
                for saved in cache.get_properties(config.registry_freshness_seconds):
                    if saved.get("source") != "booking_page":
                        continue
                    candidate, _ = _candidate(saved, config, anchor, kind, source="booking_page", base=source_url)
                    if candidate is None:
                        continue
                    key = _url_key(candidate["url"])
                    if key in conflict_keys or key in own_urls or candidate["property_id"] == own_id or any(
                            token in seen_ids for token in (key, candidate["property_id"])):
                        continue
                    candidate["provenance"] = saved.get("provenance", {})
                    candidate["verified_at"] = saved["verified_at"]
                    candidate["registry_retained"] = True
                    result["candidates"].append(candidate)
                    seen_ids.update((key, candidate["property_id"]))
                    registry_retained += 1
                stamp = datetime.now(timezone.utc).isoformat()
                for candidate in result["candidates"]:
                    if not candidate.get("registry_retained"):
                        cache.put_property(candidate, stamp, candidate.get("provenance", {}))
        except (OSError, ValueError, sqlite3.Error) as exc:
            errors.append({"stage": "registry", "error": str(exc)})
    coverage["search_pages_omitted"] = max(0, coverage["search_pages_planned"] - coverage["search_pages_requested"])
    coverage.update(properties_seen=len(pending), properties_encountered=appearances,
                    properties_unique=len(pending), properties_verified=len(result["candidates"]) - registry_retained,
                    properties_deduplicated=rejected["duplicate"], properties_registry_retained=registry_retained,
                    properties_geographically_excluded=rejected["outside_radius"],
                    properties_capacity_excluded=rejected["insufficient_capacity"],
                    properties_rejected=dict(rejected), http=_http_coverage(client))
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
    if config.provider in _OFFLINE:
        result["coverage"].update(_offline_policy())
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
                     *, public: bool = False, retrieved_at: str = "",
                     require_timestamp: bool = False, validated: bool = False) -> tuple[dict | None, str]:
    """Check explicit stay dates, declared availability, party fit, price, and currency.

    An ingestion stamp is never presented as a source observation.  A feed may
    declare ``observed_at`` (or ``source_observed_at``); that value, rather than
    the time InnPRED read the feed, governs freshness.  Public-page observations
    are made by InnPRED itself at retrieval time.
    """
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
    if declared_capacity is None and (any(raw.get(key) is not None for key in ("max_guests", "maxGuests"))
                                      or raw.get("occupancy") is not None):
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
    if public:
        property_url = _property_url(raw_url, candidate["url"])
        if property_url and _url_key(property_url) != _url_key(candidate["url"]):
            return None, "identity_conflict"
        offer_id = _identifier({"property_id": raw.get("property_id")})
        if offer_id and offer_id not in {candidate["property_id"], _url_key(candidate["url"])}:
            return None, "identity_conflict"
    url = (_property_url(raw_url, candidate["url"]) or candidate["url"]) if public else (_string(raw_url) or candidate["url"])
    if validated:
        # Normalization re-validates a provider quote.  Only an explicit
        # validated=True preserves the first pass's provenance; a raw feed
        # cannot spoof it by declaring those fields itself.
        declared = _string(raw.get("observed_at") or "") or None
        source_stamp = _string(raw.get("retrieved_at")) or retrieved_at
        source = raw.get("timestamp_source") or ("provider" if source_stamp else "innpred_ingestion")
        observation = raw.get("timestamp_is_observation")
        if type(observation) is not bool:
            observation = bool(source_stamp)
        ingested = _string(raw.get("ingested_at") or "") or retrieved_at or None
    else:
        declared = _string(raw.get("observed_at") or raw.get("source_observed_at"))
        if declared:
            try:
                parse_timestamp(declared)
            except ValueError:
                return None, "invalid_source_timestamp"
        source_stamp = declared or _string(raw.get("retrieved_at"))
        if public and not source_stamp:
            # InnPRED fetched and observed this page itself; ingestion is observation.
            declared = source_stamp = retrieved_at
            source = "innpred_retrieval"
        elif declared:
            source = "provider_observation"
        elif source_stamp:
            source = "provider"
        elif require_timestamp:
            return None, "missing_source_timestamp"
        else:
            source = "innpred_ingestion"
            # The ingestion clock is retained for age checks, but explicitly
            # marked as not being a source observation.
            source_stamp = retrieved_at
        observation = bool(source_stamp and not (source == "innpred_ingestion"))
        ingested = retrieved_at or None
    # These terms are declarations, not inferred defaults. Malformed terms cannot
    # be used as evidence of equivalence between rate plans.
    for field in ("refundable", "breakfast_included", "tax_included", "fees_included"):
        if field in raw and raw[field] is not None and type(raw[field]) is not bool:
            return None, "invalid_rate_terms"
    for field in ("room_category", "rate_plan"):
        if field in raw and raw[field] is not None and not isinstance(raw[field], str):
            return None, "invalid_rate_terms"
    quote = {"property_id": candidate["property_id"], "date": checkin, "checkin": checkin, "checkout": checkout,
             "currency": code, "price": price, "available": available, "max_guests": limit, "guests": party,
             "room_type": _string(raw.get("room_type", raw.get("roomType"))) or candidate.get("room_type", ""),
             "url": url, "retrieved_at": source_stamp,
             "observed_at": declared or None, "ingested_at": ingested or None,
             "timestamp_source": source, "timestamp_is_observation": observation}
    for field in ("room_category", "rate_plan", "refundable", "breakfast_included", "tax_included", "fees_included",
                  "mandatory_fees", "price_semantics", "provenance", "parser_version", "timestamp_source",
                  "retrieved_at_source", "observed_at", "ingested_at", "timestamp_is_observation"):
        if field in raw:
            quote[field] = raw[field]
    return quote, ""


def quote_key(quote: dict) -> tuple:
    """Identify equivalent observations regardless of retrieval timestamp or tracking URL."""
    return tuple(str(quote.get(key, "")) for key in ("property_id", "date", "guests", "currency", "available", "price",
                      "max_guests", "room_type", "room_category", "rate_plan", "refundable", "breakfast_included",
                      "tax_included", "fees_included", "mandatory_fees", "price_semantics", "retrieved_at"))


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
    per_night = coverage["per_night"] = {
        day: {"rejected_offers": 0, "request_failures": 0, "budget_omissions": 0}
        for day in stays
    }
    observed_by_day: dict[str, set[str]] = {day: set() for day in stays}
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
            raw_day = raw.get("date") or raw.get("checkin") or raw.get("checkinDate")
            if isinstance(raw_day, str) and raw_day in per_night:
                per_night[raw_day]["rejected_offers"] += 1
            continue
        candidate = by_id[next(iter(matches))]
        raw_day = raw.get("date") or raw.get("checkin") or raw.get("checkinDate")
        if isinstance(raw_day, str) and raw_day in observed_by_day:
            observed_by_day[raw_day].add(candidate["property_id"])
        quote, reason = comparable_quote(raw, candidate, stays,
                                         None if getattr(config, "convert_currencies", False) else currency_code(config.currency),
                                         retrieved_at=stamp,
                                         require_timestamp=getattr(config, "require_quote_timestamp", False))
        if quote is None:
            rejected[reason] += 1
            raw_day = raw.get("date") or raw.get("checkin") or raw.get("checkinDate")
            if isinstance(raw_day, str) and raw_day in per_night:
                per_night[raw_day]["rejected_offers"] += 1
        else:
            result["quotes"].append(quote)
    coverage["_observed_by_day"] = {day: sorted(ids) for day, ids in observed_by_day.items()}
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
    quote_currency = None if getattr(config, "convert_currencies", False) else currency
    per_night = coverage["per_night"] = {}
    observed_by_day: dict[str, set[str]] = {day: set() for day in stays}

    def harvest(item: dict, candidate: dict, day: str, priced: set[str]) -> None:
        observed_by_day[day].add(candidate["property_id"])
        declared_id = _identifier(item)
        if (declared_id and candidate["property_id"] != _url_key(candidate["url"])
                and declared_id != candidate["property_id"]):
            rejected["identity_conflict"] += 1
            return
        if property_type(item) and type_key(property_type(item)) != type_key(candidate["property_type"]):
            rejected["type_mismatch"] += 1
            return
        diagnostics: list[dict] = []
        parsed = offers(item, diagnostics=diagnostics)
        for diagnostic in diagnostics:
            if diagnostic.get("status") == "rejected":
                rejected["parser_" + str(diagnostic.get("reason") or "unknown")] += 1
        for raw in parsed:
            raw = dict(raw, provenance={"parser": raw.get("_parser", "json_ld_offer"),
                                        "property": "enclosing_record", "context": "direct"})
            quote, reason = comparable_quote(raw, candidate, {day: stays[day]}, quote_currency,
                                             public=True, retrieved_at=stamp)
            if quote is None:
                rejected[reason] += 1
            else:
                result["quotes"].append(quote)
                if quote["available"] and quote["price"] is not None:
                    priced.add(quote["property_id"])

    priced_by_day: dict[str, set[str]] = {day: set() for day in stays}
    queues: dict[str, list[tuple[str, dict | None]]] = {}
    for day, (checkout, guests) in stays.items():
        per_night[day] = {"search_pages_requested": 0, "search_pages_fetched": 0,
                          "property_pages_requested": 0, "priced_properties": 0,
                          "rejected_offers": 0, "request_failures": 0, "budget_omissions": 0}
        try:
            searches = [(url, None) for url in _search_urls(config, day, checkout, guests)]
        except ValueError as exc:
            errors.append({"stage": "quote_search", "date": day, "error": str(exc)})
            searches = []
        properties = [(_dated_property_url(c["url"], day, checkout, guests, currency), c)
                      for c in candidates.values() if c.get("url")
                      and (c.get("max_guests") is None or c["max_guests"] >= guests)]
        queues[day] = searches + properties

    # One attempt per night per round: initial horizon breadth precedes depth.
    # Actual retries, redirects, robots and browser requests are charged by HTTP.
    while candidates and any(queues.values()) and not client.blocked and client.request_count < config.max_requests:
        for day in stays:
            night, queue, priced = per_night[day], queues[day], priced_by_day[day]
            if client.blocked or client.request_count >= config.max_requests:
                break
            if night["search_pages_requested"] + night["property_pages_requested"] >= config.max_pages:
                queue.clear()
                continue
            while queue and queue[0][1] is not None and queue[0][1]["property_id"] in priced:
                queue.pop(0)
            if not queue:
                continue
            url, candidate = queue.pop(0)
            before = len(errors)
            before_rejected = rejected.total()
            if candidate is None:
                night["search_pages_requested"] += 1
                items, effective = _page(client, url, errors, "quote_search")
                if len(errors) == before:
                    night["search_pages_fetched"] += 1
                elif errors[-1].get("code") in {"policy_denied", "rate_limited", "challenge", "budget_exhausted"}:
                    client.blocked = True
                for item in items:
                    public = _property_url(item.get("url") or item.get("@id"), effective)
                    match = by_url.get(_url_key(public)) if public else candidates.get(_identifier(item))
                    if match:
                        harvest(item, match, day, priced)
            else:
                night["property_pages_requested"] += 1
                items, effective = _page(client, url, errors, "quote_property_page")
                if len(errors) != before and errors[-1].get("code") in {
                        "policy_denied", "rate_limited", "challenge", "budget_exhausted"}:
                    client.blocked = True
                if _url_key(effective) != _url_key(candidate["url"]):
                    rejected["unexpected_property_redirect"] += 1
                else:
                    item = _match_detail(items, effective)
                    if item:
                        harvest(item, candidate, day, priced)
            night["request_failures"] = night.get("request_failures", 0) + len(errors) - before
            night["rejected_offers"] = night.get("rejected_offers", 0) + rejected.total() - before_rejected
    for day, night in per_night.items():
        night["priced_properties"] = len(priced_by_day[day])
        if client.request_count >= config.max_requests:
            night["budget_omissions"] = len(queues[day])
    coverage["_observed_by_day"] = {day: sorted(ids) for day, ids in observed_by_day.items()}
    http = _http_coverage(client)
    previous = discovery.get("coverage", {}).get("http", {})
    # A fresh quote client may never request anything (e.g. discovery failed or
    # found no candidates). Its initial state must not erase discovery evidence.
    if http.get("reason") == "not_checked" and isinstance(previous, dict):
        http.update({key: previous[key] for key in POLICY_EVIDENCE_KEYS if key in previous})
    for night in per_night.values():
        night.update({key: http[key] for key in POLICY_EVIDENCE_KEYS if key in http})
    coverage.update(complete=False, http=http, quotes_rejected=dict(rejected),
                    budget_strategy=config.budget_strategy)
    result["fetched_urls"] = client.fetched_urls


def _summarize_nights(config: Config, discovery: dict, result: dict,
                      stays: dict[str, tuple[str, int]]) -> None:
    """Describe candidate-night evidence; these counts overlap and are not inventory claims."""
    coverage = result["coverage"]
    nights = coverage.setdefault("per_night", {})
    observed_by_day = coverage.pop("_observed_by_day", {})
    now = datetime.now(timezone.utc)
    max_age = getattr(config, "observation_max_age_seconds", 86400)
    for day, (_, guests) in stays.items():
        night = nights.setdefault(day, {})
        eligible = {p["property_id"] for p in discovery.get("candidates", [])
                    if isinstance(p, dict) and isinstance(p.get("property_id"), str)
                    and (p.get("max_guests") is None or
                         (type(p.get("max_guests")) is int and p["max_guests"] >= guests))}
        observations = [q for q in result["quotes"] if q.get("date") == day and q.get("property_id") in eligible]
        observed = ({q["property_id"] for q in observations} | set(observed_by_day.get(day, ()))) & eligible
        fresh = []
        stale = set()
        for quote in observations:
            try:
                age = (now - parse_timestamp(quote.get("retrieved_at"))).total_seconds()
            except (ValueError, TypeError):
                continue
            if age > max_age:
                stale.add(quote["property_id"])
            elif age >= -1:
                fresh.append(quote)
        priced = {q["property_id"] for q in fresh if q.get("available") is True and q.get("price") is not None}
        unavailable = {q["property_id"] for q in fresh if q.get("available") is False} - priced
        night.update(eligible_properties=len(eligible), observed_properties=len(observed),
                     priced_properties=len(priced), unavailable_properties=len(unavailable),
                     unknown_availability=len(eligible - priced - unavailable),
                     missing_properties=len(eligible - observed), stale_observations=len(stale))
        night.setdefault("rejected_offers", 0)
        night.setdefault("request_failures", 0)
        night.setdefault("budget_omissions", 0)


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
    if config.provider in _OFFLINE:
        result["coverage"].update(_offline_policy())
    unique = {quote_key(quote): quote for quote in result["quotes"]}
    result["coverage"].update(quote_count=len(unique), duplicate_quotes=len(result["quotes"]) - len(unique),
                              nights_requested=len(stays),
                              nights_priced=len({q["date"] for q in unique.values() if q["available"] and q["price"] is not None}))
    result["quotes"] = list(unique.values())
    _summarize_nights(config, discovery, result, stays)
    evidence = (result["coverage"] if config.provider in _OFFLINE else
                result["coverage"].get("http", discovery.get("coverage", {}).get("http", {})))
    for night in result["coverage"]["per_night"].values():
        night.update({key: evidence[key] for key in POLICY_EVIDENCE_KEYS if key in evidence})
    if result["errors"]:
        result["coverage"]["complete"] = False
    return result
