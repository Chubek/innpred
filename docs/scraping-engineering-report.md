# Scraping engineering report

## Scope, evidence and authorization

The evidence for source-specific extraction is implementation inspection and deterministic, synthetic offline fixtures. **No authorized sanitized Booking.com captures were supplied, and no live Booking.com or real-browser acquisition was performed.** Consequently this report does not establish that current Booking.com pages contain the supported markup, that an authorized search template works, or that discovery is exhaustive. See [the compatibility matrix](extraction-compatibility.md) for the distinction between direct page fields, unsupported assumptions and context. Synthetic fictional fixtures are not sanitized captures; future captures require independent authorization and removal of private customer data, cookies, credentials and confidential sessions.

Operators must independently establish permission to collect and use data under applicable law, site terms and contracts. Robots rules are necessary policy input, not a legal grant. Stop on denial or challenge; no CAPTCHA solving, login, identity rotation, private endpoints or other access-control circumvention is provided. An authorized file, licensed feed or official API adapter is preferable where public page access or semantics cannot be verified.

This report describes implemented contracts and offline evidence. It does not claim live compatibility, production reliability or legal authorization.

## Evidence levels

`source.live_evidence_level` is an operator declaration with three accepted values. It is copied into transport and coverage evidence but is not independently verified.

| Level | Declared meaning | What it does not establish |
| --- | --- | --- |
| `synthetic_only` (default) | Evidence comes from constructed fixtures. | Any live page behavior, permission or current offer. |
| `authorized_capture` | The operator supplied independently authorized, sanitized captures. | That the capture is complete, current or representative; sanitization is an attestation. |
| `live_verified` | The operator declares live verification. | An InnPRED-verified crawl, permission or exhaustive coverage. |

`source.authorization_confirmed` is a separate boolean attestation. It is required for `booking_page` document requests, but it is not a grant of permission and does not override robots denial, challenges or law. Missing or unverifiable policy fails closed.

## Implemented interfaces and operational contracts

### Transport and error contracts

* `FetchResult` carries text, effective URL, status, headers, redirect history, retrieval timestamp and size when available. `FetchError.code` categories are `transient_transport`, `permanent_http`, `policy_denied`, `rate_limited`, `challenge`, `invalid_response`, `budget_exhausted`, and `parsing_failure`. Bounded retries count against the request budget, and valid Retry-After values are considered. Host, URL and redirect validation happen before a subsequent permitted document request, and an unverifiable robots document denies public requests rather than permitting them.
* `PublicHTTP` enforces one request budget across the subject page, robots checks, search pages, property pages, retries and redirects. A robots fetch, a redirect hop and a retry each consume budget. A wait longer than 60 seconds defers rather than sleeping indefinitely. A challenge, sign-in page, access-denied status or exhausted budget stops further requests.
* Redirects are returned unfollowed to `PublicHTTP`, which re-checks the target host, login/challenge paths and robots policy before the next document request. Effective-URL and redirect-history checks reject navigation outside the allowed hosts.
* Content types are restricted: `text/plain` for robots, `text/html` or `application/xhtml+xml` for pages. Oversized documents are rejected before parsing.

### Browser transport

Optional Playwright returns a rendered document for the common parser; it blocks subordinate resources including scripts by default, allows bounded first-party resources only when explicitly configured, and intercepts redirects before further document requests. Browser-attempt limits are separate from the global document request budget; blocked subordinate attempts do not imply a completed request. This conservative accounting means asset-dependent pages can fail to render. Mocked browser tests are not evidence of live rendering.

With `source.browser_allow_scripts = true`, bounded first-party `script`, `stylesheet`, `font`, `xhr` and `fetch` requests on the same Booking.com host are permitted and counted against `browser_max_requests`. Third-party origins, media, additional document navigations, non-GET requests and challenge URLs remain blocked. Readiness is evidence that a representation may be present, not extraction success. Allowing scripts is not a challenge or access-control bypass.

### Policy and refresh contracts

