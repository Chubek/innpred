# Operations and profile contract

`examples/profile.toml` documents every setting. `[source].url` must be an HTTPS booking.com or www.booking.com property page. `[forecast].nights` is the number of future nights and `[forecast].guests` is the requested party size. The optional occupancy `guests` count is informational and is not the same value. The CLI flag `--once` runs one cycle for cron.

Occupancy JSON (or trusted script stdout) must be one JSON object with integer `reservations`, `occupied_rooms`, and `empty_rooms` fields (nonnegative); `guests` is optional. On change beyond a nonzero threshold, either upward or downward, a cycle starts. A threshold of zero disables that field. All three thresholds default to 1. The hourly forced tick runs regardless of changes. Polling captures changes since the last poll, not every transient event. If you need an event ledger, integrate a durable queue.

Profile script example: `profiles/logistics_example.py`. Enable it with `logistics_script = "../profiles/logistics_example.py"` in `[paths]`. It runs under the current Python interpreter with working directory set to the profile's directory; it must print a JSON occupancy object to stdout within 30 seconds. Only install scripts you trust: these are executed as code. If you use the example profile, copy `examples/occupancy.json` and update counts there.

```sh
export INNPRED_PROFILE=/absolute/path/to/profile.toml
export INNPRED_PIDFILE=/tmp/innpred.pid
export INNPRED_LOGFILE=/tmp/innpred.log
bin/run.sh                     # foreground; Ctrl-C to stop
bin/daemon.sh start            # background, stop with bin/daemon.sh stop
bin/cron.sh                    # single run; uses flock to avoid overlaps
```

Crontab example (use absolute paths and an installed environment):

```cron
INNPRED_PROFILE=/srv/innpred/profile.toml
0 * * * * cd /srv/innpred && /srv/innpred/bin/cron.sh >> /srv/innpred/cron.log 2>&1
```

**Do not run daemon and cron concurrently.** Cron runs once hourly; it does not detect between-run occupancy changes. Daemon does both 5-second occupancy polling and hourly forced cycles. The `bin/` scripts assume `python3` is on `PATH` (activate a venv or install the package); `cron.sh` needs Linux `flock`. `/dev/shm` is Linux tmpfs and is cleared on restart. For other platforms, set `[paths].blotter_dir` to another writable directory. The PID script is a minimal convenience wrapper; for production use a service manager (systemd) with restart policy and sandboxing. The publisher output is persistent, but the blotter is not.

Scrape errors on individual candidates are recorded under `scrape.errors`; source-page or occupancy errors are reported to stderr. In daemon mode the next tick/change can retry. Keep contact details in the User-Agent and use conservative `max_pages` and delay. Avoid storing credentials, guest identities, or private data in scripts/outputs. Do not treat a missing offer as an empty room.
