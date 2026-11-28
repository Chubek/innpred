# Operations and profiles

Run with `python3 -m innpred --profile /path/to/profile.toml`. The CLI reads `.env` from the working directory as simple `KEY=VALUE` data before argument parsing, without executing shell code or overriding live environment variables. `--profile` takes precedence over the `INNPRED_PROFILE` fallback. Relative paths **inside TOML** are resolved relative to the profile directory. Use `--once` to perform one startup cycle even when occupancy is unchanged, provided the live refresh cooldown has elapsed; a too-frequent live `--once` run defers without scraping. A worker-reported failure exits with status `1` after its failure audit is persisted, or after the auditor fails or times out. Configuration errors exit with status `2`.

## TOML reference

| Section | Keys and meaning |
| --- | --- |
| `[source]` | `provider`: `booking_page`, `file`, or `script`. `provider_file` points to an existing authorized JSON file in file mode; `provider_script` points to an existing trusted Python script in script mode. `url` is an HTTPS Booking.com property URL in page mode. |
| `[source]` | `search_url_template` is required in page mode and must include `{checkin}`, `{checkout}`, and `{guests}`. If `search_pages` exceeds 1, include `{page}` or `{offset}`. URL-encode any literal search destination. No search endpoint is inferred from `url`. |
| `[source]` | `property_type`, `latitude`, `longitude`, `radius_km`: comparable type and geographic origin/radius. Provide the type and origin for a feed if not supplied in its `source` metadata. `currency` selects the currency; when omitted, normalization selects a single currency from the eligible offers without conversion. |
| `[source]` | `max_pages` caps combined search and competitor pages during discovery and separately for each quote night; it must be at least `search_pages`. `max_requests` is the total HTTP attempt budget across discovery and quotes, including the subject page, robots checks, retries, and redirects. Its minimum allows the subject and initial search pages plus one robots fetch when enabled; extra requests can still exhaust the budget. |
| `[source]` | `request_delay_seconds`, `timeout_seconds`, `retry_attempts`, `user_agent`, `respect_robots`: fetching policy. Keep robots checks enabled and provide a real contact. `max_guests` caps the requested party size. |
| `[source]` | `fetch_mode` is `urllib` (default) or `browser`. `browser` uses optional Playwright Chromium for authorized JavaScript-rendered public pages; install with `pip install -e '.[browser]'` and `playwright install chromium`. It still enforces robots checks (and requires `respect_robots = true`), request budgets, rate limits, redirect validation, and challenge detection; it does not solve WAF/CAPTCHA challenges. `browser_wait_until` defaults to `domcontentloaded`. |
| `[forecast]` | `nights`, default party size `guests`, optional `guest_counts` with exactly one entry per night, optional `start_date` (TOML date such as `2030-06-14`). Omit `start_date` for a rolling horizon. |
| `[schedule]` | `interval_seconds` (normally 3600), `refresh_interval_seconds` (normally 1800 or greater), and `poll_seconds` (typically 5). The first two have a 1800-second / 30-minute minimum; `refresh_interval_seconds` gates every live re-scrape, including occupancy-triggered cycles and separate cron invocations. |
| `[paths]` | `occupancy_file` or trusted `logistics_script`; `output_file`, `model_file`, `audit_file`, `blotter_dir`, and persistent `refresh_state_file` for operational data. |
| `[model]` | `history_file`, `l2` (ridge regularization), and `min_training_rows`. Omitting history selects the prior fallback. Add explicit `decision_date` (or `observed_at`/`retrieved_at`) to history rows to enable decision-date temporal validation; rows without valid provenance can still train but are not validated. |
| `[triggers]` | `reservations`, `occupied_rooms`, `empty_rooms`: absolute changes that trigger a cycle. `0` disables that field, not polling or scheduled cycles. |

See [the offline profile](../examples/profile-offline.toml) for a pinned file-feed run and [the live template](../examples/profile.toml) for Booking.com settings. Store forecast/model/audit JSON and `refresh_state_file` outside `/dev/shm` if they must survive reboot. Use writable, instance-specific paths and restrict permissions on the profile and input data. File and script providers are offline fixtures; they do not use the live refresh gate.

## Embedded browser alternative

The original stdlib `urllib` scraper remains the default. Set `fetch_mode = "browser"` under `[source]` only for public pages you are authorized to render with automation. Install the optional extra and browser binary, then keep `respect_robots = true` and a real contact User-Agent:

```sh
python3 -m pip install -e '.[browser]'
python3 -m playwright install chromium
```

The browser transport shares the same discovery, quote, robots, request-budget, and rate-limit logic. It returns the final effective URL after redirects. AWS WAF, CAPTCHA, challenge URLs, and sign-in pages stop the run with an explicit error; InnPRED does not solve challenges, log in, rotate identities, or bypass access controls. If a site requires those measures, use an authorized feed/API instead.

## Refresh floor

For `booking_page` providers, a process-safe `refresh_state_file` reserves each re-scrape using wall-clock epoch seconds. Both the daemon supervisor and `--once` cron runs consult it. A cron entry more frequent than `refresh_interval_seconds` exits successfully with `live refresh deferred` and performs no scrape. Occupancy changes inside the cooldown may still be observed, but they cannot trigger another network refresh until the floor has elapsed. Deleting the state file resets the cooldown, so protect it like other operational state.

## Counts and trusted hooks

Occupancy input is a JSON object with nonnegative integer `reservations`, `occupied_rooms`, and `empty_rooms`. These describe your property, not the requested party size or competitors' room counts. To use room projections for specific nights, add a `by_date` object keyed by ISO dates with those nights' counts; the top-level counts are still required and are the ones used for thresholds. An absolute change at least as large as the threshold since the last accepted cycle can trigger a new cycle, whether the count went up or down. A trigger observed during an active cycle queues one follow-up cycle. Polling pauses while that snapshot waits to start, so changes between polls can be missed. Scheduled cycles refresh data even when counts do not change.

To run the example logistics hook instead of reading the file directly, put `logistics_script = "../profiles/logistics_example.py"` under `[paths]`. To run the example provider hook, set `provider = "script"` and `provider_script = "../profiles/provider_example.py"` under `[source]` instead of `provider = "file"` and `provider_file`. Both hooks run as Python from the profile directory. They read `occupancy.json` and `market.json`, respectively, and print one JSON object on stdout; use stderr for logs and exit nonzero on failure. Scripts are trusted executable code, not data or a sandbox. Keep secrets out of stdout and keep execution within the configured runtime limits.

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

Do not run daemon and cron against the same profile at the same time. Cron is only for scheduled refreshes; use the foreground supervisor or a daemon to observe occupancy changes. The persistent refresh gate prevents a second live scrape inside the configured floor, but `flock` remains necessary to avoid overlapping bookkeeping. The PID wrapper is a convenience; a service manager is preferable for production lifecycle, log retention, and permissions. Inspect the persisted audit and forecast coverage, errors, and quality before relying on a result. A completed run with `insufficient_data` or a deferred refresh is not a new forecast.
