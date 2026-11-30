"""Capture envelopes are constructed examples, not claims of real capture evidence."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from innpred.captures import load_capture, verify_captures
from conftest import write_profile


def example(**changes):
    result = {"origin": "https://example.test", "authorization_tag": "operator-reference-1",
              "capture_time": "2025-01-01T12:00:00+00:00", "sanitized": True,
              "page_kind": "property", "body": '<div data-testid="property-card"><a href="/hotel/a">A</a></div>'}
    result.update(changes)
    return result


def write_capture(path: Path, **changes):
    path.write_text(json.dumps(example(**changes)), encoding="utf-8")
    return path


def test_valid_and_recognized_representations_are_separate_from_synthetic(tmp_path):
    write_capture(tmp_path / "capture.json")
    report = verify_captures(tmp_path)
    assert report["status"] == "ok"
    assert report["authorized_captures"]["representations"] == ["property_card", "property_link"]
    assert report["synthetic_fixtures"] == {"inspected": False, "representations": []}
    assert "no live compatibility" in report["evidence_note"]
    assert "conservative privacy screen cannot prove complete sanitization" in report["evidence_note"]
    assert "operator-reference-1" not in json.dumps(report)
    assert "<div" not in json.dumps(report)


@pytest.mark.parametrize("changes", [
    {"origin": "https://user:pass@example.test"}, {"origin": "https://example.test/?session=1"},
    {"origin": "file:///tmp/a"}, {"authorization_tag": ""}, {"authorization_tag": "Bearer secret"},
    {"capture_time": "2025-01-01"}, {"capture_time": "not-a-time"}, {"sanitized": False},
    {"sanitized": 1}, {"page_kind": "login"}, {"page_kind": []}, {"body": ""},
    {"body": "<input name='password' value='abc'>"}, {"body": "Set-Cookie: test=abc"},
    {"body": '{"session_id":"abc"}'}, {"body": "Authorization: Bearer abc"},
    {"body": "person@example.test"}, {"body": '{"api_key":"abc"}'},
    {"body": '{"sessionId":"abc"}'}, {"body": "pass&#119;ord=abc"},
    {"body": "email%3Dperson%40example.test"},
    {"body": "pass%2577ord%253Dvalue"},
    {"origin": "https://customername.example.test"},
    {"origin": "https://%65mail.example.test"},
    {"authorization_tag": "person%40example.test"},
    {"authorization_tag": "pass&#119;ord"},
])
def test_invalid_capture_is_rejected(tmp_path, changes):
    path = write_capture(tmp_path / "capture.json", **changes)
    with pytest.raises(ValueError):
        load_capture(path)
    report = verify_captures(tmp_path)
    assert report["status"] == "invalid"
    assert report["authorized_captures"]["accepted"] == 0
    assert report["authorized_captures"]["representations"] == []


def test_missing_extra_and_duplicate_fields_rejected(tmp_path):
    path = tmp_path / "capture.json"
    obj = example()
    del obj["authorization_tag"]
    path.write_text(json.dumps(obj))
    with pytest.raises(ValueError):
        load_capture(path)
    path.write_text(json.dumps(example(headers={"cookie": "abc"})))
    with pytest.raises(ValueError):
        load_capture(path)
    path.write_text('{"origin":"https://example.test","origin":"https://example.test"}')
    with pytest.raises(ValueError):
        load_capture(path)


def test_attestation_required_per_capture_and_rejection_does_not_leak_metadata(tmp_path):
    write_capture(tmp_path / "good.json")
    path = tmp_path / "unattested.json"
    obj = example()
    del obj["sanitized"]
    path.write_text(json.dumps(obj))
    write_capture(tmp_path / "private.json", authorization_tag="person%40example.test")
    report = verify_captures(tmp_path)
    assert report["status"] == "invalid"
    assert report["authorized_captures"]["accepted"] == 1
    assert report["authorized_captures"]["rejected"] == 2
    assert report["authorized_captures"]["representations"] == ["property_card", "property_link"]
    assert "person%40example.test" not in json.dumps(report)
    assert "cannot prove complete sanitization" in verify_captures(None)["evidence_note"]


def test_empty_missing_bad_directory_and_symlink(tmp_path):
    assert verify_captures(None)["status"] == "missing"
    assert verify_captures(tmp_path)["status"] == "missing"
    with pytest.raises(ValueError):
        verify_captures(tmp_path / "absent")
    original = write_capture(tmp_path / "original.json")
    (tmp_path / "linked.json").symlink_to(original)
    report = verify_captures(tmp_path)
    assert report["status"] == "invalid"
    assert report["authorized_captures"]["accepted"] == 1
    assert report["authorized_captures"]["rejected"] == 1


def test_cli_verification_and_existing_modes(tmp_path, cli_env):
    (tmp_path / "market.json").write_text('{}')
    captures = tmp_path / "captures"
    captures.mkdir()
    write_capture(captures / "example.json")
    profile = write_profile(tmp_path / "profile.toml", source={"provider": "file", "provider_file": "market.json",
                            "compatibility_capture_dir": "captures"})
    def run(*args):
        return subprocess.run([sys.executable, "-m", "innpred", "--profile", str(profile), *args],
                              cwd=tmp_path, env=cli_env, capture_output=True, text=True, timeout=30)
    result = run("--verify-captures")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["authorized_captures"]["representations"] == ["property_card", "property_link"]
    assert run("--verify-captures", "--once").returncode == 2
    assert "backtest requires" in run("--backtest").stderr
    for flag in ("--verify", "--repair"):
        result = run(flag)
        assert result.returncode in (0, 1), result.stderr
        assert "status" in json.loads(result.stdout)
    write_capture(captures / "bad.json", sanitized=False)
    result = run("--verify-captures")
    assert result.returncode == 1
    assert "attestation required" in result.stdout
    assert "cannot prove complete sanitization" in result.stdout