* `respect_robots` must be true for `booking_page`. Defaults and bounds for policy cache/timeout/size/redirects, browser timeout/attempts, discovery offsets, budget strategy, registry and observation age, forecast interval and cache path are listed in [operations](operations.md).
* `RobotsPolicy` parses REP groups for the configured product token, applies longest-match allow/disallow rules, and exposes the matching rule, selected agent, matched agents and crawl-delay. Empty documents and documents with only unknown directives are valid; a non-blank document with no `name: value` directive at all, invalid UTF-8, an invalid path rule or an invalid crawl-delay is unverifiable and fails closed.
* The persistent gate reserves live acquisitions with a 30-minute minimum; malformed or unexpectedly missing state fails closed and clock rollback defers. The state file, lock marker and SQLite archive provide independent reservation evidence; loss of all three destroys that history.
* A fresh, error-free, matching-context snapshot with usable observations can support a forecast without acquisition; partial coverage remains partial. A cached quote stamped at ingestion (`timestamp_is_observation = false`) is excluded from reuse.

### Provider and observation contracts

* Provider interface `MarketProvider` exposes `capabilities`, `discover` and `fetch_quotes`; `get_provider` wraps the file, script and Booking page adapters. Interface and observation versions are 1. Capability declarations describe authorization and coverage requirements rather than confer permission.
* External timestamps are distinguished from InnPRED-generated ingestion timestamps. `observed_at` (or `source_observed_at`) declares source observation time and governs freshness when present. Future, invalid and stale observations are not silently treated as fresh. `source.require_quote_timestamp = true` rejects undated feed quotes instead of stamping them.
* Currency isolation is the default; conversion requires explicit opt-in and fresh direct operator-declared rates with retained provenance. Converted quotes preserve original amount, currency, rate, timestamp and source.

### SQLite archive

Schema version 2 has `properties`, `cycles`, `observations`, `cycle_observations`, `provenance`, `coverage` and `canonical_outputs`, with indexes on verification, date and retrieval fields. Observation semantic keys include property identity, stay, guests, currency, timestamp and supported room/rate characteristics, status and price. A cycle transaction commits snapshot and derived records atomically; an identical cycle replay is a no-op and a conflicting replay errors. Version 0 initializes to 1, version 1 migrates to 2, and unknown newer versions fail. The cache is not a cross-file transaction with forecast, model or audit JSON. Optional whole-cycle pruning removes expired cycles and orphaned observations; registry freshness is revalidated separately.

## Policy evidence fields

`PublicHTTP.policy_state()` exposes a flat evidence schema shared by provider coverage, normalized per-night coverage, scraping metrics and audit. The keys are defined once in `innpred/sources.py` (`POLICY_EVIDENCE_KEYS`).

| Field | Meaning |
| --- | --- |
| `status` | `permitted`, `deferred`, `rate_limited`, `blocked`, `unauthorized` or `disabled`. |
| `reason` | Machine-readable reason such as `policy_allowed`, `authorization_required`, `robots_unverifiable`, `robots_disallowed`, `cooldown`, `clock_rollback`, `budget_exhausted` or an error code. |
| `allowed` | True only when status is `permitted`. |
| `authorization_confirmed` | The operator's attestation, not proof of permission. |
| `live_evidence_level` | The operator's declared evidence level. |
| `robots_verified` | Whether a robots document was successfully parsed for the checked host. |
| `robots_rule` | The matched allow/disallow rule with directive, value and matched user agents, or null. |
| `robots_user_agent` | The product token used for matching. |
| `robots_matched_agents` | Sorted agent groups that matched the token. |
| `crawl_delay` | Parsed crawl-delay in seconds, or null. |
| `retry_after_header` | The last observed raw Retry-After header, including one followed by a successful retry. |
| `retry_after_seconds` | The parsed Retry-After delay, or null when absent or unparseable. |

Raw and parsed Retry-After are response evidence, distinct from the refresh cooldown and from crawl-delay. Offline providers use synthetic-only defaults: no authorization, no robots verification and no Retry-After. These fields are evidence reporting, not a census and not proof of permission.

## Recovery and verification additions

The current implementation adds several durability mechanisms beyond the original pipeline. Details and failure modes are in [architecture](architecture.md) and [limitations](limitations.md).

