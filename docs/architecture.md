# Runtime architecture

One supervisor starts a plain `multiprocessing` broker and eight workers using the `spawn` context. All senders share one ingress queue. The broker alone dispatches to the addressed recipient's inbox (one each for the supervisor and eight workers). A worker receives only its own inbox; there is no broadcast or direct worker-to-worker queue. Every message is an addressed JSON envelope, and the broker is the only router.

This page is the runtime reference. For profile keys see [operations](operations.md); for feed and model formats see [design](design.md); for the C ABI see [c-api](c-api.md); for failure modes and mitigations see [limitations](limitations.md).

## Workers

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

The supervisor schedules startup and periodic ticks and polls for occupancy changes. It permits one active cycle at a time and suppresses repeated occupancy-triggered work with the same signature. For live `booking_page` providers, a process-safe `RefreshGate` reserves each re-scrape in a persistent state file with a 30-minute minimum. A fresh, error-free snapshot with matching acquisition context and usable quotes may be reused for a new forecast without another scrape; a reused partial snapshot remains partial. Otherwise a too-early `--once` defers and records an audit. File/script providers do not use the gate. Workers report cycle errors to the supervisor and request an audit record. The supervisor checks process health, can restart unexpectedly dead workers up to three times, and sends shutdown messages on SIGINT or SIGTERM. A successful `--once` cycle waits for publication and audit acknowledgement.

Workers cache up to four completed stage responses per cycle (`_REPLAY_LIMIT`). If the same cycle's transport message is delivered again, the worker re-emits the cached responses instead of repeating requests or side effects. This is a per-process cache; a restarted worker falls back to its durable stage checkpoint and any idempotent output or SQLite cycle record.

## Envelopes and broker routing

An envelope is a JSON object with exactly these fields:

| Field | Meaning and validation |
| --- | --- |
| `sender` | Nonempty worker name or `supervisor`; identifies the producer. |
| `recipient` | Addressed inbox name; the broker routes only by this field. |
| `topic` | Stage or control topic, for example `cycle.start` or `audit.record`. |
| `payload` | JSON object with finite numbers (`NaN`/`Infinity` rejected). |
| `cycle_id` | Correlates one forecast cycle; `-` for independent control messages. |
| `message_id` | Stable identity for a cycle/correlation; random for independent control messages. |
| `created_at` | Producer timestamp; regenerated on each send and not part of identity. |
| `attempt` | Positive integer; a retry may advance it. |

`BusClient.send` copies the payload through a JSON round-trip before the queue feeder serializes it. When `cycle_id` is not `-`, or an explicit `correlation_id` is supplied, the message ID is a SHA-256 signature over sender, recipient, topic, cycle_id, correlation ID and payload. Re-sending the same semantic message therefore produces the same stable ID; changing the payload, correlation or attempt changes it.

Routing rules:

- All senders put envelopes on the shared ingress queue. The broker reads only that queue and puts a copy into the single inbox named by `recipient`.
- An unknown recipient is logged as `broker.unknown_recipient`. With the SQLite message journal enabled, its unacknowledged row is retained for a later topology rather than silently discarded.
- A malformed envelope is logged as `broker.invalid` and dropped.
- Duplicate suppression is bounded. Without the SQLite message journal the broker keeps a recent routed-ID set, optionally persisted in `paths.message_dedup_file` (default `message-dedup.sqlite3`) so a broker restart does not forget routed IDs. With the journal, replay deliberately ignores the old routed-ID cache and uses the journal's pending state, because an unacknowledged message must be redelivered even if the broker previously routed it.
- The broker logs `broker.routed`, `broker.duplicate`, `broker.replayed`, `broker.conflicting_id`, `broker.invalid`, `broker.unknown_recipient`, `broker.started` and `broker.stopped` to the shared blotter.

### Message flow

The steady-state pipeline is linear. Control and acknowledgement messages run alongside it.

