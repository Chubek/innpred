"""Reduce validated observations to per-night comparable market statistics."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from statistics import mean

from .config import Config
from .parsers import type_key
from .sources import assertion_covers, comparable_quote, currency_code, quote_key, requested_stays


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
                or type(distance) not in (int, float) or not 0 <= distance <= config.radius_km):
            rejected["invalid_candidate"] += 1
            continue
        properties.setdefault(ident, candidate)

    currency = currency_code(config.currency)
    unique: dict[tuple, dict] = {}
    for raw in quote_result["quotes"]:
        candidate = properties.get(raw.get("property_id"))
        if candidate is None:
            rejected["not_a_comparable_property"] += 1
            continue
        quote, reason = comparable_quote(raw, candidate, stays, currency)
        if quote is None:
            rejected[reason] += 1
        else:
            unique.setdefault(quote_key(quote), quote)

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

    nights = [_night(day, currency, by_day[day], properties) for day in stays]
    priced_nights = sum(night["count"] > 0 for night in nights)
    status = "ok" if priced_nights == len(stays) else "partial" if priced_nights else "insufficient_data"
    errors = [*discovery["errors"], *quote_result["errors"]]
    # The transport carries monotonic scheduling state between workers, not in published market metadata.
    def public_coverage(data: dict) -> dict:
        return {**data, "http": {key: value for key, value in data["http"].items() if key != "next_request_at"}} if "http" in data else dict(data)

    discovery_coverage, quote_coverage = discovery["coverage"], quote_result["coverage"]
    snapshot = discovery_coverage.get("feed_snapshot")
    coverage = {"complete": (not errors and not rejected and currency == currency_code(config.currency)
                             and bool(snapshot) and snapshot == quote_coverage.get("feed_snapshot")
                             and all(stage.get("complete") is True and assertion_covers(stage, config, source, stays)
                                     for stage in (discovery_coverage, quote_coverage))),
                "discovery": public_coverage(discovery_coverage), "quotes": public_coverage(quote_coverage),
                "fetched_urls": list(dict.fromkeys([*discovery["fetched_urls"], *quote_result["fetched_urls"]])),
                "candidate_count": len(properties), "quote_count": len(quotes), "nights_requested": len(stays),
                "nights_priced": priced_nights, "currencies_seen": sorted(currencies), "rejected": dict(rejected)}
    return {"source": source, "currency": currency, "horizon": list(horizon), "guest_counts": list(guest_counts),
            "nights": nights, "properties": list(properties.values()), "quotes": quotes,
            "coverage": coverage, "errors": errors, "status": status}
