# Operations and profiles

Run with `python3 -m innpred --profile /path/to/profile.toml`. The CLI reads `.env` from the working directory as simple `KEY=VALUE` data before argument parsing, without executing shell code or overriding live environment variables. `--profile` takes precedence over the `INNPRED_PROFILE` fallback. Relative paths **inside TOML** are resolved relative to the profile directory. Use `--once` to perform one startup cycle even when occupancy is unchanged, provided the live refresh cooldown has elapsed; a too-frequent live `--once` run defers without scraping. A worker-reported failure exits with status `1` after its failure audit is persisted, or after the auditor fails or times out. Configuration errors exit with status `2`.

## CLI modes and exit codes

The modes are mutually exclusive.

| Mode | Behavior | Exit status |
| --- | --- | --- |
| *(none)* | Run the supervisor: scheduled cycles plus occupancy polling until SIGINT/SIGTERM. | `0` on clean shutdown; `1` on a cycle, broker, worker-budget or timeout failure. |
| `--once` | Run one audited cycle and exit. A live run inside the refresh floor defers, records an audit, and exits `0` when no fresh matching cache exists. | `0` on success or a recorded deferral; `1` on failure. |
| `--backtest` | Evaluate historical rates over an expanding window and print JSON. | `0` when `status == "ok"`; `1` when history cannot support a comparison. |
| `--verify` | Check committed projections against a validated cycle record and print JSON. | `0` when `status == "ok"`; `1` for `drift`, `invalid`, `conflict` or `missing`. |
| `--repair` | Restore projections from one validated record and print JSON. | `0` when `status == "ok"` or `"missing"` (nothing to restore); `1` for `drift`, `invalid` or `conflict`. |
| `--verify-captures` | Inspect operator-supplied sanitized capture envelopes offline and print JSON. | `0` when `status == "ok"`; `1` for `missing` or `invalid`. |

Argument and configuration errors, including a missing profile, an unreadable TOML file, an invalid value, or a dotenv parse error, exit with status `2` and a diagnostic on stderr. A worker failure exits `1` only after its failure audit is persisted, or after the auditor fails or times out.

`--verify-captures` requires `source.compatibility_capture_dir`; an absent or invalid capture set reports a non-OK status. Each envelope requires literal `sanitized: true`, the operator's own attestation. The metadata and body privacy screen is conservative and cannot prove complete sanitization; inspect captures independently. Recognized parser representations are reported separately from synthetic fixtures and do not establish live compatibility. See [the capture format](extraction-compatibility.md#offline-capture-verification).

## Dotenv behavior

Before argument parsing, the CLI reads `.env` from the current working directory:

- Only `KEY=VALUE` lines are recognized. Blank lines and lines starting with `#` are skipped.
- Keys must match `[A-Za-z_][A-Za-z0-9_]*`. Values may be single- or double-quoted; otherwise an unquoted ` #` starts a comment.
- Values are loaded with `os.environ.setdefault`, so a live environment variable always wins.
- No shell expansion, command substitution or code execution occurs.
- A malformed line is skipped; an unreadable or invalid `.env` exits `2`.

The shell wrappers in `bin/` do not read `.env`; they require `INNPRED_PROFILE` in their environment. Set it explicitly, or export it before invoking them.

## TOML reference

Unknown keys are ignored. Every numeric bound below is enforced at load time; an out-of-range value exits `2`. Paths are resolved relative to the profile directory unless they are absolute.

### `[source]`

