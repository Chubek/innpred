"""Domain contracts for InnML inputs shared by the CLI and MCP control."""
from dataclasses import replace
import os
import shutil
import tomllib
from pathlib import Path

import pytest

from addons.mcp.operations import Operations
from innml import InnMLError, compile_document, dump_document, load_document
from innml.domain import _occupancy_state, check_document, validate
from innpred.config import load
from innpred.forecast import _history_samples, backtest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not (os.environ.get("INNML_READER") or shutil.which("innml-reader")
         or (ROOT / "build/innml-reader").is_file()), reason="build make innml-backend first")


def _copy_examples(tmp_path, *names):
    for name in names:
        shutil.copy(ROOT / "examples" / name, tmp_path / name)


def test_profile_domain_matches_toml(tmp_path):
    _copy_examples(tmp_path, "profile-offline.toml", "market.json", "history.json", "occupancy.json")
    toml = load(tmp_path / "profile-offline.toml")
    data = tomllib.loads((tmp_path / "profile-offline.toml").read_text())
    data["forecast"]["start_date"] = data["forecast"]["start_date"].isoformat()
    path = tmp_path / "profile.innml"
    path.write_text(dump_document("profile", data))
    compilation = check_document(path, "profile")
    assert compilation.locations[()].path == path.resolve()
    assert replace(load(path), profile=toml.profile) == toml


def test_profile_error_maps_to_value_span(tmp_path):
    path = tmp_path / "bad.innml"
    (tmp_path / "market.json").write_text("{}")
    path.write_text(dump_document("profile", {
        "source": {"provider": "file", "provider_file": "market.json"},
        "forecast": {"nights": 0},
    }))
    expected = compile_document(path, "profile").locations[("forecast", "nights")]
    with pytest.raises(InnMLError) as caught:
        check_document(path, "profile")
    error = caught.value
    assert error.code == "invalid_profile"
    assert error.span == expected
    assert "forecast.nights" in error.message


def test_runtime_profile_load_reuses_domain_span(tmp_path):
    (tmp_path / "market.json").write_text("{}")
    path = tmp_path / "bad.innml"
    path.write_text(dump_document("profile", {
        "source": {"provider": "file", "provider_file": "market.json"},
        "forecast": {"nights": 0},
    }))
    expected = compile_document(path, "profile").locations[("forecast", "nights")]
    with pytest.raises(InnMLError) as caught:
        load(path)
    assert caught.value.code == "invalid_profile"
    assert caught.value.span == expected


def test_check_profile_does_not_execute_hooks_or_write_state(tmp_path):
    script = tmp_path / "provider.py"
    script.write_text('raise RuntimeError("check must not run the provider")\n')
    profile = tmp_path / "profile.innml"
    profile.write_text('(profile (source (provider script) (provider_script "provider.py")))')
    original_files = {path.name for path in tmp_path.iterdir()}
    assert check_document(profile, "profile").data["source"]["provider"] == "script"
    assert {path.name for path in tmp_path.iterdir()} == original_files


def test_occupancy_defaults_and_invalid_count(tmp_path):
    valid = tmp_path / "valid.innml"
    valid.write_text(dump_document("occupancy", {"reservations": 1, "occupied_rooms": 0, "empty_rooms": 2}))
    compilation = check_document(valid, "occupancy")
    assert "guests" not in compilation.data
    assert _occupancy_state(compilation)["guests"] == 0
    invalid = tmp_path / "invalid.innml"
    invalid.write_text(dump_document("occupancy", {"reservations": 1, "occupied_rooms": -1, "empty_rooms": 2}))
    with pytest.raises(InnMLError) as caught:
        check_document(invalid, "occupancy")
    assert caught.value.code == "invalid_occupancy"
    assert "occupied_rooms" in caught.value.message


def test_market_and_history_shape_without_row_filtering(tmp_path):
    market = tmp_path / "market.innml"
    data = {"source": {}, "properties": [{"property_id": "a"}], "quotes": [{"price": 1}],
            "coverage": {"complete": False}}
    market.write_text(dump_document("market", data))
    assert check_document(market, "market").data == data
    history = tmp_path / "history.innml"
    rows = [{"market_median": 100.0, "stay_date": "2030-01-01", "decision_date": "2029-12-01",
             "occupancy": {"occupied_rooms": 1}}]
    history.write_text(dump_document("history", {"rows": rows, "currency": "USD"}))
    compilation = check_document(history, "history")
    config = replace(load(ROOT / "examples/profile-offline.toml"), currency="USD")
    assert compilation.data["rows"] == rows
    assert _history_samples(compilation.data, "USD", config).samples == \
        _history_samples(load_document(history), "USD", config).samples


