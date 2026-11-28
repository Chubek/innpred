"""Extract conservative property metadata and explicit nightly offers from public HTML."""
from __future__ import annotations

import json
import math
import re
from datetime import date, timedelta
from html.parser import HTMLParser
from urllib.parse import urlsplit

TYPES = {"Hotel", "LodgingBusiness", "Hostel", "Motel", "BedAndBreakfast", "Resort", "Apartment", "VacationRental"}
_TYPE_ALIASES = {"apartmentcomplex": "Apartment", "guesthouse": "GuestHouse", "guesthouses": "GuestHouse"}
_TYPE_KEYS = {typ.lower(): typ for typ in TYPES} | _TYPE_ALIASES
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


def type_key(value: object) -> str:
    """Normalize spelling without treating generic lodging as a specific type."""
    if not isinstance(value, str):
        return ""
    value = re.split(r"[/#: ]", value.rstrip("/"))[-1] if "://" in value or ":" in value else value
    key = re.sub(r"[^a-z0-9]", "", value.lower())
    return _TYPE_KEYS.get(key, value.strip()).casefold().replace(" ", "")


class Page(HTMLParser):
    """Collect JSON-LD scripts, scoped property card links and card data attributes."""

    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self.links: list[str] = []
        self.cards: list[dict] = []
        self._parts: list[str] | None = None
        self._stack: list[str] = []
        self._card_depth: int | None = None
        self._title_depth: int | None = None
        self._card: dict = {}
        self._title: list[str] = []

    def handle_starttag(self, tag: str, raw_attrs: list[tuple[str, str | None]]) -> None:
        attrs = {key: value or "" for key, value in raw_attrs}
        if tag not in _VOID:
            self._stack.append(tag)
        if tag == "script" and attrs.get("type", "").lower().split(";", 1)[0].strip() == "application/ld+json":
            self._parts = []
        role = attrs.get("data-testid")
        if role == "property-card" and self._card_depth is None and tag not in _VOID:
            self._card_depth = len(self._stack)
            self._title = []
            self._card = {"_card": True, "name": attrs.get("data-property-name"),
                          "property_id": attrs.get("data-property-id") or attrs.get("data-hotelid"),
                          "property_type": attrs.get("data-property-type"),
                          "latitude": attrs.get("data-latitude"), "longitude": attrs.get("data-longitude"),
                          "max_guests": attrs.get("data-max-guests")}
        if self._card_depth is not None:
            # Only consume explicitly labeled offer data, not localized display prices.
            if role in {"property-card", "nightly-offer"} and attrs.get("data-checkin") and attrs.get("data-checkout"):
                available = attrs.get("data-available", "").casefold()
                self._card.setdefault("offers", []).append({
                    "checkin": attrs["data-checkin"], "checkout": attrs["data-checkout"],
                    "guests": attrs.get("data-guests"), "currency": attrs.get("data-currency"),
                    "price": attrs.get("data-price"), "max_guests": attrs.get("data-max-guests"),
                    "room_type": attrs.get("data-room-type"),
                    "available": available == "true" if available in {"true", "false"} else None,
                })
            if role == "title" and tag not in _VOID:
                self._title_depth = len(self._stack)
            href = attrs.get("href")
            if tag == "a" and href:
                try:
                    property_link = urlsplit(href).path.startswith("/hotel/")
                except ValueError:
                    property_link = False
                if role == "title-link" or (property_link and "url" not in self._card):
                    self._card["url"] = href
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._parts is not None:
            self.scripts.append("".join(self._parts))
            self._parts = None
        try:
            depth = len(self._stack) - self._stack[::-1].index(tag)
        except ValueError:
            return
        del self._stack[depth - 1:]
        if self._title_depth is not None and depth <= self._title_depth:
            self._title_depth = None
        if self._card_depth is not None and depth <= self._card_depth:
            if self._title and not self._card.get("name"):
                self._card["name"] = " ".join("".join(self._title).split())
            self.cards.append(self._card)
            self._card_depth = None

    def handle_data(self, data: str) -> None:
        if self._parts is not None:
            self._parts.append(data)
        elif self._title_depth is not None:
            self._title.append(data)