| Key | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `provider` | `booking_page` | `booking_page`, `file`, `script` | Data adapter. |
| `provider_file` | `[paths].provider_file` | existing regular file | Authorized JSON feed for `file` mode. Required for `file`. |
| `provider_script` | `[paths].provider_script` | existing regular file | Trusted Python script for `script` mode. Required for `script`. |
| `url` | `""` | HTTPS `booking.com` URL without credentials | Subject property URL for `booking_page`. Required in page mode. |
| `search_url_template` | none | template with `{checkin}`, `{checkout}`, `{guests}` | Required in page mode. Add `{page}` or `{offset}` when `search_pages > 1`. URL-encode literal destinations. No endpoint is inferred from `url`. |
| `search_pages` | `1` | integer `>= 1` | Search pages per discovery. Must not exceed `max_pages`. |
| `max_pages` | `10` | integer `>= 1` | Combined search and competitor pages during discovery and separately per quote night. |
| `max_requests` | `100` | integer `>= 1` | Total HTTP attempt budget across discovery and quotes, including subject page, robots, retries and redirects. For `booking_page` it must be at least `search_pages + 2`. |
| `property_type` | `""` | string | Comparable type. |
| `latitude`, `longitude` | none | both or neither; lat `-90..90`, lon `-180..180` | Geographic origin. |
| `radius_km` | `5` | finite `> 0` | Comparable radius. |
| `request_delay_seconds` | `2` | finite `>= 0` | Pacing between requests. |
| `timeout_seconds` | `15` | finite `> 0` | Per-request timeout. |
| `retry_attempts` | `2` | integer `>= 0` | Bounded transient retries. |
| `user_agent` | `innpred/0.2 (contact: operator@example.com)` | printable ASCII | HTTP User-Agent; provide a real contact. |
| `respect_robots` | `true` | boolean | Must be `true` for `booking_page`; browser is not a robots bypass. |
| `max_guests` | `30` (also readable from `[forecast].max_guests`) | integer `>= 1` | Caps the requested party size and per-night guest counts. |
| `currency` | none (also readable from `[forecast].currency`) | three-letter code | Selects the currency. When omitted, normalization selects one currency without conversion. |
| `fetch_mode` | `urllib` | `urllib`, `browser` | Transport. `browser` requires Playwright. |
| `browser_wait_until` | `domcontentloaded` | `commit`, `domcontentloaded`, `load`, `networkidle` | Browser readiness condition. |
| `browser_timeout_seconds` | `15` | finite `> 0` and `<= 60` | Browser navigation timeout. |
| `browser_max_requests` | `30` | integer `1..1000` | Browser request budget. |
| `browser_allow_scripts` | `false` | boolean | Permit bounded first-party scripts/styles/fonts/same-host data requests. |
| `robots_cache_seconds` | `21600` | integer `1..86400` | Robots policy cache lifetime. |
| `robots_timeout_seconds` | `10` | finite `> 0` and `<= 60` | Robots fetch timeout. |
| `robots_max_bytes` | `512000` | integer `1..512000` | Robots response size cap. |
| `robots_max_redirects` | `3` | integer `0..5` | Robots redirect cap. |
| `discovery_date_offsets` | up to three evenly distributed nights | unique zero-based offsets, at most 32, each `0..nights-1` | Representative discovery nights. |
| `budget_strategy` | `coverage_first` | `coverage_first`, `balanced` | Budget allocation. |
| `coverage_strategy` | value of `budget_strategy` | `coverage_first`, `balanced`, `horizon_fair` | Coverage allocation. If both keys are supplied they must agree. |
| `registry_freshness_seconds` | `604800` | integer `1..31536000` | Registry metadata freshness. |
| `observation_max_age_seconds` | `86400` | integer `1..31536000` | Quote and conversion-rate freshness. |
| `require_quote_timestamp` | `false` | boolean | Reject undated feed quotes instead of stamping them at ingestion. |
| `hook_sandbox` | `true` | boolean | Run trusted hooks in the contained interpreter. |
| `authorization_confirmed` | `false` | boolean | Explicit attestation of independently established permission for Booking.com document acquisition. Not a robots bypass. |
| `live_evidence_level` | `synthetic_only` | `synthetic_only`, `authorized_capture`, `live_verified` | Operator declaration; not independently verified. |
| `compatibility_capture_dir` | none | directory | Operator-supplied sanitized capture envelopes for `--verify-captures`. |
| `convert_currencies` | `false` | boolean | Opt into conversion; requires a target `currency`. |
| `currency_conversions` | `[]` | array of `{from,to,rate,as_of,source}` | Direct conversion declarations. Distinct three-letter currencies, `rate > 0`, timezone-aware `as_of`, nonempty `source`, no duplicate pairs, no cycles. |
| `hook_allowed_site_packages` | `[]` | array of at most 128 import names | Import-name allowlist for sandboxed hooks. |
| `hook_network` | `false` | boolean | Permit network access in sandboxed hooks. |
| `hook_uid` | none | integer `>= 0` | Optional fail-closed UID drop; requires sandbox and platform support. |

