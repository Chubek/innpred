"""Addressed handlers for the eight InnPRED worker processes."""
from __future__ import annotations

import json
import subprocess
import sys
from collections import OrderedDict
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Config
    from .messaging import BusClient, Envelope

WORKERS = (
    "occupancy", "discovery", "scraper", "normalizer",
    "trainer", "predictor", "publisher", "auditor",
)

_COUNT_FIELDS = ("reservations", "occupied_rooms", "empty_rooms")
_STAGE_TOPICS = {
    "occupancy": "cycle.start",
    "discovery": "cycle.start",
    "scraper": "discovery.result",
    "normalizer": "scrape.result",
    "trainer": "market.snapshot",
    "predictor": "model.ready",
    "publisher": "forecast.ready",
    "auditor": "audit.record",
}
_REPLAY_LIMIT = 4  # Snapshot-bearing results can be large.
_Response = tuple[str, str, dict]  # recipient, topic, payload


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_occupancy(data: object) -> dict:
    if not isinstance(data, dict):
        raise ValueError("occupancy must be a JSON object")
    state = dict(data)
    state.setdefault("guests", 0)
    for field in (*_COUNT_FIELDS, "guests"):
        value = state.get(field)
        if type(value) is not int or value < 0:
            raise ValueError(f"occupancy.{field} must be a nonnegative integer")
    return state


def _read_occupancy(config: Config) -> dict:
    from .util import read_json

    if config.logistics_script is None:
        return _validate_occupancy(read_json(config.occupancy_file))
    # A logistics hook is operator-trusted Python, never code from a market feed.
    completed = subprocess.run(
        [sys.executable, str(config.logistics_script)], cwd=config.profile.parent,
        capture_output=True, encoding="utf-8", timeout=30, check=True,
    )
    return _validate_occupancy(json.loads(completed.stdout))


def _changed(previous: dict | None, current: dict, config: Config) -> bool:
    if previous is None:
        return True
    for field in _COUNT_FIELDS:
        threshold = getattr(config, f"{field}_trigger")
        if threshold > 0 and abs(current[field] - previous[field]) >= threshold:
            return True
    return False


def _stored_cycle(path: Path, cycle_id: str) -> dict | None:
    """Reuse a matching checkpoint after a worker restart."""
    from .util import read_json

    try:
        document = read_json(path)
    except (FileNotFoundError, ValueError):
        return None
    return document if document.get("cycle_id") == cycle_id else None


def _audit(config: Config, message: Envelope) -> _Response:
    from .util import atomic_json, read_json, signature

    try:
        audit = read_json(config.audit_file)
    except FileNotFoundError:
        audit = {"records": []}
    records = audit.setdefault("records", [])
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise ValueError("audit file must contain a records array of objects")
    sender = message.sender
    if sender == "supervisor" and message.payload.get("event") == "cycle.error":
        # The supervisor can replay a pending failure audit after a topology
        # restart. Keep the original worker identity for idempotent persistence.
        sender = message.payload["worker"]
    record = {**message.payload, "cycle_id": message.cycle_id, "sender": sender}
    record.pop("record_id", None)
    record.pop("recorded_at", None)
    record_id = signature(record)
    if not any(row.get("record_id") == record_id for row in records):
        records.append({**record, "record_id": record_id, "recorded_at": _now()})
        atomic_json(config.audit_file, audit)
    return "supervisor", "cycle.audited", {
        "file": str(config.audit_file), "record_id": record_id,
        "event": record.get("event"), "status": record.get("status"),
    }


def _stage(name: str, config: Config, message: Envelope) -> list[_Response]:
    """Process one cycle stage and return its point-to-point responses."""
    payload = message.payload
    cycle_id = message.cycle_id
    if name == "auditor":
        return [_audit(config, message)]
    if name == "publisher":
        from .util import atomic_json

        output = _stored_cycle(config.output_file, cycle_id)
        if output is None:
            output = {
                **payload["forecast"], "cycle_id": cycle_id, "generated_at": _now(),
                "occupancy": payload["occupancy"], "horizon": payload["horizon"],
                "guest_counts": payload["guest_counts"], "market": payload["market"],
                "source": payload["market"]["source"],
            }
            atomic_json(config.output_file, output)
        notice = {"file": str(config.output_file), "status": output["status"]}
        return [
            ("auditor", "audit.record", {
                **notice, "event": "cycle.done", "currency": output.get("currency"),
                "forecast_nights": len(output.get("trace", [])),
                "model_file": str(config.model_file),
            }),
            ("supervisor", "cycle.done", notice),
        ]

    horizon = payload["horizon"]
    guest_counts = payload["guest_counts"]
    occupancy = payload["occupancy"]
    context = {"horizon": horizon, "guest_counts": guest_counts, "occupancy": occupancy}

    if name == "discovery":
        from .sources import discover

        # Use the cycle's frozen search date even if a replay crosses midnight.
        cycle_config = replace(config, start_date=date.fromisoformat(horizon[0]))
        return [("scraper", "discovery.result", {**context, "discovery": discover(cycle_config)})]
    if name == "scraper":
        from .sources import fetch_quotes

        discovery = payload["discovery"]
        quote_result = fetch_quotes(config, discovery, horizon, guest_counts)
        return [("normalizer", "scrape.result", {
            **context, "discovery": discovery, "quote_result": quote_result,
        })]
    if name == "normalizer":
        from .market import normalize_market

        market = normalize_market(payload["discovery"], payload["quote_result"],
                                  config, horizon, guest_counts, occupancy)
        return [("trainer", "market.snapshot", {**context, "market": market})]

    market = payload["market"]
    if name == "trainer":
        from .forecast import build_model
        from .util import atomic_json

        model = _stored_cycle(config.model_file, cycle_id)
        if model is None:
            model = {**build_model(config, market, occupancy, horizon, guest_counts),
                     "cycle_id": cycle_id}
            atomic_json(config.model_file, model)
        return [("predictor", "model.ready", {**context, "market": market, "model": model})]
    if name == "predictor":
        from .forecast import forecast_trace

        forecast = forecast_trace(market, occupancy, guest_counts, payload["model"], config)
        return [("publisher", "forecast.ready", {**context, "market": market, "forecast": forecast})]
    raise ValueError(f"unknown worker stage: {name}")


