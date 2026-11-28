"""TOML profile loading and basic validation."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


@dataclass(frozen=True)
class Config:
    profile: Path
    url: str
    guests: int
    nights: int
    interval_seconds: int
    occupancy_file: Path
    logistics_script: Path | None
    output_file: Path
    blotter_dir: Path
    radius_km: float
    max_pages: int
    request_delay_seconds: float
    timeout_seconds: float
    user_agent: str
    empty_rooms_trigger: int
    occupied_rooms_trigger: int
    reservations_trigger: int
    once: bool = False


def load(path: str | Path, *, once: bool = False) -> Config:
    profile = Path(path).expanduser().resolve()
    with profile.open("rb") as f:
        data = tomllib.load(f)
    source = data.get("source", {})
    forecast = data.get("forecast", {})
    schedule = data.get("schedule", {})
    paths = data.get("paths", {})
    triggers = data.get("triggers", {})
    def relative(value: str) -> Path:
        p = Path(value).expanduser()
        return (p if p.is_absolute() else profile.parent / p).resolve()

    url = source["url"]
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ("booking.com", "www.booking.com"):
        raise ValueError("source.url must be an HTTPS booking.com URL")
    guests = int(forecast.get("guests", 2))
    nights = int(forecast.get("nights", 7))
    interval = int(schedule.get("interval_seconds", 3600))
    max_pages = int(source.get("max_pages", 10))
    radius = float(source.get("radius_km", 5))
    delay = float(source.get("request_delay_seconds", 2))
    timeout = float(source.get("timeout_seconds", 15))
    if guests < 1 or nights < 1 or interval < 1 or max_pages < 1 or radius <= 0 or delay < 0 or timeout <= 0:
        raise ValueError("guests, nights, interval, max_pages, radius and timeout must be positive")
    return Config(
        profile=profile, url=url, guests=guests, nights=nights,
        interval_seconds=interval,
        occupancy_file=relative(paths.get("occupancy_file", "occupancy.json")),
        logistics_script=relative(paths["logistics_script"]) if paths.get("logistics_script") else None,
        output_file=relative(paths.get("output_file", "forecast.json")),
        blotter_dir=relative(paths.get("blotter_dir", "/dev/shm/innpred")),
        radius_km=radius, max_pages=max_pages, request_delay_seconds=delay,
        timeout_seconds=timeout,
        user_agent=source.get("user_agent", "innpred/0.1 (contact: operator@example.com)"),
        empty_rooms_trigger=int(triggers.get("empty_rooms", 1)),
        occupied_rooms_trigger=int(triggers.get("occupied_rooms", 1)),
        reservations_trigger=int(triggers.get("reservations", 1)), once=once,
    )
