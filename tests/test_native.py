"""Optional C ABI v2 must agree with the Python numerical fallback."""
from __future__ import annotations

import math

import pytest

from innpred.forecast import _forecast_values, fit_ridge as python_fit_ridge


def test_native_version_and_ridge_agreement(native_lib):
    assert native_lib.available is True
    assert native_lib.version().split(".", 1)[0] == "2"
    X = [[1.0, float(index), math.sin(index / 3.0)] for index in range(12)]
    y = [2.0 + 0.5 * row[1] - 0.25 * row[2] for row in X]
    weights = native_lib.fit_ridge(X, y, 0.75)
    expected = python_fit_ridge(X, y, 0.75)
    assert weights == pytest.approx(expected, rel=1e-10, abs=1e-10)
    assert all(math.isfinite(value) for value in weights)


def test_native_forecast_agreement(native_lib):
    features = [
        [1.0, 0.4, 0.2, 0.3, 0.1, 0.0, 0.0, 0.5, 0.1, 0.2],
        [1.0, 0.8, 0.6, 0.9, 0.5, 1.0, 0.3, 0.8, 0.6, 0.4],
    ]
    weights = [0.0, 0.16, 0.10, -0.03, 0.05, 0.04, 0.0, 0.0, 0.0, 0.0]
    base = [100.0, 250.0]
    native = native_lib.forecast_trace(features, weights, base, 0.65, 1.60)
    expected = _forecast_values(features, weights, base, 0.65, 1.60)
    assert native == pytest.approx(expected, rel=1e-12, abs=1e-12)
    with pytest.raises(ValueError):
        native_lib.forecast_trace(features, weights, [0.0, 1.0])


def test_python_fallback_without_library(tmp_path, monkeypatch):
    import importlib

    from innpred import native

    monkeypatch.setenv("INNPRED_LIB", str(tmp_path / "absent-libinnpred.so"))
    fallback = importlib.reload(native)
    try:
        assert fallback.available is False
        assert fallback.version() is None
        X = [[1.0, float(index)] for index in range(5)]
        y = [1.0 + 2.0 * row[1] for row in X]
        assert fallback.fit_ridge(X, y, 0.5) == pytest.approx(python_fit_ridge(X, y, 0.5))
        features = [[1.0, 0.2], [1.0, 0.5]]
        weights = [0.1, 0.2]
        base = [100.0, 200.0]
        assert fallback.forecast_trace(features, weights, base) == pytest.approx(
            _forecast_values(features, weights, base, 0.65, 1.60)
        )
    finally:
        monkeypatch.undo()
        importlib.reload(native)
