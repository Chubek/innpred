"""Reduce validated observations to per-night comparable market statistics."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime, timezone
from statistics import mean

from .config import Config
from .parsers import type_key
from .provider import OBSERVATION_VERSION, parse_timestamp
from .sources import assertion_covers, comparable_quote, currency_code, requested_stays


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    index = (len(values) - 1) * q
    low, high = math.floor(index), math.ceil(index)
    return values[low] + (index - low) * (values[high] - values[low])


def _night(day: str, currency: str | None, quotes: list[dict], properties: dict[str, dict]) -> dict:
    priced: dict[str, float] = {}
    available: set[str] = set()
    for quote in quotes:
        ident, price = quote["property_id"], quote["price"]
        if quote["available"]:
            available.add(ident)
            if price is not None and (ident not in priced or price < priced[ident]):
                # Each property contributes at most one rate: its cheapest comparable offer.
                priced[ident] = price
    values = sorted(priced.values())
    p25, p75 = _quantile(values, 0.25), _quantile(values, 0.75)
    return {"date": day, "currency": currency, "median": _quantile(values, 0.5),
            "p25": p25, "p75": p75, "minimum": values[0] if values else None,
            "maximum": values[-1] if values else None, "count": len(values), "available_count": len(available),
            "mean_distance_km": mean(properties[key]["distance_km"] for key in priced) if priced else None,
            "spread": p75 - p25 if values else None, "imputed": False,
            "property_ids": sorted(priced), "quality": min(1.0, len(values) / 5)}


def normalize_market(discovery: dict, quote_result: dict, config: Config, horizon: list[str],
                     guest_counts: list[int], occupancy: dict) -> dict:
    """Summarize one currency without conversion, imputation or invented prices."""
    stays = requested_stays(horizon, guest_counts, config.max_guests)
    source = discovery["source"]
    kind = type_key(config.property_type or source.get("property_type"))
    properties: dict[str, dict] = {}
    rejected: Counter[str] = Counter()
    for candidate in discovery["candidates"]:
        ident, distance = candidate.get("property_id"), candidate.get("distance_km")
        if (not isinstance(ident, str) or not ident or not kind or type_key(candidate.get("property_type")) != kind
                or type(distance) not in (int, float) or not 0 <= distance <= config.radius_km
                or (candidate.get("max_guests") is not None and
                    (type(candidate["max_guests"]) is not int or candidate["max_guests"] < 1))):
            rejected["invalid_candidate"] += 1
            continue
        properties.setdefault(ident, candidate)

    currency = currency_code(config.currency)
    unique: dict[tuple, dict] = {}
    per_day: dict[str, dict[str, object]] = {
        day: {"observed": set(), "rejected": 0, "stale": set(), "unknown": set()}
        for day in stays
    }
    now = datetime.now(timezone.utc)
    max_age = getattr(config, "observation_max_age_seconds", 86400)
    stale_ages: list[float] = []
    for raw in quote_result["quotes"]:
        if not isinstance(raw, dict):
            rejected["invalid_quote"] += 1
            continue
        day = raw.get("date") or raw.get("checkin")
        stats = per_day.get(day) if isinstance(day, str) else None
        ident = raw.get("property_id")
        candidate = properties.get(ident) if isinstance(ident, str) else None
        if candidate is None:
            rejected["not_a_comparable_property"] += 1
            if stats is not None:
                stats["rejected"] += 1
            continue
        if stats is not None:
            stats["observed"].add(ident)
        quote, reason = comparable_quote(raw, candidate, stays, currency, validated=True)
        if quote is None:
            rejected[reason] += 1
            if stats is not None:
                stats["rejected"] += 1
                if reason == "missing_or_invalid_availability":
                    stats["unknown"].add(ident)
            continue
        try:
            stamp = parse_timestamp(quote.get("retrieved_at"))
        except ValueError:
            rejected["invalid_retrieval_timestamp"] += 1
            per_day[quote["date"]]["rejected"] += 1
            continue
        age = (now - stamp).total_seconds()
        # A freshly collected timestamp can be microseconds after the loop's
        # clock capture only if a caller concurrently produces observations.
        if age < -1:
            rejected["future_retrieval_timestamp"] += 1
            per_day[quote["date"]]["rejected"] += 1
            continue
        if age > max_age:
            rejected["stale_observation"] += 1
            stale_ages.append(age)
            per_day[quote["date"]]["stale"].add(ident)
            continue
        # Preserve only source-declared rate characteristics; never infer them.
        for field in ("rate_plan", "refundable", "breakfast_included", "tax_included",
                      "mandatory_fees", "price_semantics", "provenance", "parser_version",
                      "timestamp_source", "retrieved_at_source", "observed_at", "ingested_at",
                      "timestamp_is_observation"):
            if field in raw:
                quote[field] = raw[field]
        quote["observation_version"] = OBSERVATION_VERSION
        quote["age_seconds"] = max(0.0, age)
        quote.setdefault("timestamp_source", "provider_unspecified")
        # Same room/rate terms may have multiple prices; don't collapse different plans.
        key = tuple(str(quote.get(field, "")) for field in (
            "property_id", "checkin", "checkout", "guests", "currency", "available", "price",
            "max_guests", "room_type", "rate_plan", "refundable", "breakfast_included",
            "tax_included", "mandatory_fees", "retrieved_at"))
        unique.setdefault(key, quote)

    priced_pairs: dict[str, set[tuple[str, str]]] = defaultdict(set)
    currencies: set[str] = set()
    for quote in unique.values():
        code = quote["currency"]
        currencies.add(code)
        if quote["available"] and quote["price"] is not None:
            priced_pairs[code].add((quote["property_id"], quote["date"]))
    if currency is None and currencies:
        # Select by distinct priced property-night observations, not repeated room/rate variants.
        currency = min(currencies, key=lambda code: (-len(priced_pairs[code]), code))
    quotes: list[dict] = []
    by_day: dict[str, list[dict]] = defaultdict(list)
    for quote in unique.values():
        if quote["currency"] == currency:
            quotes.append(quote)
            by_day[quote["date"]].append(quote)
        else:
            rejected["mixed_currency"] += 1
            per_day[quote["date"]]["rejected"] += 1

    # If known rate characteristics disagree, do not call the cheapest plan comparable.
    for day, day_quotes in by_day.items():
        by_property: dict[str, list[dict]] = defaultdict(list)
        for quote in day_quotes:
            if quote["available"] and quote["price"] is not None:
                by_property[quote["property_id"]].append(quote)
        for ident, variants in by_property.items():
            terms = {tuple(str(q.get(k, "")) for k in ("room_type", "rate_plan", "refundable",
                     "breakfast_included", "tax_included", "mandatory_fees")) for q in variants}
            if len(terms) > 1:
                for quote in variants:
                    day_quotes.remove(quote)
                    quotes.remove(quote)
                rejected["incomparable_rate_plans"] += len(variants)
                per_day[day]["rejected"] += len(variants)

    nights = [_night(day, currency, by_day[day], properties) for day in stays]
    priced_nights = sum(night["count"] > 0 for night in nights)
    status = "ok" if priced_nights == len(stays) else "partial" if priced_nights else "insufficient_data"
    errors = [*discovery["errors"], *quote_result["errors"]]
    # The transport carries monotonic scheduling state between workers, not in published market metadata.
    def public_coverage(data: dict) -> dict:
        return {**data, "http": {key: value for key, value in data["http"].items() if key != "next_request_at"}} if "http" in data else dict(data)

    discovery_coverage, quote_coverage = discovery["coverage"], quote_result["coverage"]
    night_coverage = {}
    provider_nights = quote_coverage.get("per_night", {})
    for day, (_, guests) in stays.items():
        eligible = {ident for ident, prop in properties.items()
                    if prop.get("max_guests") is None or prop["max_guests"] >= guests}
        day_quotes = by_day[day]
        valid = {q["property_id"] for q in day_quotes if q["available"] and q["price"] is not None}
        unavailable = {q["property_id"] for q in day_quotes if not q["available"]} - valid
        observed = per_day[day]["observed"] & eligible
        reported = provider_nights.get(day, {}) if isinstance(provider_nights, dict) else {}
        night_coverage[day] = {
            "eligible_properties": len(eligible), "observed_properties": len(observed),
            "valid_offers": sum(q["available"] and q["price"] is not None for q in day_quotes),
            "priced_properties": len(valid), "rejected_offers": per_day[day]["rejected"] + reported.get("rejected_offers", 0),
            "unavailable_properties": len(unavailable),
            "unknown_availability": len(eligible - valid - unavailable),
            "missing_properties": len(eligible - observed), "stale_observations": len(per_day[day]["stale"]),
            "request_failures": reported.get("request_failures", 0),
            "budget_omissions": reported.get("budget_omissions", 0),
        }
    snapshot = discovery_coverage.get("feed_snapshot")
    coverage = {"complete": (not errors and not rejected and currency == currency_code(config.currency)
                             and bool(snapshot) and snapshot == quote_coverage.get("feed_snapshot")
                             and all(stage.get("complete") is True and assertion_covers(stage, config, source, stays)
                                     for stage in (discovery_coverage, quote_coverage))),
                "discovery": public_coverage(discovery_coverage), "quotes": public_coverage(quote_coverage),
                "fetched_urls": list(dict.fromkeys([*discovery["fetched_urls"], *quote_result["fetched_urls"]])),
                "candidate_count": len(properties), "quote_count": len(quotes), "nights_requested": len(stays),
                "nights_priced": priced_nights, "currencies_seen": sorted(currencies), "rejected": dict(rejected),
                "per_night": night_coverage, "observation_version": OBSERVATION_VERSION,
                "staleness": {"max_age_seconds": max_age, "stale_observations": len(stale_ages),
                              "oldest_stale_age_seconds": max(stale_ages) if stale_ages else None}}
    return {"source": source, "currency": currency, "horizon": list(horizon), "guest_counts": list(guest_counts),
            "nights": nights, "properties": list(properties.values()), "quotes": quotes,
            "coverage": coverage, "errors": errors, "status": status}