def _report_error(client: BusClient, name: str, message: Envelope, exc: Exception) -> None:
    detail = {"worker": name, "topic": message.topic,
              "error_type": type(exc).__name__, "error": str(exc)}
    try:
        client.note("worker.error", message.cycle_id, status="error", detail=detail)
    finally:
        try:
            client.send("supervisor", "cycle.error", detail, message.cycle_id,
                        correlation_id=message.message_id)
        finally:
            # Send the notice first so the supervisor can log the original
            # error before the auditor acknowledges it. An auditor failure is
            # terminal; sending it back to the auditor would create a loop.
            if name != "auditor":
                client.send("auditor", "audit.record", {**detail, "event": "cycle.error", "status": "error"},
                            message.cycle_id, correlation_id=message.message_id)


def worker_main(name: str, inbox: Any, ingress: Any, config: Config, blotter_dir: Path) -> None:
    """Run one worker with its own inbox and the broker's shared ingress."""
    from .blotter import Blotter
    from .messaging import BusClient
    from .util import atomic_json, horizon_dates, signature

    if name not in WORKERS:
        raise ValueError(f"unknown worker: {name}")
    blotter = Blotter(blotter_dir)
    try:
        client = BusClient(name, ingress, inbox, blotter)
    except Exception:
        blotter.close()
        raise
    baseline: dict | None = None
    latest_state: dict | None = None
    cached: OrderedDict[str, list[_Response]] = OrderedDict()
    try:
        client.note("worker.started")
        while True:
            message = client.receive()
            if message is None:
                continue
            started = monotonic()
            cycle_id = message.cycle_id
            topic = message.topic
            try:
                if topic == "shutdown":
                    return
                if topic == "ping":
                    responses = [(message.sender, "pong", {"worker": name})]
                    status = "ok"
                elif name == "occupancy" and topic in ("poll", "tick"):
                    latest_state = _read_occupancy(config)
                    force = topic == "tick"
                    changed = force or _changed(message.payload.get("baseline", baseline), latest_state, config)
                    notice_topic = "occupancy.changed" if changed else "occupancy.unchanged"
                    responses = [("supervisor", notice_topic, {
                        "occupancy": latest_state, "signature": signature(latest_state), "force": force,
                    })]
                    status = "ok"
                elif topic == _STAGE_TOPICS[name]:
                    # Audit can also be requested for failures before a cycle starts.
                    if name != "auditor" and (not cycle_id or cycle_id == "-"):
                        raise ValueError(f"{topic} requires a cycle ID")
                    if cycle_id in cached:
                        # A new transport message for the same cycle may be a retry.
                        # Re-emit results without repeating requests or side effects.
                        responses = cached[cycle_id]
                        cached.move_to_end(cycle_id)
                        status = "replayed"
                    else:
                        if name == "occupancy":
                            # A poll proposes a state; only an accepted cycle advances
                            # the threshold baseline (including during long cycles).
                            if "occupancy" in message.payload:
                                state = _validate_occupancy(message.payload["occupancy"])
                            elif latest_state is not None:
                                state = latest_state
                            else:
                                state = _read_occupancy(config)
                            responses = [("discovery", "cycle.start", {
                                "occupancy": state,
                                "horizon": message.payload.get("horizon") or horizon_dates(config.start_date, config.nights),
                                "guest_counts": message.payload.get("guest_counts") or list(config.guest_counts),
                            })]
                            baseline = state
                        else:
                            responses = _stage(name, config, message)
                        status = "ok"
                else:
                    client.note("worker.ignored", cycle_id, status="ignored", detail={"topic": topic})
                    continue

                checkpoint = message.payload.get("_checkpoint")
                for recipient, out_topic, payload in responses:
                    if checkpoint and recipient != "auditor" and out_topic == _STAGE_TOPICS.get(recipient):
                        if status != "replayed":
                            # Persist the successor's input before handing it to the
                            # broker. Only linear pipeline stages advance the checkpoint;
                            # the publisher stays replayable until both final acks arrive.
                            atomic_json(Path(checkpoint), {"cycle_id": cycle_id, "recipient": recipient,
                                                           "topic": out_topic, "payload": payload})
                        payload = {**payload, "_checkpoint": checkpoint, "attempt": message.attempt}
                    client.send(recipient, out_topic, payload, cycle_id, correlation_id=message.message_id)
                if status == "ok" and topic == _STAGE_TOPICS[name] and name != "auditor":
                    cached[cycle_id] = responses
                    if len(cached) > _REPLAY_LIMIT:
                        cached.popitem(last=False)
                client.note("worker.handled", cycle_id, status=status, detail={
                    "topic": topic, "message_id": message.message_id,
                    "elapsed_ms": round((monotonic() - started) * 1000, 2),
                })
            except Exception as exc:
                _report_error(client, name, message, exc)
    finally:
        try:
            client.note("worker.stopped")
        finally:
            client.close()
