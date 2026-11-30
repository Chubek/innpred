# Data flow and forecasting

This document is the reference for the inputs, normalization rules, history schema and forecasting mathematics. See [runtime architecture](architecture.md) for worker roles and IPC, [operations](operations.md) for the TOML keys that control these stages, and [limitations](limitations.md) before acting on a result.

## Pipeline overview

A cycle moves through these stages, each of which is a separate worker:

1. **Discovery** reads the authorized feed (or page adapter) and produces candidate properties.
2. **Quote collection** reads the same feed for the requested horizon and party sizes and produces raw offers.
3. **Normalization** validates, filters, deduplicates and summarizes offers into one currency's per-night statistics plus coverage diagnostics.
4. **Training** reads operator history, fits a bounded ridge model or selects the prior, and records validation.
5. **Prediction** applies the model to each night's comparable median and emits a price, bounds and quality flags.
6. **Publication and audit** write the forecast, model and audit JSON, then the supervisor commits them.

Discovery and quote collection read the feed separately. The feed contract below must therefore be stable across both reads for a completeness assertion to survive.

## Feed JSON contract

The file adapter reads a local authorized JSON file; the script adapter accepts the same JSON object on stdout from trusted Python code. [`examples/market.json`](../examples/market.json) is a fictional offline example. The top-level object has four recognized fields: `source`, `properties`, `quotes` and `coverage`. Unknown fields are ignored. The adapter rejects a document that is not a JSON object, and rejects a recognized field of the wrong type.

### `source`

Metadata for the subject property and the feed as a whole. Recognized values include:

| Field | Meaning |
| --- | --- |
| `name` | Human-readable feed or property name. |
| `property_id` | Canonical subject-property identifier. |
| `property_type` | Comparable type, matched case-insensitively after normalization. |
| `latitude`, `longitude` | Geographic origin used to compute comparable distances. |

The profile's `[source]` values override or supply these where documented in [operations](operations.md). `require_quote_timestamp` is a profile setting under `[source]`, not a feed field; a feed cannot enable it. A property with no explicit ID uses its URL as the canonical ID.

### `properties`

An array of comparable properties. Each entry should carry:

- `property_id`: stable identifier. If absent, the URL supplies the canonical ID.
- `name`: required for a usable candidate.
- `url`: property page; also a fallback identity.
- `property_type`: must match the configured or source type.
- `latitude`, `longitude` (or a `geo` object): used to compute distance from the origin.
- `max_guests`: positive integer room capacity.
- `room_type`: optional descriptive room label.

### `quotes`

An array of offers. Each offer references a property by `property_id`, by its `property_url`, or by an `url` that matches the property. Each offer identifies one night:

| Field | Meaning |
| --- | --- |
| `date` or `checkin` | ISO stay date. The next day is the checkout. |
| `checkout` | Optional; must equal the next day when supplied. |
| `guests` | Positive party size the price was observed for. Missing or mismatched party sizes are rejected even when `max_guests` would fit. |
| `currency` | Three-letter currency code. |
| `price` | Positive numeric price for an available offer. |
| `available` | Boolean availability. Missing availability is unknown, not sold out. |
| `max_guests` | Capacity for the offer. |
| `room_type` | Room label. |
| `url` | Offer or property URL. |
| `retrieved_at` | Timezone-aware ISO-8601 retrieval time when known. |
| `observed_at` / `source_observed_at` | When the source actually observed the price. When present it replaces `retrieved_at` for freshness checks and is recorded with provenance. |

Optional rate-plan declarations are preserved but never inferred: `room_category`, `rate_plan`, `refundable`, `breakfast_included`, `tax_included`, `fees_included`, `mandatory_fees`, `price_semantics`, `provenance` and `parser_version`. Malformed boolean or string terms reject the quote rather than being treated as equivalent.

### `coverage`