### `[forecast]`

| Key | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `guests` | `2` | integer `>= 1` | Default party size. Must not exceed `max_guests`. |
| `nights` | `7` | integer `>= 1` | Horizon length; final checkout must fit in the date range. |
| `start_date` | none (today) | TOML date or `YYYY-MM-DD` | Pinned horizon start. Omit for a rolling horizon. |
| `guest_counts` | `guests` repeated | list of exactly `nights` integers `>= 1` | One party size per night; each must not exceed `max_guests`. |
| `max_guests` | `30` | integer `>= 1` | Fallback for `[source].max_guests`. |
| `currency` | none | three-letter code | Fallback for `[source].currency`. |

### `[schedule]`

| Key | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `interval_seconds` | `3600` | integer `>= 1800` | Scheduled cycle interval. |
| `refresh_interval_seconds` | `interval_seconds` | integer `>= 1800` | Live re-scrape floor, gating scheduled and occupancy-triggered scrapes. |
| `forecast_interval_seconds` | `interval_seconds` | integer `1..31536000` | Forecast cadence; may reuse a sufficiently fresh matching cache. |
| `poll_seconds` | `5` | integer `>= 1` | Occupancy poll interval. |

### `[paths]`

| Key | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `occupancy_file` | `occupancy.json` | path | Room-count JSON. |
| `logistics_script` | none | existing regular file | Trusted script that prints the occupancy JSON. |
| `output_file` | `forecast.json` | path | Forecast JSON. |
| `audit_file` | `audit.json` | path | Audit JSON. |
| `model_file` | `model.json` | path | Model JSON. Fallback for `[model].model_file`. |
| `history_file` | none | path | Authorized history JSON. Fallback for `[model].history_file`. |
| `blotter_dir` | `/dev/shm/innpred` | path | mmap ring and lock directory. |
| `refresh_state_file` | `refresh-state.json` | path | Process-safe live refresh reservation. |
| `market_cache_file` | `market-cache.sqlite3` | path | SQLite market archive. |
| `event_journal_file` | `events.jsonl` | path | Durable rotating event journal. |
| `event_journal_max_bytes` | `10485760` | integer `1024..1073741824` | Journal rotation size. |
| `event_journal_files` | `5` | integer `1..64` | Rotated journal generations; also pre-prune backup generations. |
| `cycle_state_file` | `cycle-state.json` | path | Supervisor state and lock target. |
| `cycle_commit_file` | `cycle-commit.json` | path | Recoverable cycle commit record. |
| `message_dedup_file` | `message-dedup.sqlite3` | path | Broker duplicate filter. |
| `market_cache_retention_days` | `0` | integer `0..36500` | Prune whole expired cycles; `0` keeps history. |
| `hook_writable_paths` | `[]` | array of at most 32 paths | Writable roots for sandboxed hooks. |
| `occupancy_events_file` | none | path | External occupancy JSONL journal. |
| `occupancy_events_cursor_file` | none | path | Cursor for the occupancy journal. |
| `message_journal_file` | none | path | Optional SQLite message journal. |
| `message_journal_tombstone_limit` | `8192` | integer `1..1000000` | Newest acknowledgement tombstones retained by count. |
| `occupancy_events_rotation_files` | `5` | integer `0..64` | Numbered retained rotations to inspect. |
| `occupancy_events_max_line_bytes` | `1048576` | integer `1..16777216` | Oversized records are discarded and counted. |
| `audit_backup_dir` | none | path | Pre-prune backup directory. |
| `audit_retention_days` | `0` | integer `0..36500` | Age retention for audit records; `0` keeps history. |
| `event_journal_retention_days` | `0` | integer `0..36500` | Age retention for journal records; `0` keeps history. |
| `canonical_output_db` | none | path | Canonical SQLite cycle store. |
| `provider_file` | none | path | Fallback for `[source].provider_file`. |
| `provider_script` | none | path | Fallback for `[source].provider_script`. |

