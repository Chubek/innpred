"""Public API contract; the module is supplied by the packaging/API task."""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest

import innpred

from conftest import write_json, write_profile


api = pytest.importorskip("innpred.api")


def _profile(tmp_path: Path) -> Path:
    write_json(tmp_path / "feed.json", {})
    return write_profile(
        tmp_path / "profile.toml",
        source={"provider": "file", "provider_file": "feed.json", "property_type": "Hotel"},
        forecast={"guests": 2, "nights": 1, "start_date": "2030-06-14"},
        paths={"output_file": "forecast.json", "audit_file": "audit.json",
               "model_file": "model.json", "blotter_dir": "blotter"},
    )


def _module_with_run(monkeypatch: pytest.MonkeyPatch, run):
    from innpred import runtime

    monkeypatch.setattr(runtime, "run", run)
    module = importlib.reload(api)
    monkeypatch.setattr(module, "run", run, raising=False)
    return module


def test_load_profile_and_version(tmp_path: Path):
    profile = _profile(tmp_path)
    config = api.load_profile(profile)
    assert config.once is False
    assert config.profile == profile.resolve()
    assert api.load_profile(profile, once=True).once is True
    assert api.version() == innpred.__version__
    assert isinstance(api.version(), str) and api.version()


def test_forecast_once_overrides_output_and_forces_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from innpred import runtime

    original_run = runtime.run
    profile = _profile(tmp_path)
    output = tmp_path / "custom" / "result.json"
    captured: dict = {}

    def fake_run(config):
        captured["config"] = config
        write_json(config.output_file, {"status": "ok", "cycle_id": "test-cycle", "trace": []})
        return 0

    def failed_run(config):
        return 7

    module = _module_with_run(monkeypatch, fake_run)
    try:
        result = module.forecast_once(str(profile), output=str(output))
        assert result["status"] == "ok" and result["cycle_id"] == "test-cycle"
        config = captured["config"]
        assert config.once is True
        assert config.output_file == output.resolve()
        assert config.audit_file == (tmp_path / "audit.json").resolve()
        assert output.exists()

        module = _module_with_run(monkeypatch, failed_run)
        with pytest.raises(RuntimeError):
            module.forecast_once(profile)
    finally:
        monkeypatch.setattr(runtime, "run", original_run)
        importlib.reload(api)
