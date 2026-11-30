"""Compile declarative InnML documents through libstone's S-expression reader."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path

_KINDS = {"profile", "market", "occupancy", "history"}
_SECTIONS = {"source", "forecast", "schedule", "paths", "model", "triggers"}
_MAX_BYTES = 1024 * 1024
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


class Symbol(str):
    """An unquoted atom from libstone."""


def _parse(source: bytes):
    local = Path(__file__).resolve().parent.parent / "build" / "innml-reader"
    command = os.environ.get("INNML_READER") or shutil.which("innml-reader") or local
    try:
        result = subprocess.run([command], input=source, capture_output=True, check=False)
    except OSError as exc:
        raise ValueError(f"could not start InnML reader ({exc}); build it with make innml-backend "
                         "and set INNML_READER to its absolute path") from exc
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "InnML reader failed")
    levels = [[]]
    for line in result.stdout.splitlines():
        if line == b"(":
            levels.append([])
        elif line == b")" and len(levels) > 1:
            node = levels.pop()
            levels[-1].append(node)
        elif line[:1] in (b"A", b"Q"):
            atom = bytes.fromhex(line[1:].decode("ascii")).decode("utf-8")
            levels[-1].append(Symbol(atom) if line.startswith(b"A") else atom)
        else:
            raise ValueError("invalid output from InnML reader")
    if len(levels) != 1 or len(levels[0]) != 1:
        raise ValueError("incomplete output from InnML reader")
    return levels[0][0]


def _form(node, where):
    if not isinstance(node, list) or not node or not isinstance(node[0], Symbol):
        raise ValueError(f"{where} requires a named form")
    return node[0], node[1:]


def _fields(nodes, where):
    result = {}
    for node in nodes:
        if not isinstance(node, list) or not node or not isinstance(node[0], str):
            raise ValueError(f"{where} requires a field name")
        name, args = node[0], node[1:]
        if name in result:
            raise ValueError(f"{where}.{name} is repeated")
        if len(args) != 1:
            raise ValueError(f"{where}.{name} requires one value")
        result[str(name)] = _value(args[0], f"{where}.{name}")
    return result


def _value(node, where):
    if isinstance(node, list):
        name, args = _form(node, where)
        if name == "list":
            return [_value(item, where) for item in args]
        if name == "record":
            return _fields(args, where)
        units = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}
        if name in units and len(args) == 1:
            count = _value(args[0], where)
            if type(count) is int and count >= 0:
                return count * units[name]
        raise ValueError(f"{where} has invalid value form {name!r}")
    if isinstance(node, Symbol):
        if node in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[node]
        if _NUMBER.fullmatch(node):
            if not any(c in node for c in ".eE"):
                return int(node)
            number = float(node)
            if not math.isfinite(number):
                raise ValueError(f"{where} requires a finite number")
            return number
    return str(node)


def load_document(path: str | Path, expected: str | None = None) -> dict:
    """Read one typed document. Relative path fields retain their source spelling."""
    path = Path(path)
    with path.open("rb") as stream:
        source = stream.read(_MAX_BYTES + 1)
    try:
        if len(source) > _MAX_BYTES:
            raise ValueError("document exceeds 1 MiB")
        source.decode("utf-8")
        kind, forms = _form(_parse(source), "document")
        if kind not in _KINDS or (expected is not None and kind != expected):
            raise ValueError(f"expected {expected or 'profile, market, history or occupancy'}, got {kind}")
        if kind != "profile":
            return _fields(forms, kind)
        sections = {}
        for form in forms:
            section, fields = _form(form, kind)
            if section not in _SECTIONS or section in sections:
                raise ValueError(f"unknown or repeated profile section {section!r}")
            sections[str(section)] = _fields(fields, section)
        return sections
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _quote(text):
    return '"' + (text.replace('\\', '\\\\').replace('"', '\\"')
                  .replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')) + '"'


def _field_text(data):
    return " ".join(f"({_quote(k)} {_value_text(v)})" for k, v in data.items())


def _value_text(value):
    if isinstance(value, dict):
        return "(record " + _field_text(value) + ")"
    if isinstance(value, list):
        return "(list " + " ".join(map(_value_text, value)) + ")"
    if isinstance(value, str):
        return _quote(value)
    return json.dumps(value, allow_nan=False)


def dump_document(kind: str, data: dict) -> str:
    """Encode a compiled document using canonical literal values."""
    if kind not in _KINDS or not isinstance(data, dict):
        raise ValueError("invalid InnML document")
    if kind == "profile":
        if any(k not in _SECTIONS or not isinstance(v, dict) for k, v in data.items()):
            raise ValueError("invalid profile section")
        body = "\n  ".join(f"({k} {_field_text(v)})" for k, v in data.items())
    else:
        body = _field_text(data)
    return f"({kind}\n  {body})\n"
