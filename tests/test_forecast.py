"""Ridge fitting, model fallbacks, forecasting and missing-night imputation."""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path

import pytest

from innpred.config import load
from innpred.forecast import (
    FEATURE_NAMES, MAX_MULTIPLIER, PRIOR_WEIGHTS, backtest, build_features, build_model, fit_ridge,
    forecast_trace, history_rows,
)

from conftest import write_json, write_profile


def _profile(tmp_path: Path, *, history: Path | None = None, min_rows: int = 8, l2: float = 1.0,
             backtest_folds: int | None = None, backtest_min_rows: int | None = None) -> Path:
    write_json(tmp_path / "feed.json", {})
    model: dict = {"l2": l2, "min_training_rows": min_rows}
    if backtest_folds is not None:
        model["backtest_folds"] = backtest_folds
    if backtest_min_rows is not None:
        model["backtest_min_training_rows"] = backtest_min_rows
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
            "date": (start + timedelta(days=index)).isoformat(),
            "decision_date": (start + timedelta(days=index)).isoformat(), "offset": 0,
            "occupancy_as_of": (start + timedelta(days=index - 1)).isoformat(),
            "market_as_of": (start + timedelta(days=index - 1)).isoformat(),
            "currency": "USD",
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
    assert model["validation"]["split_field"] == "decision_date"
    assert model["quality"] == "validated_no_baseline_gain"
    assert model["baseline_gain"]["mae_delta"] < 0
    forecast = forecast_trace(market, occupancy, [2, 2, 3], model, config)
    assert forecast["status"] == "ok"
    assert forecast["method"] == "market_median"
    assert [row["price"] for row in forecast["trace"]] == [150.0, 170.0, 185.0]
    assert len(forecast["trace"]) == 3
    assert forecast["quality"]["observed_nights"] == 3
    for row in forecast["trace"]:
        assert row["price"] and row["lower"] <= row["price"] <= row["upper"]
        assert row["quality"] in {"observed", "sparse", "imputed"}
    assert forecast["quality"]["validation_status"] == "ok"


def test_history_rows_order_by_decision_date_then_stay_date(tmp_path: Path):
    records = []
    for index, (decision, stay) in enumerate((
        ("2025-02-01", "2025-06-01"),
        ("2025-01-01", "2025-07-01"),
        ("2025-01-15", "2025-08-01"),
    )):
        features = [1.0] * len(FEATURE_NAMES)
        features[1] = float(index)
        records.append({"date": stay, "decision_date": decision, "currency": "USD",
                        "market_median": 100.0, "actual_price": 101.0, "features": features})
    config = load(_profile(tmp_path))
    rows, targets = history_rows({"rows": records}, {}, {}, [], config)
    assert [row[1] for row in rows] == [1.0, 2.0, 0.0]
    assert len(targets) == 3


def test_validation_splits_on_decision_date_not_stay_date(tmp_path: Path):
    start = date(2025, 1, 1)
    records = []
    for index in range(12):
        stay = (date(2025, 12, 31) - timedelta(days=index) if index >= 8
                else start + timedelta(days=index))
        median = 100.0 + index
        records.append({
            "date": stay.isoformat(),
            "decision_date": (start + timedelta(days=index)).isoformat(),
            "occupancy_as_of": (start + timedelta(days=index - 1)).isoformat(),
            "market_as_of": (start + timedelta(days=index - 1)).isoformat(),
            "currency": "USD", "market_median": median, "actual_price": median * 1.02,
            "features": [1.0, 0.2, 0.1, 0.2, 0.1, 0.0, 0.0, 0.3, 0.1, 0.2],
        })
    history = write_json(tmp_path / "history.json", {"rows": records})
    config = load(_profile(tmp_path, history=history, min_rows=8))
    model = build_model(config, _market([100.0]), {}, [], [])
    validation = model["validation"]
    assert validation["split_field"] == "decision_date"
    assert validation["start_date"] == "2025-01-11"
    assert validation["boundary_decision_date"] == "2025-01-11"
    assert validation["training_decision_date_max"] == "2025-01-08"
    assert validation["excluded_unfinished_training_stays"] == 2
    # Stay dates descend, so these held stays are not the latest stay dates.
    assert validation["held_stay_date_min"] == "2025-12-20"
    assert validation["held_stay_date_max"] == "2025-12-21"
    assert validation["excluded_no_decision_date"] == 0
    assert validation["excluded_invalid_decision_date"] == 0