def records(html: str) -> tuple[list[dict], list[str]]:
    """Return property records from JSON-LD (including ItemList) and property cards."""
    page = Page()
    page.feed(html)
    result: list[dict] = []
    for script in page.scripts:
        try:
            pending = [json.loads(script)]
        except (ValueError, RecursionError):
            continue
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(reversed(node))
            elif isinstance(node, dict):
                if property_type(node):
                    result.append(node)
                for field in ("@graph", "itemListElement", "item", "mainEntity"):
                    if field in node:
                        value = node[field]
                        # ItemList links are candidates to verify, not evidence of type or coordinates.
                        if field == "item" and isinstance(value, str):
                            if value.startswith(("https://", "/hotel/")):
                                result.append({"url": value, "name": node.get("name")})
                        elif field == "item" and isinstance(value, dict) and not property_type(value):
                            url = value.get("url") or value.get("@id")
                            if isinstance(url, str):
                                result.append({"url": url, "name": value.get("name") or node.get("name")})
                        pending.append(value)
    return result + page.cards, page.links


def property_type(record: dict) -> str:
    explicit = record.get("property_type") or record.get("propertyType") or record.get("type")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    types = record.get("@type", [])
    types = [types] if isinstance(types, str) else types
    if not isinstance(types, list):
        return ""
    known = [_TYPE_KEYS[key] for value in types if (key := type_key(value)) in _TYPE_KEYS]
    return next((kind for kind in known if kind != "LodgingBusiness"), known[0] if known else "")


def coordinates(record: dict) -> tuple[float, float] | None:
    geo = record.get("geo") or record
    if not isinstance(geo, dict):
        return None
    try:
        raw = geo["latitude"], geo["longitude"]
        if any(isinstance(value, bool) for value in raw):
            return None
        lat, lon = map(float, raw)
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Return great-circle distance in kilometers."""
    x1, y1 = map(math.radians, a)
    x2, y2 = map(math.radians, b)
    delta = math.sin((x2 - x1) / 2) ** 2 + math.cos(x1) * math.cos(x2) * math.sin((y2 - y1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(max(0, min(1, delta))))


def positive_int(value: object) -> int | None:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) < 10:
        return int(value) or None
    return None


def capacity(record: dict) -> int | None:
    value = record.get("max_guests") or record.get("maxGuests")
    occupancy = record.get("occupancy")
    if value is None and isinstance(occupancy, dict):
        value = occupancy.get("maxValue", occupancy.get("value"))
    return positive_int(value)


def stay_dates(raw: dict, *, allow_date_only: bool = True) -> tuple[str, str] | None:
    """Accept an explicit one-night stay; validity periods and broad rates are not stays."""
    checkin = raw.get("checkin", raw.get("checkinDate"))
    checkout = raw.get("checkout", raw.get("checkoutDate"))
    day = raw.get("date", raw.get("stayDate"))
    if allow_date_only and day is not None and checkin is None and checkout is None:
        checkin = day
        try:
            checkout = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        except (TypeError, ValueError, OverflowError):
            return None
    if not isinstance(checkin, str) or not isinstance(checkout, str):
        return None
    try:
        first, last = date.fromisoformat(checkin), date.fromisoformat(checkout)
    except ValueError:
        return None
    if (first.isoformat() != checkin or last.isoformat() != checkout or (last - first).days != 1
            or (day is not None and day != checkin)):
        return None
    return checkin, checkout


def offers(record: dict) -> list[dict]:
    """Extract offer records associated with a property (never aggregate lead prices)."""
    found: list[dict] = []
    pending = [record.get("offers"), record.get("makesOffer"), record.get("containsPlace")]
    while pending:
        raw = pending.pop()
        if isinstance(raw, list):
            pending.extend(reversed(raw))
        elif isinstance(raw, dict):
            pending.extend([raw.get("offers"), raw.get("makesOffer")])
            if stay_dates(raw) is None or "aggregateoffer" in str(raw.get("@type", "")).casefold():
                continue
            item = raw.get("itemOffered")
            if not isinstance(item, dict):
                item = {}
            offer = dict(raw)
            offer.setdefault("max_guests", capacity(raw) or capacity(item))
            offer.setdefault("room_type", item.get("name"))
            found.append(offer)
    return found
