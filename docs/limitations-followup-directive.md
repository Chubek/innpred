# InnPRED — Follow-up remediation order (variable-size swarm)

This is the authoritative work order for the *second* swarm run. It is
committed so every isolated worker worktree contains it. **Read it in full
before starting your task.** The first 12-worker run finished with status
`applied`; an independent check of the integrated tree produced
`321 passed, 1 skipped`, a clean `make -B c-api`, a successful offline `--once`
smoke test from a temp copy of `examples/`, and `--verify` status `ok`. Do not
redo that work. This run closes the residual issues that the first run's
synthesis and the independent review found.

## I. Mission and constraints

1. Fix the concrete issues below with working code, deterministic offline
   regression tests, and documentation that states exactly what changed.
   **Allocate as many focused tasks as these issues require** — do not force a
   fixed worker count; use the minimum useful number with one owner per file
   and dependencies where shared modules are involved.

2. The orchestrator's synthesis is not an acceptance gate. Every worker must
   run `python3 -m pytest -q`, `make -B c-api`, and an offline `--once` smoke
   test from a **temp copy** of `examples/`; report actual output, not
   paraphrased success. The final documentation task must independently run
   the full suite on the integrated tree and report the real result.

3. Preserve the project identity: Python 3.11+ stdlib-only default, Playwright
   as an optional extra, eight-worker broker/supervisor architecture,
   envelopes, cycle IDs, mmap blotter, standalone C ABI, JSON output
   compatibility and existing configuration keys. Do not add AI/Pi/jury
   runtime dependencies, Scrapy/Selenium/BeautifulSoup/pandas/NumPy, or new
   network access in tests.

4. Correctness first. Never fabricate prices, timestamps, captures, citations
   or test output. Never implement CAPTCHA solving, login, identity rotation,
   private API guessing, robots bypass or challenge circumvention. Never claim
   live Booking.com compatibility from synthetic fixtures, exhaustive market
   coverage, exactly-once delivery, fully sanitized captures, or calibrated
   prediction intervals. Currency conversion stays explicit, opt-in and
   provenance-carrying; default isolation is unchanged.

5. Do not commit, push, edit outside your allocated scope, or launch recursive
   swarms. Keep `git diff --check` clean. Do not touch `Swarm.json` or this
   directive file except in the documentation task's declared scope.

## II. Issue clusters and file ownership

`innpred/config.py`, both example profiles and `tests/test_config_dotenv.py`
belong solely to cluster H. `innpred/runtime.py` belongs solely to cluster C.
`innpred/workers.py` belongs solely to cluster D. `innpred/__main__.py` belongs
solely to cluster G. Every other cluster that needs a setting or an integration
point depends on the owning cluster.

### H — Configuration and handoff closure
**Owns:** `innpred/config.py`, `examples/profile.toml`,
`examples/profile-offline.toml`, `tests/test_config_dotenv.py`.
**Depends on:** none.
Declare and validate the few new settings this run needs, with conservative
defaults that change no existing behaviour: bounded message-journal tombstone
retention, occupancy journal rotation retention and an explicit oversized-line
diagnostic policy, canonical-output consistency checking, and capture
sanitization attestation. Add regression tests that close every integration
handoff reported by the first run: hook settings are forwarded at both hook
call sites, conversion-provenance fields are in the archive semantic key,
authorization/evidence fields appear in acquisition diagnostics, and
`RefreshGate` receives the attestation. Do not merely assert that another
worker said so — assert the integrated code path.

### A — Policy evidence propagation
**Owns:** `innpred/http.py`, `innpred/refresh.py`, `tests/test_http.py`,
`tests/test_refresh.py`.
**Depends on:** H.
Propagate robots matching-rule provenance, crawl-delay and parsed
`Retry-After` evidence from `PublicHTTP` into the acquisition policy state,
coverage diagnostics and audit record. Keep the 30-minute floor, fail-closed
unverifiable policy, clock-rollback deferral, lock-marker/archive recovery and
the `authorization_required` gate. Add deterministic tests for a 429 with a
valid `Retry-After`, a robots `Crawl-delay`, an unverifiable robots document
and a missing attestation. Do not weaken robots enforcement.

### B — Acquisition evidence in coverage
**Owns:** `innpred/sources.py`, `tests/test_providers.py`,
`tests/test_scraping_metrics.py`.
**Depends on:** H, A.
Make the acquisition evidence level, authorization attestation and policy
decision visible in per-night coverage and scraping metrics, distinguishing
`synthetic_only`, `authorized_capture` and `live_verified`. A bounded search
still cannot assert exhaustiveness; a missing offer remains unknown, not sold
out. Preserve discovery, quote collection, rate-plan comparability and the
provider interface.

