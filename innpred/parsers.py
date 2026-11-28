"""Extract conservative property metadata and explicit nightly offers from public HTML."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta
from html.parser import HTMLParser
from urllib.parse import urlsplit

TYPES = {"Hotel", "LodgingBusiness", "Hostel", "Motel", "BedAndBreakfast", "Resort", "Apartment",
         "VacationRental", "GuestHouse", "Inn", "Cottage", "Campground", "HotelRoom"}
_TYPE_ALIASES = {"apartmentcomplex": "Apartment", "apartments": "Apartment",
                 "guesthouses": "GuestHouse", "guesthouse": "GuestHouse",
                 "bedbreakfast": "BedAndBreakfast", "bandb": "BedAndBreakfast",
                 "vacationrentals": "VacationRental", "holidayrental": "VacationRental",
                 "holidayhome": "VacationRental", "holidayhomes": "VacationRental"}
_TYPE_KEYS = {typ.lower(): typ for typ in TYPES} | _TYPE_ALIASES
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
MAX_SCRIPT_BYTES = 256 * 1024
MAX_SCRIPTS = 64
MAX_JSON_NODES = 10000
MAX_JSON_DEPTH = 40
MAX_OFFERS_NODES = 10000


def _diagnose(diagnostics: list[dict] | None, **event: object) -> None:
    if diagnostics is not None:
        diagnostics.append(event)


def type_key(value: object) -> str:
    """Normalize spelling without treating generic lodging as a specific type."""
    if not isinstance(value, str):
        return ""
    value = re.split(r"[/#: ]", value.rstrip("/"))[-1] if "://" in value or ":" in value else value
    key = re.sub(r"[^a-z0-9]", "", value.lower())
    return _TYPE_KEYS.get(key, value.strip()).casefold().replace(" ", "")


class Page(HTMLParser):
    """Collect JSON-LD scripts, scoped property card links and card data attributes."""

    def __init__(self, diagnostics: list[dict] | None = None) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self.links: list[str] = []
        self.cards: list[dict] = []
        self.diagnostics = diagnostics
        self._parts: list[str] | None = None
        self._script_size = 0
        self._script_count = 0
        self._malformed_script = False
        self._skipping_oversized_script = False
        self._in_script = False
        self._stack: list[str] = []
        self._card_depth: int | None = None
        self._title_depth: int | None = None
        self._card: dict = {}
        self._title: list[str] = []
        self._suppressed_depth: int | None = None

    def _finish_card(self, reason: str = "") -> None:
        if self._card_depth is None:
            return
        if self._title and not self._card.get("name"):
            self._card["name"] = " ".join("".join(self._title).split())
        # Synthetic card attributes have no evidence establishing their price convention.
        if reason and self._card.get("offers"):
            self._card.pop("offers")
            _diagnose(self.diagnostics, parser="property_card_attributes", status="rejected",
                      reason="malformed_card_context")
        self.cards.append(self._card)
        _diagnose(self.diagnostics, parser="property_card", status="recognized", reason=reason,
                  direct_fields=sorted(k for k, v in self._card.items() if not k.startswith("_") and v),
                  inferred_fields=[], missing_fields=[k for k in ("name", "url", "property_id")
                                                       if not self._card.get(k)])
        self._card_depth = self._title_depth = None
        self._suppressed_depth = None
        self._card, self._title = {}, []

    def handle_starttag(self, tag: str, raw_attrs: list[tuple[str, str | None]]) -> None:
        attrs = {key: value or "" for key, value in raw_attrs}
        if tag not in _VOID:
            self._stack.append(tag)
        if tag == "script":
            self._in_script = True
        if tag == "script" and attrs.get("type", "").lower().split(";", 1)[0].strip() == "application/ld+json":
            self._script_count += 1
            self._script_size = 0
            self._malformed_script = False
            self._skipping_oversized_script = False
            self._parts = [] if self._script_count <= MAX_SCRIPTS else None
            if self._parts is None:
                _diagnose(self.diagnostics, parser="json_ld", status="rejected", reason="script_count_limit")
        role = attrs.get("data-testid")
        # Ignore prices explicitly nested in obsolete/promotional display markup.
        classes = set(attrs.get("class", "").casefold().split())
        if (self._card_depth is not None and tag not in _VOID and self._suppressed_depth is None
                and (tag in {"del", "s", "strike"} or "hidden" in attrs
                     or classes & {"old-price", "crossed-out", "strikethrough", "discount", "promotion"})):
            self._suppressed_depth = len(self._stack)
        # An implicitly unclosed previous card must never absorb the next card.
        if role == "property-card" and self._card_depth is not None:
            self._finish_card("unclosed_before_next_card")
        if role == "property-card" and tag not in _VOID:
            self._card_depth = len(self._stack)
            self._title = []
            self._card = {"_card": True, "name": attrs.get("data-property-name"),
                          "property_id": attrs.get("data-property-id") or attrs.get("data-hotelid"),
                          "property_type": attrs.get("data-property-type"),
                          "latitude": attrs.get("data-latitude"), "longitude": attrs.get("data-longitude"),
                          "max_guests": attrs.get("data-max-guests")}
        if self._card_depth is not None:
            # Only consume explicitly labeled offer data, not localized display prices.
            if (self._suppressed_depth is None and role in {"property-card", "nightly-offer"}
                    and attrs.get("data-checkin") and attrs.get("data-checkout")):
                available = attrs.get("data-available", "").casefold()
                self._card.setdefault("offers", []).append({
                    "checkin": attrs["data-checkin"], "checkout": attrs["data-checkout"],
                    "guests": attrs.get("data-guests"), "currency": attrs.get("data-currency"),
                    "price": attrs.get("data-price"), "max_guests": attrs.get("data-max-guests"),
                    "room_type": attrs.get("data-room-type"),
                    "available": available == "true" if available in {"true", "false"} else None,
                    "_parser": "property_card_attributes",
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
        if tag == "script":
            self._in_script = False
        if tag == "script" and self._skipping_oversized_script:
            self._skipping_oversized_script = False
        if tag == "script" and self._parts is not None:
            if self._malformed_script:
                _diagnose(self.diagnostics, parser="json_ld", status="rejected", reason="malformed_script")
            else:
                self.scripts.append("".join(self._parts))
            self._parts = None
        try:
            depth = len(self._stack) - self._stack[::-1].index(tag)
        except ValueError:
            return
        del self._stack[depth - 1:]
        if self._title_depth is not None and depth <= self._title_depth:
            self._title_depth = None
        if self._suppressed_depth is not None and depth <= self._suppressed_depth:
            self._suppressed_depth = None
        if self._card_depth is not None and depth <= self._card_depth:
            self._finish_card()

    def unknown_decl(self, data: str) -> None:
        if self._parts is not None:
            self._malformed_script = True

    def handle_data(self, data: str) -> None:
        if self._parts is not None:
            self._script_size += len(data.encode("utf-8", errors="replace"))
            if self._script_size > MAX_SCRIPT_BYTES:
                self._parts = None
                self._skipping_oversized_script = True
                _diagnose(self.diagnostics, parser="json_ld", status="rejected", reason="script_size_limit")
            else:
                self._parts.append(data)
        elif self._title_depth is not None and not self._in_script:
            self._title.append(data)

    def close(self) -> None:
        super().close()
        if self._parts is not None:
            _diagnose(self.diagnostics, parser="json_ld", status="rejected", reason="unclosed_script")
            self._parts = None
        self._finish_card("unclosed_at_end_of_document")


def records(html: str, *, diagnostics: list[dict] | None = None) -> tuple[list[dict], list[str]]:
    """Return property records and links; diagnostics are optional and never change the result shape."""
    page = Page(diagnostics)
    try:
        page.feed(html)
        page.close()
    except (AssertionError, ValueError):
        # HTMLParser can reject malformed declarations; discard partially parsed records.
        _diagnose(diagnostics, parser="html", status="rejected", reason="malformed_document")
        return [], []
    result: list[dict] = []
    remaining = MAX_JSON_NODES
    for script in page.scripts:
        try:
            root = json.loads(script, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except (ValueError, RecursionError):
            _diagnose(diagnostics, parser="json_ld", status="rejected", reason="invalid_json")
            continue
        pending = [(root, 0)]
        # Stage records so a truncated document cannot masquerade as complete extraction.
        staged: list[dict] = []
        failure = ""
        while pending:
            if remaining <= 0:
                failure = "node_limit"
                break
            node, depth = pending.pop()
            remaining -= 1
            if depth > MAX_JSON_DEPTH:
                failure = "depth_limit"
                break
            if isinstance(node, list):
                if len(node) > remaining:
                    failure = "node_limit"
                    break
                pending.extend((child, depth + 1) for child in reversed(node))
            elif isinstance(node, dict):
                if property_type(node):
                    staged.append(node)
                for field in ("@graph", "itemListElement", "item", "mainEntity"):
                    if field in node:
                        value = node[field]
                        # ItemList links are candidates to verify, not evidence of type or coordinates.
                        if field == "item" and isinstance(value, str):
                            if value.startswith(("https://", "/hotel/")):
                                staged.append({"url": value, "name": node.get("name")})
                        elif field == "item" and isinstance(value, dict) and not property_type(value):
                            url = value.get("url") or value.get("@id")
                            if isinstance(url, str):
                                staged.append({"url": url, "name": value.get("name") or node.get("name")})
                        pending.append((value, depth + 1))
        if failure:
            _diagnose(diagnostics, parser="json_ld", status="rejected", reason=failure)
        else:
            result.extend(staged)
            for record in staged:
                _diagnose(diagnostics, parser="json_ld", status="recognized",
                          direct_fields=sorted(k for k in record if not k.startswith("_")), inferred_fields=[],
                          missing_fields=[k for k in ("name", "url") if not record.get(k)])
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
    for names in (("checkin", "checkinDate"), ("checkout", "checkoutDate"), ("date", "stayDate")):
        values = [raw[key] for key in names if raw.get(key) is not None]
        if len(values) > 1 and any(value != values[0] for value in values[1:]):
            return None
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


_SYMBOLS = {"$": {"USD", "CAD", "AUD", "NZD", "SGD"}, "€": {"EUR"}, "£": {"GBP"},
            "¥": {"JPY", "CNY"}, "₹": {"INR"}, "₩": {"KRW"}, "₽": {"RUB"}}
_LOCALES = {"en-us": (".", ","), "en-gb": (".", ","), "en-ca": (".", ","),
            "de-de": (",", "."), "es-es": (",", "."), "it-it": (",", "."),
            "fr-fr": (",", " ")}


def parse_amount(value: object, *, locale: str | None = None, currency: str | None = None) -> float | None:
    """Parse unambiguous numeric amounts; localized grouping requires an explicit supported locale.

    Symbols are accepted only alongside a compatible explicit ISO currency code. No conversion or
    currency inference is performed. Bare decimal strings use the JSON/Schema.org dot convention.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    if isinstance(value, str) and len(value) > 128:
        return None
    code = currency.upper() if isinstance(currency, str) and re.fullmatch(r"[A-Za-z]{3}", currency) else None
    text = unicodedata.normalize("NFKC", str(value)).strip()
    codes = re.findall(r"(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])", text)
    if codes:
        if (code is None or len(codes) != 1 or codes[0].upper() != code
                or not (text.startswith(codes[0]) or text.endswith(codes[0]))):
            return None
        text = re.sub(r"(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])", "", text).strip()
    symbols = [char for char in text if char in _SYMBOLS]
    if symbols:
        if (len(symbols) != 1 or code is None or code not in _SYMBOLS[symbols[0]]
                or not (text.startswith(symbols[0]) or text.endswith(symbols[0]))):
            return None
        text = text.replace(symbols[0], "").strip()
    if not text or not text.isascii():
        return None
    if locale is None:
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", text):
            return None
        normalized = text
    else:
        separators = _LOCALES.get(locale.replace("_", "-").casefold()) if isinstance(locale, str) else None
        if separators is None:
            return None
        decimal, grouping = separators
        grouped = rf"[0-9]{{1,3}}(?:{re.escape(grouping)}[0-9]{{3}})+"
        pattern = rf"(?:[0-9]+|{grouped})(?:{re.escape(decimal)}[0-9]{{1,2}})?"
        if not re.fullmatch(pattern, text):
            return None
        normalized = text.replace(grouping, "").replace(decimal, ".")
    try:
        number = float(Decimal(normalized))
        return number if math.isfinite(number) and number > 0 else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _offer_rejection(raw: dict) -> str:
    types = raw.get("@type", "")
    if "aggregateoffer" in str(types).casefold():
        return "aggregate_offer"
    if stay_dates(raw, allow_date_only=False) is None:
        return "missing_or_invalid_stay"
    # A one-night explicit stay amount is compatible with nightly or total-stay pricing.
    semantics = raw.get("price_semantics", raw.get("priceSemantics"))
    if semantics is not None and (not isinstance(semantics, str) or semantics.casefold() not in
                                  {"nightly_room", "total_stay"}):
        return "incompatible_price_semantics"
    for names in (("checkin", "checkinDate"), ("checkout", "checkoutDate"), ("date", "stayDate"),
                  ("guests", "guest_count", "numberOfGuests"), ("currency", "priceCurrency"),
                  ("price", "nightlyPrice"), ("price_semantics", "priceSemantics")):
        values = [raw[key] for key in names if raw.get(key) is not None]
        if len(values) > 1 and any(value != values[0] for value in values[1:]):
            return "conflicting_offer_fields"
    for snake, camel in (("room_category", "roomCategory"), ("rate_plan", "ratePlan"),
                         ("breakfast_included", "breakfastIncluded")):
        if snake in raw and camel in raw and raw[snake] != raw[camel]:
            return "conflicting_offer_fields"
    for snake, camel in (("refundable", "refundable"), ("breakfast_included", "breakfastIncluded"),
                         ("tax_included", "taxIncluded"), ("fees_included", "feesIncluded")):
        for key in {snake, camel}:
            if key in raw and raw[key] is not None and type(raw[key]) is not bool:
                return "invalid_rate_terms"
    for key in ("room_category", "roomCategory", "rate_plan", "ratePlan"):
        if key in raw and raw[key] is not None and not isinstance(raw[key], str):
            return "invalid_rate_terms"
    for key in ("price_unit", "priceUnit", "unitText", "unitCode", "billing_duration"):
        if raw.get(key) not in (None, ""):
            return "unsupported_price_unit"
    for key in ("price_type", "priceType", "rate_type", "rateType"):
        if raw.get(key) not in (None, ""):
            return "unsupported_price_type"
    if any(raw.get(key) not in (None, False, "", 0) for key in (
            "per_person", "perPerson", "tax", "taxes", "fee", "fees", "mandatory_fee", "mandatory_fees",
            "discount", "discounted", "promotional", "isPromotional", "crossed_out", "originalPrice",
            "minimum_price", "lowPrice", "highPrice", "priceSpecification")):
        return "ambiguous_price_components"
    if positive_int(raw.get("guests", raw.get("guest_count", raw.get("numberOfGuests")))) is None:
        return "missing_or_invalid_party_size"
    code = raw.get("currency", raw.get("priceCurrency"))
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z]{3}", code):
        return "missing_or_invalid_currency"
    available = raw.get("available")
    if isinstance(raw.get("availability"), str):
        status = raw["availability"].rsplit("/", 1)[-1].rsplit(":", 1)[-1].casefold()
        if status in {"instock", "limitedavailability", "soldout", "outofstock"}:
            status_available = status in {"instock", "limitedavailability"}
            if available is not None and available is not status_available:
                return "conflicting_availability"
            available = status_available
        elif available is not None:
            return "conflicting_availability"
    if type(available) is not bool:
        return "missing_or_invalid_availability"
    value = raw.get("price", raw.get("nightlyPrice"))
    if available and parse_amount(value, locale=raw.get("locale"), currency=code) is None:
        return "missing_invalid_or_ambiguous_price"
    if not available and value is not None:
        return "unavailable_with_price"
    if available:
        for snake, camel in (("tax_included", "taxIncluded"), ("fees_included", "feesIncluded")):
            present = [raw[key] for key in (snake, camel) if key in raw]
            if not present:
                return "unverified_price_components"
            if len(present) != 1 or present[0] is not True:
                return "excluded_or_conflicting_price_components"
    return ""


