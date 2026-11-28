# Operations and profiles

Run with `python3 -m innpred --profile /path/to/profile.toml`. The CLI reads `.env` from the working directory as simple `KEY=VALUE` data before argument parsing, without executing shell code or overriding live environment variables. `--profile` takes precedence over the `INNPRED_PROFILE` fallback. Relative paths **inside TOML** are resolved relative to the profile directory. Use `--once` to perform one startup cycle even when occupancy is unchanged, provided the live refresh cooldown has elapsed; a too-frequent live `--once` run defers without scraping. A worker-reported failure exits with status `1` after its failure audit is persisted, or after the auditor fails or times out. Configuration errors exit with status `2`.

## TOML reference

| Section | Keys and meaning |
| --- | --- |
| `[source]` | `provider`: `booking_page`, `file`, or `script`. `provider_file` points to an existing authorized JSON file in file mode; `provider_script` points to an existing trusted Python script in script mode. `url` is an HTTPS Booking.com property URL in page mode. |
| `[source]` | `search_url_template` is required in page mode and must include `{checkin}`, `{checkout}`, and `{guests}`. If `search_pages` exceeds 1, include `{page}` or `{offset}`. URL-encode any literal search destination. No search endpoint is inferred from `url`. |
| `[source]` | `property_type`, `latitude`, `longitude`, `radius_km`: comparable type and geographic origin/radius. Provide the type and origin for a feed if not supplied in its `source` metadata. `currency` selects the currency; when omitted, normalization selects a single currency from the eligible offers without conversion. |
| `[source]` | `max_pages` caps combined search and competitor pages during discovery and separately for each quote night; it must be at least `search_pages`. `max_requests` is the total HTTP attempt budget across discovery and quotes, including the subject page, robots checks, retries, and redirects. Its minimum allows the subject and initial search pages plus one robots fetch when enabled; extra requests can still exhaust the budget. |
| `[source]` | `request_delay_seconds`, `timeout_seconds`, `retry_attempts`, `user_agent`, `respect_robots`: fetching policy. `respect_robots = true` is mandatory for `booking_page`; provide a real contact. `max_guests` caps the requested party size. |
| `[source]` | `fetch_mode` is `urllib` (default) or `browser`. `browser` uses optional Playwright Chromium for authorized JavaScript-rendered public pages; install with `pip install -e '.[browser]'` and `playwright install chromium`. It still enforces robots checks (and requires `respect_robots = true`), request budgets, rate limits, redirect validation, and challenge detection; it does not solve WAF/CAPTCHA challenges. `browser_wait_until` defaults to `domcontentloaded`; `browser_timeout_seconds` defaults to 15 (positive, at most 60) and `browser_max_requests` defaults to 30 (1–1000). Subordinate requests are blocked by default; `browser_allow_scripts = true` permits bounded first-party scripts, styles, fonts and same-host data requests. |
| `[source]` | `robots_cache_seconds` (default 21600, 1–86400), `robots_timeout_seconds` (10, >0–60), `robots_max_bytes` (512000, 1–512000), `robots_max_redirects` (3, 0–5) bound policy retrieval and caching. Unverifiable policy fails closed. |
| `[source]` | `discovery_date_offsets` defaults to up to three evenly distributed nights; specify unique zero-based horizon offsets (at most 32). `budget_strategy` is `coverage_first` (default) or `balanced`. `registry_freshness_seconds` defaults to 604800 and `observation_max_age_seconds` to 86400 (each 1–31536000). A finite budget and retries can leave dates uncovered. `require_quote_timestamp = true` rejects undated feed quotes instead of stamping them at ingestion. `hook_sandbox` defaults to true (see trusted hooks below). |
| `[forecast]` | `nights`, default party size `guests`, optional `guest_counts` with exactly one entry per night, optional `start_date` (TOML date such as `2030-06-14`). Omit `start_date` for a rolling horizon. |
| `[schedule]` | `interval_seconds` (normally 3600), `refresh_interval_seconds` (normally 1800 or greater), `forecast_interval_seconds` (defaults to `interval_seconds`, 1–31536000), and `poll_seconds` (typically 5). The first two have a 1800-second minimum; `refresh_interval_seconds` gates live re-scrapes, not forecasts using a sufficiently fresh matching cache. |
| `[paths]` | `occupancy_file` or trusted `logistics_script`; `output_file`, `model_file`, `audit_file`, `blotter_dir`, persistent `refresh_state_file`, and `market_cache_file` (default `market-cache.sqlite3`) for operational data. Durability keys: `event_journal_file` (default `events.jsonl`), `event_journal_max_bytes` (default 10485760), `event_journal_files` (default 5), `cycle_state_file` (default `cycle-state.json`), `message_dedup_file` (default `message-dedup.sqlite3`), `cycle_commit_file` (default `cycle-commit.json`), `market_cache_retention_days` (default 0, keep history), and `hook_writable_paths` (default empty). Keep these outside `/dev/shm`; use instance-specific paths for each supervisor. |
| `[model]` | `history_file`, `l2` (ridge regularization), and `min_training_rows`. Omitting history selects the prior fallback. Add explicit `decision_date` (or `observed_at`/`retrieved_at`) to history rows to enable decision-date temporal validation; rows without valid provenance can still train but are not validated. |
| `[triggers]` | `reservations`, `occupied_rooms`, `empty_rooms`: absolute changes that trigger a cycle. `0` disables that field, not polling or scheduled cycles. |

