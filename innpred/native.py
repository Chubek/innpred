"""Optional ctypes access to the standalone InnPRED numerical ABI v2."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
from typing import Iterator

from .forecast import (
    MAX_MULTIPLIER, MIN_MULTIPLIER, _forecast_values, _ridge_inputs, _trace_inputs,
    fit_ridge as _python_fit_ridge,
)

_DOUBLE = ctypes.c_double
_VECTOR = ctypes.POINTER(_DOUBLE)
_SIZE = ctypes.c_size_t


def _paths() -> Iterator[Path]:
    configured = os.environ.get("INNPRED_LIB")
    if configured:
        try:
            yield Path(configured).expanduser().absolute()
        except (OSError, RuntimeError, ValueError):
            return
    else:
        yield Path("build/libinnpred.so").absolute()
        yield Path(__file__).resolve().parent.parent / "build" / "libinnpred.so"


def _load() -> tuple[ctypes.CDLL | None, str | None]:
    for path in dict.fromkeys(_paths()):
        try:
            lib = ctypes.CDLL(str(path))
            lib.innpred_version.argtypes = []
            lib.innpred_version.restype = ctypes.c_char_p
            abi_version = lib.innpred_version().decode("ascii")
            if abi_version.split(".", 1)[0] != "2":
                continue
            lib.innpred_fit_ridge.argtypes = [_VECTOR, _VECTOR, _SIZE, _SIZE, _DOUBLE, _VECTOR]
            lib.innpred_fit_ridge.restype = ctypes.c_int
            lib.innpred_forecast_trace.argtypes = [
                _VECTOR, _VECTOR, _VECTOR, _SIZE, _SIZE, _DOUBLE, _DOUBLE, _VECTOR,
            ]
            lib.innpred_forecast_trace.restype = ctypes.c_int
            return lib, abi_version
        except (OSError, ValueError, AttributeError):
            continue
    return None, None


_lib, _version = _load()
available: bool = _lib is not None


def version() -> str | None:
    """Return the native library version, or None for the Python fallback."""
    return _version


def _array(values: list[float]) -> ctypes.Array:
    return (_DOUBLE * len(values))(*values)


def fit_ridge(X: list[list[float]], y: list[float], l2: float) -> list[float]:
    """Fit the same dense ridge system as forecast.fit_ridge."""
    if _lib is None:
        return _python_fit_ridge(X, y, l2)
    X, y, l2 = _ridge_inputs(X, y, l2)
    cols = len(X[0])
    out = (_DOUBLE * cols)()
    status = _lib.innpred_fit_ridge(_array([v for row in X for v in row]), _array(y), len(X), cols, l2, out)
    if status != 0:
        raise ValueError("native ridge fit failed (singular, non-finite or out of memory)")
    return list(out)


def forecast_trace(
    features: list[list[float]], weights: list[float], base_prices: list[float],
    min_multiplier: float = MIN_MULTIPLIER, max_multiplier: float = MAX_MULTIPLIER,
) -> list[float]:
    """Return unrounded prices for positive baselines; no market processing is done here."""
    if _lib is None:
        return _forecast_values(features, weights, base_prices, min_multiplier, max_multiplier)
    features, weights, base_prices, min_multiplier, max_multiplier = _trace_inputs(
        features, weights, base_prices, min_multiplier, max_multiplier,
    )
    out = (_DOUBLE * len(base_prices))()
    status = _lib.innpred_forecast_trace(
        _array([v for row in features for v in row]), _array(weights), _array(base_prices),
        len(features), len(weights), min_multiplier, max_multiplier, out,
    )
    if status != 0:
        raise ValueError("native forecast produced a non-finite or nonpositive price")
    return list(out)
