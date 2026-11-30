"""Load and validate a TOML or InnML operating profile."""
from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from string import Formatter
from urllib.parse import urlsplit

MIN_REFRESH_SECONDS = 1800
_BROWSER_WAIT_UNTIL = {"commit", "domcontentloaded", "load", "networkidle"}


@dataclass(frozen=True)
class Config:
    profile: Path
    url: str
    provider: str
    provider_file: Path | None
    provider_script: Path | None
    search_url_template: str | None
    search_pages: int
    property_type: str
    latitude: float | None
    longitude: float | None
    guests: int
    guest_counts: tuple[int, ...]
    nights: int
    start_date: date | None
    interval_seconds: int
    poll_seconds: int
    occupancy_file: Path
    logistics_script: Path | None
    output_file: Path
    audit_file: Path
    model_file: Path
    history_file: Path | None
    blotter_dir: Path
    radius_km: float
    max_pages: int
    max_requests: int
    request_delay_seconds: float
    timeout_seconds: float
    retry_attempts: int
    user_agent: str
    respect_robots: bool
    currency: str | None
    max_guests: int
    empty_rooms_trigger: int
    occupied_rooms_trigger: int
    reservations_trigger: int
    once: bool = False
    l2: float = 1.0
    min_training_rows: int = 8
    fetch_mode: str = "urllib"
    browser_wait_until: str = "domcontentloaded"
    refresh_interval_seconds: int = MIN_REFRESH_SECONDS
    refresh_state_file: Path | None = None
    robots_cache_seconds: int = 21600
    robots_timeout_seconds: float = 10.0
    robots_max_bytes: int = 512000
    robots_max_redirects: int = 3
    discovery_date_offsets: tuple[int, ...] = ()
    registry_freshness_seconds: int = 604800
    observation_max_age_seconds: int = 86400
    market_cache_file: Path | None = None
    browser_max_requests: int = 30
    browser_timeout_seconds: float = 15.0
    budget_strategy: str = "coverage_first"
    forecast_interval_seconds: int = 3600
    # Durability, containment and provenance settings (set by load()).
    event_journal_file: Path | None = None
    event_journal_max_bytes: int = 10 * 1024 * 1024
    event_journal_files: int = 5
    cycle_state_file: Path | None = None
    cycle_commit_file: Path | None = None
    message_dedup_file: Path | None = None
    market_cache_retention_days: int = 0
    hook_sandbox: bool = True
    hook_writable_paths: tuple[Path, ...] = ()
    require_quote_timestamp: bool = False
    browser_allow_scripts: bool = False
    authorization_confirmed: bool = False
    compatibility_capture_dir: Path | None = None
    live_evidence_level: str = "synthetic_only"
    currency_conversions: tuple[dict, ...] = ()
    convert_currencies: bool = False
    occupancy_events_file: Path | None = None
    occupancy_events_cursor_file: Path | None = None
    message_journal_file: Path | None = None
    hook_allowed_site_packages: tuple[str, ...] = ()
    hook_network: bool = False
    hook_uid: int | None = None
    audit_backup_dir: Path | None = None
    audit_retention_days: int = 0
    event_journal_retention_days: int = 0
    backtest_folds: int = 5
    backtest_min_training_rows: int = 8
    canonical_output_db: Path | None = None
    coverage_strategy: str = "coverage_first"
    # Count-limited tombstones suppress stable-ID retries only within this window.
    message_journal_tombstone_limit: int = 8192
    # Search at most this many numbered rotations; deleted files cannot be recovered.
    occupancy_events_rotation_files: int = 5
    occupancy_events_max_line_bytes: int = 1024 * 1024


def _text(value: object, key: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"{key} must be a nonempty string")
    return value.strip()


