"""Command-line contracts for the standalone InnML compiler."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
COMPOSED = EXAMPLES / "innml"
pytestmark = pytest.mark.skipif(
    not (os.environ.get("INNML_READER") or shutil.which("innml-reader")
         or (ROOT / "build/innml-reader").is_file()), reason="build make innml-backend first")


def run(*args: object, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        [str(ROOT), *(filter(None, [os.environ.get("PYTHONPATH")]))])}
    return subprocess.run(
        [sys.executable, "-m", "innml", *(str(arg) for arg in args)],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_compile_bare_path_and_explicit_command():
    bare = run(COMPOSED / "profile-offline.innml")
    explicit = run("compile", COMPOSED / "profile-offline.innml")
    assert bare.returncode == explicit.returncode == 0
    assert bare.stderr == explicit.stderr == ""
    assert json.loads(bare.stdout) == json.loads(explicit.stdout)
    profile = json.loads(bare.stdout)
    assert profile["source"]["provider"] == "file"
    assert profile["source"]["provider_file"] == "market.innml"
    assert profile["forecast"]["guest_counts"] == [1, 2, 3, 2]
    assert profile["schedule"]["refresh_interval_seconds"] == 1800


@pytest.mark.parametrize("document", [
    COMPOSED / "profile-offline.innml",
    COMPOSED / "market.innml",
    COMPOSED / "occupancy.innml",
    COMPOSED / "history.innml",
    EXAMPLES / "profile-offline.innml",
])
def test_check_accepts_examples(document):
    result = run("check", document)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


def test_check_all_four_kinds_and_compile_matches_literal_data():
    compiled = {}
    for kind in ("market", "occupancy", "history"):
        result = run("compile", COMPOSED / f"{kind}.innml")
        assert result.returncode == 0, result.stderr
        compiled[kind] = json.loads(result.stdout)
    assert compiled["occupancy"] == {"reservations": 12, "occupied_rooms": 17, "empty_rooms": 8}
    assert compiled["market"]["source"]["property_type"] == "Hotel"
    assert compiled["market"]["quotes"][0]["currency"] == "USD"
    assert len(compiled["history"]["rows"]) == 12
    assert compiled["history"]["rows"][0]["offset"] == 2


def test_deps_reports_unique_absolute_edges_in_first_encounter_order():
    result = run("deps", COMPOSED / "profile-offline.innml")
    assert result.returncode == 0, result.stderr
    edges = json.loads(result.stdout)
    profile = str((COMPOSED / "profile-offline.innml").resolve())
    defaults = str((COMPOSED / "modules/profile-defaults.innml").resolve())
    site = str((COMPOSED / "modules/site.innml").resolve())
    assert edges == [
        {"importer": profile, "imported": defaults},
        {"importer": defaults, "imported": site},
    ]
    assert all(Path(edge["importer"]).is_absolute() for edge in edges)
    assert all(Path(edge["imported"]).is_absolute() for edge in edges)


def test_deps_of_literal_document_is_empty_array():
    result = run("deps", EXAMPLES / "profile-offline.innml")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == []


def test_compile_module_prints_only_exports(tmp_path):
    module = tmp_path / "module.innml"
    module.write_text(
        '(module (define public 1) (define private 2) (export public))\n',
        encoding="utf-8",
    )
    result = run("compile", module)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"public": 1}


def test_forward_reference_compiles_and_binding_cycle_is_distinct(tmp_path):
    forward = tmp_path / "forward.innml"
    forward.write_text(
        '(history (define early (ref later)) (define later 7) (rows (ref early)))\n',
        encoding="utf-8",
    )
    result = run("compile", forward)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"rows": 7}

    cycle = tmp_path / "cycle.innml"
    cycle.write_text(
        '(history (define a (ref b)) (define b (ref a)) (rows (ref a)))\n',
        encoding="utf-8",
    )
    result = run("compile", "--diagnostics", "json", cycle)
    assert result.returncode == 2
    assert json.loads(result.stderr)["code"] == "binding_cycle"


def test_legacy_reserved_single_value_fields_remain_data(tmp_path):
    document = tmp_path / "legacy.innml"
    document.write_text(
        '(history (define old.value) (import "./plain.innml") (export null)'
        ' ("quoted" quoted-key))\n',
        encoding="utf-8",
    )
    result = run("compile", document)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "define": "old.value",
        "import": "./plain.innml",
        "export": None,
        "quoted": "quoted-key",
    }


def test_malformed_single_value_declaration_is_reported_as_section(tmp_path):
    document = tmp_path / "profile.innml"
    document.write_text("(profile (define name))\n", encoding="utf-8")
    result = run("check", "--diagnostics", "json", document)
    assert result.returncode == 2
    assert json.loads(result.stderr)["code"] == "unknown_section"


def test_diagnostic_columns_use_tabs_crlf_and_unicode_code_points(tmp_path):
    document = tmp_path / "spans.innml"
    document.write_bytes(
        b'(market\r\n\t(source (record (name "\xc3\xa9") (x (ref missing)))))\r\n'
    )
    result = run("compile", "--diagnostics", "json", document)
    assert result.returncode == 2
    diagnostic = json.loads(result.stderr)
    assert diagnostic["code"] == "unknown_name"
    assert diagnostic["line"] == 2
    # Tab advances to column 9; "missing" starts at column 44.
    assert diagnostic["column"] == 44


def test_imports_resolve_from_the_importing_file_not_the_working_directory(tmp_path):
    copy = tmp_path / "moved"
    shutil.copytree(COMPOSED, copy)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = run("deps", copy / "profile-offline.innml", cwd=elsewhere)
    assert result.returncode == 0, result.stderr
    edges = json.loads(result.stdout)
    assert edges[0]["importer"] == str((copy / "profile-offline.innml").resolve())
    assert edges[0]["imported"] == str((copy / "modules/profile-defaults.innml").resolve())


def test_json_diagnostics_are_structured_and_stdout_stays_empty(tmp_path):
    document = tmp_path / "broken.innml"
    document.write_text("(profile (source (provider file)\n", encoding="utf-8")
    result = run("compile", "--diagnostics", "json", document)
    assert result.returncode == 2
    assert result.stdout == ""
    diagnostic = json.loads(result.stderr)
    assert re.fullmatch(r"[a-z][a-z0-9_]*", diagnostic["code"])
    assert Path(diagnostic["path"]).name == "broken.innml"
    assert diagnostic["line"] >= 1 and diagnostic["column"] >= 1
    assert diagnostic["message"]
    assert isinstance(diagnostic["related"], list)
    for related in diagnostic["related"]:
        assert set(related) == {"message", "path", "line", "column"}


def test_text_diagnostics_use_path_line_column_code(tmp_path):
    document = tmp_path / "broken.innml"
    document.write_text("(profile (model (l2 1) (l2 2)))\n", encoding="utf-8")
    result = run("check", document)
    assert result.returncode == 2
    assert result.stdout == ""
    first = result.stderr.splitlines()[0]
    assert re.match(r"^.*broken\.innml:\d+:\d+: [a-z][a-z0-9_]*: .+$", first)


def test_import_chain_error_identifies_the_failing_document(tmp_path):
    site = tmp_path / "site.innml"
    site.write_text("(module (define currency USD) (export currency))\n", encoding="utf-8")
    middle = tmp_path / "middle.innml"
    middle.write_text(
        '(module (import "site.innml" as site) (define price (ref site.missing))'
        " (export price))\n",
        encoding="utf-8",
    )
    root = tmp_path / "root.innml"
    root.write_text(
        '(market (import "middle.innml" as middle)'
        " (source (record (name (ref middle.price))))) \n",
        encoding="utf-8",
    )
    result = run("compile", "--diagnostics", "json", root)
    assert result.returncode == 2
    assert result.stdout == ""
    diagnostic = json.loads(result.stderr)
    assert Path(diagnostic["path"]).name in {"middle.innml", "site.innml"}
    assert "missing" in diagnostic["message"]


def test_missing_import_is_reported_at_the_importer(tmp_path):
    document = tmp_path / "root.innml"
    document.write_text('(market (import "absent.innml" as absent))\n', encoding="utf-8")
    result = run("compile", "--diagnostics", "json", document)
    assert result.returncode == 2
    diagnostic = json.loads(result.stderr)
    assert Path(diagnostic["path"]).name == "root.innml"
    assert "absent.innml" in diagnostic["message"]


def test_domain_diagnostic_has_stable_code_and_location(tmp_path):
    document = tmp_path / "profile.innml"
    document.write_text(
        '(profile (source (provider file) (provider_file "missing.json"))'
        " (forecast (nights 4)))\n",
        encoding="utf-8",
    )
    result = run("check", "--diagnostics", "json", document)
    assert result.returncode == 2
    diagnostic = json.loads(result.stderr)
    assert diagnostic["code"] == "invalid_profile"
    assert diagnostic["line"] >= 1 and diagnostic["column"] >= 1
    assert "missing.json" in diagnostic["message"]


def test_check_does_not_perform_operating_actions(tmp_path):
    copy = tmp_path / "innml"
    shutil.copytree(COMPOSED, copy)
    result = run("check", copy / "profile-offline.innml")
    assert result.returncode == 0, result.stderr
    assert not list(copy.glob("forecast.json"))
    assert not list(copy.glob("audit.json"))
    assert not list(copy.glob("model.json"))
    assert not list(copy.glob("blotter"))


def test_help_lists_all_commands():
    result = run("--help")
    assert result.returncode == 0
    for command in ("compile", "check", "deps"):
        assert command in result.stdout