### `[model]`

| Key | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `history_file` | none | path | Authorized history; falls back to `[paths].history_file`. Omitting both selects the prior fallback. |
| `l2` | `1.0` | finite `>= 0` | Ridge regularization. |
| `min_training_rows` | `8` | integer `>= 1` | Minimum valid rows before fitting. |
| `backtest_folds` | `5` | integer `>= 1` | Maximum successive decision-date blocks. |
| `backtest_min_training_rows` | `min_training_rows` | integer `>= 1` | Required completed training rows per backtest fold. |
| `model_file` | `model.json` | path | Model JSON; falls back to `[paths].model_file`. |

Add explicit `decision_date` (or `observed_at`/`retrieved_at`) and operator-declared `occupancy_as_of` and `market_as_of` to enable decision-time evaluation. Feature availability must be strictly before the start of the decision date in UTC; date-only values denote end of day. Rows with unverified feature provenance are labelled and excluded from evaluation, but can still enter the final fit. See [design](design.md) for the row schema and metrics.

### `[triggers]`

| Key | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `reservations` | `1` | integer `>= 0` | Absolute reservation change that triggers a cycle. |
| `occupied_rooms` | `1` | integer `>= 0` | Absolute occupied-room change that triggers a cycle. |
| `empty_rooms` | `1` | integer `>= 0` | Absolute empty-room change that triggers a cycle. |

`0` disables that field, not polling or scheduled cycles.

### Worked profile fragment

```toml
[source]
provider = "file"
provider_file = "market.json"
property_type = "Hotel"
latitude = 40.7300
longitude = -73.9900
radius_km = 5.0
currency = "USD"
require_quote_timestamp = true

[forecast]
guests = 2
nights = 4
guest_counts = [1, 2, 3, 2]
start_date = 2030-06-14

[schedule]
interval_seconds = 3600
refresh_interval_seconds = 1800
poll_seconds = 5

[paths]
output_file = "forecast.json"
audit_file = "audit.json"
model_file = "model.json"
market_cache_file = "market-cache.sqlite3"

[model]
history_file = "history.json"
l2 = 1.0
min_training_rows = 8
```

See [the offline profile](../examples/profile-offline.toml) for a pinned file-feed run and [the live template](../examples/profile.toml) for Booking.com settings. Store forecast/model/audit JSON and `refresh_state_file` outside `/dev/shm` if they must survive reboot. Use writable, instance-specific paths and restrict permissions on the profile and input data. The file provider does not fetch the network; a trusted script provider can use allowed capabilities. Neither uses the live refresh gate.

## Embedded browser alternative

The original stdlib `urllib` scraper remains the default. Set `fetch_mode = "browser"` under `[source]` only for public pages you are authorized to render with automation. Install the optional extra and browser binary, then keep `respect_robots = true` and a real contact User-Agent:

```sh
python3 -m pip install -e '.[browser]'
python3 -m playwright install chromium
```

The browser transport shares discovery, quote, robots, document request-budget, and rate-limit logic. It intercepts redirects before sending the next document request; PublicHTTP validates and accounts for each hop. By default all subordinate requests, including scripts, are blocked and counted as browser attempts, so asset-dependent pages may not render. For an authorized public page that needs its own scripts, set `browser_allow_scripts = true` under `[source]`: bounded first-party `script`, `stylesheet`, `font`, `xhr` and `fetch` requests on the same Booking.com host are then allowed and counted against `browser_max_requests`. Third-party origins, media, additional document navigations, non-GET requests and challenge URLs remain blocked. Bounded readiness is not proof of successful extraction, and allowing scripts is not a challenge or access-control bypass. Response metadata includes status, headers, effective URL, redirect history, timestamp and size where available. AWS WAF, CAPTCHA, challenge URLs, and sign-in pages stop the run with an explicit error; InnPRED does not solve challenges, log in, rotate identities, or bypass access controls. If a site requires those measures, use an authorized feed/API instead.

