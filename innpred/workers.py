"""Addressed handlers for the eight InnPRED worker processes."""
from __future__ import annotations

import json
from collections import Counter, OrderedDict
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
        if config.occupancy_file.suffix == ".innml":
            from innml import compile_document
            from innml.domain import _occupancy_state

            return _occupancy_state(compile_document(config.occupancy_file, "occupancy"))
        return _validate_occupancy(read_json(config.occupancy_file))
    # A logistics hook is operator-trusted Python, never code from a market feed.
    from .hooks import run_hook

    stdout = run_hook(config.logistics_script, cwd=config.profile.parent, timeout=30,
                      writable_paths=getattr(config, "hook_writable_paths", ()),
                      sandbox=getattr(config, "hook_sandbox", True),
                      allowed_site_packages=getattr(config, "hook_allowed_site_packages", ()),
                      network=getattr(config, "hook_network", False),
                      uid=getattr(config, "hook_uid", None))
    return _validate_occupancy(json.loads(stdout))


def _occupancy_poll(config: Config, baseline: dict | None) -> tuple[dict, bool, dict | None]:
    """Read journal events against the accepted baseline without committing it."""
    snapshot = _read_occupancy(config)
    events = getattr(config, "occupancy_events_file", None)
    cursor_file = getattr(config, "occupancy_events_cursor_file", None)
    if events is None or cursor_file is None:
        return snapshot, _changed(baseline, snapshot, config), None
    from .occupancy import read_events

    latest, event_changed, cursor = read_events(
        events, cursor_file, baseline,
        max_bytes=max(1024 * 1024, getattr(config, "occupancy_events_max_line_bytes", 1024 * 1024) + 1),
        max_line_bytes=getattr(config, "occupancy_events_max_line_bytes", 1024 * 1024),
        rotation_files=getattr(config, "occupancy_events_rotation_files", 5))
    # A detected event sequence, including a reversal, supplies its latest state.
    if event_changed and latest is not None:
        snapshot = latest
    return snapshot, event_changed or _changed(baseline, snapshot, config), cursor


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


def _cache_context(config: Config, horizon: list[str], guest_counts: list[int]) -> dict:
    """Identify the acquisition request, not its changing occupancy input."""
    return {
        "provider": config.provider, "url": config.url,
        "provider_file": str(config.provider_file) if config.provider_file else None,
        "provider_script": str(config.provider_script) if config.provider_script else None,
        "search_url_template": config.search_url_template, "property_type": config.property_type,
        "latitude": config.latitude, "longitude": config.longitude, "radius_km": config.radius_km,
        "currency": config.currency, "max_guests": config.max_guests,
        "search_pages": config.search_pages, "max_pages": config.max_pages,
        "max_requests": config.max_requests, "budget_strategy": config.budget_strategy,
        "discovery_date_offsets": list(config.discovery_date_offsets),
        "registry_freshness_seconds": config.registry_freshness_seconds,
        "fetch_mode": config.fetch_mode, "respect_robots": config.respect_robots,
        "user_agent": config.user_agent,
        "horizon": list(horizon), "guest_counts": list(guest_counts),
    }


def _fresh_market(config: Config, horizon: list[str], guest_counts: list[int]) -> tuple[str, dict] | None:
    """Find a compatible fresh archived acquisition; never silently revive stale offers."""
    from .cache import MarketCache
    from .provider import parse_timestamp

    path = getattr(config, "market_cache_file", None)
    if path is None or not Path(path).is_file():
        return None
    expected = _cache_context(config, horizon, guest_counts)
    now = datetime.now(timezone.utc)
    with MarketCache(path) as cache:
        rows = cache.connection.execute(
            "SELECT cycle_id, snapshot_json FROM cycles ORDER BY created_at DESC, rowid DESC"
        )
        for cycle_id, document in rows:
            market = json.loads(document)
            metadata = market.get("acquisition", {})
            if metadata.get("cache_context") != expected or metadata.get("cache_reused"):
                continue
            # An errored or wholly unpriced acquisition is not a usable fallback.
            if (market.get("errors") or market.get("status") not in {"ok", "partial"}
                    or not market.get("quotes") or not market.get("nights")
                    or not any(night.get("count", 0) > 0 for night in market["nights"])
                    or any(quote.get("timestamp_is_observation") is False for quote in market["quotes"])):
                # An ingestion-stamped quote is not evidence of a current price.
                continue
            try:
                stamps = [parse_timestamp(metadata["acquired_at"]),
                          parse_timestamp(metadata["completed_at"])] + [
                    parse_timestamp(quote["retrieved_at"]) for quote in market["quotes"]
                ]
                ages = [(now - stamp).total_seconds() for stamp in stamps]
            except (KeyError, TypeError, ValueError):
                continue
            if all(0 <= age <= config.observation_max_age_seconds for age in ages):
                for quote, age in zip(market["quotes"], ages[2:]):
                    quote["age_seconds"] = age
                return cycle_id, market
    return None


