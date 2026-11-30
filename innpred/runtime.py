"""Supervise the brokered worker pipeline and serialize forecast cycles."""
from __future__ import annotations

import fcntl
import multiprocessing as mp
import os
import signal
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from .blotter import Blotter
from .config import Config
from .messaging import BusClient, broker_main
from .refresh import AcquisitionPolicyState, RefreshGate
from .util import atomic_json, horizon_dates, read_json, signature
from .workers import WORKERS, _fresh_market, _now, _scraping_metrics, worker_main

_RESTART_LIMIT = 3
_SHUTDOWN_SECONDS = 3.0
_OCCUPANCY_TIMEOUT = 120.0
_FAILURE_AUDIT_TIMEOUT = 30.0
_SUPERVISOR_STATE_VERSION = 1


@contextmanager
def _supervisor_lock(state_file: Path) -> Iterator[None]:
    """Fail fast when a second supervisor would share this profile's state."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_file.with_name(state_file.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"another supervisor holds {lock_path}; use instance-specific paths") from exc
        yield
    finally:
        os.close(fd)  # releases the lock


def _serialize_cycle(cycle: _Cycle | None) -> dict | None:
    if cycle is None:
        return None
    return {"cycle_id": cycle.cycle_id, "payload": cycle.payload,
            "occupancy_signature": cycle.occupancy_signature, "attempt": cycle.attempt,
            "done": cycle.done, "audited": cycle.audited, "claimed": cycle.claimed}


def _restore_cycle(value: object) -> _Cycle | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("invalid supervisor cycle state")
    try:
        payload = value["payload"]
        if not isinstance(payload, dict) or not isinstance(value["cycle_id"], str) \
                or not isinstance(value["occupancy_signature"], str):
            raise ValueError
        cycle = _Cycle(value["cycle_id"], payload, value["occupancy_signature"])
        cycle.attempt = int(value.get("attempt", 0))
        cycle.done = bool(value.get("done", False))
        cycle.audited = bool(value.get("audited", False))
        cycle.claimed = bool(value.get("claimed", False))
        return cycle
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("invalid supervisor cycle state") from exc


def _save_state(path: Path, *, active: _Cycle | None, waiting: _Cycle | None,
                last_signature: str | None, deferred_once: str | None, deferred_record: dict) -> None:
    atomic_json(path, {"version": _SUPERVISOR_STATE_VERSION, "saved_at": _now(),
                       "active": _serialize_cycle(active), "waiting": _serialize_cycle(waiting),
                       "last_signature": last_signature, "deferred_once": deferred_once,
                       "deferred_record": deferred_record})


def _load_state(path: Path) -> dict:
    try:
        state = read_json(path)
        if state.get("version") != _SUPERVISOR_STATE_VERSION:
            return {}
        _restore_cycle(state.get("active"))
        _restore_cycle(state.get("waiting"))
        return state
    except (FileNotFoundError, ValueError, TypeError, OSError):
        return {}


def _clear_state(path: Path, checkpoint: Path) -> None:
    path.unlink(missing_ok=True)
    checkpoint.unlink(missing_ok=True)


class _Topology:
    """Own one generation of processes and queues; only the broker routes messages."""

    def __init__(self, config: Config) -> None:
        journal = {
            "journal_path": getattr(config, "event_journal_file", None),
            "journal_max_bytes": getattr(config, "event_journal_max_bytes", 0),
            "journal_files": getattr(config, "event_journal_files", 0),
        }
        blotter = Blotter(config.blotter_dir, **journal)
        self.ctx = mp.get_context("spawn")
        self.ingress = self.ctx.Queue()
        self.inboxes = {name: self.ctx.Queue() for name in (*WORKERS, "supervisor")}
        self.stop_event = self.ctx.Event()
        self.bus = BusClient("supervisor", self.ingress, self.inboxes["supervisor"], blotter,
                             getattr(config, "message_journal_file", None),
                             tombstone_limit=getattr(config, "message_journal_tombstone_limit", 8192))
        self.router = self.ctx.Process(
            name="broker", target=broker_main,
            args=(self.ingress, self.inboxes, config.blotter_dir, self.stop_event),
            kwargs={**journal, "dedup_path": getattr(config, "message_dedup_file", None),
                    "message_journal_file": getattr(config, "message_journal_file", None),
                    "tombstone_limit": getattr(config, "message_journal_tombstone_limit", 8192)},
        )
        self.workers = {
            name: self.ctx.Process(name=name, target=worker_main,
                                   args=(name, self.inboxes[name], self.ingress,
                                         config, config.blotter_dir))
            for name in WORKERS
        }

    def start(self) -> None:
        self.router.start()
        for process in self.workers.values():
            process.start()

    @staticmethod
    def _stop(processes: list[mp.Process]) -> None:
        started = [process for process in processes if process.pid is not None]
        deadline = time.monotonic() + _SHUTDOWN_SECONDS
        for process in started:
            process.join(max(0.0, deadline - time.monotonic()))
        remaining = [process for process in started if process.is_alive()]
        for process in remaining:
            process.terminate()
        deadline = time.monotonic() + 1.0
        for process in remaining:
            process.join(max(0.0, deadline - time.monotonic()))
        for process in remaining:
            if process.is_alive():
                process.kill()
                process.join()
        for process in processes:
            process.close()

    def _stop_workers(self, workers: dict[str, mp.Process]) -> None:
        try:
            if self.router.is_alive():
                for name, process in workers.items():
                    if process.is_alive():
                        self.bus.send(name, "shutdown", {})
        finally:
            self._stop(list(workers.values()))

    def close(self) -> None:
        try:
            self._stop_workers({name: process for name, process in self.workers.items()
                                if name != "auditor"})
        finally:
            # Producers exit first, so the auditor can persist their final records.
            try:
                self._stop_workers({"auditor": self.workers["auditor"]})
            finally:
                self.stop_event.set()
                try:
                    self._stop([self.router])
                finally:
                    try:
                        self.bus.close()
                    finally:
                        for channel in (self.ingress, *self.inboxes.values()):
                            channel.cancel_join_thread()
                            channel.close()


@dataclass
class _OccupancyCheck:
    cycle_id: str
    forced: bool
    started: float
    failed_at: float | None = None
    failure: dict | None = None


@dataclass
class _Cycle:
    cycle_id: str
    payload: dict
    occupancy_signature: str
    started: float = 0.0
    attempt: int = 0
    done: bool = False
    audited: bool = False
    claimed: bool = False
    failed_at: float | None = None
    failure: dict | None = None

    def start(self, bus: BusClient, checkpoint: Path) -> None:
        if self.attempt:
            stage = read_json(checkpoint)
            if (stage.get("cycle_id") != self.cycle_id or stage.get("recipient") not in WORKERS[:-1]
                    or not isinstance(stage.get("topic"), str) or not isinstance(stage.get("payload"), dict)):
                raise ValueError(f"invalid checkpoint for cycle {self.cycle_id}")
            bus.note("cycle.replay", self.cycle_id, status="retry",
                     detail={"worker": stage["recipient"], "topic": stage["topic"], "attempt": self.attempt + 1})
        else:
            stage = {"cycle_id": self.cycle_id, "recipient": "occupancy", "topic": "cycle.start",
                     "payload": self.payload}
            atomic_json(checkpoint, stage)
        self.started = time.monotonic()
        self.attempt += 1
        self.done = self.audited = False
        bus.send(stage["recipient"], stage["topic"],
                 {**stage["payload"], "attempt": self.attempt, "_checkpoint": str(checkpoint)}, self.cycle_id)


def _state_file(config: Config) -> Path:
    return config.cycle_state_file or config.audit_file.with_name("cycle-state.json")


def _report(message: str) -> None:
    print(f"innpred: {message}", file=sys.stderr)


def run(config: Config) -> int:
    """Run scheduled/occupancy cycles, or await one audited cycle."""
    stop_at: float | None = None

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stop_at
        if stop_at is None:
            stop_at = time.monotonic() + _SHUTDOWN_SECONDS

    previous = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, stop)
        with _supervisor_lock(_state_file(config)):
            from .commit import pending_manifest
            from .util import recover_batch

            recover_batch(pending_manifest(config))
            gate = None
            if config.provider == "booking_page":
                state = config.refresh_state_file or config.profile.parent / "refresh-state.json"
                from inspect import signature as callable_signature

                gate_options = {"fallback_last_scrape": _cache_last_scrape(config)}
                # W11 adds this evidence argument; tolerate older deployments.
                if "authorization_confirmed" in callable_signature(RefreshGate).parameters:
                    gate_options["authorization_confirmed"] = getattr(config, "authorization_confirmed", False)
                gate = RefreshGate(state, config.refresh_interval_seconds, **gate_options)
                if config.once:
                    decision = gate.due()
                    horizon = horizon_dates(config.start_date, config.nights)
                    if not decision.allowed and _fresh_market(config, horizon, list(config.guest_counts)) is None:
                        policy = decision.policy_state().as_dict()
                        # No worker topology is needed, but the deferral remains durable and visible.
                        from .messaging import Envelope
                        from .workers import _audit

                        cycle_id = uuid4().hex
                        config.blotter_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        blotter = Blotter(config.blotter_dir,
                                          journal_path=getattr(config, "event_journal_file", None),
                                          journal_max_bytes=getattr(config, "event_journal_max_bytes", 0),
                                          journal_files=getattr(config, "event_journal_files", 0))
                        try:
                            blotter.append({"sender": "supervisor", "event": "refresh.deferred",
                                            "cycle_id": cycle_id, "status": policy["status"],
                                            "created_at": _now(), "detail": policy})
                        finally:
                            blotter.close()
                        _audit(config, Envelope("supervisor", "auditor", "audit.record", {
                            "event": "acquisition.deferred", "status": policy["status"],
                            "acquisition_policy": policy,
                            "scraping_metrics": {"cache_hits": 0, "cache_misses": 1},
                        }, cycle_id, uuid4().hex, _now()))
                        _report(f"live refresh deferred for {decision.retry_after:.0f}s "
                                f"(minimum {config.refresh_interval_seconds}s)")
                        return 0
            return _supervise(config, lambda: stop_at, gate)
    except (OSError, OverflowError, RuntimeError, ValueError) as exc:
        _report(str(exc))
        return 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _cache_last_scrape(config: Config) -> Callable[[], float | None]:
    """Secondary evidence of the last acquisition when the gate state is lost."""
    def read() -> float | None:
        from .cache import MarketCache
        from .provider import parse_timestamp

        path = config.market_cache_file
        if path is None or not Path(path).is_file():
            return None
        try:
            with MarketCache(path) as cache:
                row = cache.connection.execute(
                    "SELECT created_at FROM cycles ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
            return parse_timestamp(row[0]).timestamp() if row else None
        except (ValueError, OSError, KeyError, TypeError):
            return None
    return read


def _accept_cycle(config: Config, cycle: _Cycle) -> None:
    """Record intent, commit output, then advance the event cursor.

    A durable intent lets startup finish the cursor after output acceptance
    without rerunning workers. A crash before output acceptance still replays
    the cycle; a crash between independent commits leaves temporary uncertainty.
    Side effects, broker acknowledgements, output and cursor are not one ACID
    transaction and may repeat; this is not exactly-once delivery.
    """
    from .commit import commit_cycle
    from .occupancy import _valid_cursor, commit_cursor

    cursor = cycle.payload.get("occupancy_cursor")
    cursor_file = getattr(config, "occupancy_events_cursor_file", None)
    state_file = _state_file(config) if cursor is not None and cursor_file is not None else None
    intent = state_file.with_name(state_file.name + ".accept.json") if state_file is not None else None
    if intent is not None:
        if not _valid_cursor(cursor):
            raise ValueError("invalid occupancy event cursor")
        atomic_json(intent, {"version": 1, "cycle_id": cycle.cycle_id, "cursor": cursor})
    commit_cycle(config, cycle.cycle_id)
    if intent is not None:
        if not commit_cursor(cursor_file, cursor):
            raise OSError("occupancy event cursor commit failed")


def _recover_acceptance(config: Config, active: _Cycle | None) -> bool:
    """Complete a cursor whose same-cycle output commit is already durable."""
    from .commit import _commit_file
    from .occupancy import commit_cursor

    state_file = _state_file(config)
    intent = state_file.with_name(state_file.name + ".accept.json")
    try:
        record = read_json(intent)
    except FileNotFoundError:
        return False
    if active is None:
        # State was durably cleared after the cursor was committed.
        intent.unlink(missing_ok=True)
        return False
    if record.get("version") != 1 or not isinstance(record.get("cycle_id"), str):
        raise ValueError("invalid cycle acceptance intent")
    if record["cycle_id"] != active.cycle_id:
        # The preceding cycle's state was saved before unlinking its intent.
        intent.unlink(missing_ok=True)
        return False
    if record.get("cursor") != active.payload.get("occupancy_cursor"):
        raise ValueError("invalid cycle acceptance intent")
    try:
        committed = read_json(_commit_file(config))
    except FileNotFoundError:
        return False
    if committed.get("cycle_id") != active.cycle_id:
        return False
    from .commit import verify_cycle_commit
    if verify_cycle_commit(config).get("status") != "ok":
        return False
    cursor_file = getattr(config, "occupancy_events_cursor_file", None)
    if cursor_file is None or not commit_cursor(cursor_file, record["cursor"]):
        raise OSError("occupancy event cursor recovery failed")
    return True


def _supervise(config: Config, stop_deadline: Callable[[], float | None],
               gate: RefreshGate | None) -> int:
    config.blotter_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_file = _state_file(config)
    checkpoint = state_file.with_name(state_file.name + ".stage.json")
    return _run_topologies(config, stop_deadline, checkpoint, state_file, gate)


def _run_topologies(config: Config, stop_deadline: Callable[[], float | None],
                    checkpoint: Path, state_file: Path, gate: RefreshGate | None) -> int:
    restarts = dict.fromkeys(WORKERS, 0)
    next_tick = next_poll = time.monotonic()
    saved = _load_state(state_file)
    if state_file.exists() and not saved:
        raise ValueError(f"invalid supervisor state: {state_file}")
    active: _Cycle | None = _restore_cycle(saved.get("active"))
    waiting: _Cycle | None = _restore_cycle(saved.get("waiting"))
    startup_pending = active is None and waiting is None
    last_signature: str | None = saved.get("last_signature")
    baseline: dict | None = active.payload.get("occupancy") if active else None
    if _recover_acceptance(config, active):
        last_signature = active.occupancy_signature
        baseline = active.payload["occupancy"]
        active = None
        if waiting is None and saved.get("deferred_once") is None:
            _clear_state(state_file, checkpoint)
        else:
            _save_state(state_file, active=None, waiting=waiting, last_signature=last_signature,
                        deferred_once=saved.get("deferred_once"), deferred_record=saved.get("deferred_record") or {})
        state_file.with_name(state_file.name + ".accept.json").unlink(missing_ok=True)
        if config.once:
            return 0
    check: _OccupancyCheck | None = None
    status = 0
    deferred_once: str | None = saved.get("deferred_once")
    deferred_started = time.monotonic() if deferred_once else 0.0
    deferred_record: dict = saved.get("deferred_record") or {}

    def persist() -> None:
        """Durably record the supervisor's in-flight cycle between generations."""
        if active is None and waiting is None and deferred_once is None:
            _clear_state(state_file, checkpoint)
        else:
            _save_state(state_file, active=active, waiting=waiting, last_signature=last_signature,
                        deferred_once=deferred_once, deferred_record=deferred_record)

    # Two fetching stages each have a request budget; allow for retries and pacing.
    cycle_timeout = 120.0 + 4 * config.max_requests * (1 + config.retry_attempts) * (
        config.timeout_seconds + config.request_delay_seconds + 1.0
    )

    while stop_deadline() is None:
        topology = _Topology(config)
        try:
            topology.start()
            bus = topology.bus
            if stop_deadline() is None:
                for pending in (active, check):
                    if pending is not None and pending.failure is not None:
                        bus.send("auditor", "audit.record", {**pending.failure, "event": "cycle.error", "status": "error"},
                                 pending.cycle_id)
                if active is not None and active.failure is None:
                    # A crash can occur after the cycle state was saved but
                    # before its first send. Resume from the persisted stage.
                    if active.attempt == 0:
                        active.attempt = 1
                    active.start(bus, checkpoint)
                    persist()
                if deferred_once is not None:
                    # The old generation may have died before persisting this record.
                    bus.send("auditor", "audit.record", deferred_record, deferred_once)
            while True:
                now = time.monotonic()
                stop_at = stop_deadline()
                if stop_at is not None and (active is None or now >= stop_at):
                    return 1 if config.once else status
                if not topology.router.is_alive():
                    _report(f"broker exited unexpectedly (exit code {topology.router.exitcode})")
                    return 1
                dead = [name for name, process in topology.workers.items()
                        if not process.is_alive()]
                if dead:
                    if stop_at is not None:
                        return 1
                    for name in dead:
                        restarts[name] += 1
                        if restarts[name] > _RESTART_LIMIT:
                            _report(f"{name} exceeded its restart limit")
                            return 1
                        exitcode = topology.workers[name].exitcode
                        _report(f"{name} exited unexpectedly (exit code {exitcode}); "
                                f"restart {restarts[name]}/{_RESTART_LIMIT}")
                        bus.note("worker.restart", active.cycle_id if active else "-", status="retry",
                                 detail={"worker": name, "exitcode": exitcode, "restart": restarts[name]})
                    if check is not None and check.failure is None:
                        if check.forced:
                            next_tick = now
                        next_poll = now
                        check = None
                    # A dead worker can corrupt a multiprocessing queue mid-write.
                    # Tear down the entire generation before using its last atomic
                    # stage checkpoint; no old workers may write to it after replay.
                    break
                if deferred_once is not None and now - deferred_started >= _FAILURE_AUDIT_TIMEOUT:
                    _report(f"deferred acquisition audit for {deferred_once} timed out")
                    return 1
                for pending, timeout in ((active, cycle_timeout), (check, _OCCUPANCY_TIMEOUT)):
                    if pending is None:
                        continue
                    if pending.failed_at is not None:
                        if now - pending.failed_at >= _FAILURE_AUDIT_TIMEOUT:
                            _report(f"failure audit for {pending.cycle_id} timed out")
                            return 1
                    elif now - pending.started >= timeout:
                        _report(f"cycle or occupancy check {pending.cycle_id} timed out")
                        return 1
                if stop_at is None:
                    if active is None and waiting is not None:
                        horizon = horizon_dates(config.start_date, config.nights)
                        guests = list(config.guest_counts)
                        waiting.payload.update(horizon=horizon, guest_counts=guests)
                        # Reuse is independent of occupancy; the trainer sees the new state.
                        claim = gate.claim(waiting.cycle_id) if gate is not None and not waiting.claimed else None
                        hit = (_fresh_market(config, horizon, guests)
                               if claim is not None and not claim.allowed else None)
                        if hit is not None:
                            from .cache import MarketCache

                            source_cycle, cached_market = hit
                            policy = claim.policy_state().as_dict()
                            market = dict(cached_market)
                            market["acquisition"] = {**cached_market["acquisition"], "cache_reused": True,
                                                     "source_cycle_id": source_cycle}
                            market["acquisition_policy"] = policy
                            market["scraping_metrics"] = _scraping_metrics(market, cache_hit=True, elapsed_ms=0)
                            with MarketCache(config.market_cache_file) as cache:
                                cache.write_cycle(waiting.cycle_id, market)
                                retention = getattr(config, "market_cache_retention_days", 0)
                                if retention:
                                    cache.prune(retention * 86400)
                            waiting.payload.update(cached_market=market, acquisition_policy=policy)
                            waiting.claimed = True
                            bus.note("scraping.metrics", waiting.cycle_id, status=market["status"], detail={
                                "metrics": market["scraping_metrics"], "acquisition_policy": policy})
                        elif claim is not None:
                            policy = claim.policy_state().as_dict()
                            waiting.payload["acquisition_policy"] = policy
                            if not claim.allowed:
                                bus.note("refresh.deferred", waiting.cycle_id, status=policy["status"], detail=policy)
                                deferred_record = {"event": "acquisition.deferred",
                                                   "status": policy["status"], "acquisition_policy": policy,
                                                   "scraping_metrics": {"cache_hits": 0, "cache_misses": 1}}
                                bus.send("auditor", "audit.record", deferred_record, waiting.cycle_id)
                                if config.once:
                                    _report(f"live refresh deferred for {claim.retry_after:.0f}s ({claim.reason})")
                                    deferred_once = waiting.cycle_id
                                    deferred_started = now
                                # Keep the old baseline so a changed occupancy is retried.
                                waiting = None
                                next_poll = now + min(config.poll_seconds, max(claim.retry_after, 0.01))
                                persist()
                            else:
                                waiting.claimed = True
                        else:
                            waiting.claimed = True
                            waiting.payload["acquisition_policy"] = AcquisitionPolicyState(
                                "permitted", "offline_provider").as_dict()
                        if waiting is not None:
                            active, waiting = waiting, None
                            active.payload.setdefault("acquisition_started_at", _now())
                            # Persist a replayable checkpoint and cycle before
                            # dispatch: a fast worker may act before send returns.
                            atomic_json(checkpoint, {"cycle_id": active.cycle_id, "recipient": "occupancy",
                                                     "topic": "cycle.start", "payload": active.payload})
                            persist()
                            active.start(bus, checkpoint)
                            # Keep the prior accepted baseline until output and
                            # cursor commit; active remains durable while running.
                            persist()
                    # Forecast scheduling and occupancy polling do not depend on the scrape gate.
                    # With an event journal, wait until the active cycle commits
                    # its cursor before polling again; this avoids queueing the same
                    # uncommitted event batch as a second cycle.
                    event_busy = active is not None and getattr(config, "occupancy_events_file", None) is not None
                    if (deferred_once is None and waiting is None and check is None and not event_busy
                            and (not config.once or active is None)):
                        forced = startup_pending or now >= next_tick
                        if forced or now >= next_poll:
                            check = _OccupancyCheck(uuid4().hex, forced, now)
                            bus.send("occupancy", "tick" if forced else "poll", {"baseline": baseline}, check.cycle_id)
                            startup_pending = False
                            if forced:
                                next_tick = now + getattr(config, "forecast_interval_seconds", config.interval_seconds)
                            next_poll = now + config.poll_seconds

                notice = bus.receive()
                if notice is None:
                    continue
                if not bus.is_pending(notice):
                    continue
                # Supervisor state changes below are persisted before acknowledgement.
                # The finally block is intentionally avoided: early terminal errors
                # leave the message replayable on the next generation.
                if (deferred_once == notice.cycle_id and notice.sender == "auditor"
                        and notice.topic == "cycle.audited" and notice.payload.get("event") == "acquisition.deferred"):
                    deferred_once = None
                    persist()
                    bus.ack(notice)
                    return 0
                if deferred_once == notice.cycle_id and notice.topic == "cycle.error":
                    _report(f"deferred acquisition audit failed: {notice.payload}")
                    deferred_once = None
                    persist()
                    return 1
                pending = (check if check and notice.cycle_id == check.cycle_id else
                           active if active and notice.cycle_id == active.cycle_id else None)
                if pending is None:
                    bus.ack(notice)
                    continue
                audit_event = (notice.payload.get("event", "cycle.done") if notice.sender == "auditor"
                               and notice.topic == "cycle.audited" else None)
                if notice.topic == "cycle.error":
                    _report(f"cycle {pending.cycle_id} ({notice.sender}): {notice.payload}")
                    status = 1
                    persist()
                    if notice.sender != "auditor":
                        if pending.failed_at is None:
                            pending.failed_at = time.monotonic()
                            pending.failure = notice.payload
                        bus.ack(notice)
                        continue
                    # A failed auditor cannot acknowledge persistence. Its own
                    # error is terminal and is also recorded in the blotter.
                if notice.topic == "cycle.error" or audit_event == "cycle.error":
                    status = 1
                    if config.once:
                        return 1
                    if pending is check:
                        if check.forced:
                            next_tick = time.monotonic() + config.poll_seconds
                        check = None
                    else:
                        active = None
                    persist()
                    bus.ack(notice)
                    continue
                if pending.failed_at is not None:
                    bus.ack(notice)
                    continue
                if pending is check:
                    if notice.sender == "occupancy" and notice.topic in (
                        "occupancy.changed", "occupancy.unchanged"
                    ):
                        if check.forced or notice.topic == "occupancy.changed":
                            occupancy = notice.payload.get("occupancy")
                            if not isinstance(occupancy, dict):
                                _report("occupancy worker did not return a snapshot")
                                return 1
                            current = signature(occupancy)
                            comparison = active.occupancy_signature if active else last_signature
                            # Journal changes are compared with the last committed
                            # cursor, so a changed notice must survive reversal.
                            if check.forced or current != comparison or notice.payload.get("events_changed"):
                                waiting = _Cycle(check.cycle_id, {"occupancy": occupancy, "force": check.forced,
                                                 "occupancy_cursor": notice.payload.get("occupancy_cursor")}, current)
                                persist()
                        check = None
                    bus.ack(notice)
                    continue
                if notice.sender == "publisher" and notice.topic == "cycle.done":
                    bus.note("scraping.summary", active.cycle_id, status=notice.payload.get("status", "ok"),
                             detail={"metrics": notice.payload.get("scraping_metrics", {}),
                                     "acquisition_policy": notice.payload.get("acquisition_policy", {})})
                    active.done = True
                elif audit_event == "cycle.done":
                    active.audited = True
                if active.done and active.audited:
                    try:
                        _accept_cycle(config, active)
                    except (OSError, ValueError, TypeError) as exc:
                        _report(f"cycle commit failed: {exc}")
                        # Keep the durable cycle and checkpoint for recovery.
                        return 1
                    last_signature = active.occupancy_signature
                    baseline = active.payload["occupancy"]
                    active = None
                    persist()
                    state_file.with_name(state_file.name + ".accept.json").unlink(missing_ok=True)
                    bus.ack(notice)
                    if config.once:
                        return status
                else:
                    persist()
                    bus.ack(notice)
        finally:
            topology.close()
    return 1 if config.once else status