| Step | Sender → recipient | Topic | Notes |
| --- | --- | --- | --- |
| 1 | supervisor → occupancy | `tick` or `poll` | `tick` forces a cycle; `poll` compares against the accepted baseline. |
| 2 | occupancy → supervisor | `occupancy.changed` / `occupancy.unchanged` | Carries snapshot, signature, event change flag and proposed occupancy cursor. |
| 3 | occupancy → discovery | `cycle.start` | Sent when the supervisor accepts a cycle; carries occupancy, horizon, guests, acquisition policy and optional cached market. |
| 4 | discovery → scraper | `discovery.result` | Candidate properties, coverage and errors. |
| 5 | scraper → normalizer | `scrape.result` | Discovery result plus raw quote result. |
| 6 | normalizer → trainer | `market.snapshot` | One-currency normalized market, coverage and scraping metrics. |
| 7 | trainer → predictor | `model.ready` | Fitted or prior model and the market snapshot. |
| 8 | predictor → publisher | `forecast.ready` | Price trace and diagnostics. |
| 9 | publisher → supervisor | `cycle.done` | Publication status, scraping metrics and acquisition policy. |
| 10 | publisher → auditor | `audit.record` | `cycle.done` audit record with the same metrics and policy. |
| 11 | auditor → supervisor | `cycle.audited` | Confirms the audit record was persisted. |
| 12 | any worker → supervisor | `cycle.error` | Failure detail; the supervisor persists a failure audit. |
| 13 | any non-auditor worker → auditor | `audit.record` | `cycle.error` record for the same cycle. |

When the supervisor reuses a cached acquisition, occupancy sends `market.snapshot` directly to the trainer instead of starting discovery. When the supervisor defers a live refresh, it sends `audit.record` with `event = acquisition.deferred` and does not start a cycle.

### Stage checkpoints

Before dispatching a stage, the pipeline atomically checkpoints its input in a durable stage file next to `paths.cycle_state_file` (`cycle-state.json.stage.json`). The checkpoint names the cycle, recipient, topic and payload. Only linear pipeline stages advance it; the publisher stays replayable until both final acknowledgements arrive.

On a retry the supervisor reloads the checkpoint, verifies that its cycle and recipient are valid, logs `cycle.replay`, and resends from that stage. A worker that restarts without its in-memory response cache therefore repeats only the checkpointed stage, not earlier stages. A stage is idempotent only where its worker, output file or SQLite cycle record recognizes the replay. Exactly-once delivery is not claimed.

## Supervisor lifecycle

1. **Lock.** The supervisor takes an exclusive non-blocking `flock` on `cycle_state_file.lock` (created `O_NOFOLLOW`, mode `0600`). A second supervisor for the same profile fails fast with an error telling the operator to use instance-specific paths.
2. **Recover staged commit.** It calls `recover_batch` on the pending commit manifest, completing any interrupted multi-file write before starting work.
3. **Load state.** It reads `paths.cycle_state_file` (version 1). Invalid state fails the run rather than silently starting fresh. The file holds the active cycle, waiting cycle, last accepted occupancy signature and any deferred `--once` record.
4. **Refresh gate.** For `booking_page`, it constructs a `RefreshGate` from `paths.refresh_state_file` (or a profile-relative `refresh-state.json`) with the configured minimum and a fallback last-scrape reader over the SQLite archive. A too-early `--once` run writes `refresh.deferred` to the blotter and an `acquisition.deferred` audit record, then exits 0.
5. **Topology.** It starts one broker and eight workers. A new topology is created for each generation; all queues belong to that generation.
6. **Schedule.** A startup tick is forced. Later ticks occur at `schedule.forecast_interval_seconds` (default `interval_seconds`); occupancy polls occur at `schedule.poll_seconds`. Forecast scheduling and occupancy polling do not depend on the scrape gate; only a new live acquisition does.
7. **Cycle acceptance.** The supervisor accepts one active cycle and holds at most one waiting cycle. A successful `--once` run waits for `cycle.done` and `cycle.audited`, commits the cycle, and exits with the accumulated status.
8. **Health and restarts.** A dead worker is logged as `worker.restart` and replaced by tearing down the whole generation, because a process can die mid-write and corrupt a multiprocessing queue. The cycle resumes from the last atomic checkpoint. Each worker has a three-restart budget over the supervisor's lifetime; exceeding it fails the run. A broker exit fails the run immediately.
9. **Timeouts.** An occupancy check has 120 seconds. A cycle timeout scales with both fetching stages: `120 + 4 * max_requests * (1 + retry_attempts) * (timeout_seconds + request_delay_seconds + 1)`. A failure audit and a deferred-acquisition audit each have 30 seconds.
10. **Shutdown.** SIGINT/SIGTERM trigger a graceful stop. Producers are asked to shut down first and the auditor last, so final records can still be persisted. Remaining processes are terminated, then killed if needed.

