"""Fit bounded nightly price adjustments against observed comparable medians."""
from __future__ import annotations

import json
import math
from datetime import date
from statistics import mean
from sys import float_info

from .config import Config

FEATURE_NAMES: tuple[str, ...] = (
    "intercept", "occupied_share", "reservation_pressure", "empty_rooms_log",
    "guests_log", "weekend", "horizon_offset", "comparable_count_log",
    "relative_spread", "relative_distance",
)
PRIOR_WEIGHTS: tuple[float, ...] = (0.0, 0.16, 0.10, -0.03, 0.05, 0.04, 0.0, 0.0, 0.0, 0.0)
MIN_MULTIPLIER = 0.65
MAX_MULTIPLIER = 1.60
CAVEAT = (
    "Estimates are conditional on the available comparable offers and supplied history. "
    "Bands are indicative, not calibrated prediction intervals; prices are not quotes."
)


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _positive(value: object) -> float | None:
    result = _finite(value)
    return result if result is not None and result > 0 else None


def _nonnegative(value: object) -> float:
    return max(0.0, _finite(value) or 0.0)


def _number(value: object) -> float:
    result = _finite(value)
    if result is None:
        raise ValueError("expected a finite number")
    return result


def _ridge_inputs(
    X: list[list[float]], y: list[float], l2: float,
) -> tuple[list[list[float]], list[float], float]:
    penalty = _number(l2)
    if not X or not X[0] or len(X) != len(y) or penalty < 0:
        raise ValueError("ridge requires a nonempty matrix, one target per row, and l2 >= 0")
    cols = len(X[0])
    if any(len(row) != cols for row in X):
        raise ValueError("ridge feature matrix must be rectangular")
    return [[_number(value) for value in row] for row in X], [_number(value) for value in y], penalty


def fit_ridge(X: list[list[float]], y: list[float], l2: float) -> list[float]:
    """Solve (XᵀX + l2 I) w = Xᵀy with partial pivoting, penalizing all coefficients."""
    X, y, l2 = _ridge_inputs(X, y, l2)
    cols = len(X[0])
    augmented = [[0.0] * (cols + 1) for _ in range(cols)]
    for row, target in zip(X, y):
        for i, xi in enumerate(row):
            equation = augmented[i]
            for j, xj in enumerate(row):
                equation[j] += xi * xj
            equation[cols] += xi * target
    for i in range(cols):
        augmented[i][i] += l2
    if any(not math.isfinite(v) for row in augmented for v in row):
        raise ValueError("ridge system overflowed")
    scale = max(abs(v) for row in augmented for v in row[:cols])
    tolerance = scale * float_info.epsilon * cols
    for i in range(cols):
        pivot = max(range(i, cols), key=lambda j: abs(augmented[j][i]))
        if abs(augmented[pivot][i]) <= tolerance:
            raise ValueError("singular ridge system; use a larger l2")
        augmented[i], augmented[pivot] = augmented[pivot], augmented[i]
        for j in range(i + 1, cols):
            ratio = augmented[j][i] / augmented[i][i]
            augmented[j][i] = 0.0
            for k in range(i + 1, cols + 1):
                augmented[j][k] -= ratio * augmented[i][k]
    weights = [0.0] * cols
    for i in range(cols - 1, -1, -1):
        total = augmented[i][cols]
        for j in range(i + 1, cols):
            total -= augmented[i][j] * weights[j]
        weights[i] = total / augmented[i][i]
    if any(not math.isfinite(weight) for weight in weights):
        raise ValueError("ridge solve produced non-finite coefficients")
    return weights


def _trace_inputs(
    features: list[list[float]], weights: list[float], base_prices: list[float],
    minimum: float, maximum: float,
) -> tuple[list[list[float]], list[float], list[float], float, float]:
    minimum, maximum = _number(minimum), _number(maximum)
    if not 0 < minimum <= maximum:
        raise ValueError("forecast multiplier bounds must satisfy 0 < minimum <= maximum")
    if not features or not weights or len(features) != len(base_prices):
        raise ValueError("forecast requires nonempty features, weights and one base price per row")
    if any(len(row) != len(weights) for row in features):
        raise ValueError("forecast feature rows must match the weight vector")
    prices = [_number(price) for price in base_prices]
    if any(price <= 0 for price in prices):
        raise ValueError("base prices must be strictly positive")
    return [[_number(v) for v in row] for row in features], [_number(v) for v in weights], prices, minimum, maximum


