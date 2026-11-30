"""Profile-scoped operations shared by MCP and HTTP control."""
import inspect
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import tomllib
from dataclasses import asdict
from datetime import date
from pathlib import Path

from innml import compile_document, dump_document, load_document
from innml.domain import check_document
from innpred.blotter import Blotter
from innpred.cache import MarketCache
from innpred.captures import verify_captures
from innpred.commit import repair_cycle_commit, verify_cycle_commit
from innpred.config import load
from innpred.forecast import backtest, build_model, forecast_trace
from innpred.parsers import offers, records
from innpred.provider import get_provider
from innpred.refresh import RefreshGate
from innpred.util import atomic_json, read_json
from innpred.workers import _read_occupancy, _validate_occupancy

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = {
    "forecast": "guests guest_counts nights start_date",
    "schedule": "interval_seconds poll_seconds forecast_interval_seconds refresh_interval_seconds",
    "model": "l2 min_training_rows backtest_folds backtest_min_training_rows",
    "triggers": "occupied_rooms empty_rooms reservations",
    "paths": "message_journal_tombstone_limit occupancy_events_rotation_files occupancy_events_max_line_bytes",
    "source": "url search_url_template property_type latitude longitude radius_km currency max_guests search_pages max_pages max_requests request_delay_seconds timeout_seconds retry_attempts user_agent respect_robots fetch_mode browser_timeout_seconds browser_max_requests browser_wait_until robots_cache_seconds robots_timeout_seconds robots_max_bytes robots_max_redirects discovery_date_offsets budget_strategy registry_freshness_seconds observation_max_age_seconds require_quote_timestamp hook_sandbox browser_allow_scripts authorization_confirmed live_evidence_level convert_currencies currency_conversions coverage_strategy hook_allowed_site_packages hook_network hook_uid",
}
TYPES = {str: "string", int: "integer", dict: "object", list: "array"}


def literal(value):
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(map(literal, value)) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {literal(v)}" for k, v in value.items()) + " }"
    if value is None:
        raise ValueError("expected a TOML scalar, array or inline table")
    return json.dumps(value, allow_nan=False, ensure_ascii=False)