def test_invalid_decision_date_is_provenance_not_a_valid_date(tmp_path: Path):
    history = _history(tmp_path)
    payload = json.loads(history.read_text(encoding="utf-8"))
    payload["rows"][0]["decision_date"] = "2025-01-01Tbad-clock"
    write_json(history, payload)
    config = load(_profile(tmp_path, history=history, min_rows=8))
    model = build_model(config, _market([100.0]), {}, [], [])
    assert model["training_rows"] == 12
    assert model["provenance"]["invalid_decision_date"] == 1
    assert model["validation"]["excluded_invalid_decision_date"] == 1
    assert model["validation"]["excluded_no_decision_date"] == 0


def test_decision_after_stay_is_not_validation_eligible(tmp_path: Path):
    history = _history(tmp_path)
    payload = json.loads(history.read_text(encoding="utf-8"))
    payload["rows"][0]["decision_date"] = "2025-07-01"  # stay date is 2025-06-01
    write_json(history, payload)
    config = load(_profile(tmp_path, history=history, min_rows=8))
    model = build_model(config, _market([100.0]), {}, [], [])
    assert model["training_rows"] == 12
    assert model["provenance"]["decision_after_stay"] == 1
    assert model["validation"]["excluded_decision_after_stay"] == 1
    assert model["validation"]["excluded_no_decision_date"] == 0


def test_validation_requires_explicit_decision_dates(tmp_path: Path):
    history = _history(tmp_path)
    payload = json.loads(history.read_text(encoding="utf-8"))
    for row in payload["rows"]:
        row.pop("decision_date", None)
    write_json(history, payload)
    config = load(_profile(tmp_path, history=history, min_rows=8))
    model = build_model(config, _market([100.0]), {}, [], [])
    assert model["method"] == "ridge"
    assert model["training_rows"] == 12
    assert model["validation"] is None
    assert model["validation_status"] == "unavailable"
    assert model["validation_reason"] == "no_decision_dates"
    assert model["quality"] == "unvalidated"
    assert model["provenance"]["no_decision_date"] == 12


def test_validation_reports_clamp_aware_and_baseline_errors(tmp_path: Path):
    features = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    start = date(2025, 1, 1)
    records = []
    for index in range(12):
        day = (start + timedelta(days=index)).isoformat()
        records.append({
            "date": day, "decision_date": day, "currency": "USD",
            "occupancy_as_of": (start + timedelta(days=index - 1)).isoformat(),
            "market_as_of": (start + timedelta(days=index - 1)).isoformat(),
            "market_median": 100.0, "actual_price": 100.0 * math.exp(1.0),
            "features": features,
        })
    history = write_json(tmp_path / "history.json", {"rows": records})
    config = load(_profile(tmp_path, history=history, min_rows=8, l2=0.1))
    model = build_model(config, _market([100.0]), {}, [], [])
    validation = model["validation"]
    assert validation["clamp_rate"] == 1.0
    assert validation["clamped_rows"] == 2
    assert validation["mae_log_ratio"] == pytest.approx(1.0 - math.log(MAX_MULTIPLIER), abs=1e-6)
    assert validation["unclamped_mae_log_ratio"] < validation["mae_log_ratio"]
    assert validation["baseline_mae_log_ratio"] == pytest.approx(1.0, abs=1e-9)
    assert validation["mae_log_ratio"] < validation["baseline_mae_log_ratio"]
    assert validation["model"]["mae_log_ratio"] == validation["mae_log_ratio"]
    assert validation["baseline"]["mae_log_ratio"] == validation["baseline_mae_log_ratio"]
    assert model["quality"] == "temporally_validated"
    assert model["baseline_gain"]["mae_delta"] > 0


