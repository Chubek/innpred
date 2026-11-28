"""InnPRED: comparable-property nightly price forecasts."""

__version__ = "0.2.0"

# Imported after __version__ so innpred.api can read the package version
# lazily without a circular import.
from .api import forecast_once, version  # noqa: E402

__all__ = ["__version__", "forecast_once", "version"]