* **Durable event journal.** Every mmap blotter append is mirrored to a size-bounded rotating JSONL journal with its own lock and `fsync`. Journal write failures are logged, not fatal; the ring remains a bounded temporary window.
* **Persistent broker dedup and supervisor state.** Routed message IDs can persist in SQLite across broker restarts. The supervisor persists its active/waiting cycle, last accepted occupancy signature and deferred record, and holds an exclusive lock so a second supervisor cannot share the profile.
* **Optional message journal.** Accepted envelopes are recorded before send returns, replayed when unacknowledged, and acknowledged by the recipient. The newest configured count of acknowledgements suppresses stable-ID retries; older IDs can run again, pending rows are never pruned, conflicting stable IDs are rejected and repeated sends are reported.
* **Occupancy journal and cursor acceptance.** Retained numbered rotations are read oldest first; oversized lines are counted and discarded; a durable acceptance intent advances the cursor only after the same cycle's output commit verifies.
* **Refresh fallback evidence.** The lock marker and SQLite archive can recover a lost state file; unverifiable evidence still defers.
* **Canonical output store and commit verification.** With `canonical_output_db`, the cycle record and market snapshot commit in one SQLite transaction. `--verify` checks the canonical row, market projection and independent JSON/cache files; `--repair` restores drift from one validated record and refuses conflicting valid authorities.
* **Feature provenance and capture attestation.** Evaluation excludes rows whose feature-availability declarations fail the decision-time cutoff and labels rows retained only for the final fit. Capture verification requires a per-capture `sanitized: true` attestation and applies a conservative privacy screen.

These mechanisms reduce failure windows. They do not provide exactly-once delivery, a cross-file ACID transaction, proof of sanitization or proof of permission.

## Original defects and design decisions

The original workflow depended heavily on the first night's bounded search results, sequential quote requests, narrowly assumed markup and generic offer interpretation. That could bias horizons, conflate retrieval with usable prices, or let ambiguous price, currency and age contaminate the model. Previously the refresh gate, transport failures and browser redirects needed stronger policy accounting; persistent reproducible market snapshots and explicit diagnostics were absent. None of these observations proves a specific current website representation.

The integrated code keeps the standard-library default, eight-worker broker/supervisor design, JSON outputs and standalone C ABI. It introduces structured acquisition failures and response metadata, mandatory robots policy for the built-in page adapter, bounded multi-date discovery, a revalidated property registry, horizon-fair budget scheduling, conservative parser semantics, freshness/rate/currency checks, per-night diagnostics, SQLite history and versioned provider capabilities. A successful request, parse, discovery, offer validation and normalized market snapshot remain distinct events. Missing is not sold out. Bounded requests, retries, uncertain availability and incomplete metadata can still leave systematic gaps; no exhaustive market claim follows.

## Modified paths and fixtures

The workstreams touched `innpred/http.py`, `innpred/browser.py`, `innpred/refresh.py`, `innpred/config.py`, `innpred/parsers.py`, `innpred/sources.py`, `innpred/market.py`, `innpred/cache.py`, `innpred/provider.py`, `innpred/workers.py`, `innpred/runtime.py`, and their allocated test files `tests/test_http.py`, `tests/test_browser.py`, `tests/test_refresh.py`, `tests/test_parsers.py`, `tests/test_providers.py`, `tests/test_market.py`, `tests/test_scraping_metrics.py`, plus synthetic `tests/fixtures/parse` and `tests/fixtures/discovery`. Documentation and examples changed in `README.md`, `docs/design.md`, `docs/architecture.md`, `docs/operations.md`, `docs/limitations.md`, `docs/extraction-compatibility.md`, this report, `examples/profile.toml`, `examples/profile-offline.toml` and `examples/market.json`. The synthetic sample no longer claims a future retrieval timestamp; ingestion-time stamping is a demonstration convenience, not historical price evidence.

## Historical verification after integration

The numbers in this section are **historical measurements** from the assembled tree after all eight workstreams were integrated and the three residual defects listed next were corrected. They are not measurements of the current tree and are deliberately left unchanged. Commands were run in the repository root; output is quoted, not paraphrased:

```text
$ python3 -m pytest -q
180 passed, 1 skipped in 3.51s

$ make c-api
mkdir -p build
cc -O2 -Wall -Wextra -Werror -std=c11 -fPIC -Ic/include -shared -o build/libinnpred.so c/src/innpred.c -lm

$ python3 -m innpred --profile examples/profile-offline.toml --once
$ echo $?
0
```

The skipped test is the separately gated optional-browser integration; no real browser, live Booking.com request or authorized capture was exercised anywhere in this work. Both example profiles load offline (`examples/profile-offline.toml`: file provider, robots on, `budget_strategy=coverage_first`, `discovery_date_offsets=()`; `examples/profile.toml`: page provider, robots on, offsets `(0, 3, 6)`). Legacy live profiles that disable robots are deliberately incompatible and are rejected at load time.

