"""JSON record constructors for occupancy, quotes and normalized markets."""
from __future__ import annotations

import json
import math
import re
from datetime import date as Date
from datetime import timedelta


def _text(value: object, key: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or (not optional and not value.strip()):
        raise ValueError(f"{key} must be {'a string or null' if optional else 'a nonempty string'}")
    return value


def _count(value: object, key: str, minimum: int = 0, *, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if type(value) is not int or value < minimum:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return value


def _number(value: object, key: str, low: float = 0.0, high: float = math.inf) -> float | None:
    if value is None:
        return None
    try:
        if type(value) in (int, float) and low <= value <= high and math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ValueError(f"{key} must be a finite number between {low} and {high}, or null")


def _boolean(value: object, key: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _day(value: object, key: str) -> str:
    if type(value) is Date:
        return value.isoformat()
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return Date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise ValueError(f"{key} must be a YYYY-MM-DD date")


def _currency(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{3}", value):
        raise ValueError("currency must be a three-letter currency code")
    return value.upper()


def _json(value: object) -> None:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("record must be JSON-serializable with finite numbers") from exc


def _pick(record: dict, keys: str) -> dict:
    return {key: record[key] for key in keys.split() if key in record}


def make_occupancy(
    reservations: int | dict, occupied_rooms: int | None = None, empty_rooms: int | None = None,
    guests: int = 0, **extra: object,
) -> dict:
    """Validate counts and preserve optional JSON logistics metadata."""
    if isinstance(reservations, dict):
        state = dict(reservations)
    else:
        state = dict(extra, reservations=reservations, occupied_rooms=occupied_rooms, empty_rooms=empty_rooms, guests=guests)
    fields = ("reservations", "occupied_rooms", "empty_rooms", "guests")
    state.setdefault("guests", 0)
    for field in fields:
        _count(state.get(field), field)
    if "by_date" in state:
        by_date = state["by_date"]
        if not isinstance(by_date, dict):
            raise ValueError("occupancy.by_date must be an object keyed by date")
        for day, night in by_date.items():
            if not isinstance(day, str) or not isinstance(night, dict):
                raise ValueError("occupancy.by_date must map ISO date strings to objects")
            _day(day, "occupancy.by_date key")
            for field in fields:
                if field in night:
                    _count(night[field], f"occupancy.by_date.{day}.{field}")
    _json(state)
    return state


def make_candidate(
    property_id: str | dict, name: str | None = None, url: str | None = None, property_type: str | None = None,
    latitude: float | None = None, longitude: float | None = None, distance_km: float | None = None,
    max_guests: int | None = None, room_type: str | None = None, source: str | dict | None = None,
) -> dict:
    """Build one property record. Unknown optional metadata stays null."""
    if isinstance(property_id, dict):
        return make_candidate(**_pick(property_id, "property_id name url property_type latitude longitude distance_km max_guests room_type source"))
    if source is not None and not isinstance(source, (str, dict)):
        raise ValueError("source must be a string or object")
    _json(source)
    return {
        "property_id": _text(property_id, "property_id"), "name": _text(name, "name", optional=True),
        "url": _text(url, "url", optional=True), "property_type": _text(property_type, "property_type", optional=True),
        "latitude": _number(latitude, "latitude", -90, 90), "longitude": _number(longitude, "longitude", -180, 180),
        "distance_km": _number(distance_km, "distance_km"), "max_guests": _count(max_guests, "max_guests", 1, optional=True),
        "room_type": _text(room_type, "room_type", optional=True), "source": source,
    }


def make_quote(
    property_id: str | dict, date: str | Date | None = None, checkin: str | Date | None = None,
    checkout: str | Date | None = None, currency: str | None = None, price: float | None = None,
    available: bool = True, max_guests: int | None = None, room_type: str | None = None,
    url: str | None = None, retrieved_at: str | None = None, *, guests: int | None = None,
) -> dict:
    """Build a quote from a stay date alone or a one-night checkin/checkout pair.

    If also supplied with the pair, date must equal checkin. Unavailable
    offers have no price; other reported prices require a currency tag.
    """
    if isinstance(property_id, dict):
        return make_quote(**_pick(property_id, "property_id date checkin checkout currency price available max_guests room_type url retrieved_at guests"))
    if checkin is None and checkout is None:
        checkin = _day(date, "date")
        try:
            checkout = (Date.fromisoformat(checkin) + timedelta(days=1)).isoformat()
        except OverflowError as exc:
            raise ValueError("quote checkout exceeds the supported date range") from exc
    else:
        checkin = _day(checkin, "checkin")
        checkout = _day(checkout, "checkout")
    night = checkin if date is None else _day(date, "date")
    if checkin != night or (Date.fromisoformat(checkout) - Date.fromisoformat(checkin)).days != 1:
        raise ValueError("quote must span exactly one night starting on date")
    available = _boolean(available, "available")
    price = _number(price, "price")
    currency = _currency(currency)
    if price is not None:
        if not available:
            raise ValueError("an unavailable quote must not have a price")
        if price <= 0 or currency is None:
            raise ValueError("a quote price must be positive and currency-tagged")
    return {
        "property_id": _text(property_id, "property_id"), "date": night, "checkin": checkin, "checkout": checkout,
        "currency": currency, "price": price, "available": available,
        "max_guests": _count(max_guests, "max_guests", 1, optional=True), "room_type": _text(room_type, "room_type", optional=True),
        "url": _text(url, "url", optional=True), "retrieved_at": _text(retrieved_at, "retrieved_at", optional=True),
        **({"guests": _count(guests, "guests", 1)} if guests is not None else {}),
    }


def make_market_night(
    date: str | Date | dict, currency: str | None = None, median: float | None = None, p25: float | None = None,
    p75: float | None = None, minimum: float | None = None, maximum: float | None = None, count: int = 0,
    available_count: int = 0, mean_distance_km: float | None = None, spread: float | None = None,
    imputed: bool = False, property_ids: list[str] | tuple[str, ...] | None = None, quality: str | dict | None = None,
) -> dict:
    """Build per-night statistics; absent prices remain null."""
    if isinstance(date, dict):
        return make_market_night(**_pick(date, "date currency median p25 p75 minimum maximum count available_count mean_distance_km spread imputed property_ids quality"))
    if property_ids is not None and not isinstance(property_ids, (list, tuple)):
        raise ValueError("property_ids must be a sequence of strings")
    if quality is not None and not isinstance(quality, (str, dict)):
        raise ValueError("quality must be a string or object")
    _json(quality)
    return {
        "date": _day(date, "date"), "currency": _currency(currency), "median": _number(median, "median"),
        "p25": _number(p25, "p25"), "p75": _number(p75, "p75"), "minimum": _number(minimum, "minimum"),
        "maximum": _number(maximum, "maximum"), "count": _count(count, "count"),
        "available_count": _count(available_count, "available_count"), "spread": _number(spread, "spread"),
        "mean_distance_km": _number(mean_distance_km, "mean_distance_km"), "imputed": _boolean(imputed, "imputed"),
        "property_ids": [_text(prop, "property_id") for prop in property_ids or ()], "quality": quality,
    }


def make_market_snapshot(
    source: dict, currency: str | None = None, horizon: list[str] | tuple[str, ...] = (),
    guest_counts: list[int] | tuple[int, ...] = (), nights: list[dict] | None = None,
    properties: list[dict] | None = None, quotes: list[dict] | None = None,
    coverage: dict | None = None, errors: list | None = None, status: str = "ok",
) -> dict:
    """Assemble a JSON market snapshot from normalized observations."""
    if not isinstance(source, dict) or (coverage is not None and not isinstance(coverage, dict)):
        raise ValueError("source and coverage must be objects")
    if not isinstance(horizon, (list, tuple)) or not isinstance(guest_counts, (list, tuple)) or len(horizon) != len(guest_counts):
        raise ValueError("horizon and guest_counts must be sequences of equal length")
    for key, records in (("nights", nights), ("properties", properties), ("quotes", quotes)):
        if records is not None and (not isinstance(records, list) or any(not isinstance(record, dict) for record in records)):
            raise ValueError(f"{key} must be a list of objects")
    if errors is not None and not isinstance(errors, list):
        raise ValueError("errors must be a list")
    snapshot = {
        "source": source, "currency": _currency(currency), "horizon": [_day(day, "date") for day in horizon],
        "guest_counts": [_count(count, "guests", 1) for count in guest_counts], "nights": nights or [],
        "properties": properties or [], "quotes": quotes or [], "coverage": coverage or {},
        "errors": errors or [], "status": _text(status, "status"),
    }
    _json(snapshot)
    return snapshot
