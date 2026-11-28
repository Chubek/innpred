# InnPRED — Twelve-workstream limitations remediation directive

This file is the authoritative work order for a 12-worker swarm run. It is
committed so that every isolated worker worktree contains it. **Read it in full
before starting your task.** `docs/limitations.md` is the current statement of
the limits being addressed; do not silently weaken it — update it to describe
what was actually implemented and what remains.

## I. Mission and non-negotiable constraints

1. You are acting as a senior Python systems engineer and technical editor.
   Fix the *remaining* engineering gaps listed below with working code,
   deterministic offline tests and accurate documentation. Do not write an
   architectural proposal in place of an implementation.

2. **The previous remediation round is already integrated.** Do not redo it.
   Already present: a durable rotating `EventJournal` mirroring the mmap ring;
   SQLite-backed broker dedup; durable supervisor cycle state and an exclusive
   supervisor lock; lock-marker and SQLite-archive recovery for `RefreshGate`;
   `observed_at`/`timestamp_is_observation` provenance and
   `require_quote_timestamp`; hook containment via `innpred/hooks.py`;
   opt-in `browser_allow_scripts`; `MarketCache.prune` with
   `market_cache_retention_days`; `atomic_batch`/`recover_batch` with
   `commit_cycle`, `--verify` and `--repair`; expanding-window `--backtest`.
   Extend these; do not delete or regress them.

3. Preserve the project's engineering identity: default runtime is Python
   standard library only (Python 3.11+), Playwright remains an optional
   `[browser]` extra, no Scrapy/Selenium/BeautifulSoup/pandas/NumPy, no new
   runtime dependency on any AI, Pi, jury or orchestration tooling. Preserve
   the eight-worker broker/supervisor architecture, message envelopes, cycle
   IDs, mmap blotter and standalone C ABI. Keep JSON outputs and existing
   configuration keys backwards compatible.

4. Correctness first. An explicitly missing or unverifiable observation is
   preferable to a fabricated, misattributed, stale or ambiguous price.
   Separate specification from implementation, observation from inference,
   authorization from permission, and diagnostics from guarantees. State
   hypotheses, domains and invariants. Never claim live Booking.com
   compatibility from synthetic fixtures; never claim exhaustive market
   coverage; never claim exactly-once delivery over multiprocessing queues;
   never claim a prediction interval is calibrated.

5. **Never** implement CAPTCHA solving, login, identity rotation, proxy
   rotation for access-control purposes, private API guessing, robots bypass,
   challenge circumvention, or any weakening of `respect_robots = true` for
   `booking_page`. A robots allowance is not authorization. All tests must be
   deterministic and offline; no live network, no real browser, no fabricated
   test output, no invented citations or quotes.

6. Currency isolation remains the default. Any conversion support must be
   **explicit, operator-declared, opt-in and provenance-carrying** — never
   implicit, never inferred, never used to silently mix currencies.

7. Preserve comments, labels, macros, citation keys and build infrastructure.
   Do not commit, push, or edit files outside your allocated scope. Do not
   launch recursive swarms. Verify with `python3 -m pytest -q`,
   `make -B c-api`, and an offline `--once` smoke test from a temp copy of
   `examples/` (never overwrite tracked example outputs in place).

## II. Workstreams and file ownership

The planner must allocate **exactly twelve** tasks, one per workstream, with
non-overlapping file scopes and dependencies that respect the order in which
shared modules become available. `innpred/config.py` is owned solely by W1;
every other workstream that needs a new setting depends on W1 and uses the
keys W1 declares. `innpred/runtime.py` and `innpred/workers.py` are owned
solely by W7; W6 provides a pure helper module for W7 to integrate.
`innpred/__main__.py` is owned solely by W3.