Describes what the feed includes. Use `complete: true` only if the authorized provider explicitly asserts completeness for the exact request. Supply a `scope` object with:

- `latitude`, `longitude`, `radius_km`
- `property_type`
- `currency`
- `horizon`: ordered ISO check-in dates
- `guest_counts`: one party size per date

Each checkout is the next day. The origin must be known and the profile must select the asserted currency. An unscoped assertion is retained as provider metadata but is not accepted as complete.

Completeness requires the same feed snapshot in both discovery and quote reads and survives only if validation does not discard malformed or unverifiable in-scope data. Known exclusions (such as wrong property type) and duplicates are not themselves errors; unresolved quote references and available offers without prices invalidate the claim. A matching assertion with explicit empty `properties` and `quotes` arrays can describe an empty market. Completeness is a provider claim about coverage, not a guarantee that any prices exist or that a forecast can be produced.

### Worked feed snippet

```json
{
  "source": {
    "name": "Authorized neighborhood feed",
    "property_id": "own-hotel",
    "property_type": "Hotel",
    "latitude": 40.7300,
    "longitude": -73.9900,
    "require_quote_timestamp": true
  },
  "properties": [
    {
      "property_id": "comp-1",
      "name": "Comparable One",
      "url": "https://example.invalid/comp-1",
      "property_type": "Hotel",
      "latitude": 40.7343,
      "longitude": -73.9920,
      "max_guests": 4,
      "room_type": "Standard"
    }
  ],
  "quotes": [
    {
      "property_id": "comp-1",
      "date": "2030-06-14",
      "checkin": "2030-06-14",
      "checkout": "2030-06-15",
      "guests": 2,
      "currency": "USD",
      "price": 178.0,
      "available": true,
      "max_guests": 4,
      "room_type": "Standard",
      "observed_at": "2030-06-01T12:00:00Z",
      "retrieved_at": "2030-06-01T12:05:00Z"
    }
  ],
  "coverage": {
    "complete": false,
    "note": "Sample only; not a market census."
  }
}
```

## Timestamp semantics

Timestamps decide freshness and cache reuse, so their provenance is recorded explicitly.

- **`observed_at` / `source_observed_at`** declares when the source actually observed the price. When present it replaces `retrieved_at` as the freshness timestamp. `timestamp_source` becomes `provider_observation`.
- **`retrieved_at`** is when the provider retrieved the data, or when InnPRED read a public page itself. For a public page observation made by InnPRED, `timestamp_source` is `innpred_retrieval` and the retrieval is an observation.
- **Ingestion stamping.** A missing timestamp is stamped at ingestion but explicitly marked `timestamp_source = "innpred_ingestion"`, `timestamp_is_observation = false`, with a separate `ingested_at`. It is not proof of when the original price was observed and is excluded from cache reuse. The ingestion clock is retained only for age checks.
- **`require_quote_timestamp = true`** rejects undated quotes with `missing_source_timestamp` instead of stamping them.
- Future, invalid and over-age timestamps are rejected. Do not omit a known stale timestamp to make it appear fresh.
- `timestamp_source` values include `provider_observation`, `provider`, `innpred_retrieval`, `innpred_ingestion` and `provider_unspecified`. `retrieved_at_source`, `observed_at`, `ingested_at` and `timestamp_is_observation` are preserved when supplied.

The normalized quote also carries `age_seconds` (clamped at zero) and `observation_version = 1`.

## Normalization and coverage semantics

Normalization limits comparables by type, radius, party capacity, date, freshness, supported rate-plan fields and currency. Repeated observations are deduplicated by a semantic key; currencies are never mixed or implicitly converted.

### Filtering and deduplication