### C — Durable message journal and commit ordering
**Owns:** `innpred/messaging.py`, `innpred/runtime.py`,
`tests/test_messaging.py`, `tests/test_durability.py`.
**Depends on:** H, D.
Bound the acknowledgement tombstones in `MessageJournal` (retention by age
and/or count, with a documented suppression window) so the optional database
does not grow without limit; make replay idempotent for stable message IDs
and report repeated work explicitly rather than hiding it. Reduce the window
in which an output commit and the occupancy cursor commit are separate, and
document the residual failure precisely. Do not claim exactly-once delivery:
queue writes and side effects are still not transactional. Keep point-to-point
routing, dedup, durable supervisor state, the exclusive supervisor lock and
the stage checkpoints working.

### D — Occupancy journal rotation and hook call sites
**Owns:** `innpred/occupancy.py`, `innpred/workers.py`,
`tests/test_occupancy.py`, `tests/test_cli_offline.py`.
**Depends on:** H.
Recover unread records from rotated files that are still retained, and turn
discarded oversized lines into an explicit diagnostic counter instead of
silent loss. State clearly that a file deleted before reading is unrecoverable.
Keep the pure helper API, the durable cursor and the existing hook-setting
forwarding at the logistics call site. Add tests for rotation, copy-truncate,
oversized lines, cursor replay and a change that reverses between polls.

### E — Canonical output consistency
**Owns:** `innpred/cache.py`, `innpred/commit.py`, `innpred/util.py`,
`tests/test_cache.py`, `tests/test_commit.py`.
**Depends on:** H, C (keep `commit_cycle`'s signature stable).
Make the optional canonical SQLite store and the JSON projections consistent
under `--verify` and `--repair`: detect drift in the archived snapshot,
forecast, model, audit and the canonical row, and rebuild each projection from
one record. Record what is still not a single ACID transaction across
independent files. Keep `atomic_batch`, `recover_batch`, retention and backup
rotation working, and never delete data by default.

### F — Decision-time feature provenance
**Owns:** `innpred/forecast.py`, `tests/test_forecast.py`, `docs/design.md`.
**Depends on:** H.
Validate rather than assume decision-time feature availability: label or
exclude history rows whose occupancy/market features could not have been known
at `decision_date`, with explicit exclusion reasons and counts. Keep
strict expanding-window ordering, clamp-aware metrics, the market-median
baseline, diagnostic residual bands (explicitly not calibrated intervals),
the in-model holdout, imputation flags and `insufficient_data` behaviour.
Update `docs/design.md` accordingly.

### G — Capture verification hardening and CLI
**Owns:** `innpred/captures.py`, `innpred/__main__.py`,
`tests/test_captures.py`, `docs/extraction-compatibility.md`.
**Depends on:** H.
Require an explicit operator sanitization attestation per capture and reject
captures whose metadata or body fails the privacy screen; report that the
screen is conservative and cannot prove complete sanitization. Keep
`--verify-captures` reporting observed parser representations separately from
synthetic fixtures. Keep `--once`, `--backtest`, `--verify` and `--repair`
working. Never collect captures yourself and never imply live compatibility
beyond the supplied evidence.

### I — Documentation, MCP surface and independent integration verification
**Owns:** `README.md`, `docs/limitations.md`, `docs/architecture.md`,
`docs/operations.md`, `docs/scraping-engineering-report.md`,
`docs/limitations-remediation-directive.md`,
`docs/limitations-followup-directive.md`, `addons/mcp/README.md`,
`addons/mcp/operations.py`, `.gitignore`, `Makefile`,
`tests/test_integration_twelve.py`, `tests/test_limitations_fixes.py`.
**Depends on:** H, A, B, C, D, E, F, G.
Rewrite `docs/limitations.md` in its existing nine-bullet structure so every
remedy and every remaining limit is stated precisely. Align cross-references,
register new editable settings in the MCP whitelist, and ignore new generated
files. Add an **independently executed** offline integration test covering
authorization gating, evidence propagation, currency isolation by default,
tombstone retention, occupancy rotation, canonical repair, decision-time
provenance, capture attestation and hook denial. Run the full suite on the
integrated tree and report the actual counts, the C ABI build result and the
offline smoke result. Do not repeat a worker's claimed test output as your own
verification.

## III. Definition of done

- Full suite passes offline with only the pre-existing gated browser test
  skipped; `make -B c-api` builds cleanly; offline `--once`, `--verify`,
  `--repair`, `--backtest` and `--verify-captures` behave as documented.
- Every documented handoff from the first run has an integrated regression
  test, not just a message in an inbox.
- No silent currency mixing, unlabelled stale prices, fabricated offers,
  access-control circumvention, prohibited navigation, uncontrolled retries,
  false exhaustive-coverage claim, false exactly-once claim, false capture-sanitization
  claim or false live-compatibility claim.
- `docs/limitations.md` distinguishes verified fixes from remaining physical,
  legal and statistical limits. Each worker reports files changed, checks
  actually run, and unresolved issues.