The supervisor's active cycle, pending cycle, last accepted occupancy signature and deferred-acquisition record are persisted atomically in `paths.cycle_state_file`. A supervisor restart therefore resumes the same cycle from its last stage. A broker restart reloads its bounded duplicate filter from `paths.message_dedup_file` instead of forgetting routed IDs.

## Persistence files and recovery semantics

| Path key / default | Contents | Recovery semantics |
| --- | --- | --- |
| `paths.cycle_state_file` (`cycle-state.json`) | Supervisor active/waiting cycle, last signature, deferred record. | Atomic replace. Invalid content fails the run. Sibling `.lock` enforces one supervisor. Sibling `.stage.json` is the last dispatched stage. Sibling `.accept.json` is the occupancy-cursor acceptance intent. |
| `paths.cycle_commit_file` (`cycle-commit.json`) | Self-contained record of forecast, model, audit, archived market snapshot and digests. | Written through a recoverable write-ahead manifest (`cycle-commit.json.pending.json`). `--verify`/`--repair` use it as an authority. |
| `paths.message_dedup_file` (`message-dedup.sqlite3`) | Recently routed broker message IDs. | Optional. An unreadable database degrades to the in-memory window for that run; it never kills the broker. Bounded by count, not time. |
| `paths.message_journal_file` (optional) | Accepted ingress and unacknowledged inbox messages. | Replayed to recipients on broker start. Count-bounded acknowledgement tombstones; pending rows are never pruned. Conflicting stable IDs are rejected. |
| `paths.event_journal_file` (`events.jsonl`) | Durable JSONL mirror of every blotter append. | Rotated by size (`.1` newest, larger numbers older), fsynced per append. Partial final lines are ignored on read. Write failures are logged, not fatal. |
| `paths.blotter_dir` (`/dev/shm/innpred`) | Fixed-size mmap ring plus lock file. | Fast bounded diagnostic window. Lost at reboot on tmpfs; wraps and overwrites oldest slots. Not a queue. |
| `paths.market_cache_file` (`market-cache.sqlite3`) | Immutable cycles, observations, provenance, coverage and registry. | Transactional per cycle. Identical replay is a no-op; conflicting replay fails. Optional whole-cycle age pruning. |
| `paths.canonical_output_db` (optional) | Canonical cycle record committed with the market snapshot. | One SQLite transaction for row and snapshot. JSON files remain projections. Verify/repair can rebuild projections from it. |
| `paths.occupancy_events_file` + `paths.occupancy_events_cursor_file` (optional) | External occupancy JSONL and a read cursor. | Cursor commits only after cycle acceptance. Retained rotations are read oldest first; oversized lines are counted and discarded. |
| `paths.refresh_state_file` (`refresh-state.json`) + `.lock` (live only) | Last live acquisition epoch and cycle. | Recovered from the lock marker, then the SQLite archive; unverifiable evidence fails closed. |
| `paths.output_file`, `paths.model_file`, `paths.audit_file` | Forecast, model and audit JSON. | Written by their workers, then staged together at cycle acceptance. `--verify` detects drift; `--repair` restores from a validated record. |
| `paths.audit_backup_dir` (optional) | Pre-prune audit and journal copies. | Bounded generations; only used when configured. Not an external backup plan. |