See [the offline profile](../examples/profile-offline.toml) for a pinned file-feed run and [the live template](../examples/profile.toml) for Booking.com settings. Store forecast/model/audit JSON and `refresh_state_file` outside `/dev/shm` if they must survive reboot. Use writable, instance-specific paths and restrict permissions on the profile and input data. File and script providers are offline fixtures; they do not use the live refresh gate.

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

Occupancy input is a JSON object with nonnegative integer `reservations`, `occupied_rooms`, and `empty_rooms`. These describe your property, not the requested party size or competitors' room counts. To use room projections for specific nights, add a `by_date` object keyed by ISO dates with those nights' counts; the top-level counts are still required and are the ones used for thresholds. An absolute change at least as large as the threshold since the last accepted cycle can trigger a new cycle, whether the count went up or down. A trigger observed during an active cycle queues one follow-up cycle. Polling pauses while that snapshot waits to start, so changes between polls can be missed. Scheduled cycles refresh data even when counts do not change.

To run the example logistics hook instead of reading the file directly, put `logistics_script = "../profiles/logistics_example.py"` under `[paths]`. To run the example provider hook, set `provider = "script"` and `provider_script = "../profiles/provider_example.py"` under `[source]` instead of `provider = "file"` and `provider_file`. Both hooks run as Python from the profile directory. They read `occupancy.json` and `market.json`, respectively, and print one JSON object on stdout; use stderr for logs and exit nonzero on failure. By default (`source.hook_sandbox = true`) they run in a clean interpreter (`-I -S`) with a minimal environment, CPU/address-space/file-size/descriptor limits, and an audit hook that denies ordinary network access, process creation, native calls and writes outside `paths.hook_writable_paths`. `-S` means global site-packages are unavailable, so a sandboxed hook should use the standard library or a sibling module next to the script. A denied operation fails the cycle with a visible diagnostic. This containment is defence in depth for reviewed code, not a security boundary; set `source.hook_sandbox = false` only for a hook that needs full service-user access. Keep secrets out of stdout and keep execution within the configured runtime limits.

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

After an interrupted run, check or restore the committed outputs without starting a cycle:

```sh
python3 -m innpred --profile /srv/innpred/profile.toml --verify
python3 -m innpred --profile /srv/innpred/profile.toml --repair
```

`--verify` compares forecast, model, audit and the archived market snapshot against `cycle_commit_file` and exits 1 on drift; `--repair` restores the projections from that record. Both print a JSON report. The startup supervisor also completes any staged commit automatically. Inspect the persisted audit and forecast coverage, errors, and quality before relying on a result. A completed run with `insufficient_data` or a deferred refresh is not a new forecast. Audit records include policy state and scraping metrics; `acquisition.deferred` records cooldown decisions. Review per-night coverage, cache freshness and errors rather than interpreting a successful HTTP response as a valid price.

Transport error codes include `transient_transport`, `permanent_http`, `policy_denied`, `rate_limited`, `challenge`, `invalid_response`, `budget_exhausted`, and `parsing_failure`. Access restrictions and persistent rate limits stop or suspend acquisition; bounded transient retries honor valid Retry-After values and count against the budget. Policy states distinguish permitted, deferred, rate-limited, blocked, unauthorized and administratively disabled conditions. Never try to bypass an access restriction. See the [engineering report](scraping-engineering-report.md) for measured results and limitations.