Observed offline artifacts: forecast status `ok`, four observed nights, no imputed night, currencies `["USD"]`, per-night `coverage.per_night` entries, and `market.scraping_metrics` with `requests=0`, `cache_misses=1`, `extraction_yield={"properties": 3, "quotes": 8}` and an `offline_provider` policy decision. The audit holds one `cycle.done` record. The SQLite cache reports `user_version=1`; one smoke cycle wrote 8 observations, 8 provenance rows, 8 cycle links and 4 per-night coverage rows, and a second identical run appended a second cycle rather than overwriting history. Registry population stays empty for the file provider because no page-derived property was verified. These counts describe a synthetic fixture only.

### Residual defects found at integration and fixed

1. **Malformed robots documents were accepted.** The extracted `RobotsPolicy` treated any document without recognized directives as an empty allow-all file, so an HTML error page served in place of `robots.txt` would have silently permitted a document request. It now raises `RobotsPolicyError("robots.txt contains no recognizable directive")` for non-blank content with no `name: value` directive at all, while still ignoring unknown directives per RFC 9309 and still accepting genuinely empty documents. Regression: `tests/test_providers.py::test_robots_failure_is_fail_closed[invalid]`. The duplicate dead parser left in `innpred/http.py` was removed; `RobotsPolicy` is imported from `innpred/refresh.py` as the single implementation.
2. **A legacy test asserted that the live page provider may disable robots.** `respect_robots=false` is now rejected for `booking_page` (directive item 34); the expectation was inverted and a rejection assertion added, so no robots bypass is implied by the suite.
3. **A legacy test asserted that a deferred `--once` run writes no audit.** The integrated runtime persists an `acquisition.deferred` record carrying the structured policy state, which is the intended behaviour; the test now asserts that record (`status=deferred`, `reason=cooldown`, `allowed=false`) and that no forecast or model file is produced.

## Acceptance and remaining limitations

The intended criteria are no invented offers, currency mixing, unlabeled stale prices, access-control bypass, prohibited navigation, uncontrolled retries, budget overruns within the defined accounting model, or false exhaustive-coverage claims. Synthetic tests cover many of these constraints and the historical integrated suite passed (180 passed, 1 skipped); the malformed-robots case that briefly failed at integration is fixed and regression-tested. Passing tests still prove only the fixture behaviour described above. Additional authorized sanitized property, search, unavailable, error and JavaScript page captures are needed to establish field availability and live extraction compatibility. End-to-end offline fixtures do not substitute for authorized real-source verification, and no production reliability or legal authorization is asserted. Runtime metrics and atomic cache writes do not guarantee exactly-once delivery across process restarts or atomicity across all output files.

## Historical addenda

The addenda in this section are **historical** and are not updated by later work. Their measurements and dates remain as recorded.

### Later limitations remediation (not part of the measured run)

The counts above describe the assembled tree at the time of that swarm run and are deliberately left unchanged. A later pass addressed the engineering gaps recorded in [limitations](limitations.md): a durable rotating event journal mirrors the mmap ring; broker duplicate IDs and supervisor cycle state are persisted, with an exclusive supervisor lock; the refresh reservation is mirrored in the lock marker and recoverable from the SQLite archive; feed quotes can declare `observed_at` and be required to carry timestamps; hook scripts run in a contained interpreter by default; the browser can opt in to bounded first-party rendering resources; archived cycles can be pruned; and a recoverable cycle commit record with `--verify` / `--repair` detects and repairs torn cross-file outputs. The in-model holdout is supplemented by an expanding-window `--backtest`. That pass did not supply authorized live captures, legal permission, currency conversion, or exactly-once message delivery; the later twelve-workstream pass added explicit opt-in conversion, not implicit currency mixing. See [architecture](architecture.md), [operations](operations.md) and [limitations](limitations.md) for the current contracts.

### Twelve-workstream remediation, W11 isolated measurements

These are measurements from the W11 worker's isolated tree, not results for the assembled twelve-workstream tree. `python3 -m pytest -q tests/test_refresh.py` reported **10 passed**. `python3 -m pytest -q` reported **267 passed, 1 skipped, 8 failed**: the failing synthetic provider and metrics fixtures did not declare the newly required operator authorization attestation. `make -B c-api` built successfully. An offline `--once` run using a temporary copy of `examples/` exited successfully. No live network, real browser or authorized captures were used; no live compatibility or production performance was measured.