## Blotter vs. durable event journal

Broker and workers append diagnostic events to a fixed-size mmap ring, normally under `/dev/shm/innpred`. Separate `fcntl.flock` locking serializes writers; records have sequence positions and CRC checks. The directory must be owned by the current user with mode `0700`; the ring file is `0600`, a regular single-link file, and symlinks are refused. Appends overwrite the oldest slots on wraparound, oversized records are truncated to a bounded preview, and corrupt slots are skipped. The blotter is not a queue and is lost at reboot on tmpfs.

Every append is therefore mirrored to a durable, size-bounded rotating JSONL journal (`paths.event_journal_file`) outside the ring, with its own lock and `fsync`. The journal rotates when the next line would exceed `event_journal_max_bytes`; it keeps at most `event_journal_files` generations. An oversized record is replaced by a bounded marker. Journal writes that fail are recorded as `journal.write_failed` events rather than aborting a cycle, so the loss of durable history is itself visible. Evidently private keys are redacted before either log is written; redaction is best-effort, not a privacy guarantee.

The auditor adds deduplicated records to the audit document's `records` array and atomically replaces the document; optional age-based retention and audit backups are configured separately. Retention keeps records with unknown dates and prunes only dated records older than the cutoff. Neither retention nor backups is a substitute for an external backup plan.

## Optional SQLite message journal

`paths.message_journal_file` adds SQLite-backed enqueue, acknowledgement and replay for accepted envelopes; the multiprocessing queues themselves remain in memory. The journal uses WAL mode, `synchronous=FULL` and a 30-second busy timeout.

- **Enqueue is acceptance.** A sender's database commit, not the asynchronous queue feeder, is the acceptance point. The broker also enqueues every ingress message before routing it.
- **Stable IDs.** The primary key is `message_id`. An identical re-send is ignored and reported as `message.repeated`; a re-send whose semantic fields differ but whose stable ID matches raises `conflicting envelope for stable message ID`. The broker logs `broker.conflicting_id` and drops that ingress copy; the original row remains.
- **Acknowledgement.** Only the addressed recipient can acknowledge, and only once. Acknowledgement is recorded after the recipient has handled the message and persisted required successor messages.
- **Replay.** On broker start, every unacknowledged row is put into its recipient's inbox and logged as `broker.replayed`. Replay intentionally ignores the routed-ID dedup cache.
- **Tombstone limit.** The newest `paths.message_journal_tombstone_limit` acknowledgements (default 8192, range 1–1,000,000) are retained by acknowledgement sequence, not by age. Older acknowledged IDs are pruned and can be accepted again, so an old stable ID may run again. Pending messages are never pruned and can grow without bound.
- **Repeated sends.** A sender interrupted around enqueue may not know whether acceptance committed. Side effects and acknowledgements are not atomic, so work may repeat.

Exactly-once delivery is not claimed. A retried stage is idempotent only where its worker, output file or SQLite cycle recognizes the replay.

## Optional occupancy JSONL journal

When both `paths.occupancy_events_file` and `paths.occupancy_events_cursor_file` are set, the occupancy worker reads an operator-written JSONL journal in addition to the room-count file or logistics hook. This can detect a recorded reversal between polls.

