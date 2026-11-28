"""Small, stable Python entry points for embedding InnPRED.

The API is deliberately thin: configuration remains in the TOML profile,
the normal worker pipeline performs one audited cycle, and the resulting
forecast document is returned as a plain dictionary.  Nothing here imports
AI, network, or orchestration tooling.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import Config, load as load_profile
from .runtime import run
from .util import read_json

__all__ = ["Config", "forecast_once", "load_profile", "version"]


def forecast_once(profile: str | Path | Config, *, output: str | Path | None = None) -> dict[str, Any]:
    """Run exactly one forecast cycle and return the written forecast.

    ``profile`` is normally a path to a TOML profile.  Passing an already
    loaded :class:`Config` is also accepted for callers that need to adjust
    settings programmatically.  When ``output`` is supplied it replaces the
    profile's ``paths.output_file`` for this call only.
    """
    config = profile if isinstance(profile, Config) else load_profile(profile)
    output_file = config.output_file if output is None else Path(output).expanduser()
    config = replace(config, once=True, output_file=output_file)
    status = run(config)
    if status != 0:
        raise RuntimeError(f"forecast failed with status {status}")
    return read_json(config.output_file)


def version() -> str:
    """Return the installed InnPRED version string."""
    from . import __version__

    return __version__
