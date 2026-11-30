"""Validate evaluated InnML data against InnPRED's offline input contracts."""
from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from . import Compilation, InnMLError, compile_document

if TYPE_CHECKING:
    from innpred.config import Config


_PROFILE_ALIASES = {
    ("source", "provider_file"): ("paths", "provider_file"),
    ("source", "provider_script"): ("paths", "provider_script"),
    ("source", "max_guests"): ("forecast", "max_guests"),
    ("source", "currency"): ("forecast", "currency"),
    ("model", "model_file"): ("paths", "model_file"),
    ("model", "history_file"): ("paths", "history_file"),
}
_PROFILE_FIELDS = re.compile(r"\b(?:source|forecast|schedule|paths|model|triggers)(?:\.[a-z_]+)+\b")


def _fail(compilation: Compilation, exc: ValueError, *fields: tuple) -> NoReturn:
    locations = compilation.locations
    # Try actual value spans before falling back to the nearest enclosing form.
    for depth in range(max(map(len, fields), default=0), 0, -1):
        for field in fields:
            if len(field) >= depth and field[:depth] in locations:
                raise InnMLError(f"invalid_{compilation.kind}", locations[field[:depth]], str(exc)) from exc
    raise InnMLError(f"invalid_{compilation.kind}", locations[()], str(exc)) from exc


def _profile_config(compilation: Compilation, *, once: bool = False) -> Config:
    from innpred.config import _config_from_data

    try:
        return _config_from_data(compilation.data, compilation.locations[()].path, once=once)
    except ValueError as exc:
        # Reuse field names from the config errors so the TOML validator need not
        # depend on InnML. Some options also have an older section spelling.
        message = str(exc)
        fields = [tuple(key.split(".")) for key in _PROFILE_FIELDS.findall(message)]
        section = re.match(r"(source|forecast|schedule|paths|model|triggers) must be a TOML table", message)
        if section:
            fields = [(section.group(1),)]
        elif message.startswith("search pagination"):
            fields = [("source", "search_url_template"), ("source", "search_pages")]
        elif message.startswith("forecast horizon"):
            fields = [("forecast", "nights"), ("forecast", "start_date")]
        mapped = []
        for field in fields:
            mapped.append(field)
            alias = _PROFILE_ALIASES.get(field)
            section = compilation.data.get(field[0])
            if alias is not None and not (isinstance(section, dict) and field[1] in section):
                mapped.append(alias)
        _fail(compilation, exc, *mapped)


def _occupancy_state(compilation: Compilation) -> dict:
    from innpred.workers import _validate_occupancy

    try:
        return _validate_occupancy(compilation.data)
    except ValueError as exc:
        field = re.match(r"occupancy\.(\w+)", str(exc))
        _fail(compilation, exc, *([(field.group(1),)] if field else []))


def validate(compilation: Compilation) -> None:
    """Check domain structure, not individual market/history rows or live inputs."""
    if compilation.kind == "profile":
        _profile_config(compilation)
    elif compilation.kind == "occupancy":
        _occupancy_state(compilation)
    elif compilation.kind == "market":
        from innpred.sources import _validate_feed_shape

        try:
            _validate_feed_shape(compilation.data)
        except ValueError as exc:
            field = re.match(r"authorized provider '(\w+)'", str(exc))
            _fail(compilation, exc, *([(field.group(1),)] if field else []))
    elif compilation.kind == "history":
        from innpred.forecast import _require_history_rows

        try:
            _require_history_rows(compilation.data)
        except ValueError as exc:
            _fail(compilation, exc, ("rows",))
    # Modules have no InnPRED input contract beyond valid language semantics.


def check_document(path: str | Path, expected: str | None = None) -> Compilation:
    """Compile and validate a document without performing any operating action."""
    compilation = compile_document(path, expected)
    validate(compilation)
    return compilation