- **Rotations.** Numbered rotations are read oldest first: `.N` … `.1`, then the active file. First use starts at the active file so arbitrary historical rotations are not replayed. The cursor stores device, inode, offset, a 256-byte anchor hash, a `discarding` flag and cumulative `oversized_lines`.
- **Deletion.** If the cursor's file is gone, retained rotations may still hold unread later data and are read from the oldest retained file. A file deleted before it is read cannot be recovered.
- **Copy-truncate.** A rewrite matching the saved anchor is indistinguishable from an append and cannot be detected. A changed anchor causes a re-read from the start of that file.
- **Oversized and malformed lines.** A line longer than `occupancy_events_max_line_bytes` (default 1 MiB) increments the cumulative `oversized_lines` count and is discarded. If the oversized line spans polls, the `discarding` flag carries across. Malformed JSON, invalid timestamps, future timestamps and non-object records are discarded. A partial line in the active file remains pending; an incomplete line at a rotated file's end is discarded because it cannot cross files.
- **Budget.** A total read budget (`max_bytes`) bounds work across rotations. An unreadable retained rotation prevents cursor advancement rather than skipping it.
- **Acceptance intent.** No cursor is persisted until `commit_cursor` is called after cycle acceptance. The supervisor first writes a durable acceptance intent (`cycle-state.json.accept.json`), then commits output, then commits the cursor. On startup it completes a cursor whose same-cycle output commit is already durable and whose commit verifies. A crash before output acceptance replays the cycle; a crash between independent commits leaves temporary uncertainty.

## Refresh gate and fallback reservation evidence

`RefreshGate` reserves live `booking_page` acquisitions on a wall-clock epoch timeline shared by daemon, cron and occupancy-triggered cycles. `due()` is non-mutating; `claim(cycle_id)` atomically records the reservation in the state file and rewrites the lock marker in place. The minimum is 30 minutes (`1800` seconds).

Reservation history is kept in three places:

1. The primary state file (`last_scrape_at`, `cycle_id`, `refresh_interval_seconds`, `updated_at`).
2. The lock-file marker (`initialized <epoch> <cycle>`), which survives deletion of the state file alone.
3. A caller-supplied fallback reader. In the supervisor this reads the newest `cycles.created_at` from the SQLite archive.

Recovery is conservative. A first run with no state and no marker is permitted. A missing or invalid state with a valid marker uses the marker (`recovery_source = lock_marker`); otherwise the archive fallback is used (`recovery_source = archive`). If neither yields evidence, the decision is `blocked` with `missing_state`, `invalid_state` or `state_error`. A recorded reservation in the future yields `clock_rollback` and defers until the reservation plus the minimum. Inside the interval the decision is `deferred` with `cooldown` and a retry delay. `authorization_confirmed` is carried as an operator declaration, not a grant. Deleting the state, its lock and the archive destroys the history.

## Canonical output store, commit, verify and repair

Forecast, model and audit JSON are written by their own workers. At the end of an audited cycle the supervisor stages all of them plus a self-contained `paths.cycle_commit_file` through one recoverable write-ahead manifest (`atomic_batch`/`recover_batch`). Every staged file and the manifest are durable before the first rename; a crash is completed on the next run. Individual renames are not atomic as a group.

With `paths.canonical_output_db` configured, the cycle record and market snapshot are committed together in that SQLite store first, and the JSON and independent cache files are projections. Without it, the validated commit record remains the authority.

`--verify` checks the projections and archived snapshot against a validated record. With the canonical store it also checks the canonical row and market projection. It reports:

| Status | Meaning |
| --- | --- |
| `ok` | The selected authority and all projections match. |
| `drift` | A validated authority exists but one or more projections or the market archive differ. `mismatched` names them. |
| `missing` | No usable authority or commit record exists. |
| `invalid` | A record exists but is malformed, fails its digests, or cannot be read. |
| `conflict` | A valid canonical row and a valid commit copy disagree; neither may overwrite the other. |

`--repair` rebuilds drift from one validated record. It restores the canonical row, canonical market projection, independent market archive, forecast, model, audit and commit copy as needed, then re-verifies. It refuses independently valid conflicting authorities and cannot restore data without a usable record. Corrupt SQLite may require operator recovery. This makes recoverable torn cross-file state detectable; it is not a single ACID transaction across files, databases, cursor and side effects. Readers may observe intermediate generations, and another repair may be necessary after a crash.