def offers(record: dict, *, diagnostics: list[dict] | None = None) -> list[dict]:
    """Extract directly contextualized one-night offers; no request context is inferred.

    Existing synthetic explicit attributes and JSON-LD offers are supported, not validated as live
    Booking.com formats. A caller must still match the enclosing property and pricing convention.
    """
    found: list[dict] = []
    pending = [record.get("offers"), record.get("makesOffer"), record.get("containsPlace")]
    seen: set[int] = set()
    visited = 0
    while pending:
        if visited >= MAX_OFFERS_NODES:
            _diagnose(diagnostics, parser="offer", status="rejected", reason="node_limit")
            return []
        raw = pending.pop()
        visited += 1
        if isinstance(raw, (list, dict)):
            if id(raw) in seen:
                continue
            seen.add(id(raw))
        if isinstance(raw, list):
            if len(raw) > MAX_OFFERS_NODES - visited:
                _diagnose(diagnostics, parser="offer", status="rejected", reason="node_limit")
                return []
            pending.extend(reversed(raw))
        elif isinstance(raw, dict):
            pending.extend([raw.get("offers"), raw.get("makesOffer")])
            # Container nodes are not offers and must not become observations themselves.
            if not any(key in raw for key in ("checkin", "checkinDate", "checkout", "checkoutDate",
                                              "price", "nightlyPrice", "available", "availability", "@type")):
                continue
            parser = raw.get("_parser", "json_ld_offer")
            direct = sorted(key for key, value in raw.items()
                            if isinstance(key, str) and not key.startswith("_") and value is not None)
            missing = [key for key, alternatives in {
                "checkin": ("checkin", "checkinDate"), "checkout": ("checkout", "checkoutDate"),
                "guests": ("guests", "guest_count", "numberOfGuests"),
                "currency": ("currency", "priceCurrency"), "availability": ("available", "availability"),
                "price": ("price", "nightlyPrice")}.items() if not any(raw.get(k) is not None for k in alternatives)]
            item = raw.get("itemOffered") if isinstance(raw.get("itemOffered"), dict) else {}
            reason = ("missing_property_identity" if not (record.get("property_id") or record.get("url")
                                                           or record.get("@id") or record.get("identifier"))
                      else _offer_rejection(raw))
            # An unavailable offer carries no price whose pricing basis needs interpretation.
            availability = raw.get("available")
            status = str(raw.get("availability", "")).rsplit("/", 1)[-1].rsplit(":", 1)[-1].casefold()
            unavailable = availability is False or (availability is None and status in {"soldout", "outofstock"})
            if not reason and not unavailable and raw.get("price_semantics", raw.get("priceSemantics")) is None:
                reason = "unspecified_price_semantics"
            inherited = [name for name, present in (("max_guests", capacity(raw) is None and capacity(item) is not None),
                                                     ("room_type", not raw.get("room_type") and bool(item.get("name"))))
                         if present]
            for field, alternatives in (("price_semantics", ("price_semantics", "priceSemantics")),
                                        ("tax_included", ("tax_included", "taxIncluded")),
                                        ("fees_included", ("fees_included", "feesIncluded"))):
                if not unavailable and not any(raw.get(key) is not None for key in alternatives):
                    missing.append(field)
            _diagnose(diagnostics, parser=parser, status="rejected" if reason else "recognized", reason=reason,
                      direct_fields=direct, inferred_fields=[], missing_fields=missing,
                      inherited_fields=inherited, inherited_from="itemOffered" if inherited else None,
                      property_reference=record.get("property_id") or record.get("url") or record.get("@id") or record.get("identifier"),
                      property_provenance="enclosing_record")
            if reason:
                continue
            offer = dict(raw)
            offer.setdefault("max_guests", capacity(raw) or capacity(item))
            offer.setdefault("room_type", item.get("name"))
            for snake, camel in (("room_category", "roomCategory"), ("rate_plan", "ratePlan"),
                                 ("refundable", "refundable"), ("breakfast_included", "breakfastIncluded"),
                                 ("tax_included", "taxIncluded"), ("fees_included", "feesIncluded")):
                if snake not in offer and camel in raw:
                    offer[snake] = raw[camel]
            value = raw.get("price", raw.get("nightlyPrice"))
            if value is not None:
                offer["price"] = parse_amount(value, locale=raw.get("locale"),
                                              currency=raw.get("currency", raw.get("priceCurrency")))
            found.append(offer)
    return found
