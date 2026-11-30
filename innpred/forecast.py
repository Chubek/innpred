"""Fit bounded nightly price adjustments against observed comparable medians."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path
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
_VALIDATION_HOLD_FRACTION = 5
_VALIDATION_MIN_HELD = 2
_DECISION_KEYS = ("decision_date", "observed_at", "retrieved_at")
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


def _decision_day(row: dict) -> tuple[date | None, str | None]:
    """Read explicit decision-time provenance; never infer it from the stay date."""
    for key in _DECISION_KEYS:
        value = row.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, str):
            text = value.strip()
            try:
                if len(text) == 10:
                    return date.fromisoformat(text), None
                if len(text) > 10 and text[10] in "Tt ":
                    return datetime.fromisoformat(text).date(), None
            except ValueError:
                pass
        return None, "invalid_decision_date"
    return None, "no_decision_date"


def _feature_as_of(value: object) -> tuple[datetime | None, str | None]:
    """Parse a feature timestamp, interpreting a date as the end of that UTC day."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, "missing"
    if not isinstance(value, str):
        return None, "invalid"
    text = value.strip()
    try:
        if len(text) == 10:
            return datetime.combine(date.fromisoformat(text), time.max, timezone.utc), None
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None, "invalid"
        return parsed.astimezone(timezone.utc), None
    except (ValueError, OverflowError):
        return None, "invalid"


def _feature_provenance(row: dict, decision: date | None) -> list[str]:
    """Check operator-declared availability against the UTC start of decision day."""
    reasons = []
    cutoff = datetime.combine(decision, time.min, timezone.utc) if decision else None
    for feature in ("occupancy", "market"):
        as_of, error = _feature_as_of(row.get(f"{feature}_as_of"))
        if error:
            reasons.append(f"{feature}_as_of_{error}")
        elif cutoff is None:
            reasons.append(f"{feature}_as_of_unverifiable_decision")
        elif as_of >= cutoff:
            reasons.append(f"{feature}_as_of_not_before_decision")
    return reasons


@dataclass(frozen=True)
class _Sample:
    decision: date | None
    stay: date | None
    features: list[float]
    target: float
    baseline: float
    decision_exclusion: str | None = None
    feature_exclusions: tuple[str, ...] = ()


