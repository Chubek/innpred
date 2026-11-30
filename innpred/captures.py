"""Offline inspection of operator-supplied, sanitized page captures.

Sanitization checks are deliberately conservative but cannot prove absence of private
information. Authorization and sanitization remain operator responsibilities.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import parsers

MAX_CAPTURE_BYTES = 2 * 1024 * 1024
MAX_CAPTURES = 256
_FIELDS = {"origin", "authorization_tag", "capture_time", "sanitized", "page_kind", "body"}
_KINDS = {"property", "search"}
# Reject common credential/session/PII indicators even in HTML attributes and JSON.
# This is a screening aid, not a proof that a body is private-data-free.
_PRIVATE = re.compile(
    r"(?i)(?:\b(?:set[-_]?cookie|cookie|authorization|proxy[-_]?authorization|"
    r"password|passwd|secret|api[-_]?key|access[-_]?token|refresh[-_]?token|"
    r"session(?:id|[-_]?id|[-_]?token)?|csrf(?:[-_]?token)?|xsrf(?:[-_]?token)?|"
    r"credit[-_]?card|card[-_]?number|cvv|guest[-_]?name|customer[-_]?name|"
    r"email|e[-_]?mail|phone|telephone)\b|"
    r"\b(?:sessionid|sessiontoken|csrftoken|xsrftoken|accesstoken|refreshtoken|"
    r"apikey|guestname|customername|creditcard|cardnumber)\b|"
    r"\b(?:bearer|basic)\s+[a-z0-9._~+/=-]+|"
    r"\b(?:ghp|gho|github_pat|sk_live|sk_test|xox[baprs])[_-][a-z0-9_-]+|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b)")


def _object(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _privacy_indicator(value: str) -> bool:
    """Screen common encoded indicators as well as literal text, with bounded decoding.

    This deliberately over-rejects some benign text and cannot detect every secret
    or personal datum. Input has already been bounded by MAX_CAPTURE_BYTES.
    """
    for _ in range(4):
        if _PRIVATE.search(value):
            return True
        decoded = unquote(html.unescape(value))
        if decoded == value:
            break
        value = decoded
    return bool(_PRIVATE.search(value))


def load_capture(path: str | Path) -> dict:
    """Load one JSON envelope, rejecting ambiguous metadata and suspect content.

    The per-capture ``sanitized: true`` is an explicit operator attestation, not
    proof of sanitization. No body or authorization tag is included in output.
    The origin is a bare HTTP(S) origin without path, query or credentials.
    """
    path = Path(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_CAPTURE_BYTES + 1)
    if len(raw) > MAX_CAPTURE_BYTES:
        raise ValueError("capture exceeds size limit")
    try:
        capture = json.loads(raw, object_pairs_hook=_object,
                             parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid JSON constant")))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid capture JSON") from exc
    if not isinstance(capture, dict) or set(capture) != _FIELDS:
        raise ValueError("capture must contain exactly origin, authorization_tag, capture_time, sanitized, page_kind, body")
    origin = capture["origin"]
    if not isinstance(origin, str) or not origin or any(ord(c) < 33 or ord(c) == 127 or c == "\\" for c in origin):
        raise ValueError("invalid origin")
    try:
        parsed = urlsplit(origin)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or parsed.port is not None and not 1 <= parsed.port <= 65535):
            raise ValueError("invalid origin")
    except ValueError as exc:
        raise ValueError("invalid origin") from exc
    tag = capture["authorization_tag"]
    if (not isinstance(tag, str) or not tag.strip() or len(tag) > 256
            or any(ord(c) < 32 or ord(c) == 127 for c in tag)):
        raise ValueError("invalid authorization tag")
    timestamp = capture["capture_time"]
    try:
        if not isinstance(timestamp, str):
            raise ValueError
        parsed_time = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed_time.tzinfo is None or parsed_time.utcoffset() is None:
            raise ValueError
    except ValueError as exc:
        raise ValueError("capture_time must be a timezone-aware ISO timestamp") from exc
    if capture["sanitized"] is not True:
        raise ValueError("sanitized must be true: explicit operator sanitization attestation required")
    if not isinstance(capture["page_kind"], str) or capture["page_kind"] not in _KINDS:
        raise ValueError("page_kind must be property or search")
    body = capture["body"]
    if not isinstance(body, str) or not body.strip() or "\x00" in body:
        raise ValueError("body must be nonempty text")
    # Screen every string-valued metadata field too, not just the page body.
    # Schema/type errors above are generic and never echo potentially private data.
    for field in ("origin", "authorization_tag", "capture_time", "page_kind", "body"):
        if _privacy_indicator(capture[field]):
            raise ValueError(f"{field} contains private, credential or session data indicators")
    return capture


def verify_captures(directory: str | Path | None) -> dict:
    """Inspect supplied captures only; never read the network or classify them as live verification."""
    if directory is None:
        return {"status": "missing", "reason": "source.compatibility_capture_dir is not configured",
                "authorized_captures": {"accepted": 0, "rejected": 0, "representations": [], "files": []},
                "synthetic_fixtures": {"inspected": False, "representations": []},
                "evidence_note": "No live compatibility is established; authorization and sanitization are operator attestations. "
                                 "The conservative privacy screen cannot prove complete sanitization."}
    root = Path(directory)
    if not root.is_dir():
        raise ValueError("source.compatibility_capture_dir must be an existing directory")
    paths = sorted(root.glob("*.json"))
    if len(paths) > MAX_CAPTURES:
        raise ValueError("capture count exceeds limit")
    files: list[dict] = []
    representations: set[str] = set()
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError("capture must be a regular non-symlink file")
            capture = load_capture(path)
            diagnostics: list[dict] = []
            records, links = parsers.records(capture["body"], diagnostics=diagnostics)
            for record in records:
                parsers.offers(record, diagnostics=diagnostics)
            found = {str(item["parser"]) for item in diagnostics
                     if item.get("status") == "recognized" and isinstance(item.get("parser"), str)}
            for link in links:
                try:
                    if urlsplit(link).path.startswith("/hotel/"):
                        found.add("property_link")
                except ValueError:
                    continue
            representations.update(found)
            files.append({"file": path.name, "status": "accepted", "page_kind": capture["page_kind"],
                          "representations": sorted(found)})
        except (OSError, ValueError, TypeError) as exc:
            files.append({"file": path.name, "status": "rejected", "reason": str(exc)})
    accepted = sum(item["status"] == "accepted" for item in files)
    rejected = len(files) - accepted
    return {"status": "invalid" if rejected else "ok" if accepted else "missing",
            "authorized_captures": {"accepted": accepted, "rejected": rejected,
                                    "representations": sorted(representations), "files": files},
            "synthetic_fixtures": {"inspected": False, "representations": []},
            "evidence_note": "Only supplied captures were inspected; no live compatibility is established. "
                             "Authorization and sanitization are operator attestations, not independently verified. "
                             "The conservative privacy screen cannot prove complete sanitization."}
