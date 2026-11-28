"""Versioned, transport-neutral contract for authorized market providers.

Adapters retain their existing discover/fetch_quotes entry points.  The protocol
makes capabilities and coverage explicit without importing website adapters at
module import time.  It is intentionally usable by third-party adapters.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Protocol, runtime_checkable

OBSERVATION_VERSION = 1
PROVIDER_INTERFACE_VERSION = 1


def parse_timestamp(value: object) -> datetime:
    """Parse a timezone-aware ISO-8601 timestamp, normalized to UTC."""
    if (not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})", value)):
        raise ValueError("timestamp must be an ISO-8601 datetime with timezone")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must have an unambiguous timezone")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class ProviderCapabilities:
    name: str
    authorization: str
    discovery: bool = True
    quotes: bool = True
    coverage: str = "bounded_non_exhaustive"
    interface_version: int = PROVIDER_INTERFACE_VERSION
    observation_version: int = OBSERVATION_VERSION


@runtime_checkable
class MarketProvider(Protocol):
    capabilities: ProviderCapabilities

    def discover(self, config: Any, fetch: Any = None) -> dict: ...
    def fetch_quotes(self, config: Any, discovery: dict, horizon: list[str],
                     guest_counts: list[int], fetch: Any = None) -> dict: ...


class BuiltinProvider:
    """Compatibility adapter over the existing built-in source entry points."""

    def __init__(self, name: str):
        if name not in {"file", "script", "booking_page"}:
            raise ValueError(f"unsupported provider {name!r}")
        self.capabilities = ProviderCapabilities(
            name=name,
            authorization=("operator-authorized public pages; robots policy required" if name == "booking_page"
                           else "operator-provided authorized dataset"),
            coverage="bounded_non_exhaustive" if name == "booking_page" else "provider_asserted",
        )

    def discover(self, config: Any, fetch: Any = None) -> dict:
        if config.provider != self.capabilities.name:
            raise ValueError("provider does not match configuration")
        from .sources import discover
        return discover(config, fetch)

    def fetch_quotes(self, config: Any, discovery: dict, horizon: list[str],
                     guest_counts: list[int], fetch: Any = None) -> dict:
        if config.provider != self.capabilities.name:
            raise ValueError("provider does not match configuration")
        from .sources import fetch_quotes
        return fetch_quotes(config, discovery, horizon, guest_counts, fetch)


def get_provider(name: str) -> MarketProvider:
    return BuiltinProvider(name)
