"""Conservative public HTML/JSON-LD extraction. No login, CAPTCHA bypass or proxy rotation."""
from __future__ import annotations

import json
import math
import time
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

TYPES = {"Hotel", "LodgingBusiness", "Hostel", "Motel", "BedAndBreakfast", "Resort", "Apartment", "VacationRental"}


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts: list[str] = []
        self.links: list[str] = []
        self._in_json = False
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("type", "").lower() == "application/ld+json":
            self._in_json = True
            self._parts = []
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])

    def handle_endtag(self, tag):
        if tag == "script" and self._in_json:
            self.scripts.append("".join(self._parts))
            self._in_json = False

    def handle_data(self, data):
        if self._in_json:
            self._parts.append(data)


def records(html: str) -> tuple[list[dict], list[str]]:
    page = Page()
    page.feed(html)
    result = []
    def visit(node):
        if isinstance(node, list):
            for child in node:
                visit(child)
        elif isinstance(node, dict):
            typ = node.get("@type", [])
            if isinstance(typ, str):
                typ = [typ]
            if any(t in TYPES for t in typ):
                result.append(node)
            if "@graph" in node:
                visit(node["@graph"])
    for script in page.scripts:
        try:
            visit(json.loads(script))
        except (ValueError, TypeError):
            continue
    return result, page.links


def coordinates(record: dict) -> tuple[float, float] | None:
    geo = record.get("geo") or {}
    try:
        return float(geo["latitude"]), float(geo["longitude"])
    except (KeyError, ValueError, TypeError):
        return None


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    x1, y1 = map(math.radians, a)
    x2, y2 = map(math.radians, b)
    delta = math.sin((x2-x1)/2)**2 + math.cos(x1)*math.cos(x2)*math.sin((y2-y1)/2)**2
    return 12742 * math.asin(min(1, math.sqrt(delta)))


def offers(record: dict) -> list[dict]:
    found = []
    raw = record.get("offers", [])
    for offer in raw if isinstance(raw, list) else [raw]:
        if not isinstance(offer, dict):
            continue
        try:
            price = float(offer.get("price", offer.get("lowPrice")))
        except (TypeError, ValueError):
            continue
        if price > 0:
            found.append({"price": price, "currency": offer.get("priceCurrency"),
                          "valid_from": offer.get("validFrom"), "valid_through": offer.get("validThrough")})
    return found


def property_type(record: dict) -> str:
    types = record.get("@type", [])
    if isinstance(types, str):
        types = [types]
    return next((t for t in types if t in TYPES and t != "LodgingBusiness"), "LodgingBusiness")


def collect(config, fetch=None) -> dict:
    """Follow only property links exposed by the supplied page; absence is not zero availability."""
    if fetch is None:
        class AllowedRedirects(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                parsed = urlparse(newurl)
                if parsed.scheme != "https" or parsed.hostname not in ("booking.com", "www.booking.com"):
                    raise ValueError("redirect outside allowed Booking.com hosts")
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        opener = urllib.request.build_opener(AllowedRedirects())

        def fetch(url):
            req = urllib.request.Request(url, headers={"User-Agent": config.user_agent})
            with opener.open(req, timeout=config.timeout_seconds) as response:
                return response.read(4_000_000).decode("utf-8", "replace")
    base = config.url
    initial, links = records(fetch(base))
    if not initial:
        raise ValueError("No structured property data on source page; dynamic or blocked HTML is unsupported")
    own = initial[0]
    own_geo = coordinates(own)
    own_type = property_type(own)
    candidates = []
    seen = {base.split("?")[0].rstrip("/")}
    for href in links:
        url = urljoin(base, href).split("#")[0]
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in ("booking.com", "www.booking.com") or not parsed.path.startswith("/hotel/"):
            continue
        key = url.split("?")[0].rstrip("/")
        if key not in seen:
            seen.add(key)
            candidates.append(url)
    properties = []
    errors = []
    for index, url in enumerate(candidates[:config.max_pages]):
        if index and config.request_delay_seconds:
            time.sleep(config.request_delay_seconds)
        try:
            matches, _ = records(fetch(url))
            for item in matches[:1]:
                geo = coordinates(item)
                if property_type(item) != own_type or own_geo is None or geo is None or distance_km(own_geo, geo) > config.radius_km:
                    continue
                properties.append({"name": item.get("name"), "url": url, "type": own_type,
                                   "distance_km": round(distance_km(own_geo, geo), 3), "offers": offers(item)})
        except Exception as exc:  # preserve partial results, report failures
            errors.append({"url": url, "error": str(exc)})
    return {"source": base, "property_type": own_type, "properties": properties,
            "candidate_count": len(candidates), "errors": errors}
