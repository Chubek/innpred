"""Shared offline fixtures for InnPRED tests."""
from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples"


def _toml(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(item) for item in value) + "]"
    return json.dumps(str(value))


def write_profile(path: Path, **tables: dict | None) -> Path:
    """Write a small TOML profile from flat tables."""
    lines: list[str] = []
    for name, values in tables.items():
        if values is None:
            continue
        lines.append(f"[{name}]")
        lines.extend(f"{key} = {_toml(value)}" for key, value in values.items())
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_json(path: Path, value: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def profile_writer():
    return write_profile


@pytest.fixture
def json_writer():
    return write_json


@pytest.fixture
def offline_examples(tmp_path: Path) -> dict[str, Path]:
    """Copy fictional example inputs so tests never write into examples/."""
    result = {}
    for name in ("occupancy.json", "market.json", "history.json"):
        target = tmp_path / name
        shutil.copyfile(EXAMPLES / name, target)
        result[name] = target
    return result


@pytest.fixture
def cli_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("INNPRED_PROFILE", None)
    env.pop("INNPRED_ENV_FILE", None)
    env.pop("INNPRED_LIB", None)
    return env


@pytest.fixture(scope="session")
def native_lib(tmp_path_factory: pytest.TempPathFactory):
    """Compile ABI v2 into a temporary path and load it before C assertions."""
    compiler = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not compiler:
        pytest.skip("no C compiler available; native assertions skipped")
    directory = tmp_path_factory.mktemp("innpred-c-api")
    library = directory / "libinnpred.so"
    completed = subprocess.run(
        [compiler, "-O2", "-Wall", "-Wextra", "-Werror", "-std=c11", "-fPIC",
         "-Ic/include", "-shared", "-o", str(library), "c/src/innpred.c", "-lm"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=False,
    )
    if completed.returncode != 0:
        pytest.fail(f"C ABI build failed:\n{completed.stdout}\n{completed.stderr}")
    previous = os.environ.get("INNPRED_LIB")
    os.environ["INNPRED_LIB"] = str(library)
    try:
        from innpred import native

        native = importlib.reload(native)
        if not native.available:
            pytest.fail("compiled C ABI v2 was not accepted by innpred.native")
        yield native
    finally:
        if previous is None:
            os.environ.pop("INNPRED_LIB", None)
        else:
            os.environ["INNPRED_LIB"] = previous
        from innpred import native

        importlib.reload(native)