class Operations:
    def __init__(self, profile):
        self.profile = Path(profile).resolve(strict=True)
        load(self.profile)
        self.lock = threading.RLock()
        self.child = None
        self.mode = None
        self.tools = {name: getattr(self, name) for name in dir(type(self))
                      if name.startswith(("profile_", "input_", "cycle_", "service_", "market_",
                                          "history_", "model_", "forecast_", "diagnostics_", "page_",
                                           "commit_", "capture_", "innml_"))}

    def catalog(self):
        result = []
        for name, fn in self.tools.items():
            params = inspect.signature(fn).parameters
            props = {k: {"type": TYPES[v.annotation]} for k, v in params.items()}
            required = [k for k, v in params.items() if v.default is inspect.Parameter.empty]
            result.append({"name": name, "description": fn.__doc__, "inputSchema": {
                "type": "object", "properties": props, "required": required, "additionalProperties": False}})
        return result

    def call(self, name, arguments):
        with self.lock:
            if name not in self.tools or not isinstance(arguments, dict):
                raise ValueError("unknown tool or invalid arguments")
            fn = self.tools[name]
            bound = inspect.signature(fn).bind(**arguments)
            for key, value in bound.arguments.items():
                if type(value) is not inspect.signature(fn).parameters[key].annotation:
                    raise ValueError(f"invalid type for {key}")
            return fn(**arguments)

    def profile_read(self):
        """Read configured profile and available editable keys."""
        if self.profile.suffix == ".innml":
            compilation = compile_document(self.profile, "profile")
            return {"profile": compilation.data, "editable": SETTINGS,
                    "composed": compilation.composed}
        return {"profile": tomllib.loads(self.profile.read_text()), "editable": SETTINGS}

    def profile_update(self, changes: dict):
        """Update named profile settings atomically. Use null to restore a default."""
        if self._active():
            raise ValueError("stop the active job before changing its settings")
        snapshot = self.profile_read()
        if snapshot.get("composed"):
            raise ValueError("composed documents are read-only; edit their source literals instead")
        doc = snapshot["profile"]
        for section, patch in changes.items():
            if section not in SETTINGS or not isinstance(patch, dict):
                raise ValueError("unknown settings section")
            for key, value in patch.items():
                if key not in SETTINGS[section].split():
                    raise ValueError(f"unsupported setting {section}.{key}")
                if value is None:
                    doc.setdefault(section, {}).pop(key, None)
                else:
                    doc.setdefault(section, {})[key] = value
        # Validate with InnPRED in the same directory to preserve relative paths.
        with tempfile.NamedTemporaryFile(mode="w", dir=self.profile.parent, suffix=self.profile.suffix, delete=False) as f:
            tmp = Path(f.name)
        try:
            tmp.write_text(dump_document("profile", doc) if self.profile.suffix == ".innml" else "\n".join(f"[{json.dumps(section)}]\n" + "\n".join(
                f"{json.dumps(k)} = {literal(v)}" for k, v in values.items()) + "\n"
                for section, values in doc.items()))
            if self.profile.suffix == ".innml":
                check_document(tmp, "profile")
            else:
                load(tmp)
            os.replace(tmp, self.profile)
        finally:
            tmp.unlink(missing_ok=True)
        return self.profile_read()

    def _active(self):
        return self.child is not None and self.child.poll() is None

    def _start(self, once):
        if self._active():
            raise ValueError("a supervisor or forecast cycle is already running")
        args = [sys.executable, "-m", "innpred", "--profile", str(self.profile)]
        if once:
            args.append("--once")
        self.child = subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=sys.stderr,
                                      start_new_session=True)
        self.mode = "once" if once else "continuous"
        return self.service_status()

    def cycle_start(self):
        """Start one audited discovery, collection, normalization, training and forecast cycle."""
        return self._start(True)

    def service_start(self):
        """Start continuous occupancy monitoring and scheduled forecast cycles."""
        return self._start(False)

    def service_status(self):
        """Read the managed supervisor PID, run mode and exit status."""
        return {"active": self._active(), "mode": self.mode,
                "pid": self.child.pid if self.child else None,
                "exit_code": self.child.poll() if self.child else None}

    def service_stop(self):
        """Stop the managed supervisor and its workers."""
        if self._active():
            self.child.terminate()
            try:
                self.child.wait(20)
            except subprocess.TimeoutExpired:
                os.killpg(self.child.pid, signal.SIGKILL)
                self.child.wait()
        return self.service_status()

    def input_read(self, kind: str):
        """Read occupancy, history or feed input from the configured profile."""
        c = load(self.profile)
        if kind == "occupancy":
            return _read_occupancy(c)
        path = {"history": c.history_file, "feed": c.provider_file}.get(kind)
        if path is None:
            raise ValueError("requested file input is not configured")
        if path.suffix == ".innml":
            document_kind = "market" if kind == "feed" else kind
            return load_document(path, document_kind)
        return json.loads(path.read_text())

    def _innml_input(self, kind):
        if kind == "profile":
            path = self.profile
        elif kind in {"market", "occupancy", "history"}:
            config = load(self.profile)
            path = {
                "market": config.provider_file if config.provider == "file" else None,
                "occupancy": config.occupancy_file if config.logistics_script is None else None,
                "history": config.history_file,
            }[kind]
        else:
            raise ValueError("choose profile, market, occupancy or history")
        if path is None or path.suffix != ".innml":
            raise ValueError(f"no InnML {kind} file is configured")
        return path

    def innml_check(self, kind: str = "profile"):
        """Validate the configured InnML profile, market, occupancy or history file offline."""
        compilation = check_document(self._innml_input(kind), kind)
        return {"kind": kind, "status": "ok", "composed": compilation.composed}

    def innml_compile(self, kind: str = "profile"):
        """Compile the configured InnML profile, market, occupancy or history file to JSON data."""
        compilation = compile_document(self._innml_input(kind), kind)
        return {"kind": kind, "data": compilation.data, "composed": compilation.composed}

    def innml_deps(self, kind: str = "profile"):
        """List resolved import edges for the configured InnML profile, market, occupancy or history file."""
        compilation = compile_document(self._innml_input(kind), kind)
        return {"kind": kind, "dependencies": [
            {"importer": str(importer), "imported": str(imported)}
            for importer, imported in compilation.dependencies
        ]}

    def input_write(self, kind: str, data: dict):
        """Replace configured occupancy, history or file-provider JSON atomically."""
        c = load(self.profile)
        if kind == "occupancy" and not c.logistics_script:
            _validate_occupancy(data)
            path = c.occupancy_file
        elif kind == "history" and isinstance(data.get("rows"), list):
            path = c.history_file
        elif kind == "feed" and c.provider == "file" and all(isinstance(data.get(k), list)
                                                               for k in ("properties", "quotes")):
            path = c.provider_file
        else:
            raise ValueError("invalid input kind, shape or provider")
        if not path:
            raise ValueError("input file is not configured")
        if path.suffix == ".innml":
            document_kind = "market" if kind == "feed" else kind
            if path.is_file() and compile_document(path, document_kind).composed:
                raise ValueError("composed documents are read-only; edit their source literals instead")
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                tmp = Path(stream.name)
            try:
                tmp.write_text(dump_document(document_kind, data), encoding="utf-8")
                check_document(tmp, document_kind)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        else:
            atomic_json(path, data)
        return {"updated": kind}

    def market_cycles(self, limit: int = 20):
        """List the newest archived market cycle identifiers."""
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be 1 through 1000")
        with MarketCache(load(self.profile).market_cache_file) as cache:
            return [dict(id=row[0], created_at=row[1]) for row in cache.connection.execute(
                "SELECT cycle_id,created_at FROM cycles ORDER BY created_at DESC LIMIT ?", (limit,))]

    def market_snapshot(self, cycle_id: str):
        """Read a cycle's normalized offers, property identities, provenance and per-night coverage."""
        with MarketCache(load(self.profile).market_cache_file) as cache:
            market = cache.read_cycle(cycle_id)
        if market is None:
            raise ValueError("unknown cycle")
        return market

    def market_provider(self):
        """Inspect source capabilities and the current live refresh decision."""
        c = load(self.profile)
        out = asdict(get_provider(c.provider).capabilities)
        if c.provider == "booking_page":
            out["refresh"] = RefreshGate(c.refresh_state_file, c.refresh_interval_seconds).due().policy_state().as_dict()
        return out

    def page_parse(self, html: str):
        """Inspect property records and offers from supplied HTML without fetching URLs."""
        diagnostics = []
        items, links = records(html, diagnostics=diagnostics)
        return {"properties": items, "offers": [offers(i, diagnostics=diagnostics) for i in items],
                "links": list(links), "diagnostics": diagnostics}

    def history_backtest(self):
        """Backtest configured history against the market median."""
        return backtest(load(self.profile))

    def model_fit(self, cycle_id: str, occupancy: dict):
        """Fit a preview model on configured history for an archived market."""
        market = self.market_snapshot(cycle_id)
        return build_model(load(self.profile), market, _validate_occupancy(occupancy),
                           market["horizon"], market["guest_counts"])

    def forecast_preview(self, cycle_id: str, occupancy: dict, model: dict):
        """Price an archived market with supplied occupancy and model, without publishing."""
        market = self.market_snapshot(cycle_id)
        return forecast_trace(market, _validate_occupancy(occupancy), market["guest_counts"], model, load(self.profile))

    def diagnostics_read(self, kind: str, limit: int = 100):
        """Read latest forecast, model, audit records or ring events."""
        c = load(self.profile)
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be 1 through 1000")
        if kind == "events":
            ring = Blotter(c.blotter_dir)
            try:
                return ring.read(limit)
            finally:
                ring.close()
        if kind == "audit":
            return read_json(c.audit_file)["records"][-limit:]
        if kind in {"forecast", "model"}:
            return read_json(c.output_file if kind == "forecast" else c.model_file)
        raise ValueError("unknown diagnostic")

    def commit_verify(self):
        """Check committed cycle outputs, canonical store and archived market against the validated record."""
        return verify_cycle_commit(load(self.profile))

    def commit_repair(self):
        """Restore drifted cycle outputs from one validated record; requires the supervisor stopped."""
        if self._active():
            raise ValueError("stop the active job before repairing its outputs")
        return repair_cycle_commit(load(self.profile))

    def capture_verify(self):
        """Inspect operator-supplied sanitized captures offline; establishes no live compatibility."""
        return verify_captures(load(self.profile).compatibility_capture_dir)

    def market_discover(self):
        """Begin manual acquisition, reserving the normal live refresh budget."""
        from innpred.util import horizon_dates
        from dataclasses import replace

        if self._active():
            raise ValueError("stop the supervisor before manual collection")
        c = load(self.profile)
        days = horizon_dates(c.start_date, c.nights)
        c = replace(c, start_date=date.fromisoformat(days[0]))
        if c.provider == "booking_page":
            from uuid import uuid4
            claim = RefreshGate(c.refresh_state_file, c.refresh_interval_seconds).claim(uuid4().hex)
            if not claim.allowed:
                raise ValueError(f"refresh deferred: {claim.reason}")
        self.manual = None
        discovery = get_provider(c.provider).discover(c)
        self.manual = [c, days, discovery, None]
        return discovery

    def market_collect(self):
        """Collect nightly quotes once for the most recent manual discovery."""
        if not getattr(self, "manual", None) or self.manual[3] is not None:
            raise ValueError("start a new manual discovery first")
        c, days, discovery, _ = self.manual
        self.manual[3] = False
        quotes = get_provider(c.provider).fetch_quotes(c, discovery, days, list(c.guest_counts))
        self.manual[3] = quotes
        return quotes

    def market_normalize(self):
        """Normalize the most recent manual collection and report coverage."""
        from innpred.market import normalize_market
        if not getattr(self, "manual", None) or not isinstance(self.manual[3], dict):
            raise ValueError("complete manual collection first")
        c, days, discovery, quotes = self.manual
        return normalize_market(discovery, quotes, c, days, list(c.guest_counts), _read_occupancy(c))