## Refresh floor

For `booking_page` providers, a process-safe `refresh_state_file` reserves each re-scrape using wall-clock epoch seconds. Both the daemon supervisor and `--once` cron runs consult it. A cron entry more frequent than `refresh_interval_seconds` exits successfully with `live refresh deferred` and performs no scrape unless a fresh, matching, observation-backed cache snapshot supports a forecast. When the interval has elapsed, the next cycle reserves a new acquisition even if the previous snapshot is still within its observation age limit. Occupancy changes inside the cooldown may use a fresh matching cached snapshot but cannot trigger another network refresh until the floor has elapsed. An unverifiable state defers rather than permitting an early scrape; clock rollback defers until the recorded reservation plus interval. The reservation is also written into the lock-file marker, so deleting only the state file does not reset the floor, and the SQLite `cycles` archive supplies a conservative fallback if both files are missing. Deleting the state, its lock and the market cache still destroys the history: protect all three.

## Counts and trusted hooks

Occupancy input is a JSON object with nonnegative integer `reservations`, `occupied_rooms`, and `empty_rooms`. These describe your property, not the requested party size or competitors' room counts. To use room projections for specific nights, add a `by_date` object keyed by ISO dates with those nights' counts; the top-level counts are still required and are the ones used for thresholds. An absolute change at least as large as the threshold since the last accepted cycle can trigger a new cycle, whether the count went up or down. A trigger observed during an active cycle queues one follow-up cycle. Polling pauses while that snapshot waits to start, so changes between polls can be missed.

An external JSONL occupancy journal can reveal recorded reversals between polls; configure both `occupancy_events_file` and `occupancy_events_cursor_file`. Unread records in retained numbered rotations are resumed oldest first; first use starts at the active file rather than replaying historical rotations. `oversized_lines` is a cumulative cursor diagnostic and oversized records are discarded; malformed records are also discarded. Files deleted before reading cannot be recovered, and copy-truncate rewrites indistinguishable from the saved cursor anchor cannot be detected. A durable acceptance intent recovers the cursor after a verified output commit, but cursor and output commits remain separate and crashes can still repeat work. Scheduled cycles refresh data even when counts do not change.

To run the example logistics hook instead of reading the file directly, put `logistics_script = "../profiles/logistics_example.py"` under `[paths]`. To run the example provider hook, set `provider = "script"` and `provider_script = "../profiles/provider_example.py"` under `[source]` instead of `provider = "file"` and `provider_file`. Both hooks run as Python from the profile directory. They read `occupancy.json` and `market.json`, respectively, and print one JSON object on stdout; use stderr for logs and exit nonzero on failure.

By default (`source.hook_sandbox = true`) hooks run in a clean interpreter (`-B -I -S`) with a minimal environment, CPU/address-space/file-size/descriptor limits, and an audit hook that denies ordinary network access, process creation, native calls and writes outside `paths.hook_writable_paths`. `-S` means global site-packages are unavailable unless individual import names are explicitly allowlisted via `hook_allowed_site_packages`. Network remains denied unless `hook_network = true`; `hook_uid` optionally requests a privilege drop that fails closed if unavailable. A denied operation fails the cycle with a visible diagnostic. This containment is defence in depth for reviewed code, not a security boundary; set `source.hook_sandbox = false` only for a hook that needs full service-user access. Keep secrets out of stdout and keep execution within the configured runtime limits.

## Foreground, daemon, and cron

```sh
export INNPRED_PROFILE=/srv/innpred/profile.toml
export INNPRED_PIDFILE=/run/user/1000/innpred.pid  # use a writable private directory
export INNPRED_LOGFILE=/srv/innpred/innpred.log
bin/run.sh
# Alternatively: bin/daemon.sh start  (stop with bin/daemon.sh stop)
# Or: bin/cron.sh  (one cycle, protected by flock against other cron invocations)
```

Unlike the Python CLI, the shell wrappers require `INNPRED_PROFILE` in their environment before invoking Python. Set it explicitly; copying `.env.example` to `.env` is not enough for these wrappers. Use absolute paths in cron and put your Python 3.11+ environment on `PATH`.