@dataclass(frozen=True)
class _HistorySamples:
    samples: list[_Sample]
    exclusions: dict[str, int]
    provenance: dict[str, int]
    feature_provenance: dict[str, int]
    rows_read: int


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
) -> _HistorySamples:
    """Parse history, counting the first reason each unusable row is excluded.

    Missing or invalid decision dates do not invalidate a training row, but that row
    is not eligible for the decision-date holdout. Decision dates are never inferred
    from stay dates because that would reintroduce look-ahead leakage.
    """
    records = history.get("rows", []) if isinstance(history, dict) else history
    if not isinstance(records, list):
        raise ValueError("history must be an array or an object containing a rows array")
    default_currency = history.get("currency") if isinstance(history, dict) else None
    result: list[_Sample] = []
    exclusions: dict[str, int] = {}
    provenance = {"no_decision_date": 0, "invalid_decision_date": 0,
                  "decision_after_stay": 0}
    feature_provenance = {f"{feature}_as_of_{reason}": 0
                          for feature in ("occupancy", "market")
                          for reason in ("missing", "invalid", "unverifiable_decision", "not_before_decision")}
    feature_provenance.update(eligible_rows=0, excluded_rows=0)

    def exclude(reason: str) -> None:
        exclusions[reason] = exclusions.get(reason, 0) + 1

    for row in records:
        if not isinstance(row, dict):
            exclude("not_an_object")
            continue
        decision, decision_reason = _decision_day(row)
        if decision_reason is not None:
            provenance[decision_reason] += 1
        nested_market = row.get("market_night", row.get("market"))
        archival_market = nested_market if isinstance(nested_market, dict) else {}
        if row.get("imputed") or archival_market.get("imputed"):
            exclude("imputed_observation")
            continue
        baseline = _positive(row.get("market_median", archival_market.get("median")))
        if baseline is None:
            exclude("missing_market_median")
            continue
        actual = _positive(row.get("actual_price"))
        if actual is None:
            exclude("missing_actual_price")
            continue
        row_currency = row.get("currency") or archival_market.get("currency") or default_currency
        if not row_currency:
            exclude("missing_currency")
            continue
        if ((currency and row_currency != currency)
                or (archival_market.get("currency") and archival_market["currency"] != row_currency)):
            exclude("currency_mismatch")
            continue
        raw_date = row.get("date", archival_market.get("date"))
        day = _day(raw_date)
        if day is None:
            exclude("invalid_stay_date")
            continue
        if decision is not None and day is not None and decision > day:
            provenance["decision_after_stay"] += 1
            decision_reason = "decision_after_stay"
            decision = None
        features = row.get("features")
        if features is None:
            state = row.get("occupancy", row)
            market_night = {**row, **archival_market, "date": day.isoformat() if day else None,
                            "median": baseline}
            market_night.setdefault("count", row.get("comparable_count"))
            guests = row.get("guests", getattr(config, "guests", 2))
            offset = row.get("offset", row.get("horizon_offset", (day - decision).days if decision else 0))
            features = build_features(market_night, state if isinstance(state, dict) else {},
                                      guests, offset, config.radius_km)
        if not isinstance(features, (list, tuple)) or len(features) != len(FEATURE_NAMES):
            exclude("invalid_feature_vector")
            continue
        try:
            vector = [_number(value) for value in features]
        except ValueError:
            exclude("invalid_feature_vector")
            continue
        target = math.log(actual) - math.log(baseline)
        if not math.isfinite(target):
            exclude("non_finite_target")
            continue
        feature_reasons = _feature_provenance(row, decision)
        for reason in feature_reasons:
            feature_provenance[reason] += 1
        feature_provenance["excluded_rows" if feature_reasons else "eligible_rows"] += 1
        result.append(_Sample(decision, day, vector, target, baseline, decision_reason,
                              tuple(feature_reasons)))
    result.sort(key=lambda sample: (sample.decision is None, sample.decision or date.min,
                                    sample.stay is None, sample.stay or date.min))
    return _HistorySamples(result, exclusions, provenance, feature_provenance, len(records))


def history_rows(
    history: object, market: dict, occupancy: dict, guest_counts: list[int], config: Config,
) -> tuple[list[list[float]], list[float]]:
    """Return archival feature rows and log(actual/median) targets.

    Rows are ordered by explicit decision_date/observed_at/retrieved_at when present,
    then by stay date, so the matrix does not imply stay-date chronology. History is a
    list or {"rows": [...]}. Rows carry actual_price and market_median, optionally
    decision_date, date, currency, guests, offset, archival market/occupancy fields or
    a full feature vector. Current occupancy and offers are never backfilled into history.
    """
    samples = _history_samples(history, _currency(market, config), config)
    return [sample.features for sample in samples.samples], [sample.target for sample in samples.samples]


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


def _validation_metrics(values: list[float]) -> tuple[float, float]:
    if not values:
        raise ValueError("validation requires at least one held row")
    if any(not math.isfinite(value) for value in values):
        raise ValueError("validation scores overflowed")
    try:
        mae = math.fsum(abs(value) for value in values) / len(values)
        divisor = math.sqrt(len(values))
        rmse = math.hypot(*(value / divisor for value in values))
    except (OverflowError, ValueError) as exc:
        raise ValueError("validation error overflowed") from exc
    if not math.isfinite(mae) or not math.isfinite(rmse):
        raise ValueError("validation error overflowed")
    return mae, rmse