## Policy, coverage and scraping metrics

Transport policy state originates in `PublicHTTP.policy_state()` and is copied through provider coverage into normalized per-night coverage, scraping metrics and audit. The flat evidence keys are defined once in `innpred/sources.py` (`POLICY_EVIDENCE_KEYS`):

`status`, `reason`, `allowed`, `authorization_confirmed`, `live_evidence_level`, `robots_verified`, `robots_rule`, `robots_user_agent`, `robots_matched_agents`, `crawl_delay`, `retry_after_header`, `retry_after_seconds`.

Propagation path:

1. `PublicHTTP` records authorization attestation, declared evidence level, robots verification and matching rule/agents, crawl-delay, and the last raw and parsed Retry-After response.
2. Discovery and quote coverage carry an `http` block with those fields plus request count, budget, budget-exhausted flag and blocked state.
3. `normalize_market` copies the flat evidence keys into each `coverage.per_night[day]` entry, alongside eligible/observed/priced/unavailable/unknown counts, rejected offers, request failures and budget omissions.
4. The normalizer derives `market.acquisition_policy` from quote transport evidence, falling back to error codes or the cycle's starting policy.
5. `_scraping_metrics` builds `market.scraping_metrics`: requests, request budget, budget exhausted, response categories, extraction yield (`properties`, `quotes`), parser failures, cache hits/misses, stale observations, rejected quotes, acquisition duration, policy decisions, the flat policy evidence and per-night coverage.
6. The publisher copies metrics and policy into `cycle.done` for the supervisor and `audit.record` for the auditor; the normalizer and supervisor also append `scraping.metrics` and `scraping.summary` blotter events.

Offline file/script providers use conservative synthetic defaults: `authorization_confirmed = false`, `live_evidence_level = synthetic_only`, no robots verification, and no Retry-After. These are observed counters and declarations, not a census or a guarantee that every failure category is counted, and none of them proves permission or live compatibility.

## Failure and recovery

| Failure | Immediate effect | Recovery and remaining limit |
| --- | --- | --- |
| Worker exits unexpectedly | Generation is torn down; queues may be corrupt. | Supervisor replays from the last stage checkpoint and resends interrupted occupancy work. Three restarts per worker; then the run fails. |
| Broker exits | No routing is possible. | Run fails. The next supervisor start replays unacknowledged journal rows and reloads the persisted dedup window. |
| Supervisor exits mid-cycle | Active cycle is durable in `cycle-state.json`. | Next start resumes the same cycle from `.stage.json`. A crash before the first send is handled by the attempt counter. |
| Torn forecast/model/audit/commit write | Files may belong to different generations. | `recover_batch` completes the pending manifest at startup; `--verify`/`--repair` detect and restore drift. Not one ACID transaction. |
| Refresh state lost | Gate cannot read the primary reservation. | Lock marker, then SQLite archive, enforce the floor. Losing all three allows an early scrape. |
| Blotter ring lost or wrapped | Old diagnostic events are gone. | Durable rotating journal retains bounded history. Journal write failures are reported, not fatal. |
| Message journal conflict | A stable ID carries different semantics. | Broker logs `broker.conflicting_id` and drops the copy; the original remains. Sender-side conflict raises. |
| Acknowledged ID evicted | Tombstone no longer suppresses the ID. | The old stable ID may be accepted and work may repeat. Pending rows are never pruned. |
| Crash around occupancy cursor commit | Output and cursor may disagree. | Acceptance intent completes the cursor after a verified commit. Independent commits can still repeat work. |
| Canonical row and commit copy disagree | Two valid authorities. | Verify/repair report `conflict` and refuse to choose. Operator must resolve. |
| Corrupt SQLite archive | Cycle or canonical rows unreadable. | Verify reports `invalid`; repair cannot reconstruct without a usable record. Restore from backup. |

See [limitations](limitations.md) for operator-facing caveats and [operations](operations.md) for configuration and runbook commands.
