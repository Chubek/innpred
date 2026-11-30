"""Independent compatibility, adversarial and installed-package checks.

These tests deliberately exercise the public contracts from outside the
reader/language/domain/CLI implementations.  They are not a replacement for
the focused tests owned by those layers; they catch integration regressions
such as a legacy document changing meaning, an import graph escaping its
canonical paths, a composed document becoming writable, or an installed wheel
depending on files that only exist in a source checkout.
"""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import textwrap

import pytest

import innml
from innml import InnMLError
from innml.domain import check_document


ROOT = Path(__file__).resolve().parents[1]
needs_reader = pytest.mark.skipif(
    not (os.environ.get("INNML_READER") or shutil.which("innml-reader")
         or (ROOT / "build/innml-reader").is_file()),
    reason="build make innml-backend first",
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return path


def _error(path: Path, *fragments: str, span_path: Path | None | str = "same") -> InnMLError:
    with pytest.raises(InnMLError) as captured:
        innml.compile_document(path)
    error = captured.value
    assert error.code and error.code == error.code.lower()
    if span_path is not None:
        expected = path if span_path == "same" else span_path
        assert error.span.path == Path(expected).resolve()
    haystack = f"{error.code} {error.message}".lower()
    for fragment in fragments:
        assert fragment.lower() in haystack
    return error


def _run(*args: str, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=120, check=False)


def test_toml_and_json_paths_are_independent_of_the_native_reader(monkeypatch, tmp_path):
    """TOML/JSON users must not need a reader merely because InnML is installed."""
    monkeypatch.setenv("INNML_READER", str(tmp_path / "missing-reader"))
    from innpred.config import load
    from innpred.forecast import backtest
    from innpred.sources import _read_feed
    from innpred.workers import _read_occupancy

    toml = load(ROOT / "examples/profile-offline.toml")
    assert backtest(toml) == backtest(toml)
    assert _read_feed(toml) == json.loads(
        (ROOT / "examples/market.json").read_text(encoding="utf-8"))
    assert _read_occupancy(toml)["empty_rooms"] == json.loads(
        (ROOT / "examples/occupancy.json").read_text(encoding="utf-8"))["empty_rooms"]
    # dump_document is a pure Python compatibility surface.
    assert innml.dump_document("occupancy", {"reservations": 1, "occupied_rooms": 2,
                                             "empty_rooms": 3}).startswith("(occupancy")


@needs_reader
def test_legacy_literal_documents_match_json_inputs(tmp_path):
    for kind in ("market", "occupancy", "history"):
        data = json.loads((ROOT / f"examples/{kind}.json").read_text(encoding="utf-8"))
        path = tmp_path / f"{kind}.innml"
        path.write_text(innml.dump_document(kind, data), encoding="utf-8")
        assert innml.load_document(path, kind) == data
        compilation = check_document(path, kind)
        assert compilation.kind == kind
        assert not compilation.composed
        assert compilation.locations[()].path == path.resolve()


@needs_reader
def test_legacy_arity_and_quoted_keys_stay_literal(tmp_path):
    # Arity one remains a legacy single-value field; quoted keys are always
    # legacy, even in a module.  Arity two/three is a declaration.
    literal = ROOT / "tests/fixtures/innml/legacy-fields.innml"
    expected = {
        "define": "old.value",
        "import": "./plain.innml",
        "export": None,
        "values": [
            "ref", "old.value", True, "true", False, "false", None, "null",
            "01", "1", 1, 0,
            {"define": "simple", "import": "simple", "ref": "β"},
        ],
    }
    compilation = innml.compile_document(literal)
    assert compilation.data == expected
    assert compilation.dependencies == ()
    assert not compilation.composed
    assert [type(value) for value in compilation.data["values"]] == [
        type(value) for value in expected["values"]
    ]
    path = tmp_path / "roundtrip.innml"
    path.write_text(innml.dump_document("history", expected), encoding="utf-8")
    assert innml.load_document(path, "history") == expected

    declared = _write(tmp_path / "declared.innml", """
        (history (define answer 42) (rows (list (ref answer))))
    """)
    assert innml.compile_document(declared).data == {"rows": [42]}
    assert innml.compile_document(declared).composed

    quoted = _write(tmp_path / "quoted.innml", """
        (module ("define" answer 42))
    """)
    _error(quoted, "module")


@needs_reader
def test_ref_is_only_special_in_value_position(tmp_path):
    literal = _write(tmp_path / "refs.innml", """
        (history (rows (list ref foo.bar (record (ref x)))))
    """)
    assert innml.compile_document(literal).data == {
        "rows": ["ref", "foo.bar", {"ref": "x"}]
    }
    unknown = _write(tmp_path / "unknown.innml", """
        (history (rows (list (ref foo))))
    """)
    _error(unknown, "foo")
    quoted = _write(tmp_path / "quoted-ref.innml", """
        (history (rows (list (ref "foo"))))
    """)
    _error(quoted, "ref")


@needs_reader
def test_module_exports_and_imported_root_kind(tmp_path):
    module = _write(tmp_path / "private.innml", """
        (module (define secret 7))
    """)
    assert innml.compile_document(module).data == {}
    root = _write(tmp_path / "root.innml", """
        (market (import "private.innml" as p) (source (record (secret (ref p.secret)))))
    """)
    _error(root, "export")

    profile = _write(tmp_path / "profile.innml", """
        (profile (source (provider file) (provider_file "market.json")))
    """)
    wrong = _write(tmp_path / "wrong.innml", """
        (market (import "profile.innml" as p))
    """)
    _error(wrong, "module", span_path=profile)


@needs_reader
def test_compilation_cache_is_not_global(tmp_path):
    module = _write(tmp_path / "value.innml", """
        (module (define value 1) (export value))
    """)
    root = _write(tmp_path / "root.innml", """
        (market (import "value.innml" as v) (source (record (value (ref v.value)))))
    """)
    assert innml.compile_document(root).data == {"source": {"value": 1}}
    module.write_text("(module (define value 2) (export value))\n", encoding="utf-8")
    assert innml.compile_document(root).data == {"source": {"value": 2}}


@needs_reader
def test_language_only_loader_rejects_modules(tmp_path):
    module = _write(tmp_path / "module.innml", """
        (module (define value 1) (export value))
    """)
    with pytest.raises(ValueError, match="module"):
        innml.load_document(module)
    with pytest.raises(ValueError, match="invalid"):
        innml.dump_document("module", {})


@needs_reader
def test_import_edges_are_canonical_unique_and_first_encounter(tmp_path):
    common = _write(tmp_path / "common.innml", """
        (module (define value 3) (export value))
    """)
    (tmp_path / "alias.innml").symlink_to(common.name)
    root = _write(tmp_path / "root.innml", """
        (market (import "common.innml" as a)
                (import "alias.innml" as b)
                (import "./common.innml" as c))
    """)
    first = innml.compile_document(root)
    second = innml.compile_document(root)
    expected = ((root.resolve(), common.resolve()),)
    assert first.dependencies == expected
    assert second.dependencies == expected
    assert first.composed and second.composed


@needs_reader
def test_diamond_imports_preserve_data_path_spelling(tmp_path):
    shutil.copytree(ROOT / "examples", tmp_path / "examples")
    source = tmp_path / "examples"
    modules = source / "modules"
    modules.mkdir()
    common = _write(modules / "common.innml", """
        (module (define feed "./market.json") (define days 4) (export feed days))
    """)
    (modules / "same.innml").symlink_to(common.name)
    left = _write(modules / "left.innml", """
        (module (import "./common.innml" as a)
                (define feed (ref a.feed)) (export feed))
    """)
    right = _write(modules / "right.innml", """
        (module (import "./same.innml" as a)
                (import "../modules/common.innml" as b)
                (define nights (ref b.days)) (export nights))
    """)
    profile = _write(source / "composed.innml", (source / "profile-offline.innml").read_text())
    text = profile.read_text()
    text = text.replace(
        "(profile",
        '(profile (import "modules/left.innml" as left)'
        ' (import "modules/right.innml" as right)',
        1,
    ).replace('"market.json"', "(ref left.feed)").replace(
        "(nights 4)", "(nights (ref right.nights))"
    )
    profile.write_text(text, encoding="utf-8")

    compiled = innml.compile_document(profile, "profile")
    assert compiled.composed
    assert compiled.data["source"]["provider_file"] == "./market.json"
    assert compiled.dependencies == (
        (profile.resolve(), left.resolve()),
        (left.resolve(), common.resolve()),
        (profile.resolve(), right.resolve()),
        (right.resolve(), common.resolve()),
    )
    assert compiled.locations[("source", "provider_file")].path == profile.resolve()

    from innpred.config import load
    from innpred.forecast import backtest

    expected = load(source / "profile-offline.toml")
    actual = load(profile)
    assert replace(actual, profile=expected.profile) == expected
    assert backtest(actual) == backtest(expected)


@needs_reader
def test_cycles_are_detected_through_canonical_symlinks(tmp_path):
    path = tmp_path / "cycle.innml"
    (tmp_path / "self.innml").symlink_to(path.name)
    _write(path, """
        (module (import "self.innml" as loop))
    """)
    error = _error(path, "cycle")
    assert error.span.path == path.resolve()


@needs_reader
def test_unused_definitions_are_validated_in_transitive_modules(tmp_path):
    root = _write(tmp_path / "root.innml", """
        (market (import "./bridge.innml" as b))
    """)
    _write(tmp_path / "bridge.innml", """
        (module (import "./broken.innml" as b))
    """)
    broken = tmp_path / "broken.innml"
    broken.write_bytes(b'(module\r\n\t(define unused (ref missing)))')
    error = _error(root, "missing", span_path=broken)
    assert error.span.path == broken.resolve()
    assert error.span.line == 2 and error.span.column > 8
    assert error.as_dict()["path"] == str(broken.resolve())
    assert str(error).startswith(f"{broken.resolve()}:2:")


@needs_reader
def test_compact_string_expansion_is_bounded(tmp_path):
    # ≈256 MiB of logical string output from ≈128 KiB of source, 11 definitions
    # and only a few thousand evaluated positions.  The compiler must account
    # for materialized text rather than only source nodes.
    path = tmp_path / "expanded.innml"
    forms = ['(define v0 "' + ("x" * (128 * 1024)) + '")']
    forms.extend(f"(define v{i} (list (ref v{i-1}) (ref v{i-1})))" for i in range(1, 12))
    path.write_text(f"(history {' '.join(forms)} (rows (ref v11)))", encoding="utf-8")
    _error(path, "limit")


@needs_reader
def test_import_depth_is_bounded(tmp_path):
    for index in range(200):
        _write(tmp_path / f"m{index}.innml",
               f'(module (import "m{index + 1}.innml" as next))' if index < 199 else "(module)")
    error = _error(tmp_path / "m0.innml", "deep", span_path=None)
    assert "depth" in error.code or "depth" in error.message.lower()


@needs_reader
def test_spans_follow_utf8_bytes_tabs_crlf_and_code_points(tmp_path):
    source = b'(history\r\n\t(rows (list "\xc3\xa9" 1)))'
    path = tmp_path / "spans.innml"
    path.write_bytes(source)
    root = innml.parse(source, path)
    assert root.kind == "list"
    assert root.span.path == path
    assert (root.span.start, root.span.end) == (0, len(source))
    assert (root.span.line, root.span.column) == (1, 1)
    rows = root.value[1]
    assert (rows.span.line, rows.span.column) == (2, 9)
    quoted = rows.value[1].value[1]
    assert quoted.kind == "quoted" and quoted.value == "é"
    assert (quoted.span.start, quoted.span.end) == (23, 27)
    assert (quoted.span.line, quoted.span.column) == (2, 21)


@needs_reader
def test_diagnostics_are_located_and_actionable(tmp_path):
    path = tmp_path / "bad.innml"
    path.write_bytes(b"(history (rows")
    with pytest.raises(InnMLError) as captured:
        innml.parse(path.read_bytes(), path)
    error = captured.value
    assert error.code == "syntax_error"
    assert error.span.path == path
    assert error.span.start == len(path.read_bytes())
    assert error.as_dict() == {
        "code": "syntax_error", "path": str(path), "line": 1, "column": 15,
        "message": "unterminated list", "related": [],
    }
    assert str(error) == f"{path}:1:15: syntax_error: unterminated list"

    invalid = tmp_path / "invalid.innml"
    invalid.write_bytes(b"(history \xff)")
    with pytest.raises(InnMLError) as captured:
        innml.parse(invalid.read_bytes(), invalid)
    assert captured.value.code == "invalid_utf8"

    fake = tmp_path / "fake-reader"
    fake.write_text("#!/bin/sh\necho NOT-INNML/2\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("INNML_READER", str(fake))
    try:
        with pytest.raises(InnMLError) as captured:
            innml.parse(b"(history)", path)
        assert "reader" in captured.value.code or "incompatible" in captured.value.message
        assert "make innml-backend" in captured.value.message
    finally:
        monkeypatch.undo()


@needs_reader
def test_composed_documents_are_read_only_but_literal_writes_validate(tmp_path):
    from addons.mcp.operations import Operations

    shutil.copytree(ROOT / "examples/innml", tmp_path / "innml")
    directory = tmp_path / "innml"
    profile = directory / "profile-offline.innml"
    operations = Operations(profile)
    assert operations.profile_read()["composed"] is True
    assert operations.input_read("history")["rows"]
    with pytest.raises(ValueError, match="read-only"):
        operations.profile_update({"forecast": {"nights": 3}})
    with pytest.raises(ValueError, match="read-only"):
        operations.input_write("history", {"rows": []})
    with pytest.raises(ValueError, match="read-only"):
        operations.input_write("occupancy", {"reservations": 1, "occupied_rooms": 1,
                                             "empty_rooms": 1})

    # Flatten every composed document to literals; writes must then work and
    # invalid writes must leave the previous bytes untouched.
    for kind, name in (("profile", "profile-offline.innml"), ("market", "market.innml"),
                       ("occupancy", "occupancy.innml"), ("history", "history.innml")):
        compiled = innml.compile_document(directory / name, kind)
        (directory / name).write_text(innml.dump_document(kind, compiled.data),
                                      encoding="utf-8")
    operations = Operations(profile)
    assert operations.profile_read()["composed"] is False
    assert operations.input_write("history", {"rows": []}) == {"updated": "history"}
    assert operations.input_read("history") == {"rows": []}
    before = (directory / "occupancy.innml").read_bytes()
    with pytest.raises(ValueError, match="occupancy"):
        operations.input_write("occupancy", {"bad": 1})
    assert (directory / "occupancy.innml").read_bytes() == before
    updated = operations.profile_update({"forecast": {"nights": 3, "guest_counts": [1, 2, 3]}})
    assert updated["profile"]["forecast"]["nights"] == 3


@needs_reader
def test_cli_contract_and_diagnostics(tmp_path):
    profile = ROOT / "examples/innml/profile-offline.innml"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    compile_result = _run(sys.executable, "-m", "innml", "compile", str(profile),
                          cwd=ROOT, env=env)
    assert compile_result.returncode == 0, compile_result.stderr
    assert json.loads(compile_result.stdout)["source"]["provider_file"] == "market.innml"
    bare = _run(sys.executable, "-m", "innml", str(profile), cwd=ROOT, env=env)
    assert bare.returncode == 0 and json.loads(bare.stdout) == json.loads(compile_result.stdout)
    deps = _run(sys.executable, "-m", "innml", "deps", str(profile), cwd=ROOT, env=env)
    assert deps.returncode == 0
    edges = json.loads(deps.stdout)
    assert edges and all(Path(edge["importer"]).is_absolute()
                         and Path(edge["imported"]).is_absolute() for edge in edges)
    check = _run(sys.executable, "-m", "innml", "check", str(profile), cwd=ROOT, env=env)
    assert check.returncode == 0, check.stderr

    bad = tmp_path / "bad.innml"
    bad.write_bytes(b"(history (rows")
    diagnostic = _run(sys.executable, "-m", "innml", "check", "--diagnostics", "json",
                      str(bad), cwd=ROOT, env=env)
    assert diagnostic.returncode == 2
    payload = json.loads(diagnostic.stderr)
    assert payload["code"] == "syntax_error"
    assert payload["path"] == str(bad)
    assert payload["line"] == 1 and payload["column"] == 15
    text = _run(sys.executable, "-m", "innml", "compile", str(bad), cwd=ROOT, env=env)
    assert text.returncode == 2
    assert text.stderr.startswith(f"{bad}:1:15: syntax_error:")


def _copy_project(target: Path) -> None:
    names = ("Makefile", "MANIFEST.in", "pyproject.toml", "setup.py", "README.md",
             "LICENSE", "requirements.txt", "requirements-browser.txt", "innml",
             "innpred", "examples", "addons", "c", "bin", "profiles", "tests")
    target.mkdir(parents=True)
    for name in names:
        source = ROOT / name
        destination = target / name
        if source.is_dir():
            shutil.copytree(source, destination,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc",
                                                          ".pytest_cache"))
        else:
            shutil.copy2(source, destination)
    dsl = target / "third_party/libstone/firestone/libdsl"
    dsl.parent.mkdir(parents=True)
    shutil.copytree(ROOT / "third_party/libstone/firestone/libdsl", dsl)


@pytest.fixture(scope="module")
def isolated_project(tmp_path_factory):
    if not shutil.which("make") or not (shutil.which("c++") or shutil.which("g++")):
        pytest.skip("make and a C++ compiler are required for the isolated build")
    header = ROOT / "third_party/libstone/firestone/libdsl/LibDSL.hpp"
    if not header.is_file():
        pytest.skip("libstone submodule is not present")
    source = tmp_path_factory.mktemp("innml-isolated") / "src"
    _copy_project(source)
    env = os.environ.copy()
    for key in ("CXX", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "LIBSTONE_DIR", "PYTHONPATH"):
        env.pop(key, None)
    result = _run("make", "innml-backend", cwd=source, env=env)
    assert result.returncode == 0, result.stderr
    assert (source / "build/innml-reader").is_file()
    return source


def test_isolated_copy_builds_and_runs_examples(isolated_project):
    env = os.environ.copy()
    for key in ("PYTHONPATH", "INNML_READER"):
        env.pop(key, None)
    env["INNML_READER"] = str(isolated_project / "build/innml-reader")
    profile = "examples/innml/profile-offline.innml"
    for kind in ("profile", "market", "occupancy", "history"):
        name = profile if kind == "profile" else f"examples/innml/{kind}.innml"
        result = _run(sys.executable, "-m", "innml", "check", name,
                      cwd=isolated_project, env=env)
        assert result.returncode == 0, result.stderr
    compiled = _run(sys.executable, "-m", "innml", "compile", profile,
                    cwd=isolated_project, env=env)
    assert compiled.returncode == 0, compiled.stderr
    assert json.loads(compiled.stdout)["source"]["provider_file"] == "market.innml"
    backtest = _run(sys.executable, "-m", "innpred", "--profile", profile, "--backtest",
                    cwd=isolated_project, env=env)
    assert backtest.returncode == 0, backtest.stderr
    assert json.loads(backtest.stdout)["status"] == "ok"


def test_sdist_ships_reader_build_and_fixture_inputs(isolated_project, tmp_path):
    result = _run(sys.executable, "setup.py", "sdist", "--dist-dir", str(tmp_path),
                  cwd=isolated_project)
    assert result.returncode == 0, result.stderr
    archives = list(tmp_path.glob("*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0]) as archive:
        names = archive.getnames()
    prefix = names[0].split("/", 1)[0] + "/"
    required = {
        "Makefile",
        "MANIFEST.in",
        "pyproject.toml",
        "setup.py",
        "innml/__init__.py",
        "innml/_reader.py",
        "innml/domain.py",
        "innml/reader.cpp",
        "third_party/libstone/firestone/libdsl/LibDSL.hpp",
        "examples/innml/profile-offline.innml",
        "tests/fixtures/innml/legacy-fields.innml",
    }
    assert required <= {name.removeprefix(prefix) for name in names}


@pytest.fixture(scope="module")
def installed_environment(isolated_project, tmp_path_factory):
    root = tmp_path_factory.mktemp("innml-installed")
    venv = root / "venv"
    result = _run(sys.executable, "-m", "venv", "--system-site-packages", str(venv),
                  cwd=root)
    assert result.returncode == 0, result.stderr
    python = venv / "bin/python"
    result = _run(str(python), "-m", "pip", "install", "--no-deps", "--no-build-isolation",
                  "--disable-pip-version-check", str(isolated_project), cwd=root)
    assert result.returncode == 0, result.stderr
    stage = root / "stage"
    result = _run("make", "install-innml-reader", f"PREFIX={stage}",
                  cwd=isolated_project)
    assert result.returncode == 0, result.stderr
    binaries = stage / "bin"
    assert (binaries / "innml-reader").is_file()
    work = root / "work"
    work.mkdir()
    return {"venv": venv, "bin": binaries, "work": work, "source": isolated_project}


def test_installed_package_smoke(installed_environment):
    installed = installed_environment
    env = os.environ.copy()
    for key in ("PYTHONPATH", "INNML_READER"):
        env.pop(key, None)
    env["PATH"] = str(installed["bin"]) + os.pathsep + env.get("PATH", "")
    profile = installed["source"] / "examples/innml/profile-offline.innml"
    python = installed["venv"] / "bin/python"
    innml_cli = installed["venv"] / "bin/innml"
    innpred_cli = installed["venv"] / "bin/innpred"
    work = installed["work"]

    module = _run(str(python), "-c", "import innml, innml.domain; print(innml.__file__)",
                  cwd=work, env=env)
    assert module.returncode == 0, module.stderr
    assert str(installed["venv"]) in module.stdout
    assert str(installed["source"]) not in module.stdout

    check = _run(str(innml_cli), "check", str(profile), cwd=work, env=env)
    assert check.returncode == 0, check.stderr
    compiled = _run(str(innml_cli), "compile", str(profile), cwd=work, env=env)
    assert compiled.returncode == 0, compiled.stderr
    assert json.loads(compiled.stdout)["source"]["provider_file"] == "market.innml"
    deps = _run(str(innml_cli), "deps", str(profile), cwd=work, env=env)
    assert deps.returncode == 0, deps.stderr
    assert json.loads(deps.stdout)
    module_cli = _run(str(python), "-m", "innml", "check", str(profile), cwd=work, env=env)
    assert module_cli.returncode == 0, module_cli.stderr
    backtest = _run(str(innpred_cli), "--profile", str(profile), "--backtest", cwd=work, env=env)
    assert backtest.returncode == 0, backtest.stderr
    assert json.loads(backtest.stdout)["status"] == "ok"
