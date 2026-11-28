# innpred

A Python 3.11+ scaffold for an hourly, occupancy-triggered **baseline** price trace from visible Booking.com property pages. It accepts a Booking.com property URL in a TOML profile, extracts JSON-LD comparable offers from property links on that page, and writes nightly scenario estimates. This is **not** a trained model, a Booking.com API integration, a guaranteed price quote, or exhaustive coverage of nearby inventory.

## Quick start

```sh
python3 -m pip install -e '.[test]'
# Edit examples/profile.toml: replace example URL and contact email.
# Update examples/occupancy.json with your room counts (or use a logistics script).
INNPRED_PROFILE=examples/profile.toml bin/run.sh --once
make test
make c-api
```

The example URL is a placeholder and cannot produce a real forecast. Run `INNPRED_PROFILE=/absolute/path/profile.toml bin/run.sh` for an ongoing supervisor. Config file paths are resolved relative to the TOML file. Use `bin/daemon.sh start|stop` for background service, or `bin/cron.sh` in a crontab for single runs (see [operations](docs/operations.md)). Copy `.env.example` to `.env` for local reference and export its variables in your shell; secrets and `.env` are not loaded or committed automatically.

## Behavior & limits

* Four child workers (`occupancy`, `scraper`, `predictor`, `publisher`) plus a fifth child process (`broker`). A supervisor schedules hourly ticks. Workers send one-to-one addressed queue messages through the broker; the broker atomically writes the latest routed message per recipient to `/dev/shm/innpred/` as a **diagnostic blotter**, not a durable queue. The publisher atomically writes JSON to the configured output file.
* Occupancy polls every ~5 seconds, scraping when reservations, occupied rooms, or empty rooms change by the configured absolute threshold (up or down), and on each forced hourly tick. A trusted logistics Python script in a profile may replace the JSON occupancy input. No source of reservations is inferred from Booking.com.
* The extractor only follows HTTPS Booking.com `/hotel/` links actually present in the supplied page HTML. It filters same JSON-LD property type and geographic distance; absent coordinates, missing offers, dynamic content, blocked requests, and missing candidate links mean incomplete or zero comparable data. No search endpoint is guessed, and **it does not find all properties**. The forecast returns `insufficient_data` rather than inventing prices when no currency-tagged offers are found.
* The baseline uses the median visible price in the most common currency, a bounded occupancy/reservation pressure factor, requested guest factor, and a small Friday/Saturday adjustment. It does **not** model future actual availability, check-in dates, taxes, guest-specific rates, or booking intent; prices observed without a date are not date-specific. See [design](docs/design.md).
* Respect Booking.com's terms, robots instructions, rate limits, and privacy requirements. Use only pages you are permitted to access. This scaffold does not log in, bypass challenges, rotate identities, or promise access to restricted content. If blocked, use an authorized data feed instead. Avoid putting private guest data in the blotter or output.

The optional standalone C ABI implements the numeric baseline: `c/include/innpred.h`, `make c-api` creates `build/libinnpred.so`. It does not perform scraping or IPC. See [C API](docs/c-api.md).