def _market_policy_evidence(market: dict) -> dict:
    """Read B's flat evidence schema from quote transport or provider coverage."""
    from .sources import POLICY_EVIDENCE_KEYS

    coverage = market.get("coverage", {})
    for name in ("quotes", "discovery"):
        stage = coverage.get(name, {})
        if not isinstance(stage, dict):
            continue
        evidence = stage.get("http", stage)
        if isinstance(evidence, dict) and evidence.get("status") and evidence.get("reason"):
            return {key: evidence[key] for key in POLICY_EVIDENCE_KEYS if key in evidence}
        # Do not replace an incomplete quote transport state with an earlier
        # discovery decision; generic quote errors still need interpretation.
        if name == "quotes" and "http" in stage:
            return {}
    return {}


def _scraping_metrics(market: dict, *, cache_hit: bool, elapsed_ms: float) -> dict:
    coverage = market.get("coverage", {})
    discovery = coverage.get("discovery", {})
    quotes = coverage.get("quotes", {})
    http = quotes.get("http") or discovery.get("http") or {}
    errors = market.get("errors", [])
    categories = ({} if cache_hit else dict(Counter(str(item.get("code", "unknown"))
                                                   for item in errors if isinstance(item, dict))))
    rejected = coverage.get("rejected", {})
    parser_rejected = quotes.get("quotes_rejected", {})
    provider_rejected = sum(value for value in parser_rejected.values() if isinstance(value, int))
    normalized_rejected = sum(value for key, value in rejected.items()
                              if key != "invalid_candidate" and isinstance(value, int))
    return {
        "requests": 0 if cache_hit else http.get("requests", 0),
        "request_budget": http.get("budget"),
        "budget_exhausted": False if cache_hit else bool(http.get("budget_exhausted", False)),
        "response_categories": categories,
        "extraction_yield": {"properties": coverage.get("candidate_count", 0),
                             "quotes": coverage.get("quote_count", 0)},
        "parser_failures": sum(value for key, value in parser_rejected.items()
                               if key.startswith("parser_") and isinstance(value, int)),
        "cache_hits": int(cache_hit), "cache_misses": int(not cache_hit),
        "stale_observations": coverage.get("staleness", {}).get("stale_observations", 0),
        "rejected_quotes": normalized_rejected + provider_rejected,
        "acquisition_duration_ms": round(elapsed_ms, 2),
        "policy_decisions": market.get("acquisition_policy", {}),
        **_market_policy_evidence(market),
        "per_night": coverage.get("per_night", {}),
    }