### W1 — Configuration, profiles and operator authorization declaration
**Owns:** `innpred/config.py`, `examples/profile.toml`,
`examples/profile-offline.toml`, `tests/test_config_dotenv.py`.
**Depends on:** none.
Declare, validate and document every new setting the other workstreams need,
with conservative defaults that do not change existing behaviour:
- `source.authorization_confirmed` (bool, default false): for `booking_page`,
  an explicit operator attestation that independent permission has been
  established. It is not a grant, not a robots bypass, and must be recorded in
  audit/acquisition state.
- `source.compatibility_capture_dir` (optional path) for authorized sanitized
  capture fixtures; `source.live_evidence_level` (`synthetic_only` default,
  `authorized_capture`, `live_verified`).
- `source.currency_conversions` (array of explicit `{from, to, rate, as_of,
  source}` objects, default empty) and `source.convert_currencies` (bool,
  default false).
- `paths.occupancy_events_file` and `paths.occupancy_events_cursor_file`
  (optional).
- `paths.message_journal_file` (optional durable broker WAL).
- `source.hook_allowed_site_packages` (array, default empty),
  `source.hook_network` (bool, default false), `source.hook_uid` (optional
  integer for an optional privilege drop).
- `paths.audit_backup_dir`, `paths.audit_retention_days` (default 0 = keep),
  `paths.event_journal_retention_days` (default 0 = keep).
- `model.backtest_folds` (default 5), `model.backtest_min_training_rows`
  (default = `min_training_rows`).
