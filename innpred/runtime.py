"""Supervise the brokered worker pipeline and serialize forecast cycles."""
from __future__ import annotations

import multiprocessing as mp
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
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


class _Topology:
    """Own one generation of processes and queues; only the broker routes messages."""

    def __init__(self, config: Config) -> None:
        blotter = Blotter(config.blotter_dir)
        self.ctx = mp.get_context("spawn")
        self.ingress = self.ctx.Queue()
        self.inboxes = {name: self.ctx.Queue() for name in (*WORKERS, "supervisor")}
        self.stop_event = self.ctx.Event()
        self.bus = BusClient("supervisor", self.ingress, self.inboxes["supervisor"], blotter)
        self.router = self.ctx.Process(
            name="broker", target=broker_main,
            args=(self.ingress, self.inboxes, config.blotter_dir, self.stop_event),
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
        gate = None
        if config.provider == "booking_page":
            state = config.refresh_state_file or config.profile.parent / "refresh-state.json"
            gate = RefreshGate(state, config.refresh_interval_seconds)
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
                    blotter = Blotter(config.blotter_dir)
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


def _supervise(config: Config, stop_deadline: Callable[[], float | None],
               gate: RefreshGate | None) -> int:
    config.blotter_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".replay-", dir=config.blotter_dir) as directory:
        return _run_topologies(config, stop_deadline, Path(directory), gate)


def _run_topologies(config: Config, stop_deadline: Callable[[], float | None],
                    checkpoint_dir: Path, gate: RefreshGate | None) -> int:
    restarts = dict.fromkeys(WORKERS, 0)
    next_tick = next_poll = time.monotonic()
    startup_pending = True
    last_signature: str | None = None
    baseline: dict | None = None
    checkpoint = checkpoint_dir / "active.json"
    active: _Cycle | None = None
    waiting: _Cycle | None = None
    check: _OccupancyCheck | None = None
    status = 0
    deferred_once: str | None = None
    deferred_started = 0.0
    deferred_record: dict = {}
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
                    active.start(bus, checkpoint)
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
                            else:
                                waiting.claimed = True
                        else:
                            waiting.claimed = True
                            waiting.payload["acquisition_policy"] = AcquisitionPolicyState(
                                "permitted", "offline_provider").as_dict()
                        if waiting is not None:
                            active, waiting = waiting, None
                            active.payload.setdefault("acquisition_started_at", _now())
                            active.start(bus, checkpoint)
                            baseline = active.payload["occupancy"]
                    # Forecast scheduling and occupancy polling do not depend on the scrape gate.
                    if deferred_once is None and waiting is None and check is None and (not config.once or active is None):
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
                if (deferred_once == notice.cycle_id and notice.sender == "auditor"
                        and notice.topic == "cycle.audited" and notice.payload.get("event") == "acquisition.deferred"):
                    return 0
                if deferred_once == notice.cycle_id and notice.topic == "cycle.error":
                    _report(f"deferred acquisition audit failed: {notice.payload}")
                    return 1
                pending = (check if check and notice.cycle_id == check.cycle_id else
                           active if active and notice.cycle_id == active.cycle_id else None)
                if pending is None:
                    continue
                audit_event = (notice.payload.get("event", "cycle.done") if notice.sender == "auditor"
                               and notice.topic == "cycle.audited" else None)
                if notice.topic == "cycle.error":
                    _report(f"cycle {pending.cycle_id} ({notice.sender}): {notice.payload}")
                    status = 1
                    if notice.sender != "auditor":
                        if pending.failed_at is None:
                            pending.failed_at = time.monotonic()
                            pending.failure = notice.payload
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
                    continue
                if pending.failed_at is not None:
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
                            if check.forced or current != comparison:
                                waiting = _Cycle(check.cycle_id, {"occupancy": occupancy, "force": check.forced}, current)
                        check = None
                    continue
                if notice.sender == "publisher" and notice.topic == "cycle.done":
                    bus.note("scraping.summary", active.cycle_id, status=notice.payload.get("status", "ok"),
                             detail={"metrics": notice.payload.get("scraping_metrics", {}),
                                     "acquisition_policy": notice.payload.get("acquisition_policy", {})})
                    active.done = True
                elif audit_event == "cycle.done":
                    active.audited = True
                if active.done and active.audited:
                    last_signature = active.occupancy_signature
                    active = None
                    if config.once:
                        return status
        finally:
            topology.close()
    return 1 if config.once else status