def _policy_from_market(market: dict, fallback: dict) -> dict:
    from .refresh import AcquisitionPolicyState

    evidence = _market_policy_evidence(market)
    if evidence:
        return {**fallback, **evidence}
    for item in market.get("errors", []):
        code = item.get("code") if isinstance(item, dict) else None
        state = {"rate_limited": "rate_limited", "policy_denied": "unauthorized",
                 "authorization_required": "unauthorized", "challenge": "blocked"}.get(code)
        if state:
            return AcquisitionPolicyState(state, code).as_dict()
    return fallback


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
                "scraping_metrics": output["market"].get("scraping_metrics", {}),
                "acquisition_policy": output["market"].get("acquisition_policy", {}),
            }),
            ("supervisor", "cycle.done", {**notice,
                "scraping_metrics": output["market"].get("scraping_metrics", {}),
                "acquisition_policy": output["market"].get("acquisition_policy", {})}),
        ]

    horizon = payload["horizon"]
    guest_counts = payload["guest_counts"]
    occupancy = payload["occupancy"]
    context = {"horizon": horizon, "guest_counts": guest_counts, "occupancy": occupancy}
    for field in ("acquisition_policy", "acquisition_started_at"):
        if field in payload:
            context[field] = payload[field]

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
        from .cache import MarketCache
        from .market import normalize_market
        from .refresh import AcquisitionPolicyState

        path = getattr(config, "market_cache_file", None)
        if path is not None:
            with MarketCache(path) as cache:
                market = cache.read_cycle(cycle_id)
        else:
            market = None
        if market is None:
            market = normalize_market(payload["discovery"], payload["quote_result"],
                                      config, horizon, guest_counts, occupancy)
            acquired_at = context.get("acquisition_started_at", _now())
            try:
                elapsed = max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(acquired_at)).total_seconds() * 1000)
            except (ValueError, TypeError):
                elapsed = 0.0
            fallback = context.get("acquisition_policy") or AcquisitionPolicyState("permitted", "acquisition_started").as_dict()
            market["acquisition_policy"] = _policy_from_market(market, fallback)
            market["acquisition"] = {"acquired_at": acquired_at, "completed_at": _now(), "cache_reused": False,
                                     "cache_context": _cache_context(config, horizon, guest_counts)}
            market["scraping_metrics"] = _scraping_metrics(market, cache_hit=False, elapsed_ms=elapsed)
            if path is not None:
                with MarketCache(path) as cache:
                    cache.write_cycle(cycle_id, market)
                    retention = getattr(config, "market_cache_retention_days", 0)
                    if retention:
                        cache.prune(retention * 86400)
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
    if message.payload.get("acquisition_policy"):
        detail["acquisition_policy"] = message.payload["acquisition_policy"]
    if getattr(exc, "code", None):
        detail["error_code"] = exc.code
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
    blotter = Blotter(blotter_dir, journal_path=getattr(config, "event_journal_file", None),
                      journal_max_bytes=getattr(config, "event_journal_max_bytes", 0),
                      journal_files=getattr(config, "event_journal_files", 0))
    try:
        client = BusClient(name, ingress, inbox, blotter,
                           getattr(config, "message_journal_file", None))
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
                    client.ack(message)
                    return
                if topic == "ping":
                    responses = [(message.sender, "pong", {"worker": name})]
                    status = "ok"
                elif name == "occupancy" and topic in ("poll", "tick"):
                    latest_state, event_changed, cursor = _occupancy_poll(
                        config, message.payload.get("baseline", baseline))
                    force = topic == "tick"
                    changed = force or event_changed
                    notice_topic = "occupancy.changed" if changed else "occupancy.unchanged"
                    responses = [("supervisor", notice_topic, {
                        "occupancy": latest_state, "signature": signature(latest_state), "force": force,
                        "events_changed": event_changed, "occupancy_cursor": cursor,
                    })]
                    if cursor is not None:
                        client.note("occupancy.events", cycle_id, status="ok", detail={
                            "oversized_lines": cursor.get("oversized_lines", 0),
                        })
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
                            context = {
                                "occupancy": state,
                                "horizon": message.payload.get("horizon") or horizon_dates(config.start_date, config.nights),
                                "guest_counts": message.payload.get("guest_counts") or list(config.guest_counts),
                                "acquisition_policy": message.payload.get("acquisition_policy", {}),
                                "acquisition_started_at": message.payload.get("acquisition_started_at", _now()),
                            }
                            if "cached_market" in message.payload:
                                responses = [("trainer", "market.snapshot", {**context, "market": message.payload["cached_market"]})]
                            else:
                                responses = [("discovery", "cycle.start", context)]
                            baseline = state
                        else:
                            responses = _stage(name, config, message)
                        status = "ok"
                else:
                    client.note("worker.ignored", cycle_id, status="ignored", detail={"topic": topic})
                    client.ack(message)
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
                if name == "normalizer" and responses:
                    market = responses[0][2].get("market", {})
                    client.note("scraping.metrics", cycle_id, status=market.get("status", status), detail={
                        "metrics": market.get("scraping_metrics", {}),
                        "acquisition_policy": market.get("acquisition_policy", {}),
                    })
                client.note("worker.handled", cycle_id, status=status, detail={
                    "topic": topic, "message_id": message.message_id,
                    "elapsed_ms": round((monotonic() - started) * 1000, 2),
                })
                client.ack(message)
            except Exception as exc:
                _report_error(client, name, message, exc)
                client.ack(message)
    finally:
        try:
            client.note("worker.stopped")
        finally:
            client.close()