def test_history_exclusions_are_counted(tmp_path: Path):
    valid = {"date": "2025-01-01", "decision_date": "2025-01-01", "currency": "USD",
             "occupancy_as_of": "2024-12-31", "market_as_of": "2024-12-31",
             "market_median": 100.0, "actual_price": 101.0,
             "features": [1.0, 0, 0, 0, 0, 0, 0, 0, 0, 0]}
    rows = [
        valid,
        {"date": "2025-01-02", "decision_date": "2025-01-02", "currency": "USD",
         "market_median": 100.0},
        {"date": "2025-01-03", "decision_date": "2025-01-03", "currency": "USD",
         "actual_price": 100.0},
        {**valid, "date": "2025-01-04", "decision_date": "2025-01-04", "imputed": True},
        {**valid, "date": "2025-01-05", "decision_date": "2025-01-05", "currency": "EUR"},
        {**valid, "date": "not-a-date", "decision_date": "2025-01-06"},
        {**valid, "date": "2025-01-07", "decision_date": "2025-01-07", "features": [1.0]},
        "not-an-object",
    ]
    history = write_json(tmp_path / "history.json", {"rows": rows})
    config = load(_profile(tmp_path, history=history, min_rows=1))
    model = build_model(config, _market([100.0]), {}, [], [])
    assert model["history_rows"] == 8
    assert model["training_rows"] == 1
    assert model["exclusions"] == {
        "not_an_object": 1, "missing_actual_price": 1, "missing_market_median": 1,
        "imputed_observation": 1, "currency_mismatch": 1, "invalid_stay_date": 1,
        "invalid_feature_vector": 1,
    }
    assert model["validation_reason"] == "insufficient_decision_dates"


def test_validation_failure_reasons_are_explicit(tmp_path: Path):
    start = date(2025, 1, 1)
    shared = []
    for index in range(12):
        day = (start + timedelta(days=index)).isoformat()
        shared.append({"date": day, "decision_date": "2025-01-01", "currency": "USD",
                       "occupancy_as_of": "2024-12-31", "market_as_of": "2024-12-31",
                       "market_median": 100.0 + index, "actual_price": 102.0 + index,
                       "features": [1.0, 0.1, 0.1, 0.2, 0.1, 0.0, 0.0, 0.3, 0.1, 0.2]})
    history = write_json(tmp_path / "shared.json", {"rows": shared})
    config = load(_profile(tmp_path / "shared", history=history, min_rows=8))
    model = build_model(config, _market([100.0]), {}, [], [])
    assert model["method"] == "ridge"
    assert model["validation"] is None
    assert model["validation_reason"] == "shared_decision_boundary"

    mixed = [dict(row) for row in shared]
    for index, row in enumerate(mixed):
        row["decision_date"] = (start + timedelta(days=index)).isoformat()
        if index >= 8:
            row.pop("decision_date", None)
    history = write_json(tmp_path / "mixed.json", {"rows": mixed})
    config = load(_profile(tmp_path / "mixed", history=history, min_rows=8))
    model = build_model(config, _market([100.0]), {}, [], [])
    assert model["method"] == "ridge"
    assert model["training_rows"] == 12
    assert model["validation"] is None
    assert model["validation_reason"] == "insufficient_training_rows"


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

def test_carry_forward_matches_party_size(tmp_path: Path):
    config = load(_profile(tmp_path))
    market = _market([100.0, None, None])
    forecast = forecast_trace(market, {}, [2, 3, 2], {}, config)
    assert [row["market_median"] for row in forecast["trace"]] == [100.0, None, 100.0]


