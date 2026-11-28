"""Transparent baseline price trace; not a trained statistical model."""
from __future__ import annotations

import json
import statistics
from datetime import date, timedelta

FIELDS = ("reservations", "occupied_rooms", "empty_rooms")


def occupancy(data: dict) -> dict:
    result = {field: int(data[field]) for field in FIELDS}
    if any(value < 0 for value in result.values()):
        raise ValueError("occupancy counts cannot be negative")
    result["guests"] = int(data.get("guests", 0))
    if result["guests"] < 0:
        raise ValueError("guests cannot be negative")
    return result


def load_occupancy(path) -> dict:
    with open(path, encoding="utf-8") as f:
        return occupancy(json.load(f))


def changed_enough(previous: dict | None, current: dict, config) -> bool:
    if previous is None:
        return True
    return any(abs(current[field] - previous[field]) >= getattr(config, field + "_trigger")
               for field in FIELDS if getattr(config, field + "_trigger") > 0)


def predict(snapshot: dict, state: dict, config, *, today: date | None = None) -> dict:
    """Median comparable nightly offer, occupancy pressure, guest factor, weekday adjustment.

    Prices with missing currency, mixed currencies, missing dates or no prices are never invented.
    This is a deterministic scenario projection, not an availability or price guarantee.
    """
    by_currency: dict[str, list[float]] = {}
    for prop in snapshot["properties"]:
        for offer in prop["offers"]:
            currency = offer.get("currency")
            if currency and isinstance(offer.get("price"), (float, int)) and offer["price"] > 0:
                by_currency.setdefault(currency, []).append(offer["price"])
    if not by_currency:
        return {"status": "insufficient_data", "reason": "no comparable offers with currency",
                "trace": [], "comparable_count": len(snapshot["properties"])}
    currency = max(sorted(by_currency), key=lambda c: len(by_currency[c]))
    prices = by_currency[currency]
    baseline = statistics.median(prices)
    total = state["occupied_rooms"] + state["empty_rooms"]
    utilization = state["occupied_rooms"] / total if total else 0
    # Clamp pressure: explicit bounds make this baseline predictable and auditable.
    pressure = max(0.75, min(1.35, 0.85 + 0.45 * utilization + 0.005 * state["reservations"]))
    guest_factor = 1 + 0.08 * max(0, config.guests - 2)
    start = today or date.today()
    trace = []
    for offset in range(config.nights):
        day = start + timedelta(days=offset)
        weekend = 1.05 if day.weekday() in (4, 5) else 1.0
        trace.append({"date": day.isoformat(), "price": round(baseline * pressure * guest_factor * weekend, 2),
                      "currency": currency})
    return {"status": "ok", "method": "median_comparables_baseline", "trace": trace,
            "comparable_count": len(snapshot["properties"]), "priced_offer_count": len(prices),
            "baseline": baseline, "occupancy": state, "requested_guests": config.guests,
            "caveat": "Scenario estimate from visible offers, not a quote or trained forecast"}
