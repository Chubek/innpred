"""Bridge libstone's versioned native output to located InnML nodes."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_HEADER = b"INNML/2"
_MAX_BYTES = 1024 * 1024
_MAX_NODES = 65536
_MAX_DEPTH = 128
_INTEGER = re.compile(rb"[0-9]{1,7}")
_HEX = re.compile(rb"[0-9a-f]*")
_REBUILD = "build it with make innml-backend and set INNML_READER to its absolute path"


@dataclass(frozen=True, slots=True)
class Span:
    """Source location with zero-based half-open byte offsets."""

    path: Path
    start: int
    end: int
    line: int
    column: int


@dataclass(frozen=True, slots=True)
class Node:
    kind: str
    value: tuple[Node, ...] | str
    span: Span


class InnMLError(ValueError):
    """A located diagnostic, optionally with related source locations."""

    def __init__(self, code: str, span: Span, message: str,
                 related: Sequence[tuple[str, Span]] = ()):
        self.code = code
        self.span = span
        self.message = message
        self.related = tuple(related)
        super().__init__(f"{span.path}:{span.line}:{span.column}: {code}: {message}")

    def as_dict(self) -> dict:
        def location(span: Span) -> dict:
            return {"path": str(span.path), "line": span.line, "column": span.column}

        return {"code": self.code, **location(self.span), "message": self.message,
                "related": [{"message": message, **location(span)}
                            for message, span in self.related]}


def _continuation(byte: int) -> bool:
    return byte & 0xC0 == 0x80


class _Locations:
    """Track columns in one forward scan, since the wire is in pre-order."""

    def __init__(self, source: bytes, path: Path):
        self.source = source
        self.path = path
        self.offset = 0
        self.line = self.column = 1

    def span(self, start: int, end: int, align: bool = True) -> Span:
        # An error offset can point into a multibyte character (e.g. an
        # unknown escape). Preserve the byte offset but use its glyph's column.
        offset = start
        if align:
            while offset and offset < len(self.source) and _continuation(self.source[offset]):
                offset -= 1
        for byte in self.source[self.offset:offset]:
            if byte == 13 or (byte == 10 and self.source[self.offset - 1:self.offset] != b"\r"):
                self.line += 1
                self.column = 1
            elif byte == 9:
                self.column += 8 - (self.column - 1) % 8
            elif byte != 10 and not _continuation(byte):
                self.column += 1
            self.offset += 1
        return Span(self.path, start, end, self.line, self.column)


def _wire_int(token: bytes) -> int:
    if not _INTEGER.fullmatch(token):
        raise ValueError("expected a byte offset or child count")
    return int(token)


@dataclass(slots=True)
class _List:
    span: Span
    count: int
    children: list[Node]


def _decode_nodes(records: list[bytes], locations: _Locations) -> Node:
    if not 1 <= len(records) <= _MAX_NODES:
        raise ValueError("invalid node count")
    source = locations.source
    parents: list[_List] = []
    root = None
    for record in records:
        if root is not None or len(parents) > _MAX_DEPTH:
            raise ValueError("extra or excessively nested nodes")
        tag, start_bytes, end_bytes, payload = record.split(b" ", 3)
        start, end = _wire_int(start_bytes), _wire_int(end_bytes)
        if not 0 <= start < end <= len(source):
            raise ValueError("node byte offsets outside source")
        if parents:
            parent = parents[-1]
            previous = parent.children[-1].span.end if parent.children else parent.span.start + 1
            if start < previous or end >= parent.span.end:
                raise ValueError("overlapping or out-of-order node spans")
        if _continuation(source[start]) or (end < len(source) and _continuation(source[end])):
            raise ValueError("node byte offsets split a UTF-8 character")

        span = locations.span(start, end)
        if tag == b"L":
            count = _wire_int(payload)
            if end - start < 2 or source[start] != ord("(") or source[end - 1] != ord(")"):
                raise ValueError("list span is missing delimiters")
            if count >= len(records):
                raise ValueError("invalid list child count")
            if count:
                parents.append(_List(span, count, []))
                continue
            node = Node("list", (), span)
        elif tag in (b"A", b"Q"):
            if len(payload) > 2 * (end - start) or not _HEX.fullmatch(payload):
                raise ValueError("invalid atom payload")
            raw = bytes.fromhex(payload.decode("ascii"))
            if tag == b"Q":
                if source[start] == ord('"'):
                    if (end - start < 2 or len(raw) > end - start - 2 or
                            source[end - 1] != ord('"')):
                        raise ValueError("invalid quoted atom span")
                elif source[start] in b"()" or source[start:end] != raw:
                    # libstone marks bare tokens containing a backslash or
                    # quote as data; their wire tag is Q over a bare span.
                    raise ValueError("invalid quoted atom span")
            elif source[start] in b'(")' or source[start:end] != raw:
                raise ValueError("bare atom does not match source")
            node = Node("quoted" if tag == b"Q" else "atom", raw.decode("utf-8"), span)
        else:
            raise ValueError("unknown node tag")

        while parents:
            parent = parents[-1]
            parent.children.append(node)
            if len(parent.children) < parent.count:
                break
            parents.pop()
            node = Node("list", tuple(parent.children), parent.span)
        else:
            root = node
    if root is None:
        raise ValueError("incomplete node tree")
    return root


def _decode_result(result: subprocess.CompletedProcess, locations: _Locations) -> Node:
    lines = result.stdout.split(b"\n")
    if lines[0] != _HEADER:
        raise ValueError("expected the INNML/2 header")
    if lines[-1] != b"":
        raise ValueError("truncated output")
    records = lines[1:-1]
    if result.returncode == 0:
        return _decode_nodes(records, locations)
    if result.returncode == 1 and len(records) == 1:
        tag, offset_bytes, text = records[0].split(b" ", 2)
        offset = _wire_int(offset_bytes)
        if tag == b"E" and offset <= len(locations.source) and text:
            raise InnMLError("syntax_error", locations.span(offset, offset), text.decode("utf-8"))
    raise ValueError(f"invalid response with exit status {result.returncode}")


def parse(source: bytes, path: Path) -> Node:
    """Read one bounded UTF-8 S-expression through the native reader."""
    origin = Span(path, 0, 0, 1, 1)
    if len(source) > _MAX_BYTES:
        raise InnMLError("syntax_error", origin, "document exceeds 1 MiB")
    locations = _Locations(source, path)
    try:
        source.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InnMLError("invalid_utf8", locations.span(exc.start, exc.end, align=False),
                         "document is not valid UTF-8") from exc

    local = Path(__file__).resolve().parent.parent / "build" / "innml-reader"
    command = os.environ.get("INNML_READER") or shutil.which("innml-reader") or local
    try:
        result = subprocess.run([command], input=source, capture_output=True, check=False)
    except OSError as exc:
        raise InnMLError("reader_unavailable", origin,
                         f"could not start InnML reader ({exc}); {_REBUILD}") from exc
    try:
        return _decode_result(result, locations)
    except InnMLError:
        raise
    except ValueError as exc:
        raise InnMLError("reader_protocol", origin,
                         f"incompatible InnML reader ({exc}); {_REBUILD}") from exc