Refresh decisions can carry the operator's attestation and identify whether the reservation evidence came from the primary state, lock marker or archive. Robots decisions expose the matching rule and selected agent, crawl-delay, and caller-supplied Retry-After evidence. A robots allowance is not authorization; these evidence interfaces do not themselves establish permission. The subsequent follow-up connects transport evidence to coverage, scraping metrics and audit as described below.

### Follow-up policy and recovery work

The follow-up propagates `PublicHTTP.policy_state()` evidence through provider and normalized per-night coverage, scraping metrics and audit. The policy fields include status, reason, allowed, operator authorization and evidence-level declarations, robots verification, matching rule and agents, crawl-delay and raw/parsed Retry-After. Offline providers use synthetic-only defaults; missing offers remain unknown. This is evidence reporting, not proof of permission or a census.

Other changes include count-bounded message acknowledgement tombstones and repeated-send diagnostics; retained occupancy rotation reading and oversized-record counts; a durable cursor acceptance intent; verification and repair of canonical and independent projections; decision-time feature-availability exclusions for evaluations; and per-capture sanitization attestation plus conservative metadata/body screening. Stable-ID replay, file rotations and recovery reduce failure windows but do not provide exactly-once delivery or a cross-file ACID transaction. The final model can still use labelled, unverified feature history; capture screening cannot prove complete sanitization. See [limitations](limitations.md) and [operations](operations.md) for precise remaining limits.

No live source, real-browser compatibility or sanitized-capture claim follows from these offline changes. The historical measurements above remain unchanged. On the assembled H–G implementation tree (`ff97f5b`), the documentation worker independently ran `python3 -m pytest -q`: **359 passed, 1 skipped in 17.66s**; `make -B c-api` built the C library, and offline `--once` from a temporary examples copy exited 0. In another temporary copy, `--verify`, `--repair` and `--backtest` each reported `status: ok` and exited 0; `--verify-captures` reported `status: missing` and exited 1 with no capture directory configured. These are not measurements of any later changes.

## Residual limitations

* No live Booking.com access, real-browser run or authorized sanitized capture was performed for this report. Field presence, selector stability, pagination behavior and JavaScript rendering remain unverified.
* Robots permission is not authorization. Policy evidence records what was observed or declared; it does not establish a legal basis, and unverifiable policy fails closed.
* Discovery and quote collection are bounded. Budgets, retries, pagination limits, registry freshness and candidate filtering can leave systematic gaps; no exhaustive market claim follows.
* Missing, unavailable and unobserved are distinct. A missing quote is not sold out, and a successful HTTP response is not a valid price.
* Capture verification checks envelope shape, a per-capture attestation and a conservative pattern screen. It cannot prove complete sanitization, permission, bookability or current compatibility.
* Durable journals, message replay and commit verification reduce failure windows but do not provide exactly-once delivery or a single ACID transaction across files, databases, cursors and side effects.
* Retry-After and crawl-delay handling is bounded; a long cooldown defers rather than waiting indefinitely, and a run may end without a new acquisition.
* The optional browser transport is tested with mocks, not against a live authorized page. Asset-dependent pages may fail to render under the default resource policy.

## Reproducibility

Run these from the repository root. They are offline and do not contact Booking.com. The current documentation pass measured `360 passed, 1 skipped in 20.28s`; this is a current-tree measurement, separate from the historical numbers above.

```sh
# Full test suite (one optional-browser integration test is skipped).
python3 -m pytest -q

# Optional standalone C library.
make -B c-api

# One offline cycle from a temporary copy of the examples.
tmp=$(mktemp -d)
cp -R examples "$tmp/examples"
python3 -m innpred --profile "$tmp/examples/profile-offline.toml" --once
echo $?

# Inspect the committed outputs without starting a cycle.
python3 -m innpred --profile "$tmp/examples/profile-offline.toml" --verify
python3 -m innpred --profile "$tmp/examples/profile-offline.toml" --repair

# Expanding-window historical comparison (requires usable history).
python3 -m innpred --profile "$tmp/examples/profile-offline.toml" --backtest

# Offline capture inspection; with no configured directory this reports
# status "missing" and exits 1.
python3 -m innpred --profile "$tmp/examples/profile-offline.toml" --verify-captures
```

`--verify` exits 0 only for `status: ok`; `--repair` also accepts `missing` because there is nothing to restore. `--backtest` exits 1 when history cannot support a comparison. `--verify-captures` exits 0 only when at least one capture is accepted and none are rejected. See [operations](operations.md) for profile keys and [architecture](architecture.md) for commit and recovery semantics.
