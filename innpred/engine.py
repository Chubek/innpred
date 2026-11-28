"""Compatibility exports for forecasts and legacy occupancy helpers."""
from __future__ import annotations

import json
from pathlib import Path

from .config import Config
from .forecast import forecast_trace as predict

FIELDS = ("reservations", "occupied_rooms", "empty_rooms")


def occupancy(data: dict) -> dict:
    result = {field: int(data[field]) for field in FIELDS}
    if any(value < 0 for value in result.values()):
        raise ValueError("occupancy counts cannot be negative")
    result["guests"] = int(data.get("guests", 0))
    if result["guests"] < 0:
        raise ValueError("guests cannot be negative")
    return result


def load_occupancy(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return occupancy(json.load(f))


def changed_enough(previous: dict | None, current: dict, config: Config) -> bool:
    if previous is None:
        return True
    return any(abs(current[field] - previous[field]) >= getattr(config, field + "_trigger")
               for field in FIELDS if getattr(config, field + "_trigger") > 0)

