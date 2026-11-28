"""Ridge fitting, model fallbacks, forecasting and missing-night imputation."""
from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path

import pytest

from innpred.config import load
from innpred.forecast import (
    FEATURE_NAMES, PRIOR_WEIGHTS, build_features, build_model, fit_ridge, forecast_trace,
)

from conftest import write_json, write_profile


def _profile(tmp_path: Path, *, history: Path | None = None, min_rows: int = 8, l2: float = 1.0) -> Path:
    write_json(tmp_path / "feed.json", {})
    model: dict = {"l2": l2, "min_training_rows": min_rows}
    if history is not None:
        model["history_file"] = str(history)
    return write_profile(
        tmp_path / "profile.toml",
        source={"provider": "file", "provider_file": "feed.json", "property_type": "Hotel",
                "latitude": 40.73, "longitude": -73.99, "radius_km": 5.0, "currency": "USD",
                "max_guests": 4},
        forecast={"guests": 2, "guest_counts": [2, 2], "nights": 2, "start_date": "2030-06-14"},
        paths={"blotter_dir": "blotter"},
        model=model,
    )


def _history(tmp_path: Path, rows: int = 12) -> Path:
    records = []
    start = date(2025, 6, 1)
    for index in range(rows):
        median = 100.0 + index * 3.0
        records.append({
            "date": (start + timedelta(days=index)).isoformat(), "currency": "USD",
            "market_median": median, "actual_price": median * (1.0 + 0.01 * (index % 3 - 1)),
            "guests": 2, "reservations": 10 + index, "occupied_rooms": 15 + index,
            "empty_rooms": 10 - index % 5, "count": 3, "spread": 10.0, "mean_distance_km": 1.0,
        })
    return write_json(tmp_path / "history.json", {"rows": records})


def _market(medians: list[float | None], start: str = "2030-06-14") -> dict:
    base = date.fromisoformat(start)
    horizon = [(base + timedelta(days=index)).isoformat() for index in range(len(medians))]
    nights = []
    for day, median in zip(horizon, medians):
        if median is None:
            continue
        nights.append({"date": day, "currency": "USD", "median": median, "count": 3,
                       "spread": 12.0, "mean_distance_km": 1.2, "quality": 0.6})
    return {"currency": "USD", "horizon": horizon, "nights": nights, "status": "ok"}


def test_ridge_exact_solution_and_singular_detection():
    X = [[1.0, float(index)] for index in range(6)]
    y = [3.0 + 2.0 * row[1] for row in X]
    weights = fit_ridge(X, y, 0.0)
    assert weights == pytest.approx([3.0, 2.0], abs=1e-9)
    with pytest.raises(ValueError):
        fit_ridge([[1.0], []], [1.0], 1.0)
    with pytest.raises(ValueError):
        fit_ridge([[1.0, 1.0], [1.0, 1.0]], [1.0, 2.0], 0.0)


def test_build_features_is_finite_and_ordered():
    night = {"date": "2030-06-16", "median": 150.0, "count": 8, "spread": 30.0,
             "mean_distance_km": 2.0}
    occupancy = {"occupied_rooms": 20, "empty_rooms": 5, "reservations": 12}
    features = build_features(night, occupancy, 3, 2, 5.0)
    assert len(features) == len(FEATURE_NAMES)
    assert all(math.isfinite(value) for value in features)
    assert features[0] == 1.0
    assert 0.0 <= features[1] <= 1.0


def test_prior_fallback_and_insufficient_history(tmp_path: Path):
    config = load(_profile(tmp_path))
    market = _market([150.0, 170.0])
    model = build_model(config, market, {"occupied_rooms": 10, "empty_rooms": 10, "reservations": 4},
                        market["horizon"], [2, 2])
    assert model["method"] == "weighted_prior"
    assert model["fallback_reason"] == "history_not_configured"
    assert model["weights"] == list(PRIOR_WEIGHTS)
    forecast = forecast_trace(market, {"occupied_rooms": 10, "empty_rooms": 10, "reservations": 4},
                              [2, 2], model, config)
    assert forecast["status"] == "ok"
    assert all(row["price"] and row["price"] > 0 for row in forecast["trace"])

    history = _history(tmp_path, rows=3)
    config = load(_profile(tmp_path / "short", history=history, min_rows=8))
    short_model = build_model(config, market, {}, market["horizon"], [2, 2])
    assert short_model["method"] == "weighted_prior"
    assert short_model["fallback_reason"] == "not_enough_valid_history"
    assert short_model["training_rows"] == 3


def test_ridge_model_fit_and_forecast(tmp_path: Path):
    history = _history(tmp_path)
    config = load(_profile(tmp_path, history=history, min_rows=8, l2=0.5))
    market = _market([150.0, 170.0, 185.0])
    occupancy = {"occupied_rooms": 17, "empty_rooms": 8, "reservations": 12}
    model = build_model(config, market, occupancy, market["horizon"], [2, 2, 3])
    assert model["method"] == "ridge"
    assert model["training_rows"] == 12
    assert len(model["weights"]) == len(FEATURE_NAMES)
    assert model["l2"] == 0.5
    assert model["validation"]["method"] == "temporal_holdout"
    assert model["quality"] == "temporally_validated"
    forecast = forecast_trace(market, occupancy, [2, 2, 3], model, config)
    assert forecast["status"] == "ok"
    assert forecast["method"] == "ridge"
    assert len(forecast["trace"]) == 3
    assert forecast["quality"]["observed_nights"] == 3
    for row in forecast["trace"]:
        assert row["price"] and row["lower"] <= row["price"] <= row["upper"]
        assert row["quality"] in {"observed", "sparse", "imputed"}


def test_missing_night_imputation_and_no_data(tmp_path: Path):
    config = load(_profile(tmp_path))
    model = build_model(config, _market([100.0]), {}, [], [])
    occupancy = {"occupied_rooms": 10, "empty_rooms": 10, "reservations": 5}
    market = _market([100.0, None, 120.0])
    forecast = forecast_trace(market, occupancy, [2, 2, 2], model, config)
    assert forecast["status"] == "ok"
    assert [row["imputed"] for row in forecast["trace"]] == [False, True, False]
    assert forecast["trace"][1]["market_median"] == 100.0
    assert forecast["trace"][1]["price"] is not None
    assert forecast["trace"][1]["quality"] == "imputed"
    assert forecast["quality"]["imputed_nights"] == 1

    leading_missing = forecast_trace(_market([None, 120.0]), occupancy, [2, 2], model, config)
    assert leading_missing["status"] == "partial"
    assert leading_missing["trace"][0]["price"] is None
    assert leading_missing["quality"]["unpriced_dates"] == ["2030-06-14"]

    empty = forecast_trace(_market([None, None]), occupancy, [2, 2], model, config)
    assert empty["status"] == "insufficient_data"
    assert empty["reason"] == "no priced comparable offers in a single currency"
    with pytest.raises(ValueError):
        forecast_trace(_market([100.0]), occupancy, [2, 2], model, config)