def _dot(row: list[float], weights: list[float]) -> float:
    total = 0.0
    for value, weight in zip(row, weights):
        total += value * weight
    return total


def _forecast_values(
    features: list[list[float]], weights: list[float], base_prices: list[float],
    minimum: float, maximum: float,
) -> list[float]:
    features, weights, base_prices, minimum, maximum = _trace_inputs(
        features, weights, base_prices, minimum, maximum,
    )
    low, high = math.log(minimum), math.log(maximum)
    values = []
    for row, base in zip(features, base_prices):
        score = _dot(row, weights)
        if not math.isfinite(score):
            raise ValueError("forecast score overflowed")
        multiplier = minimum if score <= low else maximum if score >= high else math.exp(score)
        price = base * multiplier
        if not math.isfinite(price) or price <= 0:
            raise ValueError("forecast price is not a finite, positive value")
        values.append(price)
    return values


def _day(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _night_occupancy(occupancy: dict, day: str | None) -> dict:
    state = dict(occupancy)
    for key in ("by_date", "per_night", "nights", "daily"):
        records = occupancy.get(key)
        if isinstance(records, dict):
            match = records.get(day)
        elif isinstance(records, list):
            match = next((r for r in records if isinstance(r, dict) and r.get("date") == day), None)
        else:
            continue
        if isinstance(match, dict):
            state.update(match)
    return state


def build_features(
    market_night: dict, occupancy: dict, guests: int, offset: int, radius_km: float,
) -> list[float]:
    """Build bounded, dimensionless features for one date in FEATURE_NAMES order."""
    day = _day(market_night.get("date"))
    state = _night_occupancy(occupancy, day.isoformat() if day else None)
    occupied = _nonnegative(state.get("occupied_rooms"))
    empty = _nonnegative(state.get("empty_rooms"))
    reservations = _nonnegative(state.get("reservations"))
    # Scale before summing so even very large inventory counts stay finite.
    size = max(occupied, empty, 1.0)
    capacity = occupied / size + empty / size
    baseline = _positive(market_night.get("median"))
    spread = _nonnegative(market_night.get("spread"))
    distance = _finite(market_night.get("mean_distance_km"))
    radius = _positive(radius_km)
    return [
        1.0,
        occupied / size / capacity if capacity else 0.0,
        min(2.0, reservations / size / capacity) if capacity else min(2.0, reservations),
        min(1.0, math.log1p(empty) / math.log(101.0)),
        min(2.0, math.log1p(_nonnegative(guests)) / math.log(3.0)),
        float(day is not None and day.weekday() in (4, 5)),
        min(1.0, _nonnegative(offset) / 30.0),
        min(1.0, math.log1p(_nonnegative(market_night.get("count"))) / math.log(21.0)),
        min(2.0, spread / baseline) if baseline else 0.0,
        min(1.0, max(0.0, distance) / radius) if distance is not None and radius else 0.0,
    ]


def _history_samples(
    history: object, currency: str | None, config: Config,
) -> list[tuple[date | None, list[float], float]]:
    records = history.get("rows", []) if isinstance(history, dict) else history
    if not isinstance(records, list):
        raise ValueError("history must be an array or an object containing a rows array")
    default_currency = history.get("currency") if isinstance(history, dict) else None
    result = []
    for row in records:
        if not isinstance(row, dict):
            continue
        nested_market = row.get("market_night", row.get("market"))
        archival_market = nested_market if isinstance(nested_market, dict) else {}
        baseline = _positive(row.get("market_median", archival_market.get("median")))
        actual = _positive(row.get("actual_price"))
        row_currency = row.get("currency") or archival_market.get("currency") or default_currency
        if (baseline is None or actual is None or row.get("imputed") or archival_market.get("imputed")
                or (currency and row_currency and row_currency != currency)):
            continue
        raw_date = row.get("date", archival_market.get("date"))
        day = _day(raw_date)
        if raw_date is not None and day is None:
            continue
        features = row.get("features")
        if features is None:
            state = row.get("occupancy", row)
            market_night = {**row, **archival_market, "date": day.isoformat() if day else None,
                            "median": baseline}
            market_night.setdefault("count", row.get("comparable_count"))
            guests = row.get("guests", getattr(config, "guests", 2))
            offset = row.get("offset", row.get("horizon_offset", 0))
            features = build_features(market_night, state if isinstance(state, dict) else {},
                                      guests, offset, config.radius_km)
        if not isinstance(features, (list, tuple)) or len(features) != len(FEATURE_NAMES):
            continue
        try:
            vector = [_number(value) for value in features]
        except ValueError:
            continue
        result.append((day, vector, math.log(actual) - math.log(baseline)))
    return sorted(result, key=lambda sample: (sample[0] is None, sample[0] or date.min))


def history_rows(
    history: object, market: dict, occupancy: dict, guest_counts: list[int], config: Config,
) -> tuple[list[list[float]], list[float]]:
    """Return chronological archival feature rows and log(actual/median) targets.

    History is a list or {"rows": [...]}. Rows carry actual_price and market_median,
    optionally date, currency, guests, offset, archival market/occupancy fields or
    a full feature vector. Current occupancy and offers are never backfilled into history.
    """
    samples = _history_samples(history, _currency(market, config), config)
    return [row for _, row, _ in samples], [target for _, _, target in samples]


def _currency(market: dict, config: Config) -> str | None:
    configured = getattr(config, "currency", None)
    declared = market.get("currency")
    if isinstance(configured, str) and configured:
        return configured
    if isinstance(declared, str) and declared:
        return declared
    tags = {night["currency"] for night in market.get("nights", [])
            if isinstance(night.get("currency"), str) and night["currency"]}
    return next(iter(tags)) if len(tags) == 1 else None


def _holdout(
    samples: list[tuple[date | None, list[float], float]], minimum: int, l2: float,
) -> dict | None:
    dated = [sample for sample in samples if sample[0] is not None]
    held_rows = max(2, len(dated) // 5)
    split = len(dated) - held_rows
    if split < minimum:
        return None
    boundary = dated[split][0]
    while split > 0 and dated[split - 1][0] == boundary:
        split -= 1
    if split < minimum:
        return None
    fit, held = dated[:split], dated[split:]
    weights = fit_ridge([x for _, x, _ in fit], [y for _, _, y in fit], l2)
    errors = [_dot(x, weights) - y for _, x, y in held]
    if any(not math.isfinite(error) for error in errors):
        raise ValueError("validation scores overflowed")
    divisor = math.sqrt(len(errors))
    rmse = math.hypot(*(error / divisor for error in errors))
    if not math.isfinite(rmse):
        raise ValueError("validation error overflowed")
    return {"method": "temporal_holdout", "training_rows": len(fit), "rows": len(held),
            "start_date": boundary.isoformat(), "mae_log_ratio": mean(abs(v) for v in errors),
            "rmse_log_ratio": rmse}


def build_model(
    config: Config, market: dict, occupancy: dict, horizon: list[str], guest_counts: list[int],
) -> dict:
    """Read operator history, fit ridge when possible, and report validation or fallback."""
    l2 = getattr(config, "l2", 1.0)
    minimum = getattr(config, "min_training_rows", 8)
    history_file = getattr(config, "history_file", None)
    model = {"method": "weighted_prior", "feature_names": list(FEATURE_NAMES),
             "weights": list(PRIOR_WEIGHTS), "training_rows": 0, "l2": l2,
             "min_training_rows": minimum, "validation": None, "fallback_reason": None,
             "quality": "prior_only"}
    if history_file is None:
        model["fallback_reason"] = "history_not_configured"
        return model
    try:
        with open(history_file, encoding="utf-8") as stream:
            samples = _history_samples(json.load(stream), _currency(market, config), config)
    except (OSError, ValueError) as exc:
        model.update(fallback_reason="history_unavailable", detail=str(exc))
        return model
    model["training_rows"] = len(samples)
    if len(samples) < minimum or not samples:
        model["fallback_reason"] = "not_enough_valid_history"
        return model
    from . import native

    try:
        weights = native.fit_ridge([x for _, x, _ in samples], [y for _, _, y in samples], l2)
    except ValueError as exc:
        model.update(fallback_reason="ridge_fit_failed", detail=str(exc))
        return model
    model.update(method="ridge", weights=weights, quality="unvalidated",
                 numeric_backend="native" if native.available else "python")
    try:
        validation = _holdout(samples, max(1, minimum), l2)
    except ValueError as exc:
        model["validation_error"] = str(exc)
    else:
        if validation is not None:
            model.update(validation=validation, quality="temporally_validated")
    return model


def forecast_trace(
    market: dict, occupancy: dict, guest_counts: list[int], model: dict, config: Config,
) -> dict:
    """Forecast each night with an observed or previously observed comparable median."""
    currency = _currency(market, config)
    nights = {night["date"]: night for night in market.get("nights", [])}
    horizon = market.get("horizon", list(nights))
    if len(guest_counts) != len(horizon):
        raise ValueError("guest_counts must match the market horizon")
    model_method = model.get("method", "weighted_prior")
    result = {"status": "insufficient_data", "method": model_method, "currency": currency,
              "trace": [], "model": model, "quality": {}, "caveat": CAVEAT}
    trace = []
    last_median = None
    observed = imputed_nights = missing = 0
    validation = model.get("validation") or {}
    rmse = _nonnegative(validation.get("rmse_log_ratio"))
    validated = validation.get("method") == "temporal_holdout"
    weights = model.get("weights", list(PRIOR_WEIGHTS))
    if len(weights) != len(FEATURE_NAMES):
        raise ValueError("model weights do not match FEATURE_NAMES")
    for offset, (day, guests) in enumerate(zip(horizon, guest_counts)):
        night = nights.get(day, {"date": day})
        tag = night.get("currency") or market.get("currency")
        quoted = _positive(night.get("median")) if currency and tag == currency and not night.get("imputed") else None
        count = int(_nonnegative(night.get("count"))) if quoted is not None else 0
        imputed = quoted is None and last_median is not None
        median = last_median if imputed else quoted
        context = night if quoted is not None else {"date": day, "median": median, "count": 0}
        features = build_features(context, occupancy, guests, offset, config.radius_km)
        entry = {"date": day, "price": None, "lower": None, "upper": None,
                 "market_median": median, "comparable_count": count, "guests": guests,
                 "features": features, "imputed": imputed, "quality": "missing"}
        if median is None:
            missing += 1
        elif imputed:
            imputed_nights += 1
        else:
            last_median = quoted
            observed += 1
        trace.append(entry)
    if observed:
        from . import native

        priced = [row for row in trace if row["market_median"] is not None]
        predictions = native.forecast_trace([r["features"] for r in priced], weights,
                                            [r["market_median"] for r in priced])
        for row, price in zip(priced, predictions):
            median, count, imputed = row["market_median"], row["comparable_count"], row["imputed"]
            # Heuristic bands widen for sparse data and carried medians. Not statistical coverage.
            width = max(0.08, min(0.60, 2.0 * rmse)) if validated else 0.25
            width += 0.15 if count < 3 else 0.0
            width += 0.20 if imputed else 0.0
            lower = max(median * MIN_MULTIPLIER, price * math.exp(-width))
            upper = min(median * MAX_MULTIPLIER, price * math.exp(width), float_info.max)
            quality = "imputed" if imputed else "sparse" if count < 3 else "observed"
            row.update(price=round(price, 2) or price, lower=round(lower, 2) or lower,
                       upper=round(upper, 2) or upper, quality=quality)
        result["status"] = "partial" if missing else "ok"
    result["trace"] = trace
    confidence = "none"
    if observed:
        confidence = "moderate" if validated and rmse <= 0.2 and observed == len(horizon) and all(
            row["comparable_count"] >= 3 for row in trace
        ) else "low"
    result["quality"] = {"confidence": confidence, "observed_nights": observed,
                         "imputed_nights": imputed_nights, "missing_nights": missing,
                         "unpriced_dates": [row["date"] for row in trace if row["price"] is None],
                         "validation": model.get("validation"), "market_status": market.get("status")}
    if not observed:
        result["reason"] = "no priced comparable offers in a single currency"
    elif missing:
        result["reason"] = "some nights have no comparable median to use or carry forward"
    return result