def _integer(value: object, key: str, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return value


def _bounded_integer(value: object, key: str, minimum: int, maximum: int) -> int:
    result = _integer(value, key, minimum)
    if result > maximum:
        raise ValueError(f"{key} must be <= {maximum}")
    return result


def _number(value: object, key: str, minimum: float, *, inclusive: bool = True) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{key} must be a finite number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{key} must be a finite number") from exc
    if not math.isfinite(result) or result < minimum or (not inclusive and result == minimum):
        relation = ">=" if inclusive else ">"
        raise ValueError(f"{key} must be a finite number {relation} {minimum}")
    return result


def _bounded_number(value: object, key: str, minimum: float, maximum: float) -> float:
    result = _number(value, key, minimum, inclusive=False)
    if result > maximum:
        raise ValueError(f"{key} must be <= {maximum}")
    return result


def _booking_url(value: str, key: str) -> None:
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname in {"booking.com", "www.booking.com"}
                and parsed.port in (None, 443) and parsed.username is None and parsed.password is None
                and not any(char.isspace() or ord(char) < 32 or char in "\\\x7f" for char in value)):
            return
    except ValueError:
        pass
    raise ValueError(f"{key} must be an HTTPS booking.com URL without credentials")


def _search_template(value: str, pages: int) -> None:
    example = {"checkin": "2026-01-01", "checkout": "2026-01-02", "guests": 2, "page": 1, "offset": 0}
    fields = set()
    try:
        for _, field, spec, conversion in Formatter().parse(value):
            if field is not None:
                if field not in example or spec or conversion:
                    raise ValueError("unsupported template field")
                fields.add(field)
        rendered = value.format(**example)
    except ValueError as exc:
        raise ValueError("source.search_url_template accepts only {checkin}, {checkout}, {guests}, {page}, {offset}") from exc
    if not {"checkin", "checkout", "guests"} <= fields:
        raise ValueError("source.search_url_template requires {checkin}, {checkout}, and {guests}")
    if pages > 1 and fields.isdisjoint({"page", "offset"}):
        raise ValueError("search pagination requires {page} or {offset}")
    _booking_url(rendered, "source.search_url_template")


def load(path: str | Path, *, once: bool = False) -> Config:
    """Read a profile; resolve its filesystem paths relative to the profile file."""
    profile = Path(path).expanduser().resolve()
    if profile.suffix == ".innml":
        from innml import compile_document
        from innml.domain import _profile_config

        return _profile_config(compile_document(profile, "profile"), once=once)
    with profile.open("rb") as stream:
        return _config_from_data(tomllib.load(stream), profile, once=once)


