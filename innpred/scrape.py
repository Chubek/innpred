"""Compatibility entry point for the discovery, quote and normalization pipeline."""
from __future__ import annotations

from datetime import date, timedelta

from .config import Config
from .http import Fetch
from .market import normalize_market
from .parsers import coordinates, distance_km, offers, property_type, records
from .sources import discover, fetch_quotes

__all__ = ["collect", "coordinates", "distance_km", "offers", "property_type", "records"]


def collect(config: Config, fetch: Fetch | None = None) -> dict:
    """Collect a normalized market snapshot for the configured stay horizon."""
    start = config.start_date or date.today()
    horizon = [(start + timedelta(days=i)).isoformat() for i in range(config.nights)]
    counts = list(config.guest_counts)
    discovery = discover(config, fetch)
    quotes = fetch_quotes(config, discovery, horizon, counts, fetch)
    return normalize_market(discovery, quotes, config, horizon, counts, {})