```cron
INNPRED_PROFILE=/srv/innpred/profile.toml
0 * * * * cd /srv/innpred && /srv/innpred/bin/cron.sh >> /srv/innpred/cron.log 2>&1
```

Do not run daemon and cron against the same profile at the same time. The supervisor takes an exclusive lock on `cycle_state_file.lock`, so a second process using the same paths exits with a clear error. Cron is only for scheduled refreshes; use the foreground supervisor or a daemon to observe occupancy changes. The persistent refresh gate prevents a second live scrape inside the configured floor, but `flock` remains necessary to avoid overlapping bookkeeping. The PID wrapper is a convenience; a service manager is preferable for production lifecycle, log retention, and permissions.

A minimal systemd unit for a long-running supervisor (illustrative; adjust user, paths and hardening to your host):

```ini
[Unit]
Description=InnPRED price forecast supervisor
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=innpred
WorkingDirectory=/srv/innpred
Environment=INNPRED_PROFILE=/srv/innpred/profile.toml
ExecStart=/usr/bin/python3 -m innpred
Restart=on-failure
RestartSec=30
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Use a service manager rather than the PID wrapper when you need restart policy, journal integration and consistent permissions. Keep `blotter_dir` on tmpfs and all durable state on persistent storage.

## Durability and recovery files

| File (default) | Role |
| --- | --- |
| `forecast.json`, `model.json`, `audit.json` | Independent JSON projections written by workers. |
| `market-cache.sqlite3` | Transactional archive of cycles, observations, provenance and per-night coverage. |
| `cycle-commit.json` | Self-contained record of the last audited cycle's documents and archived market snapshot. |
| `cycle-commit.json.pending.json` | Write-ahead manifest for a recoverable multi-file commit. |
| `cycle-state.json` | Supervisor active/waiting cycle, last accepted occupancy signature and deferred record. |
| `cycle-state.json.lock` | Exclusive supervisor lock. |
| `cycle-state.json.stage.json` | Atomically checkpointed pipeline stage for replay. |
| `cycle-state.json.accept.json` | Durable acceptance intent for the occupancy cursor. |
| `events.jsonl` | Durable rotating event journal mirrored from the mmap blotter. |
| `message-dedup.sqlite3` | Broker duplicate filter reloaded across restarts. |
| `message-journal.sqlite3` | Optional SQLite enqueue/acknowledgement/replay journal. |
| `refresh-state.json` | Live refresh reservation and lock marker. |
| `occupancy-events-cursor.json` | Cursor for the external occupancy journal. |
| `canonical-output.sqlite3` | Optional canonical cycle record plus market snapshot store. |

At the end of an audited cycle the supervisor writes `cycle-commit.json` containing consistent copies of forecast, model, audit and the archived snapshot via one recoverable write-ahead manifest. `--verify` and `--repair` compare or restore them. This detects and repairs a torn cross-file state, not a single ACID transaction.

`--verify` checks forecast, model, audit, archived market snapshot and commit record against a validated cycle record and exits 1 on drift. With the canonical store configured it also checks the canonical row and market projection. `--repair` rebuilds drift from one validated record; it refuses independently valid conflicting authorities and cannot recover without a usable record. Corrupt SQLite may require operator recovery. Both print a JSON report. Independent files, databases, cursor and side effects remain separate transactions, and another repair can be needed after a crash. The startup supervisor also completes any staged commit automatically.

```sh
python3 -m innpred --profile /srv/innpred/profile.toml --verify
python3 -m innpred --profile /srv/innpred/profile.toml --repair
```

## Canonical output store

Setting `paths.canonical_output_db` commits the cycle record and market snapshot together in that SQLite database. The JSON files, the independent market cache and the commit record become recoverable projections rather than the authority. `--verify` then checks the canonical row and market projection in addition to the projections. `--repair` restores the canonical row and/or market projection from a validated record, and refuses when independently valid canonical and commit copies disagree. If the canonical database and `market_cache_file` identify the same file, repair handles them as one store.

The canonical store does not make the whole cycle transactional: SQLite, independent JSON files, cursor commits and worker side effects remain separate. Readers can observe intermediate generations, and a crash can require another repair.

## Retention and backups

- `paths.market_cache_retention_days` prunes whole expired cycles and their orphaned observations; `0` keeps history. Registry freshness is revalidated separately and the registry is not pruned by this setting.
- `paths.audit_retention_days` prunes dated audit records by `recorded_at`; `0` disables age pruning. Records with unknown dates are kept.
- `paths.event_journal_retention_days` prunes dated journal records by `created_at`; `0` disables age pruning. Malformed lines are kept.
- `paths.audit_backup_dir` holds up to `event_journal_files` pre-prune copies per source, newest in `.1`, before any retention removal.
- `paths.event_journal_max_bytes` and `paths.event_journal_files` bound journal size independently of time retention.

Retention defaults do not delete by age. Plan external backups; the ring, journal and audit are not substitutes for one.

## Troubleshooting

| Symptom | Likely cause and action |
| --- | --- |
| Exit `2` with a TOML or argument message | Invalid profile value, missing required key, missing provider file/script, or unreadable `.env`. Read the stderr diagnostic; the message names the key. |
| `another supervisor holds ...` | A second process uses the same `cycle_state_file`. Use one supervisor per profile and instance-specific paths. |
| `live refresh deferred` and exit `0` | `--once` ran inside the refresh floor with no fresh matching cache. This is expected; wait for `refresh_interval_seconds` or rely on a fresh cache. |
| Forecast `status` is `insufficient_data` | No night had a usable comparable median in one currency. Check coverage, currency selection, party sizes and quote timestamps. This is not a new price. |
| Forecast `status` is `partial` | Some nights had no median and no earlier carry-forward. Inspect `quality.unpriced_dates` and per-night coverage. |
| `--verify` reports `drift` | A projection or archived snapshot no longer matches the validated record. Run `--repair`; if it reports `conflict`, reconcile the authorities manually. |
| `--verify` reports `conflict` | Independently valid canonical and commit copies disagree. Do not delete either blindly; determine which is authoritative. |
| `--verify` reports `invalid` or `missing` | No usable commit record, or a malformed one. Without a usable record, recovery may require operator action. |
| `--backtest` exits `1` | History is missing, lacks currency, has too few dated/completed rows, or fitting failed. Check `reason` and `detail`. |
| Hook fails with a permission diagnostic | The sandbox denied network, process creation, native calls or a write outside `hook_writable_paths`. Allow only the specific capability, or review the hook before setting `hook_sandbox = false`. |
| Cache schema error | A newer unknown `user_version` fails closed. Back up the database before upgrading; do not point an older build at a newer schema. |
| Robots or challenge stop | Acquisition stops by design. Do not bypass; use an authorized feed/API. |

Inspect the persisted audit and forecast coverage, errors, and quality before relying on a result. A completed run with `insufficient_data` or a deferred refresh is not a new forecast. Audit records include policy state and scraping metrics; `acquisition.deferred` records cooldown decisions. Review per-night coverage, cache freshness and errors rather than interpreting a successful HTTP response as a valid price.

## Transport errors and evidence

Transport error codes include `authorization_required`, `transient_transport`, `permanent_http`, `policy_denied`, `rate_limited`, `challenge`, `invalid_response`, `budget_exhausted`, and `parsing_failure`. Access restrictions and persistent rate limits stop or suspend acquisition; bounded transient retries honor valid Retry-After values and count against the budget. Policy states distinguish permitted, deferred, rate-limited, blocked, unauthorized and administratively disabled conditions.

Transport evidence in provider and per-night coverage, published scraping metrics and audit can include `authorization_confirmed`, `live_evidence_level`, `robots_verified`, `robots_rule`, `robots_user_agent`, `robots_matched_agents`, `crawl_delay`, `retry_after_header` and `retry_after_seconds`, alongside `status`, `reason` and `allowed`; absent evidence is not proof of permission. Never try to bypass an access restriction. See the [engineering report](scraping-engineering-report.md) for measured results and limitations.
