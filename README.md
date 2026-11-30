# InnPRED

InnPRED is a Python 3.11+ CLI for estimating a nightly price trace for a single property. It uses date- and party-size-specific comparable offers, your room counts, and a ridge model fitted to authorized historical rates. It runs at startup, hourly by default, and when reservations, occupied rooms, or empty rooms change enough in either direction. Predictions are decision support, not guaranteed quotes or instructions to change prices.

## Try it offline

From the repository root on Linux:

```sh
tmp=$(mktemp -d)
cp -R examples "$tmp/examples"
# Optional: use a private, instance-specific blotter directory in the copy.
python3 -m innpred --profile "$tmp/examples/profile-offline.toml" --once
```

The file provider uses fictional sample data and makes no network requests. The profile pins the start date and guest counts to match `examples/market.json`. Its missing quote timestamps are stamped at ingestion for demonstration; they do not represent real observations and must not be used as historical market evidence. Look for `forecast.json`, `model.json`, `audit.json`, and `market-cache.sqlite3` in the temporary copy. For a different horizon, update the profile **and** the matching quote dates and party sizes in the feed. Omit the fixed start date in production to roll the horizon forward.

Run `python3 -m innpred --profile "$tmp/examples/profile-offline.toml" --backtest` to compare ridge predictions with the market median on successive historical decision dates. Evaluation requires operator-declared `occupancy_as_of` and `market_as_of` values strictly before the decision date; the final fit labels but can still use unverified history. For a property assessment, use your own authorized history. The example uses fictional rates and declarations.

## Configure your property

- Start with the offline profile for an authorized JSON feed. A trusted Python provider script can also supply the same JSON contract.
- To explore permitted public Booking.com pages, start with `examples/profile.toml`. Replace the property URL, search destination, and User-Agent contact placeholders and establish independent authorization and set `source.authorization_confirmed = true` before running it; this attestation and robots permission are not grants of authorization. The page adapter has not been verified against authorized live or captured Booking.com pages and bounded discovery is not exhaustive. Discovery needs an explicit permitted search template. The default transport is `urllib`; optional Playwright blocks subordinate requests by default, and `browser_allow_scripts = true` permits bounded first-party rendering scripts. Both enforce robots and stop on challenges.
- Point the profile at your room-count JSON or a trusted logistics script and at your authorized history. Without enough usable history, InnPRED uses a bounded prior anchored to observed prices. With no usable comparable prices, it reports `insufficient_data`, not a fabricated price.

Run without `--once` for continuous scheduling and occupancy polling. Use `INNPRED_PROFILE` instead of `--profile` if desired. Live Booking.com profiles enforce a configurable re-scrape interval with a 30-minute minimum across daemon, cron, and occupancy-triggered cycles. Event history, broker duplicate state, supervisor cycle state and a recoverable cycle commit record are persisted beside the outputs by default; optional message journaling, occupancy events and a canonical SQLite output store provide additional recovery mechanisms. `--verify` detects output drift and `--repair` restores projections from a validated record, but refuses conflicting valid authorities; independent commits and side effects are not exactly-once. Trusted hooks run in a contained interpreter unless `hook_sandbox = false`. See [operations](docs/operations.md) for TOML settings, dotenv, daemon, cron, and the optional browser transport; [design](docs/design.md) for the feed and history formats; and [limitations](docs/limitations.md) before acting on a forecast.

See the [extraction compatibility matrix](docs/extraction-compatibility.md) and [engineering report](docs/scraping-engineering-report.md) for evidence, acceptance results, and unresolved limitations. Offline capture verification requires an explicit sanitization attestation per capture; its conservative privacy screen cannot prove complete sanitization. The [runtime](docs/architecture.md) is eight worker processes, a plain multiprocessing broker, and a supervisor. Messages are point-to-point through the broker; events are recorded in an mmap ring blotter under `/dev/shm` and mirrored to a durable rotating journal (see [limitations](docs/limitations.md)). The default Python runtime uses only the standard library; the optional browser transport requires Playwright as an extra. There is no AI, Pi, or jury runtime dependency. Jury is used only for development orchestration and review. An optional [standalone C ABI](docs/c-api.md) provides numeric routines via `ctypes` without depending on Python headers.

## Remote control

The optional [MCP and curl server](addons/mcp/README.md) exposes profile settings, acquisition stages, forecasts, supervisor controls, commit verification/repair and offline capture inspection. Preview installation with `./bin/deploy-mcp.sh --config InnPREDMCP.json --dry-run`.

### InnML

Profiles, market feeds, occupancy snapshots and training history can also be written in InnML. InnML supports reusable definitions and relative module imports; `python -m innml check FILE` validates one document offline without starting a forecast. The native reader is optional for TOML and JSON workflows. See the [language reference and build instructions](innml/README.md) and the [composed offline profile](examples/innml/profile-offline.innml). Run `make offline-smoke-innml` to check all four example inputs, run one cycle in a temporary directory, and verify its committed outputs.