- A candidate must have a valid identity, a matching property type, a finite nonnegative distance within `radius_km`, and valid capacity.
- A quote must match a requested stay date and the exact checkout, declare the requested party size, fit capacity, carry a valid currency, declare boolean availability, and carry a positive price when available.
- Each property contributes at most one priced rate per night: its cheapest comparable offer. Different room/rate terms are not collapsed; if known terms disagree for one property-night, all variants are rejected as `incomparable_rate_plans`.
- The deduplication key includes property, stay, guests, currency, availability, price, room/rate attributes, retrieval time and conversion provenance. Different plans and prices are preserved.

Rejection counters include `invalid_candidate`, `invalid_quote`, `not_a_comparable_property`, `missing_or_invalid_availability`, `invalid_retrieval_timestamp`, `future_retrieval_timestamp`, `stale_observation`, `missing_conversion_rate`, `future_conversion_rate`, `stale_conversion_rate`, `invalid_converted_price`, `mixed_currency` and `incomparable_rate_plans`.

### Currency isolation and opt-in conversion

By default only one currency is used. If the profile sets `source.currency`, that currency is required. Otherwise normalization selects the currency with the most distinct priced property-night observations, breaking ties by code. Quotes in other currencies are counted as `mixed_currency` and excluded.

`source.convert_currencies = true` opts into conversion and requires a configured target `currency`. `source.currency_conversions` is an array of direct declarations:

```toml
[[source.currency_conversions]]
from = "EUR"
to = "USD"
rate = 1.10
as_of = "2030-01-01T00:00:00Z"
source = "operator-declared"
```

Rates must be unambiguous, acyclic and fresh under `observation_max_age_seconds`. Only direct rates are used; indirect paths are never inferred. A converted quote retains `converted = true`, `original_amount`, `original_currency`, `conversion_rate`, `conversion_as_of` and `conversion_source`. Missing, ambiguous, stale or cyclic rates do not justify inferred conversion.

### Per-night statistics

Each night reports `date`, `currency`, `median`, `p25`, `p75`, `minimum`, `maximum`, `count`, `available_count`, `mean_distance_km`, `spread` (p75 minus p25), `imputed: false`, `property_ids` and `quality` (capped at 1.0 at five priced properties). Missing is not sold out.

### Coverage object

The normalized snapshot's `coverage` reports:

- `complete`: true only when there are no errors or rejections, the selected currency matches the configured currency, both reads share a feed snapshot, and both stages assert complete coverage for the exact scope.
- `discovery` and `quotes`: stage coverage with monotonic scheduling fields removed.
- `fetched_urls`, `candidate_count`, `quote_count`, `nights_requested`, `nights_priced`, `currencies_seen` and `rejected`.
- `per_night`: for each night, eligible/observed properties, valid/priced offers, rejected offers, unavailable properties, unknown availability, missing properties, stale observations, request failures and budget omissions, plus any transport policy evidence keys.
- `observation_version` and `staleness` (`max_age_seconds`, `stale_observations`, `oldest_stale_age_seconds`).

Transport policy evidence keys are `status`, `reason`, `allowed`, `authorization_confirmed`, `live_evidence_level`, `robots_verified`, `robots_rule`, `robots_user_agent`, `robots_matched_agents`, `crawl_delay`, `retry_after_header` and `retry_after_seconds`. These are declarations, not independently verified legal authorization or market completeness.

## History row schema

Supply historical observations under a `rows` array in `[model].history_file`; see [`examples/history.json`](../examples/history.json). The file may be a bare array or an object with `rows` and an optional default `currency`.

