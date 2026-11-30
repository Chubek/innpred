"""Located reader contracts: libstone wire, spans, and diagnostics."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from innml._reader import InnMLError, Node, Span, parse

ROOT = Path(__file__).resolve().parents[1]
native = pytest.mark.skipif(
    not (os.environ.get("INNML_READER") or shutil.which("innml-reader")
         or (ROOT / "build/innml-reader").is_file()),
    reason="build make innml-backend first")


def children(node: Node) -> list[Node]:
    assert node.kind == "list"
    return list(node.value)


def native_command() -> str:
    return (os.environ.get("INNML_READER") or shutil.which("innml-reader")
            or str(ROOT / "build/innml-reader"))


def fake_reader(tmp_path: Path, output: bytes, status: int = 0) -> Path:
    script = tmp_path / "fake-reader"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"sys.stdout.buffer.write({output!r})\n"
        f"raise SystemExit({status})\n",
        encoding="utf-8")
    script.chmod(0o755)
    return script


@native
def test_native_wire_header_and_preorder_records():
    source = b'(a (b "c"))'
    result = subprocess.run([native_command()], input=source, capture_output=True, check=False)
    assert result.returncode == 0
    records = result.stdout.splitlines()
    assert records[0] == b"INNML/2"
    assert records[1] == b"L 0 11 2"
    assert records[2] == b"A 1 2 61"
    assert records[3] == b"L 3 10 2"
    assert records[4] == b"A 4 5 62"
    assert records[5] == b'Q 6 9 63'


@native
def test_native_wire_error_record():
    result = subprocess.run([native_command()], input=b"(a", capture_output=True, check=False)
    assert result.returncode == 1
    assert result.stdout.splitlines() == [b"INNML/2", b"E 2 unterminated list"]
    assert result.stderr == b""


@native
def test_unicode_tabs_crlf_and_empty_string():
    source = ('; header\r\n(market\r\n'
              '\t(rate 1)\r\n'
              '\t(note "a\\tb")\r\n'
              '\t(empty "")\r\n'
              '\t(city "تهران"))\r\n').encode("utf-8")
    root = parse(source, Path("sample.innml"))

    assert root.kind == "list"
    assert root.span == Span(Path("sample.innml"), source.index(b"("),
                             source.rindex(b")") + 1, 2, 1)
    market, rate, note, empty, city = children(root)
    assert (market.kind, market.value) == ("atom", "market")
    assert market.span == Span(Path("sample.innml"), 11, 17, 2, 2)

    # One tab advances to the next eight-column stop; CRLF is one newline.
    rate_list = rate
    assert rate_list.span.line == 3 and rate_list.span.column == 9
    rate_name, rate_value = children(rate_list)
    assert rate_name.span.column == 10
    assert rate_value.span.column == 15

    assert note.kind == "list"
    note_name, note_value = children(note)
    assert note_value.kind == "quoted" and note_value.value == "a\tb"
    assert note_value.span.line == 4 and note_value.span.column == 15

    assert empty.kind == "list"
    empty_value = children(empty)[1]
    assert (empty_value.kind, empty_value.value) == ("quoted", "")
    assert empty_value.span.start + 2 == empty_value.span.end

    city_value = children(city)[1]
    assert city_value.value == "تهران"
    # Columns count Unicode code points, not UTF-8 bytes.
    assert city_value.span.column == 15
    assert city_value.span.end - city_value.span.start == len('"تهران"'.encode())


@native
def test_escapes_comments_and_root_envelope():
    source = b'; leading\r\n(history (text "a\\tb\\n\\r\\\\\\\"")) ; trailing\n'
    root = parse(source, Path("escapes.innml"))
    text = children(children(root)[1])[1]
    assert text.value == 'a\tb\n\r\\"'
    assert root.span.start == source.index(b"(")
    assert root.span.end == source.rindex(b")") + 1
    assert root.span.line == 2 and root.span.column == 1


@native
def test_crlf_inside_quoted_atom_advances_line():
    source = b'(history (text "a\r\nb") (next 1))'
    root = parse(source, Path("quoted-crlf.innml"))
    text = children(children(root)[1])[1]
    assert text.value == "a\r\nb"
    following = children(root)[2]
    assert following.span.line == 2 and following.span.column == 5


@native
@pytest.mark.parametrize("token", [rb"a\b", b'a"b'])
def test_legacy_bare_data_tokens_keep_quoted_semantics(token):
    # libstone marks bare tokens containing a backslash or quote as data.
    source = b"(history (a " + token + b"))"
    root = parse(source, Path("legacy.innml"))
    value = children(children(root)[1])[1]
    assert value.kind == "quoted"
    assert value.value == token.decode()
    assert source[value.span.start:value.span.end] == token


@native
def test_libstone_syntax_error_offset():
    source = b'(market\r\n\t(x "\\q"))'
    with pytest.raises(InnMLError) as caught:
        parse(source, Path("bad.innml"))
    error = caught.value
    assert error.code == "syntax_error"
    assert error.span.path == Path("bad.innml")
    assert error.span.line == 2 and error.span.column == 15
    assert error.span.start == source.index(b"q") + 1
    assert error.message == "unknown escape"
    assert str(error) == "bad.innml:2:15: syntax_error: unknown escape"
    assert error.as_dict() == {
        "code": "syntax_error", "path": "bad.innml", "line": 2, "column": 15,
        "message": "unknown escape", "related": []}


@native
@pytest.mark.parametrize("source", [
    b"(market", b"(market) (occupancy)", b"(market (x)) )", b"(market (x 1) (x 2)",
    b'(market (x "\\q"))', b"(market (x \xff))",
])
def test_native_rejects_malformed_input(source):
    with pytest.raises(InnMLError) as caught:
        parse(source, Path("bad.innml"))
    assert caught.value.code in {"syntax_error", "invalid_utf8"}


@native
def test_invalid_utf8_span():
    source = "(market (x \u00e9))".encode("utf-8").replace(b"\xc3\xa9", b"\xff")
    with pytest.raises(InnMLError) as caught:
        parse(source, Path("utf8.innml"))
    error = caught.value
    assert error.code == "invalid_utf8"
    assert error.span.start == source.index(b"\xff")
    assert error.span.line == 1


def test_invalid_utf8_does_not_backtrack_over_newline():
    source = b"\n\x80"
    with pytest.raises(InnMLError) as caught:
        parse(source, Path("utf8.innml"))
    error = caught.value
    assert error.code == "invalid_utf8"
    assert error.span.start == 1 and error.span.end == 2
    assert error.span.line == 2 and error.span.column == 1


def test_missing_reader(monkeypatch, tmp_path):
    monkeypatch.setenv("INNML_READER", str(tmp_path / "absent-reader"))
    with pytest.raises(InnMLError) as caught:
        parse(b"(market)", Path("missing.innml"))
    error = caught.value
    assert error.code == "reader_unavailable"
    assert "make innml-backend" in error.message
    assert error.span == Span(Path("missing.innml"), 0, 0, 1, 1)


@pytest.mark.parametrize("output,status", [
    (b"", 0),
    (b"INNML/1\nL 0 2 0\n", 0),
    (b"INNML/2\n", 0),
    (b"INNML/2\nL 0 2 0", 0),
    (b"INNML/2\nX 0 1 61\n", 0),
    (b"INNML/2\nA 0 1 zz\n", 0),
    (b"INNML/2\nL 0 9 0\n", 0),
    (b"INNML/2\nL 0 2 2\nA 1 2 61\n", 0),
    (b"INNML/2\nL 0 2 0\nA 0 1 61\n", 0),
    (b"INNML/2\nE 999 boom\n", 1),
    (b"INNML/2\nE 0 boom\nextra\n", 1),
])
def test_malformed_native_output(monkeypatch, tmp_path, output, status):
    script = fake_reader(tmp_path, output, status)
    monkeypatch.setenv("INNML_READER", str(script))
    with pytest.raises(InnMLError) as caught:
        parse(b"()", Path("wire.innml"))
    error = caught.value
    assert error.code == "reader_protocol"
    assert "incompatible InnML reader" in error.message
    assert "make innml-backend" in error.message


def test_related_diagnostic_rendering():
    path = Path("doc.innml")
    root = Span(path, 0, 10, 1, 1)
    other = Span(path, 4, 5, 1, 5)
    error = InnMLError("duplicate_field", other, "field is repeated",
                       [("first defined here", root)])
    assert error.as_dict() == {
        "code": "duplicate_field", "path": "doc.innml", "line": 1, "column": 5,
        "message": "field is repeated",
        "related": [{"message": "first defined here", "path": "doc.innml",
                     "line": 1, "column": 1}]}
    assert str(error) == "doc.innml:1:5: duplicate_field: field is repeated"


def test_oversized_source_is_located():
    source = b"(" + b"x" * (1024 * 1024)
    with pytest.raises(InnMLError) as caught:
        parse(source, Path("large.innml"))
    assert caught.value.code == "syntax_error"
    assert caught.value.span == Span(Path("large.innml"), 0, 0, 1, 1)
