# Runtime architecture

One supervisor starts a plain `multiprocessing` broker and eight workers using the `spawn` context. All senders share one ingress queue. The broker alone dispatches to the addressed recipient's inbox (one each for the supervisor and eight workers). A worker receives only its own inbox; there is no broadcast or direct worker-to-worker queue.

| Worker | Responsibility |
| --- | --- |
| `occupancy` | Read room counts on `poll`/`tick`; notify the supervisor with `occupancy.changed` or `occupancy.unchanged` and send `cycle.start` to discovery when asked to start a cycle. |
| `discovery` | Find and filter candidate properties; send `discovery.result` to the scraper. |
| `scraper` | Gather per-night quotes for the requested dates and guests; send `scrape.result` to the normalizer. |
| `normalizer` | Validate and deduplicate quotes, choose a single currency, and send `market.snapshot` to the trainer. |
| `trainer` | Read authorized history, fit or select the prior model, persist it, and send `model.ready` to the predictor. |
| `predictor` | Build the price trace and its diagnostics; send `forecast.ready` to the publisher. |
| `publisher` | Atomically publish forecast JSON, send `cycle.done` to the supervisor and `audit.record` to the auditor. |
| `auditor` | Persist cycle audit records as JSON and send `cycle.audited` to the supervisor. |

The supervisor schedules startup and periodic ticks and polls for occupancy changes. It permits one active cycle at a time and suppresses repeated occupancy-triggered work with the same signature; scheduled ticks can refresh unchanged counts. For live `booking_page` providers, a process-safe `RefreshGate` reserves each re-scrape in a persistent state file with a 30-minute minimum; `--once` defers without starting workers when the cooldown has not elapsed, and occupancy triggers cannot bypass it. File/script providers remain offline and do not use the gate. Workers report cycle errors to the supervisor and request an audit record. The supervisor checks process health, can restart unexpectedly dead workers up to three times, and sends shutdown messages on SIGINT or SIGTERM. A successful `--once` cycle waits for publication and audit acknowledgement.

Envelopes carry cycle and message IDs to correlate work and suppress duplicates. Before dispatching a stage, the pipeline atomically checkpoints its input in a private temporary directory under the blotter directory. An unexpected worker exit triggers replacement of the broker and queues because a process can die mid-write. The supervisor preserves the cycle ID, resumes from the last checkpoint, and resends any interrupted occupancy check as a fresh tick or poll. Each failed worker has a three-restart budget over the supervisor's lifetime; a broker exit or exhausted budget fails the run. The stage checkpoint is for worker recovery, not for resuming after supervisor exit or reboot. The broker's duplicate cache is bounded and in memory; these mechanisms do not amount to transactional or exactly-once delivery.

## Blotter vs. audit

Broker and workers append diagnostic events to a fixed-size mmap ring, normally under `/dev/shm/innpred`. Separate `fcntl.flock` locking serializes writers; records have sequence positions and CRC checks. Appends overwrite the oldest slots on wraparound, oversized records are truncated, and corrupt slots are skipped. The blotter is not a queue or a replay journal and is lost at reboot on tmpfs. Keep the configured model, forecast, and audit JSON on a persistent filesystem. The auditor adds deduplicated records to the audit document's `records` array and atomically replaces the document; plan retention for this growing file. Audit, model, and forecast writes are separate, not a cross-file transaction. See [limitations](limitations.md) for failure modes.