| Field | Meaning |
| --- | --- |
| `date` | ISO stay date. Required for a usable row. |
| `decision_date` | Historical decision date. Alternatively `observed_at` or `retrieved_at`. Never inferred from the stay date. |
| `currency` | Row currency; falls back to a nested market currency or the file default. |
| `actual_price` | Positive realized price. |
| `market_median` | Positive comparable median at decision time; falls back to a nested market `median`. |
| `guests` | Party size for the row. |
| `reservations`, `occupied_rooms`, `empty_rooms` | Property counts at decision time. |
| `count` | Comparable count; falls back to `comparable_count`. |
| `spread`, `mean_distance_km` | Market statistics. |
| `offset` | Horizon offset in days. Defaults to the days between decision and stay when both are present. |
| `features` | Optional precomputed feature vector in `FEATURE_NAMES` order. |
| `market_night` / `market` | Optional nested archival market object carrying `median`, `currency`, `date`, `imputed`, `count`, `spread`, `mean_distance_km`. |
| `imputed` | Marks an imputed observation; excluded from fitting. |
| `occupancy_as_of`, `market_as_of` | Operator-supplied ISO dates or timezone-aware ISO timestamps covering all corresponding feature inputs. |

When both dates are present, the default offset is the number of days between decision and stay. An explicit `offset` overrides it. `decision_date` records the historical decision date; it is never inferred from the stay date.

Each row, including a precomputed feature vector, should declare `occupancy_as_of` and `market_as_of` covering all corresponding feature inputs. A date-only value means the end of that UTC day; timestamps are converted to UTC. Both must be strictly before the start of the decision date in UTC, even when `decision_date` includes a time. Thus a date-only value must precede the decision date. Naive timestamps, malformed values and missing declarations cannot establish availability. These declarations are not independently verified and do not turn future realized occupancy into a valid input. Use authorized data actually available at the historical decision time, never today's competitor median to label a historical sale. Use consistent currency, room, tax and rate-plan conventions across the feed and history.

### Worked history rows

```json
{
  "currency": "USD",
  "rows": [
    {
      "date": "2025-06-02",
      "decision_date": "2025-05-31",
      "occupancy_as_of": "2025-05-30",
      "market_as_of": "2025-05-30",
      "offset": 2,
      "currency": "USD",
      "actual_price": 143.0,
      "market_median": 148.0,
      "guests": 1,
      "reservations": 7,
      "occupied_rooms": 12,
      "empty_rooms": 13,
      "count": 3,
      "spread": 12.0,
      "mean_distance_km": 1.0
    },
    {
      "date": "2025-06-03",
      "decision_date": "2025-06-01T09:30:00Z",
      "occupancy_as_of": "2025-05-31T18:00:00Z",
      "market_as_of": "2025-05-31T18:00:00Z",
      "currency": "USD",
      "actual_price": 146.0,
      "market_median": 151.0,
      "features": [1.0, 0.52, 0.30, 0.55, 0.63, 0.0, 0.07, 0.34, 0.09, 0.22]
    }
  ]
}
```

## Target and feature groups

The target is `log(actual_price / market_median)`. Features represent occupancy, party size, market observations, and calendar/horizon context. Ridge regression penalizes large weights.

`FEATURE_NAMES` fixes the column order used by the Python model, the history `features` array and the C ABI:

| Index | Name | Group | Definition |
| --- | --- | --- | --- |
| 0 | `intercept` | calendar | Always `1.0`. |
| 1 | `occupied_share` | occupancy | `occupied / size / capacity`, or `0` when capacity is zero. |
| 2 | `reservation_pressure` | occupancy | `min(2, reservations / size / capacity)`, or `min(2, reservations)` when capacity is zero. |
| 3 | `empty_rooms_log` | occupancy | `min(1, log1p(empty) / log(101))`. |
| 4 | `guests_log` | party | `min(2, log1p(guests) / log(3))`. |
| 5 | `weekend` | calendar | `1.0` for Friday or Saturday, else `0.0`. |
| 6 | `horizon_offset` | horizon | `min(1, offset / 30)`. |
| 7 | `comparable_count_log` | market | `min(1, log1p(count) / log(21))`. |
| 8 | `relative_spread` | market | `min(2, spread / median)`, or `0` without a positive median. |
| 9 | `relative_distance` | market | `min(1, max(0, mean_distance_km) / radius_km)`, or `0` when distance is unknown. |