def _holdout(
    samples: list[_Sample], minimum: int, l2: float,
) -> tuple[dict | None, str | None]:
    """Evaluate on newer decision dates and return an explicit reason when unavailable.

    Primary errors are clamp-aware because production output is clamped. Unclamped
    errors and the market-median baseline are reported separately for comparison.
    """
    dated = [sample for sample in samples
             if sample.decision is not None and not sample.feature_exclusions]
    if not dated:
        return None, "no_decision_dates"
    if len(dated) < _VALIDATION_MIN_HELD + 1:
        return None, "insufficient_decision_dates"
    held_rows = max(_VALIDATION_MIN_HELD, len(dated) // _VALIDATION_HOLD_FRACTION)
    if len(dated) - held_rows < minimum:
        return None, "insufficient_training_rows"
    split = len(dated) - held_rows
    boundary = dated[split].decision
    while split > 0 and dated[split - 1].decision == boundary:
        split -= 1
    if split < minimum:
        return None, "shared_decision_boundary"
    fit = [sample for sample in dated[:split] if sample.stay < boundary]
    if len(fit) < minimum:
        return None, "insufficient_completed_stays"
    held = dated[split:]
    weights = fit_ridge([sample.features for sample in fit],
                        [sample.target for sample in fit], l2)
    low, high = math.log(MIN_MULTIPLIER), math.log(MAX_MULTIPLIER)
    clamped_errors: list[float] = []
    unclamped_errors: list[float] = []
    baseline_errors: list[float] = []
    clamped_rows = 0
    for sample in held:
        score = _dot(sample.features, weights)
        if not math.isfinite(score):
            raise ValueError("validation scores overflowed")
        if score <= low:
            ratio, clamped = low, True
        elif score >= high:
            ratio, clamped = high, True
        else:
            ratio, clamped = score, False
        clamped_rows += int(clamped)
        clamped_errors.append(ratio - sample.target)
        unclamped_errors.append(score - sample.target)
        # The market-median baseline is a multiplier of one (log ratio zero).
        baseline_errors.append(-sample.target)
    model_mae, model_rmse = _validation_metrics(clamped_errors)
    raw_mae, raw_rmse = _validation_metrics(unclamped_errors)
    baseline_mae, baseline_rmse = _validation_metrics(baseline_errors)
    stay_dates = [sample.stay for sample in held if sample.stay is not None]
    decision_dates = [sample.decision for sample in dated if sample.decision is not None]
    validation = {
        "method": "temporal_holdout",
        "split_field": "decision_date",
        "status": "ok",
        "training_rows": len(fit),
        "excluded_unfinished_training_stays": split - len(fit),
        "rows": len(held),
        "start_date": boundary.isoformat(),
        "boundary_decision_date": boundary.isoformat(),
        "training_decision_date_max": fit[-1].decision.isoformat(),
        "decision_date_min": min(decision_dates).isoformat(),
        "decision_date_max": max(decision_dates).isoformat(),
        "held_stay_date_min": min(stay_dates).isoformat() if stay_dates else None,
        "held_stay_date_max": max(stay_dates).isoformat() if stay_dates else None,
        "mae_log_ratio": model_mae,
        "rmse_log_ratio": model_rmse,
        "unclamped_mae_log_ratio": raw_mae,
        "unclamped_rmse_log_ratio": raw_rmse,
        "baseline_mae_log_ratio": baseline_mae,
        "baseline_rmse_log_ratio": baseline_rmse,
        "clamped_rows": clamped_rows,
        "clamp_rate": clamped_rows / len(held),
        "model": {"mae_log_ratio": model_mae, "rmse_log_ratio": model_rmse,
                  "unclamped_mae_log_ratio": raw_mae, "unclamped_rmse_log_ratio": raw_rmse},
        "baseline": {"mae_log_ratio": baseline_mae, "rmse_log_ratio": baseline_rmse},
    }
    return validation, None


def _read_history(path):
    path = Path(path)
    if path.suffix == ".innml":
        from innml import compile_document

        return compile_document(path, "history").data
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def _require_history_rows(history: object) -> list:
    records = history.get("rows") if isinstance(history, dict) else history
    if not isinstance(records, list):
        raise ValueError("history requires an array of rows")
    return records


def build_model(
    config: Config, market: dict, occupancy: dict, horizon: list[str], guest_counts: list[int],
) -> dict:
    """Read operator history, fit ridge when possible, and report validation or fallback."""
    l2 = getattr(config, "l2", 1.0)
    minimum = getattr(config, "min_training_rows", 8)
    history_file = getattr(config, "history_file", None)
    model = {"method": "weighted_prior", "feature_names": list(FEATURE_NAMES),
             "weights": list(PRIOR_WEIGHTS), "training_rows": 0, "history_rows": 0,
             "l2": l2, "min_training_rows": minimum, "validation": None,
             "validation_status": "unavailable", "validation_reason": None,
             "exclusions": {}, "provenance": {}, "feature_provenance": {}, "fallback_reason": None,
             "quality": "prior_only"}
    if history_file is None:
        model.update(fallback_reason="history_not_configured",
                     validation_reason="history_not_configured")
        return model
    try:
        history = _history_samples(_read_history(history_file), _currency(market, config), config)
    except (OSError, ValueError) as exc:
        model.update(fallback_reason="history_unavailable", validation_reason="history_unavailable",
                     detail=str(exc))
        return model
    samples = history.samples
    model.update(history_rows=history.rows_read, training_rows=len(samples),
                 exclusions=history.exclusions, provenance=history.provenance,
                 feature_provenance=history.feature_provenance)
    if len(samples) < minimum or not samples:
        model.update(fallback_reason="not_enough_valid_history",
                     validation_reason="not_enough_valid_history")
        return model
    from . import native

    try:
        weights = native.fit_ridge([sample.features for sample in samples],
                                   [sample.target for sample in samples], l2)
    except ValueError as exc:
        model.update(fallback_reason="ridge_fit_failed", validation_reason="ridge_fit_failed",
                     detail=str(exc))
        return model
    model.update(method="ridge", weights=weights, quality="unvalidated",
                 numeric_backend="native" if native.available else "python")
    try:
        validation, reason = _holdout(samples, max(1, minimum), l2)
    except ValueError as exc:
        model.update(validation_error=str(exc), validation_reason="validation_failed")
    else:
        if validation is not None:
            validation["excluded_no_decision_date"] = history.provenance["no_decision_date"]
            validation["excluded_invalid_decision_date"] = history.provenance["invalid_decision_date"]
            validation["excluded_decision_after_stay"] = history.provenance["decision_after_stay"]
            validation["feature_provenance_exclusions"] = {
                key: sum(key in sample.feature_exclusions for sample in samples if sample.decision is not None)
                for key in history.feature_provenance if key not in ("eligible_rows", "excluded_rows")
            }
            gain = {"mae_delta": validation["baseline_mae_log_ratio"] - validation["mae_log_ratio"],
                    "rmse_delta": validation["baseline_rmse_log_ratio"] - validation["rmse_log_ratio"]}
            quality = ("temporally_validated" if gain["mae_delta"] > 0 and gain["rmse_delta"] > 0
                       else "validated_no_baseline_gain")
            model.update(validation=validation, quality=quality, baseline_gain=gain,
                         validation_status="ok", validation_reason=None)
        else:
            model["validation_reason"] = reason or "validation_unavailable"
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
    last_by_guests: dict[int, float] = {}
    observed = imputed_nights = missing = 0
    validation = model.get("validation") or {}
    rmse = _nonnegative(validation.get("rmse_log_ratio"))
    validated = (validation.get("method") == "temporal_holdout"
                 and model.get("quality") == "temporally_validated")
    weights = model.get("weights", list(PRIOR_WEIGHTS))
    if model.get("quality") == "validated_no_baseline_gain":
        result["method"] = "market_median"
        weights = [0.0] * len(FEATURE_NAMES)
    if len(weights) != len(FEATURE_NAMES):
        raise ValueError("model weights do not match FEATURE_NAMES")
    for offset, (day, guests) in enumerate(zip(horizon, guest_counts)):
        night = nights.get(day, {"date": day})
        tag = night.get("currency") or market.get("currency")
        quoted = _positive(night.get("median")) if currency and tag == currency and not night.get("imputed") else None
        count = int(_nonnegative(night.get("count"))) if quoted is not None else 0
        last_median = last_by_guests.get(guests)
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
            last_by_guests[guests] = quoted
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
        clamp_rate = _nonnegative(validation.get("clamp_rate"))
        confidence = "moderate" if (validated and rmse <= 0.2 and clamp_rate <= 0.25
                                    and observed == len(horizon)
                                    and all(row["comparable_count"] >= 3 for row in trace)) else "low"
    result["quality"] = {"confidence": confidence, "observed_nights": observed,
                         "imputed_nights": imputed_nights, "missing_nights": missing,
                         "unpriced_dates": [row["date"] for row in trace if row["price"] is None],
                         "validation": model.get("validation"),
                         "validation_status": model.get("validation_status"),
                         "validation_reason": model.get("validation_reason"),
                         "model_quality": model.get("quality"),
                         "baseline_gain": model.get("baseline_gain"),
                         "market_status": market.get("status")}
    if not observed:
        result["reason"] = "no priced comparable offers in a single currency"
    elif missing:
        result["reason"] = "some nights have no comparable median to use or carry forward"
    return result


def _residual_band(errors: list[float]) -> dict:
    """Empirical signed actual-minus-predicted log residuals, not coverage bounds."""
    ordered = sorted(-error for error in errors)

    def quantile(fraction: float) -> float:
        position = (len(ordered) - 1) * fraction
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)

    return {"kind": "diagnostic_empirical_residual_quantiles",
            "calibrated": False, "units": "log_ratio", "rows": len(ordered),
            "lower_quantile": 0.1, "upper_quantile": 0.9,
            "lower": quantile(0.1), "upper": quantile(0.9),
            "caveat": "Retrospective residual diagnostics, not calibrated prediction intervals."}