def test_backtest_waits_for_completed_stays(tmp_path: Path):
    history = _history(tmp_path)
    records = json.loads(history.read_text())["rows"]
    records[0]["date"] = "2025-12-31"
    write_json(history, {"rows": records})
    config = load(_profile(tmp_path, history=history))
    report = backtest(config)
    assert report["evaluated_rows"] == 3
    assert report["folds"][0]["first_decision"] == "2025-06-10"
    assert [fold["training_rows"] for fold in report["folds"]] == [8, 9, 10]


def test_backtest_configured_folds_ordering_and_diagnostics(tmp_path: Path):
    features = [1.0] + [0.0] * (len(FEATURE_NAMES) - 1)
    start = date(2025, 1, 1)
    records = [{"date": (start + timedelta(days=i)).isoformat(),
                "decision_date": (start + timedelta(days=i)).isoformat(),
                "currency": "USD", "market_median": 100.0,
                "occupancy_as_of": (start + timedelta(days=i - 1)).isoformat(),
                "market_as_of": (start + timedelta(days=i - 1)).isoformat(),
                "actual_price": 100.0 * math.exp(1.0), "features": features}
               for i in range(12)]
    # This earlier decision is not a completed training outcome in either fold.
    records[0]["date"] = "2025-12-31"
    # Shared decision dates must not be split across folds.
    records[9]["decision_date"] = records[8]["decision_date"]
    records[9]["occupancy_as_of"] = records[8]["occupancy_as_of"]
    records[9]["market_as_of"] = records[8]["market_as_of"]
    history = write_json(tmp_path / "history.json", {"rows": records})
    config = load(_profile(tmp_path, history=history, min_rows=8, l2=0.1,
                           backtest_folds=2, backtest_min_rows=3))
    report = backtest(config)
    assert report["status"] == "ok"
    assert report["configured_folds"] == 2
    assert report["minimum_training_rows"] == 3
    assert len(report["folds"]) == 2
    assert report["evaluated_rows"] + report["unevaluated_dated_rows"] == 12
    assert report["clamped_rows"] == report["evaluated_rows"]
    assert report["ridge_mae_log_ratio"] == pytest.approx(1 - math.log(MAX_MULTIPLIER))
    assert report["median_mae_log_ratio"] == pytest.approx(1.0)
    assert report["ridge_rmse_log_ratio"] == pytest.approx(report["ridge_mae_log_ratio"])
    assert report["residual_band"]["lower"] == pytest.approx(1 - math.log(MAX_MULTIPLIER))
    assert report["residual_band"]["calibrated"] is False
    for fold in report["folds"]:
        assert fold["training_rows"] >= 3
        assert fold["training_decision_date_max"] < fold["first_decision"]
        assert fold["training_stay_date_max"] < fold["first_decision"]
        assert fold["excluded_unfinished_training_stays"] >= 1
        assert fold["clamp_rate"] == 1.0
        assert fold["ridge_rmse_log_ratio"] == pytest.approx(fold["ridge_mae_log_ratio"])
        assert fold["median_rmse_log_ratio"] == pytest.approx(1.0)
        assert fold["residual_band"]["rows"] == fold["held_rows"]
    assert report["folds"][0]["last_decision"] < report["folds"][1]["first_decision"]


def test_backtest_exclusions_and_unavailability(tmp_path: Path):
    features = [1.0] + [0.0] * (len(FEATURE_NAMES) - 1)
    valid = {"date": "2025-01-01", "decision_date": "2025-01-01", "currency": "USD",
             "occupancy_as_of": "2024-12-31", "market_as_of": "2024-12-31",
             "market_median": 100.0, "actual_price": 100.0, "features": features}
    rows = [valid, {**valid, "decision_date": None}, {**valid, "decision_date": "invalid"},
            {**valid, "decision_date": "2025-01-02"}, {**valid, "actual_price": None},
            {**valid, "imputed": True, "decision_date": None}]
    history = write_json(tmp_path / "history.json", {"rows": rows})
    config = load(_profile(tmp_path, history=history, backtest_min_rows=2))
    report = backtest(config)
    assert report["status"] == "unavailable"
    assert report["reason"] == "insufficient_dated_history"
    assert report["valid_rows"] == 4 and report["dated_rows"] == 1
    assert report["exclusions"] == {"missing_actual_price": 1, "imputed_observation": 1}
    assert report["provenance_exclusions"] == {"no_decision_date": 1,
                                                "invalid_decision_date": 1,
                                                "decision_after_stay": 1}
    assert report["unevaluated_dated_rows"] == 1

    config = load(_profile(tmp_path, history=history, backtest_min_rows=1))
    assert backtest(config)["reason"] == "no_decisions_after_training_stays"