def _config_from_data(data: dict, profile: Path, *, once: bool = False) -> Config:
    def table(name: str) -> dict:
        result = data.get(name, {})
        if not isinstance(result, dict):
            raise ValueError(f"{name} must be a TOML table")
        return result

    source, forecast, schedule, paths, triggers, model = map(
        table, ("source", "forecast", "schedule", "paths", "triggers", "model")
    )

    def relative(value: object, key: str) -> Path:
        return (profile.parent / Path(_text(value, key)).expanduser()).resolve()

    def optional_path(value: object, key: str) -> Path | None:
        return None if value in (None, "") else relative(value, key)

    def optional_bool(value: object, key: str) -> bool:
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean")
        return value

    def path_list(value: object, key: str) -> tuple[Path, ...]:
        if value is None:
            return ()
        if not isinstance(value, list) or len(value) > 32 or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError(f"{key} must be an array of at most 32 paths")
        return tuple(relative(item, key) for item in value)

    def currency_conversions(value: object) -> tuple[dict, ...]:
        key = "source.currency_conversions"
        if not isinstance(value, list):
            raise ValueError(f"{key} must be an array of conversion tables")
        result = []
        pairs = set()
        for entry in value:
            if not isinstance(entry, dict) or set(entry) != {"from", "to", "rate", "as_of", "source"}:
                raise ValueError(f"{key} entries must contain exactly from, to, rate, as_of, source")
            origin = _text(entry["from"], f"{key}.from").upper()
            target = _text(entry["to"], f"{key}.to").upper()
            if not re.fullmatch(r"[A-Z]{3}", origin) or not re.fullmatch(r"[A-Z]{3}", target) or origin == target:
                raise ValueError(f"{key} requires distinct three-letter currencies")
            if (origin, target) in pairs:
                raise ValueError(f"{key} must not contain duplicate currency pairs")
            pairs.add((origin, target))
            rate = _number(entry["rate"], f"{key}.rate", 0, inclusive=False)
            as_of = entry["as_of"]
            if isinstance(as_of, datetime):
                timestamp = as_of
            elif isinstance(as_of, str):
                try:
                    timestamp = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
                except ValueError as exc:
                    raise ValueError(f"{key}.as_of must be a timezone-aware ISO timestamp") from exc
            else:
                raise ValueError(f"{key}.as_of must be a timezone-aware ISO timestamp")
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError(f"{key}.as_of must be a timezone-aware ISO timestamp")
            result.append({"from": origin, "to": target, "rate": rate, "as_of": timestamp.isoformat(),
                           "source": _text(entry["source"], f"{key}.source")})
        # A directed cycle can make indirect interpretations ambiguous; only direct rates are used.
        graph: dict[str, set[str]] = {}
        for origin, target in pairs:
            graph.setdefault(origin, set()).add(target)
        def visit(node: str, active: set[str], done: set[str]) -> None:
            if node in active:
                raise ValueError(f"{key} must not contain cyclic rates")
            if node in done:
                return
            active.add(node)
            for target in graph.get(node, ()):
                visit(target, active, done)
            active.remove(node)
            done.add(node)
        done: set[str] = set()
        for node in graph:
            visit(node, set(), done)
        return tuple(result)

    def site_packages(value: object) -> tuple[str, ...]:
        key = "source.hook_allowed_site_packages"
        if not isinstance(value, list) or len(value) > 128:
            raise ValueError(f"{key} must be an array of at most 128 import names")
        names = tuple(_text(item, key) for item in value)
        if any(not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name, re.ASCII) for name in names):
            raise ValueError(f"{key} must contain valid import names")
        if len(set(names)) != len(names):
            raise ValueError(f"{key} must not contain duplicates")
        return names

    def new_optional_path(table: dict, name: str, prefix: str) -> Path | None:
        if name not in table:
            return None
        return relative(table[name], f"{prefix}.{name}")

    def live_evidence_level(value: object) -> str:
        level = _text(value, "source.live_evidence_level")
        if level not in {"synthetic_only", "authorized_capture", "live_verified"}:
            raise ValueError("source.live_evidence_level must be synthetic_only, authorized_capture, or live_verified")
        return level

    provider = _text(source.get("provider", "booking_page"), "source.provider")
    if provider not in {"booking_page", "file", "script"}:
        raise ValueError("source.provider must be booking_page, file, or script")
    url = _text(source.get("url", ""), "source.url", allow_empty=provider != "booking_page")
    if provider == "booking_page":
        _booking_url(url, "source.url")
    provider_file = optional_path(source.get("provider_file", paths.get("provider_file")), "source.provider_file")
    provider_script = optional_path(source.get("provider_script", paths.get("provider_script")), "source.provider_script")
    if provider in {"file", "script"}:
        key = f"source.provider_{provider}"
        feed_path = provider_file if provider == "file" else provider_script
        if feed_path is None:
            raise ValueError(f"{key} is required for the {provider} provider")
        if not feed_path.is_file():
            raise ValueError(f"{key} must point to an existing regular file: {feed_path}")
    search_pages = _integer(source.get("search_pages", 1), "source.search_pages")
    max_pages = _integer(source.get("max_pages", 10), "source.max_pages")
    max_requests = _integer(source.get("max_requests", 100), "source.max_requests")
    if search_pages > max_pages:
        raise ValueError("source.search_pages must not exceed source.max_pages")
    search_url_template = source.get("search_url_template")
    if provider == "booking_page" and search_url_template is None:
        raise ValueError("source.search_url_template is required for the booking_page provider")
    if search_url_template is not None:
        search_url_template = _text(search_url_template, "source.search_url_template")
        _search_template(search_url_template, search_pages)

    latitude = source.get("latitude")
    longitude = source.get("longitude")
    if (latitude is None) != (longitude is None):
        raise ValueError("source.latitude and source.longitude must be provided together")
    if latitude is not None:
        latitude = _number(latitude, "source.latitude", -90)
        longitude = _number(longitude, "source.longitude", -180)
        if latitude > 90 or longitude > 180:
            raise ValueError("source.latitude and source.longitude must be within geographic bounds")

    guests = _integer(forecast.get("guests", 2), "forecast.guests")
    nights = _integer(forecast.get("nights", 7), "forecast.nights")
    start = forecast.get("start_date")
    if start is not None and type(start) is not date:
        try:
            if not isinstance(start, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", start):
                raise ValueError
            start = date.fromisoformat(start)
        except ValueError as exc:
            raise ValueError("forecast.start_date must be a YYYY-MM-DD date") from exc
    if nights > (date.max - (start or date.today())).days:
        raise ValueError("forecast horizon and final checkout must fit in the date range")
    counts = forecast.get("guest_counts")
    if counts is None:
        guest_counts = (guests,) * nights
    elif not isinstance(counts, list) or len(counts) != nights:
        raise ValueError("forecast.guest_counts must contain exactly forecast.nights entries")
    else:
        guest_counts = tuple(_integer(count, "forecast.guest_counts") for count in counts)
    max_guests = _integer(source.get("max_guests", forecast.get("max_guests", 30)), "source.max_guests")
    if guests > max_guests or max(guest_counts) > max_guests:
        raise ValueError("forecast.guests and forecast.guest_counts must not exceed source.max_guests")

    currency = source.get("currency", forecast.get("currency"))
    if currency is not None:
        currency = _text(currency, "source.currency").upper()
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise ValueError("source.currency must be a three-letter currency code")
    user_agent = _text(source.get("user_agent", "innpred/0.2 (contact: operator@example.com)"), "source.user_agent")
    if any(ord(char) < 32 or ord(char) >= 127 for char in user_agent):
        raise ValueError("source.user_agent must be printable ASCII")
    respect_robots = source.get("respect_robots", True)
    if not isinstance(respect_robots, bool):
        raise ValueError("source.respect_robots must be a boolean")
    if provider == "booking_page" and not respect_robots:
        raise ValueError("source.respect_robots must be true for the built-in booking_page provider; browser is not a robots bypass")
    if provider == "booking_page" and max_requests < search_pages + 2:
        raise ValueError("source.max_requests must allow the subject page, search pages, and initial robots check when enabled")
    fetch_mode = _text(source.get("fetch_mode", "urllib"), "source.fetch_mode").lower()
    if fetch_mode not in {"urllib", "browser"}:
        raise ValueError("source.fetch_mode must be urllib or browser")
    browser_wait_until = _text(
        source.get("browser_wait_until", "domcontentloaded"), "source.browser_wait_until"
    ).lower()
    if browser_wait_until not in _BROWSER_WAIT_UNTIL:
        raise ValueError("source.browser_wait_until must be commit, domcontentloaded, load or networkidle")
    interval_seconds = _integer(schedule.get("interval_seconds", 3600), "schedule.interval_seconds",
                                MIN_REFRESH_SECONDS)
    refresh_interval_seconds = _integer(schedule.get("refresh_interval_seconds", interval_seconds),
                                        "schedule.refresh_interval_seconds", MIN_REFRESH_SECONDS)
    refresh_state_file = relative(paths.get("refresh_state_file", "refresh-state.json"),
                                  "paths.refresh_state_file")
    discovery_offsets = source.get("discovery_date_offsets", [])
    if not isinstance(discovery_offsets, list) or len(discovery_offsets) > 32:
        raise ValueError("source.discovery_date_offsets must be an array of at most 32 offsets")
    discovery_date_offsets = tuple(_bounded_integer(value, "source.discovery_date_offsets", 0, nights - 1)
                                   for value in discovery_offsets)
    if len(set(discovery_date_offsets)) != len(discovery_date_offsets):
        raise ValueError("source.discovery_date_offsets must not contain duplicates")
    budget_strategy = _text(source.get("budget_strategy", "coverage_first"), "source.budget_strategy")
    if budget_strategy not in {"coverage_first", "balanced"}:
        raise ValueError("source.budget_strategy must be coverage_first or balanced")
    coverage_strategy = _text(source.get("coverage_strategy", budget_strategy), "source.coverage_strategy")
    if coverage_strategy not in {"coverage_first", "balanced", "horizon_fair"}:
        raise ValueError("source.coverage_strategy must be coverage_first, balanced, or horizon_fair")
    if "budget_strategy" in source and "coverage_strategy" in source and budget_strategy != coverage_strategy:
        raise ValueError("source.budget_strategy and source.coverage_strategy must agree when both are supplied")
    if "budget_strategy" not in source:
        budget_strategy = coverage_strategy
    min_training_rows = _integer(model.get("min_training_rows", 8), "model.min_training_rows")

    return Config(
        profile=profile, url=url, provider=provider, provider_file=provider_file, provider_script=provider_script,
        search_url_template=search_url_template, search_pages=search_pages,
        property_type=_text(source.get("property_type", ""), "source.property_type", allow_empty=True),
        latitude=latitude, longitude=longitude, guests=guests, guest_counts=guest_counts, nights=nights,
        start_date=start, interval_seconds=interval_seconds,
        poll_seconds=_integer(schedule.get("poll_seconds", 5), "schedule.poll_seconds"),
        occupancy_file=relative(paths.get("occupancy_file", "occupancy.json"), "paths.occupancy_file"),
        logistics_script=optional_path(paths.get("logistics_script"), "paths.logistics_script"),
        output_file=relative(paths.get("output_file", "forecast.json"), "paths.output_file"),
        audit_file=relative(paths.get("audit_file", "audit.json"), "paths.audit_file"),
        model_file=relative(model.get("model_file", paths.get("model_file", "model.json")), "paths.model_file"),
        history_file=optional_path(model.get("history_file", paths.get("history_file")), "model.history_file"),
        blotter_dir=relative(paths.get("blotter_dir", "/dev/shm/innpred"), "paths.blotter_dir"),
        radius_km=_number(source.get("radius_km", 5), "source.radius_km", 0, inclusive=False),
        max_pages=max_pages, max_requests=max_requests,
        request_delay_seconds=_number(source.get("request_delay_seconds", 2), "source.request_delay_seconds", 0),
        timeout_seconds=_number(source.get("timeout_seconds", 15), "source.timeout_seconds", 0, inclusive=False),
        retry_attempts=_integer(source.get("retry_attempts", 2), "source.retry_attempts", 0),
        user_agent=user_agent, respect_robots=respect_robots, currency=currency, max_guests=max_guests,
        empty_rooms_trigger=_integer(triggers.get("empty_rooms", 1), "triggers.empty_rooms", 0),
        occupied_rooms_trigger=_integer(triggers.get("occupied_rooms", 1), "triggers.occupied_rooms", 0),
        reservations_trigger=_integer(triggers.get("reservations", 1), "triggers.reservations", 0), once=once,
        l2=_number(model.get("l2", 1.0), "model.l2", 0),
        min_training_rows=min_training_rows,
        fetch_mode=fetch_mode, browser_wait_until=browser_wait_until,
        refresh_interval_seconds=refresh_interval_seconds, refresh_state_file=refresh_state_file,
        robots_cache_seconds=_bounded_integer(source.get("robots_cache_seconds", 21600),
                                              "source.robots_cache_seconds", 1, 86400),
        robots_timeout_seconds=_bounded_number(source.get("robots_timeout_seconds", 10),
                                               "source.robots_timeout_seconds", 0, 60),
        robots_max_bytes=_bounded_integer(source.get("robots_max_bytes", 512000),
                                           "source.robots_max_bytes", 1, 512000),
        robots_max_redirects=_bounded_integer(source.get("robots_max_redirects", 3),
                                               "source.robots_max_redirects", 0, 5),
        discovery_date_offsets=discovery_date_offsets,
        registry_freshness_seconds=_bounded_integer(source.get("registry_freshness_seconds", 604800),
                                                     "source.registry_freshness_seconds", 1, 31536000),
        observation_max_age_seconds=_bounded_integer(source.get("observation_max_age_seconds", 86400),
                                                      "source.observation_max_age_seconds", 1, 31536000),
        market_cache_file=relative(paths.get("market_cache_file", "market-cache.sqlite3"),
                                   "paths.market_cache_file"),
        browser_max_requests=_bounded_integer(source.get("browser_max_requests", 30),
                                               "source.browser_max_requests", 1, 1000),
        browser_timeout_seconds=_bounded_number(source.get("browser_timeout_seconds", 15),
                                                 "source.browser_timeout_seconds", 0, 60),
        budget_strategy=budget_strategy,
        forecast_interval_seconds=_bounded_integer(schedule.get("forecast_interval_seconds", interval_seconds),
                                                    "schedule.forecast_interval_seconds", 1, 31536000),
        event_journal_file=relative(paths.get("event_journal_file", "events.jsonl"),
                                    "paths.event_journal_file"),
        event_journal_max_bytes=_bounded_integer(paths.get("event_journal_max_bytes", 10 * 1024 * 1024),
                                                 "paths.event_journal_max_bytes", 1024, 1073741824),
        event_journal_files=_bounded_integer(paths.get("event_journal_files", 5),
                                             "paths.event_journal_files", 1, 64),
        cycle_state_file=relative(paths.get("cycle_state_file", "cycle-state.json"),
                                  "paths.cycle_state_file"),
        cycle_commit_file=relative(paths.get("cycle_commit_file", "cycle-commit.json"),
                                   "paths.cycle_commit_file"),
        message_dedup_file=relative(paths.get("message_dedup_file", "message-dedup.sqlite3"),
                                    "paths.message_dedup_file"),
        market_cache_retention_days=_bounded_integer(paths.get("market_cache_retention_days", 0),
                                                     "paths.market_cache_retention_days", 0, 36500),
        hook_sandbox=optional_bool(source.get("hook_sandbox", True), "source.hook_sandbox"),
        hook_writable_paths=path_list(paths.get("hook_writable_paths"), "paths.hook_writable_paths"),
        require_quote_timestamp=optional_bool(source.get("require_quote_timestamp", False),
                                              "source.require_quote_timestamp"),
        browser_allow_scripts=optional_bool(source.get("browser_allow_scripts", False),
                                            "source.browser_allow_scripts"),
        authorization_confirmed=optional_bool(source.get("authorization_confirmed", False),
                                               "source.authorization_confirmed"),
        compatibility_capture_dir=new_optional_path(source, "compatibility_capture_dir", "source"),
        live_evidence_level=live_evidence_level(source.get("live_evidence_level", "synthetic_only")),
        currency_conversions=currency_conversions(source.get("currency_conversions", [])),
        convert_currencies=optional_bool(source.get("convert_currencies", False), "source.convert_currencies"),
        occupancy_events_file=new_optional_path(paths, "occupancy_events_file", "paths"),
        occupancy_events_cursor_file=new_optional_path(paths, "occupancy_events_cursor_file", "paths"),
        message_journal_file=new_optional_path(paths, "message_journal_file", "paths"),
        hook_allowed_site_packages=site_packages(source.get("hook_allowed_site_packages", [])),
        hook_network=optional_bool(source.get("hook_network", False), "source.hook_network"),
        hook_uid=None if source.get("hook_uid") is None else _integer(source["hook_uid"], "source.hook_uid", 0),
        audit_backup_dir=new_optional_path(paths, "audit_backup_dir", "paths"),
        audit_retention_days=_bounded_integer(paths.get("audit_retention_days", 0),
                                              "paths.audit_retention_days", 0, 36500),
        event_journal_retention_days=_bounded_integer(paths.get("event_journal_retention_days", 0),
                                                       "paths.event_journal_retention_days", 0, 36500),
        backtest_folds=_integer(model.get("backtest_folds", 5), "model.backtest_folds"),
        backtest_min_training_rows=_integer(model.get("backtest_min_training_rows", min_training_rows),
                                             "model.backtest_min_training_rows"),
        canonical_output_db=new_optional_path(paths, "canonical_output_db", "paths"),
        coverage_strategy=coverage_strategy,
        message_journal_tombstone_limit=_bounded_integer(
            paths.get("message_journal_tombstone_limit", 8192),
            "paths.message_journal_tombstone_limit", 1, 1000000),
        occupancy_events_rotation_files=_bounded_integer(
            paths.get("occupancy_events_rotation_files", 5),
            "paths.occupancy_events_rotation_files", 0, 64),
        occupancy_events_max_line_bytes=_bounded_integer(
            paths.get("occupancy_events_max_line_bytes", 1024 * 1024),
            "paths.occupancy_events_max_line_bytes", 1, 16 * 1024 * 1024),
    )