def backtest(config: Config) -> dict:
    """Compare ridge to market median over successive blocks of decision dates.

    Training outcomes must precede the whole block. Operator-declared feature
    availability is checked, but the declarations themselves cannot be verified.
    """
    if config.history_file is None or not config.currency:
        raise ValueError("backtest requires model.history_file and source.currency")
    # Each validation row needs a decision date and a stay date.
    if Path(config.history_file).suffix == ".innml":
        from innml.domain import check_document

        history = check_document(config.history_file, "history").data
        records = history["rows"]
    else:
        history = _read_history(config.history_file)
        records = _require_history_rows(history)
    samples = _history_samples(history, config.currency, config)
    dated = [s for s in samples.samples
             if s.decision is not None and s.stay is not None and not s.feature_exclusions]
    days = sorted({s.decision for s in dated})
    minimum = getattr(config, "backtest_min_training_rows", config.min_training_rows)
    requested_folds = getattr(config, "backtest_folds", 5)
    if (isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1
            or isinstance(requested_folds, bool) or not isinstance(requested_folds, int)
            or requested_folds < 1):
        raise ValueError("backtest folds and minimum training rows must be positive integers")
    # Provenance exclusions are counted only among otherwise valid samples.
    provenance_exclusions = {key: sum(sample.decision_exclusion == key for sample in samples.samples)
                             for key in ("no_decision_date", "invalid_decision_date", "decision_after_stay")}
    report = {"status": "unavailable", "currency": config.currency, "input_rows": len(records),
              "valid_rows": len(samples.samples), "dated_rows": len(dated),
              "exclusions": samples.exclusions, "provenance_exclusions": provenance_exclusions,
              "provenance": samples.provenance, "feature_provenance": samples.feature_provenance,
              "feature_provenance_exclusions": {
                  key: sum(key in sample.feature_exclusions for sample in samples.samples
                           if sample.decision is not None)
                  for key in samples.feature_provenance if key not in ("eligible_rows", "excluded_rows")
              }, "configured_folds": requested_folds,
              "minimum_training_rows": minimum, "folds": [], "evaluated_rows": 0,
              "unevaluated_dated_rows": len(dated),
              "feature_provenance_caveat": "Availability timestamps are operator declarations, not independently verified observations; future realized occupancy is not permitted."}
    # Outcomes from a stay on the boundary are not known at its start.
    completed = sorted(s.stay for s in dated)
    if len(completed) < minimum:
        report["reason"] = "insufficient_dated_history"
        return report
    first = completed[minimum - 1]
    remaining = [day for day in days if day > first]
    if not remaining:
        report["reason"] = "no_decisions_after_training_stays"
        return report
    errors: list[float] = []
    baseline: list[float] = []
    total_clamped = 0
    nfolds = min(requested_folds, len(remaining))
    for i in range(nfolds):
        block = remaining[i * len(remaining) // nfolds:(i + 1) * len(remaining) // nfolds]
        boundary = block[0]
        train = [s for s in dated if s.decision < boundary and s.stay < boundary]
        held = [s for s in dated if boundary <= s.decision <= block[-1]]
        try:
            weights = fit_ridge([s.features for s in train], [s.target for s in train], config.l2)
            fold_errors = []
            clamped_rows = 0
            for sample in held:
                score = _number(_dot(sample.features, weights))
                bounded = min(math.log(MAX_MULTIPLIER), max(math.log(MIN_MULTIPLIER), score))
                clamped_rows += int(score <= math.log(MIN_MULTIPLIER) or score >= math.log(MAX_MULTIPLIER))
                fold_errors.append(bounded - sample.target)
            fold_baseline = [-s.target for s in held]
            mae, rmse = _validation_metrics(fold_errors)
            base_mae, base_rmse = _validation_metrics(fold_baseline)
        except ValueError as exc:
            report.update(reason="backtest_fit_or_scoring_failed", detail=str(exc), folds=[],
                          evaluated_rows=0, unevaluated_dated_rows=len(dated))
            return report
        errors.extend(fold_errors)
        baseline.extend(fold_baseline)
        total_clamped += clamped_rows
        report["folds"].append({"first_decision": boundary.isoformat(), "last_decision": block[-1].isoformat(),
                                "training_rows": len(train), "held_rows": len(held),
                                "training_decision_date_max": max(s.decision for s in train).isoformat(),
                                "training_stay_date_max": max(s.stay for s in train).isoformat(),
                                "excluded_unfinished_training_stays": sum(
                                    s.decision < boundary and s.stay >= boundary for s in dated),
                                "ridge_mae_log_ratio": mae, "ridge_rmse_log_ratio": rmse,
                                "median_mae_log_ratio": base_mae, "median_rmse_log_ratio": base_rmse,
                                "clamped_rows": clamped_rows, "clamp_rate": clamped_rows / len(held),
                                "residual_band": _residual_band(fold_errors)})
    if errors:
        mae, rmse = _validation_metrics(errors)
        base_mae, base_rmse = _validation_metrics(baseline)
        report.update(status="ok", evaluated_rows=len(errors), unevaluated_dated_rows=len(dated) - len(errors),
                      ridge_mae_log_ratio=mae, ridge_rmse_log_ratio=rmse,
                      median_mae_log_ratio=base_mae, median_rmse_log_ratio=base_rmse,
                      clamped_rows=total_clamped, clamp_rate=total_clamped / len(errors),
                      residual_band=_residual_band(errors))
    return report