- `paths.canonical_output_db` (optional path for W10's canonical store).
- `source.coverage_strategy` (`coverage_first` default, `balanced`,
  `horizon_fair`) — reuse the existing `budget_strategy` semantics where
  possible rather than inventing a parallel mechanism.
Reject malformed, negative, ambiguous or unknown values with clear errors.
Do not remove any existing key or validation. Update both example profiles with
commented-out examples of the new keys.

### W2 — Authorization gating and evidence status in acquisition
**Owns:** `innpred/http.py`, `innpred/browser.py`, `tests/test_http.py`,
`tests/test_browser.py`.
**Depends on:** W1.
Fail closed before any live document request when
`source.authorization_confirmed` is false, with a distinct structured error
code and a diagnostic that names the missing attestation; preserve robots
checks, host validation, redirect interception, budget accounting, challenge
detection and retry behaviour. Propagate `live_evidence_level` through
`FetchResult`/acquisition diagnostics so downstream output can state whether
evidence is synthetic, an authorized capture, or live. Do not allow the
browser to follow a prohibited redirect or solve a challenge. Keep first-party
script opt-in behaviour and all mocked-browser tests deterministic.

### W3 — Authorized capture verification and CLI surface
**Owns:** `innpred/captures.py` (new), `innpred/__main__.py`,
`tests/test_captures.py` (new), `docs/extraction-compatibility.md`.
**Depends on:** W1, W2.
Implement a loader for operator-supplied, sanitized capture fixtures: each
capture must carry explicit metadata (origin, authorization tag, capture time,
sanitized flag, page kind). Reject private/session data patterns, credentials,
cookies and unsanitized bodies. Add `--verify-captures` which reports which
parser representations were actually observed in the supplied captures,
separately from synthetic fixtures; it must never imply live compatibility
beyond the supplied evidence. Keep `--once`, `--backtest`, `--verify`,
`--repair` working. Do not collect captures yourself and do not fabricate
capture metadata.

### W4 — Bounded coverage and comparability
**Owns:** `innpred/sources.py`, `innpred/parsers.py`, `tests/test_providers.py`,
`tests/test_parsers.py`, `tests/fixtures/discovery/`.
**Depends on:** W1, W2, W3.
Strengthen bounded multi-date discovery (representative horizon sampling,
persistent registry revalidation, canonical identity/dedup, coordinate
validation) and per-night coverage reporting: eligible, observed, priced,
rejected, unavailable, unknown, stale, request failures, budget omissions.
Improve the accommodation-type taxonomy and rate-plan comparability (room
category, refundability, breakfast, tax/fee inclusion) without treating the
cheapest room as universally comparable. A missing offer stays unknown, never
sold out. Discovery remains bounded and non-exhaustive; keep the existing
provider interface and observation version.

### W5 — Explicit currency conversion with provenance
**Owns:** `innpred/market.py`, `tests/test_market.py`.
**Depends on:** W1, W4.
Implement opt-in conversion only when `source.convert_currencies = true` and
an exact, unambiguous rate with `as_of` timestamp and declared `source` is
present in `source.currency_conversions`. Record each converted price's
original amount, currency, rate, `as_of`, provenance and conversion flag in the
quote and in the archived observation's semantic key. Reject ambiguous,
missing, stale-by-configuration, cyclic or duplicate rates; never infer a
rate, never convert by default, never mix currencies silently. Default
behaviour (isolation, `mixed_currency` rejection) must be unchanged and all
existing currency tests must still pass.

### W6 — Occupancy event journal helper
**Owns:** `innpred/occupancy.py` (new), `tests/test_occupancy.py` (new).
**Depends on:** W1.
Implement a pure, bounded reader for an externally written JSONL occupancy
event journal: validate each snapshot with the existing occupancy rules,
track a durable byte-offset cursor in `paths.occupancy_events_cursor_file`,
and return `(latest_state, events_changed_against_baseline, cursor)` so a
change that reverses between polls is still observable. Handle malformed
lines, truncation, rotation, duplicate cursors and future timestamps without
raising on operator data. Provide `commit_cursor` for W7 to call only after
the supervisor accepts a cycle. This module must not perform network I/O,
spawn processes or edit files other than its cursor.

### W7 — Durable message transport, supervisor recovery and occupancy integration
**Owns:** `innpred/messaging.py`, `innpred/runtime.py`, `innpred/workers.py`,
`innpred/blotter.py`, `innpred/journal.py`, `tests/test_messaging.py`,
`tests/test_durability.py`, `tests/test_cli_offline.py`.
**Depends on:** W1, W6, W10 (for the stable commit-record interface).
Add an optional SQLite write-ahead journal for broker ingress/inboxes
(`paths.message_journal_file`) with explicit enqueue/ack/replay semantics, so
a broker crash does not silently lose a message that was accepted. Preserve
point-to-point routing, envelopes, cycle IDs and the existing dedup cache.
Integrate W6's occupancy event reader into the occupancy worker and supervisor
so a transient change triggers a forecast from the latest state; commit the
event cursor only when the cycle is accepted. Keep durable supervisor state,
the exclusive lock, stage checkpoints and `commit_cycle` working. Document
precisely which failures remain possible (in-flight queue writes, process
kill between ack and side effect) — do not claim exactly-once delivery.

### W8 — Hardened hook containment
**Owns:** `innpred/hooks.py`, `tests/test_hooks.py` (new).
**Depends on:** W1.
Extend the contained hook runner with an explicit allowlist for importable
site-packages (`hook_allowed_site_packages`), an opt-in `hook_network` that
still denies by default, and an optional privilege drop via `hook_uid` where
the platform permits (fail closed, never silently ignore an unavailable
drop). Keep the clean interpreter, minimal environment, CPU/memory/file
limits, audit hook denials for network/process/native calls and writes, and
the `hook_sandbox = false` opt-out. Document that this is defence in depth
for trusted code, not an adversarial security boundary; a determined script
can still misuse allowed capabilities. Add tests for denied network, denied
write, allowed site-package import, timeout and opt-out.

### W9 — Walk-forward backtest and diagnostic intervals
**Owns:** `innpred/forecast.py`, `tests/test_forecast.py`, `docs/design.md`.
**Depends on:** W1.
Extend `--backtest` to configurable fold count/minimum training rows, with
strict expanding-window ordering (no look-ahead, no future realized
occupancy), per-block and pooled clamp-aware errors for ridge and the
market-median baseline, and labelled *diagnostic* residual bands — explicitly
not calibrated prediction intervals. Report row counts, exclusions and
reasons for an unavailable backtest. Keep `build_model`'s temporal holdout,
`validation_status`/`validation_reason`, imputation flags, bounds and
`insufficient_data` behaviour intact. Update `docs/design.md` to distinguish
the holdout, the backtest and the diagnostic bands.

### W10 — Canonical transactional outputs, retention and backups
**Owns:** `innpred/commit.py`, `innpred/cache.py`, `innpred/util.py`,
`tests/test_commit.py`, `tests/test_cache.py` (new).
**Depends on:** W1, W7 (keep `commit_cycle`'s signature stable).
Make the SQLite archive the optional canonical store
(`paths.canonical_output_db`) for one cycle's forecast, model and audit
record, written in the same transaction as the market snapshot, with JSON
files as projections that `--repair` can rebuild. Keep `atomic_batch`,
`recover_batch`, `--verify` and `--repair` working. Implement bounded,
documented retention and backup rotation for the growing audit file and the
event journal using `paths.audit_retention_days`,
`paths.event_journal_retention_days` and `paths.audit_backup_dir`; never
delete data by default, never break `MarketCache.prune`, and never claim a
single ACID transaction across four independent files.

### W11 — Refresh, robots and rate-limit policy evidence
**Owns:** `innpred/refresh.py`, `tests/test_refresh.py`,
`docs/scraping-engineering-report.md`.
**Depends on:** W1, W2, W10.
Extend `RefreshGate` and `RobotsPolicy` so policy decisions carry the
authorization attestation, robots-rule provenance, crawl-delay, rate-limit
`Retry-After` evidence and the recovery source (`state`, `lock_marker`,
`archive`). Keep the 30-minute floor, fail-closed unverifiable policy, clock
rollback deferral and redundant reservation history. Add deterministic tests
for each evidence path. Add a clearly labelled addendum to the engineering
report describing *this* run's measured results (or explicitly stating that
none were measured yet); do not alter the historical counts from the earlier
swarm run.

### W12 — Documentation, examples, MCP surface and integration verification
**Owns:** `README.md`, `docs/limitations.md`, `docs/architecture.md`,
`docs/operations.md`, `docs/limitations-remediation-directive.md`,
`docs/scraping-remediation-directive.md`, `docs/c-api.md`,
`tests/test_limitations_fixes.py`, `tests/test_scraping_metrics.py`,
`tests/test_integration_twelve.py` (new), `addons/mcp/README.md`,
`addons/mcp/operations.py`, `.gitignore`, `Makefile`.
**Depends on:** W1–W11.
Rewrite `docs/limitations.md` to describe each remedy actually implemented and
each limit that remains, with the same nine bullet structure and precise,
non-promotional prose. Keep cross-references consistent across README,
architecture, design, operations, the compatibility matrix and the reports.
Register the new editable settings in the MCP whitelist, ignore new generated
runtime files in `.gitignore`, and extend `Makefile clean`. Add one offline
integration test that exercises the whole pipeline with a temp copy of
`examples/`, asserting: no network, no fabricated prices, currency isolation
by default, explicit attestation gating, event/cycle durability, capture
verification, backtest diagnostics, `--verify`/`--repair`, and hook denial.
Report actual test results, not invented ones.

## III. Definition of done

- `python3 -m pytest -q` passes with only the pre-existing gated browser
  integration test skipped; new tests are deterministic and offline.
- `make -B c-api` builds the standalone C ABI cleanly.
- `python3 -m innpred --profile <temp-copy-of-examples/profile-offline.toml> --once`
  succeeds from a temp copy, and `--verify`, `--repair`, `--backtest` and
  `--verify-captures` behave as documented.
- No silent currency mixing, no unlabelled stale observations, no fabricated
  offers, no access-control circumvention, no prohibited navigation, no
  uncontrolled retries, no budget overruns within the defined accounting
  model, no false exhaustive-coverage claim, no false exactly-once claim, and
  no claim that a synthetic fixture establishes live compatibility.
- Every worker reports files changed, checks actually run, and unresolved
  issues. The final synthesis distinguishes verified results from inference.