def test_feature_provenance_is_checked_for_fit_and_evaluations(tmp_path: Path):
    history = _history(tmp_path, rows=18)
    payload = json.loads(history.read_text())
    rows = payload["rows"]
    rows[0].pop("occupancy_as_of")
    rows[1]["market_as_of"] = "not-a-timestamp"
    rows[2]["occupancy_as_of"] = rows[2]["decision_date"]  # end of same UTC day
    rows[3]["market_as_of"] = rows[3]["decision_date"] + "T00:00:00Z"
    rows[4]["market_as_of"] = "2025-06-05T01:00:00+02:00"  # before UTC cutoff
    rows[5]["occupancy_as_of"] = "2025-06-05T23:00:00-02:00"  # after UTC cutoff
    rows[6]["market_as_of"] = "2025-06-06T12:00:00"  # ambiguous timezone
    rows[7].pop("market_as_of")
    rows[7].pop("occupancy_as_of")
    write_json(history, payload)
    config = load(_profile(tmp_path, history=history, min_rows=3, backtest_min_rows=3))
    model = build_model(config, _market([100.0]), {}, [], [])
    report = backtest(config)
    expected = {"occupancy_as_of_missing": 2, "occupancy_as_of_invalid": 0,
                "occupancy_as_of_unverifiable_decision": 0,
                "occupancy_as_of_not_before_decision": 2, "market_as_of_missing": 1,
                "market_as_of_invalid": 2, "market_as_of_unverifiable_decision": 0,
                "market_as_of_not_before_decision": 1,
                "eligible_rows": 11, "excluded_rows": 7}
    assert model["training_rows"] == 18  # retained but explicitly labelled in final fit
    assert model["feature_provenance"] == expected
    assert report["feature_provenance"] == expected
    assert report["dated_rows"] == 11
    assert report["feature_provenance_exclusions"]["occupancy_as_of_missing"] == 2
    assert model["validation_status"] == "ok"
    assert model["validation"]["feature_provenance_exclusions"]["market_as_of_invalid"] == 2
    assert report["status"] == "ok"
    for fold in report["folds"]:
        assert fold["training_stay_date_max"] < fold["first_decision"]


def test_feature_provenance_missing_prevents_validation_not_prediction(tmp_path: Path):
    history = _history(tmp_path)
    payload = json.loads(history.read_text())
    for row in payload["rows"]:
        row.pop("occupancy_as_of")
    write_json(history, payload)
    config = load(_profile(tmp_path, history=history, min_rows=3))
    model = build_model(config, _market([100.0]), {}, [], [])
    report = backtest(config)
    assert model["training_rows"] == 12
    assert model["feature_provenance"]["excluded_rows"] == 12
    assert model["validation_status"] == "unavailable"
    assert report["dated_rows"] == 0
    assert report["reason"] == "insufficient_dated_history"


def test_backtest_singular_fit_is_reported(tmp_path: Path):
    history = _history(tmp_path)
    config = load(_profile(tmp_path, history=history, l2=0.0, backtest_min_rows=2))
    report = backtest(config)
    assert report["status"] == "unavailable"
    assert report["reason"] == "backtest_fit_or_scoring_failed"
    assert report["folds"] == [] and report["evaluated_rows"] == 0