Here `size = max(occupied_rooms, empty_rooms, 1)` and `capacity = occupied_rooms / size + empty_rooms / size`, which keeps very large inventory counts finite. Per-night occupancy may be supplied under `by_date`, `per_night`, `nights` or `daily`, keyed by ISO date or as a list of records with a `date` field.

Predetermined prior weights are used when history is missing or too sparse:

```
(0.0, 0.16, 0.10, -0.03, 0.05, 0.04, 0.0, 0.0, 0.0, 0.0)
```

## Temporal holdout

Rows with missing or invalid `decision_date` can still inform the final fit, but they are excluded from the validation experiment (including its training split). The model reports `provenance.no_decision_date`, `provenance.invalid_decision_date` and `provenance.decision_after_stay`. A decision date after the stay date is not treated as decision-time provenance because the outcome was already known.

When enough decision-dated rows exist, validation fits earlier decisions whose stays precede the first held decision date and evaluates later decisions, keeping all rows that share the boundary decision date in the held set. The held count is `max(2, dated_rows // 5)`. Training requires rows whose stay is strictly before the boundary decision date. Reasons that prevent a comparison are returned explicitly:

`history_not_configured`, `history_unavailable`, `not_enough_valid_history`, `ridge_fit_failed`, `no_decision_dates`, `insufficient_decision_dates`, `insufficient_training_rows`, `shared_decision_boundary`, `insufficient_completed_stays`, `validation_failed`.

When validation runs, `validation.excluded_no_decision_date`, `validation.excluded_invalid_decision_date` and `validation.excluded_decision_after_stay` count provenance rows omitted from the experiment. `validation.feature_provenance_exclusions` counts each feature-provenance reason among decision-dated rows omitted from evaluation.

## Fitting exclusions and feature provenance

Fitting excludes rows with an imputed observation, missing or invalid target components, a currency mismatch, an invalid stay date, or an invalid feature vector, and reports the first applicable reason under `exclusions`:

`not_an_object`, `imputed_observation`, `missing_market_median`, `missing_actual_price`, `missing_currency`, `currency_mismatch`, `invalid_stay_date`, `invalid_feature_vector`, `non_finite_target`.

For backward compatibility, the final fit retains otherwise valid rows with unverified or late feature provenance, but labels them in `feature_provenance`; such rows can contaminate that fit and should be corrected or removed by the operator. Both the holdout and backtest exclude these rows from training and scoring.

`feature_provenance` counts among otherwise valid fitting rows:

- `eligible_rows` and `excluded_rows` (each row counted once);
- `{occupancy,market}_as_of_missing`;
- `{occupancy,market}_as_of_invalid`;
- `{occupancy,market}_as_of_unverifiable_decision`;
- `{occupancy,market}_as_of_not_before_decision`.

A row can contribute to more than one reason count; `excluded_rows` counts rows once. `feature_provenance_exclusions` in the backtest and successful holdout counts each reason among decision-dated rows omitted from evaluation. Decision-date exclusion counts remain separate.

## Expanding-window backtest

Run `python3 -m innpred --profile examples/profile-offline.toml --backtest` for an offline expanding-window comparison. Set the profile currency and history file. `model.backtest_folds` sets the maximum number of successive decision-date blocks (default 5); `model.backtest_min_training_rows` sets the required completed training rows (default `model.min_training_rows`).

Each block trains only on earlier decisions whose stays have completed strictly before that block starts, and keeps all rows with the same decision date together. The first block boundary is the stay date of the `minimum_training_rows`-th completed row. The in-model temporal holdout above is a separate single comparison; both experiments require the feature availability declarations to pass the same cutoff check. The operator must ensure those declarations and all underlying feature values are truthful: the program cannot independently verify them or make future realized occupancy valid.

The backtest JSON reports:

- input, valid, eligible dated, evaluated and unevaluated row counts;
- first-reason data exclusions, decision-provenance exclusions and feature-provenance exclusions;
- configured folds, minimum training rows, and per-block and pooled training/held counts;
- boundary dates, training decision/stay maxima, and unfinished training stays;
- clamp counts and rates;
- per-block and pooled clamp-aware ridge and market-median baseline log-ratio MAE and RMSE;
- per-block and pooled `residual_band` diagnostics.

A reason is reported when the comparison is unavailable: `insufficient_dated_history`, `no_decisions_after_training_stays`, or `backtest_fit_or_scoring_failed`. The command exits 1 when history cannot support a comparison. The example history is fictional.

## Clamp-aware metrics

Primary `mae_log_ratio` and `rmse_log_ratio` are clamp-aware because production output is clamped to `[0.65, 1.60]`. `unclamped_mae_log_ratio` and `unclamped_rmse_log_ratio` show the raw model, while `baseline_mae_log_ratio` and `baseline_rmse_log_ratio` compare against the market-median baseline (a multiplier of one, log-ratio zero).

`clamped_rows` and `clamp_rate` show how often the bound binds. `baseline_gain` reports baseline-minus-model MAE/RMSE deltas (positive when the model is better). Quality is `temporally_validated` only if both clamp-aware MAE and RMSE beat the baseline; otherwise it is `validated_no_baseline_gain`. This is a small temporal holdout, not a broad backtest or a calibrated interval.

## Residual bands

Per-block and pooled `residual_band` values are empirical 10th and 90th percentiles of signed actual-minus-clamped-prediction log residuals, calculated retrospectively on the scored rows. The object reports `kind = "diagnostic_empirical_residual_quantiles"`, `calibrated = false`, `units = "log_ratio"`, `rows`, `lower_quantile = 0.1`, `upper_quantile = 0.9`, `lower`, `upper` and a caveat.

They are diagnostics, not calibrated prediction intervals or coverage guarantees. They are not applied to forecast prices. Forecast bounds instead use the separate heuristic described below, not these backtest residual quantiles. Lower errors indicate a closer match to historical rates. Neither experiment establishes production performance.

## Forecast bounds and quality

Prediction applies a bounded multiplier from the feature score to the observed market median. Each night reports the price estimate, bounds, market median, comparable count, guests, features, imputation flag, and quality.

The multiplier is `exp(score)` clamped to `[0.65, 1.60]`. The heuristic band half-width starts at `max(0.08, min(0.60, 2 * rmse))` when the model is temporally validated, otherwise `0.25`. It adds `0.15` when the comparable count is below 3 and `0.20` for a carried median. Bounds are:

```
lower = max(median * 0.65, price * exp(-width))
upper = min(median * 1.60, price * exp(width))
```

Night quality is `imputed`, `sparse` (count below 3) or `observed`. `quality.confidence` is `moderate` only when the model is validated, RMSE is at most 0.2, clamp rate is at most 0.25, every night is observed, and every night has at least 3 comparables; otherwise it is `low`, or `none` when no night is priced.

## Imputation, carry-forward and `insufficient_data`

After the first valid median for a party size, a missing median may carry forward with `imputed: true`; the carry-forward does not add an observed quote and uses only an earlier observation for the same party size. Missing nights with no earlier usable median are unpriced (`price`, `lower` and `upper` are null).

The forecast reports `partial` if some nights are unpriced and `insufficient_data` if none can be priced. In the latter case `reason` is `no priced comparable offers in a single currency`. For a partial result it is `some nights have no comparable median to use or carry forward`. `quality.unpriced_dates` lists those dates, and `quality.validation_status`/`quality.validation_reason` explain whether a temporal comparison was possible.

If the fitted ridge model fails to beat the median on both holdout metrics, the forecast uses the market median and records its method as `market_median`. The nested model retains the fitted weights and evaluation for inspection.

Check model and forecast quality along with the feed's coverage; the bounds are not a guarantee. See [limitations](limitations.md).