def test_history_requires_rows(tmp_path):
    path = tmp_path / "history.innml"
    path.write_text(dump_document("history", {"currency": "USD"}))
    with pytest.raises(InnMLError) as caught:
        check_document(path, "history")
    assert caught.value.code == "invalid_history"
    assert "array of rows" in caught.value.message
    config = replace(load(ROOT / "examples/profile-offline.toml"), history_file=path)
    with pytest.raises(InnMLError) as runtime_error:
        backtest(config)
    assert runtime_error.value.as_dict() == caught.value.as_dict()


def test_module_has_no_input_contract(tmp_path):
    path = tmp_path / "module.innml"
    path.write_text('(module (define value 1) (export value))')
    compilation = check_document(path)
    assert compilation.kind == "module" and compilation.data == {"value": 1}
    validate(compilation)


def test_composed_documents_are_read_only(tmp_path):
    source = ROOT / "examples/innml"
    shutil.copytree(source, tmp_path / "innml")
    profile = tmp_path / "innml/profile-offline.innml"
    original = profile.read_bytes()
    ops = Operations(profile)
    assert ops.profile_read()["composed"] is True
    with pytest.raises(ValueError, match="read-only"):
        ops.profile_update({"forecast": {"nights": 3}})
    assert profile.read_bytes() == original
    occupancy = tmp_path / "innml/occupancy.innml"
    occupancy_original = occupancy.read_bytes()
    with pytest.raises(ValueError, match="read-only"):
        ops.input_write("occupancy", {"reservations": 1, "occupied_rooms": 1, "empty_rooms": 1})
    assert occupancy.read_bytes() == occupancy_original
    with pytest.raises(ValueError, match="read-only"):
        ops.input_write("history", {"rows": []})


def test_literal_mcp_update_validates_and_rolls_back(tmp_path):
    _copy_examples(tmp_path, "profile-offline.toml", "market.json", "history.json", "occupancy.json")
    toml = tomllib.loads((tmp_path / "profile-offline.toml").read_text())
    toml["forecast"]["start_date"] = toml["forecast"]["start_date"].isoformat()
    toml["model"]["history_file"] = "history.innml"
    profile = tmp_path / "profile.innml"
    profile.write_text(dump_document("profile", toml))
    ops = Operations(profile)
    original = profile.read_bytes()
    with pytest.raises(ValueError):
        ops.profile_update({"forecast": {"nights": 0}})
    assert profile.read_bytes() == original
    ops.profile_update({"model": {"l2": 0.5}})
    assert load(profile).l2 == 0.5
    history = tmp_path / "history.innml"
    history.write_text(dump_document("history", {"rows": []}))
    ops.input_write("history", {"rows": []})
    with pytest.raises(ValueError):
        ops.input_write("history", {"rows": {}})
    assert check_document(history, "history").data == {"rows": []}


def test_mcp_input_read_is_language_only_and_modules_cannot_be_overwritten(tmp_path):
    (tmp_path / "market.json").write_text("{}")
    profile = tmp_path / "profile.innml"
    profile.write_text(dump_document("profile", {
        "source": {"provider": "file", "provider_file": "market.json"},
        "forecast": {"nights": 1},
        "paths": {"occupancy_file": "occupancy.innml"},
        "model": {"history_file": "history.innml"},
    }))
    history = tmp_path / "history.innml"
    history.write_text(dump_document("history", {"currency": "USD"}))
    ops = Operations(profile)
    # Inspection parity: runtime/check validate rows, input_read does not.
    assert ops.input_read("history") == {"currency": "USD"}
    module = tmp_path / "module.innml"
    module.write_text("(module)\n")
    profile.write_text(dump_document("profile", {
        "source": {"provider": "file", "provider_file": "market.json"},
        "forecast": {"nights": 1},
        "paths": {"occupancy_file": "occupancy.innml"},
        "model": {"history_file": "module.innml"},
    }))
    original = module.read_bytes()
    with pytest.raises(InnMLError):
        Operations(profile).input_write("history", {"rows": []})
    assert module.read_bytes() == original
