"""Integration contracts for the optional libstone backend."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil

import pytest

from addons.mcp.operations import Operations
from innml import dump_document, load_document
from innpred.config import load
from innpred.forecast import backtest
from innpred.sources import _read_feed
from innpred.workers import _read_occupancy

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not (os.environ.get("INNML_READER") or shutil.which("innml-reader")
         or (ROOT / "build/innml-reader").is_file()), reason="build make innml-backend first")


def test_profile_equivalence():
    toml = load(ROOT / "examples/profile-offline.toml")
    innml = load(ROOT / "examples/profile-offline.innml")
    assert replace(innml, profile=toml.profile) == toml


def test_runtime_inputs_and_control_edits(tmp_path):
    text = (ROOT / "examples/profile-offline.innml").read_text()
    documents = {}
    for kind in ("market", "occupancy", "history"):
        data = json.loads((ROOT / f"examples/{kind}.json").read_text())
        documents[kind] = data
        (tmp_path / f"{kind}.innml").write_text(dump_document(kind, data))
        text = text.replace(f"{kind}.json", f"{kind}.innml")
    profile = tmp_path / "test.innml"
    profile.write_text(text)
    config = load(profile)
    assert _read_feed(config) == documents["market"]
    assert _read_occupancy(config)["empty_rooms"] == documents["occupancy"]["empty_rooms"]
    assert backtest(config) == backtest(load(ROOT / "examples/profile-offline.toml"))
    ops = Operations(profile)
    ops.profile_update({"forecast": {"nights": 3, "guest_counts": [1, 2, 3]}})
    assert load(profile).nights == 3
    ops.input_write("history", {"rows": []})
    assert ops.input_read("history") == {"rows": []}


@pytest.mark.parametrize("source", ["(profile", "(market) (occupancy)", "(profile (unknown))",
                                     "(profile (model (l2 1) (l2 2)))", "(market (rate 1e999))"])
def test_malformed_document(tmp_path, source):
    path = tmp_path / "bad.innml"
    path.write_text(source)
    with pytest.raises(ValueError, match="bad.innml"):
        load_document(path)


def test_literal_and_kind_roundtrip(tmp_path):
    path = tmp_path / "data.innml"
    data = {'weird "key': [True, 2, "2", {}, None, 'a\nb\\c', "تهران", ""]}
    path.write_text(dump_document("history", data))
    assert load_document(path, "history") == data
    with pytest.raises(ValueError, match="expected market"):
        load_document(path, "market")
