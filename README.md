# InnPRED

InnPRED is a Python 3.11+ CLI for estimating a nightly price trace for a single property. It uses date- and party-size-specific comparable offers, your room counts, and a ridge model fitted to authorized historical rates. It runs at startup, hourly by default, and when reservations, occupied rooms, or empty rooms change enough in either direction. Predictions are decision support, not guaranteed quotes or instructions to change prices.

## Try it offline

From the repository root on Linux:

```sh
python3 -m innpred --profile examples/profile-offline.toml --once
```

The file provider uses fictional sample data and makes no network requests. The profile pins the start date and guest counts to match `examples/market.json`. Look for `examples/forecast.json`, `examples/model.json`, and `examples/audit.json`. For a different horizon, update the profile **and** the matching quote dates and party sizes in the feed. Omit the fixed start date in production to roll the horizon forward.

## Configure your property

- Start with the offline profile for an authorized JSON feed. A trusted Python provider script can also supply the same JSON contract.
- To use permitted public Booking.com pages, start with `examples/profile.toml`. Replace the property URL, search destination, and User-Agent contact placeholders before running it. Discovery needs a permitted, explicit search URL template in addition to the property page; the property page alone does not enumerate the area.
- Point the profile at your room-count JSON or a trusted logistics script and at your authorized history. Without enough usable history, InnPRED uses a bounded prior anchored to observed prices. With no usable comparable prices, it reports `insufficient_data`, not a fabricated price.

Run without `--once` for continuous scheduling and occupancy polling. Use `INNPRED_PROFILE` instead of `--profile` if desired. See [operations](docs/operations.md) for TOML settings, dotenv, daemon, and cron usage; [design](docs/design.md) for the feed and history formats; and [limitations](docs/limitations.md) before acting on a forecast.

The [runtime](docs/architecture.md) is eight worker processes, a plain multiprocessing broker, and a supervisor. Messages are point-to-point through the broker; events are recorded in an mmap ring blotter under `/dev/shm`. The Python runtime uses only the standard library, with no AI, Pi, or jury dependency. Jury is used only for development orchestration and review. An optional [standalone C ABI](docs/c-api.md) provides numeric routines via `ctypes` without depending on Python headers.
