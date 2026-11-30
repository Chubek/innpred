"""Exercise the shared command catalog and deployment contract on fictional data."""
import json
import shutil
import os
import subprocess
import sys
from pathlib import Path

import pytest

from addons.mcp.deploy import settings
from addons.mcp.operations import Operations
from addons.mcp.server import rpc

ROOT = Path(__file__).resolve().parents[1]


def test_profile_stages_and_published_cycle(tmp_path):
    for name in ("profile-offline.toml", "market.json", "history.json", "occupancy.json"):
        shutil.copy(ROOT / "examples" / name, tmp_path)
    profile = tmp_path / "profile-offline.toml"
    profile.write_text(profile.read_text().replace("/dev/shm/innpred-offline", "blotter"))
    ops = Operations(profile)
    original = profile.read_bytes()
    for changes in ({"paths": {"output_file": "elsewhere"}}, {"forecast": {"nights": 0}}):
        with pytest.raises(ValueError):
            ops.call("profile_update", {"changes": changes})
        assert profile.read_bytes() == original
    ops.call("profile_update", {"changes": {"model": {"l2": 0.25}}})
    ops.market_discover()
    assert ops.market_collect()["quotes"]
    assert ops.market_normalize()["status"] == "ok"
    with pytest.raises(ValueError):
        ops.market_collect()
    try:
        ops.cycle_start()
        assert ops.child.wait(30) == 0
        cycle = ops.market_cycles(1)[0]["id"]
        occupancy = ops.input_read("occupancy")
        model = ops.model_fit(cycle, occupancy)
        assert model["l2"] == 0.25
        assert ops.forecast_preview(cycle, occupancy, model)["trace"]
        assert ops.diagnostics_read("forecast")["cycle_id"] == cycle
    finally:
        ops.service_stop()


def test_deploy_example_and_protocol(tmp_path):
    cfg, dry = settings(["--config", str(ROOT/"InnPREDMCP.json"), "--mcp-port", "9123",
                         "--override", "mcp-port=9234", "--dry-run"])
    assert dry and cfg["mcp_port"] == 9234
    with pytest.raises(ValueError):
        settings(["--mcp-bind","0.0.0.0","--mcp-auth","none"])
    ops = Operations(ROOT/"examples/profile-offline.toml")
    request = {"jsonrpc":"2.0","id":2,"method":"tools/list"}
    assert len(rpc(ops, request)["result"]["tools"]) == len(ops.tools)
    request.update(method="tools/call", params={"name":"unknown"})
    assert rpc(ops, request)["result"]["isError"]


def test_commit_and_capture_tools(tmp_path):
    for name in ("profile-offline.toml", "market.json", "history.json", "occupancy.json"):
        shutil.copy(ROOT / "examples" / name, tmp_path)
    profile = tmp_path / "profile-offline.toml"
    profile.write_text(profile.read_text().replace("/dev/shm/innpred-offline", "blotter"))
    ops = Operations(profile)
    assert ops.call("capture_verify", {})["status"] == "missing"
    try:
        ops.cycle_start()
        assert ops.child.wait(30) == 0
        assert ops.call("commit_verify", {})["status"] == "ok"
        (tmp_path / "forecast.json").write_text("{}\n")
        drift = ops.call("commit_verify", {})
        assert drift["status"] == "drift" and "forecast" in drift["mismatched"]
        report = ops.call("commit_repair", {})
        assert report["status"] == "ok" and "forecast" in report["restored"]
    finally:
        ops.service_stop()

    class Running:
        def poll(self):
            return None

    ops.child = Running()
    with pytest.raises(ValueError, match="stop the active job"):
        ops.call("commit_repair", {})
    ops.child = None

    captures = tmp_path / "captures"
    captures.mkdir()
    (captures / "capture.json").write_text(json.dumps({
        "origin": "https://example.test", "authorization_tag": "operator-reference-1",
        "capture_time": "2025-01-01T12:00:00+00:00", "sanitized": True, "page_kind": "property",
        "body": '<div data-testid="property-card"><a href="/hotel/a">A</a></div>'}))
    profile.write_text(profile.read_text().replace(
        'provider_file = "market.json"',
        'provider_file = "market.json"\ncompatibility_capture_dir = "captures"'))
    report = Operations(profile).call("capture_verify", {})
    assert report["status"] == "ok"
    assert report["authorized_captures"]["representations"] == ["property_card", "property_link"]


def test_http_auth_and_dispatch(monkeypatch):
    from io import BytesIO
    from addons.mcp.server import handler

    class Connection:
        def __init__(self, message):
            self.request = BytesIO(message)
            self.response = BytesIO()

        def makefile(self, *_):
            return self.request

        def sendall(self, data):
            self.response.write(data)

        def settimeout(self, timeout):
            pass

    ops = Operations(ROOT/"examples/profile-offline.toml")
    cfg = dict(mcp_auth="bearer", control_auth="password", endpoint="/mcp", control_endpoint="/mcp/cmd")
    for control, path, auth, payload in (
        (False, "/mcp", "Bearer test", {"jsonrpc":"2.0","id":1,"method":"tools/list"}),
        (True, "/mcp/cmd", "Basic aW5ucHJlZDp0ZXN0", {"command":"help"}),
    ):
        monkeypatch.setenv("INNPRED_CONTROL_SECRET" if control else "INNPRED_MCP_SECRET", "test")
        body = json.dumps(payload).encode()
        for credential, status in (("wrong", b"401"), (auth, b"200")):
            req = (f"POST {path} HTTP/1.0\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                   f"Authorization: {credential}\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body
            conn = Connection(req)
            handler(ops,cfg,control)(conn, ("127.0.0.1",12345), None)
            response = conn.response.getvalue()
            assert response.split(b" ")[1] == status
            assert (b"market_collect" in response) == (status == b"200")


def test_staged_install(tmp_path, monkeypatch):
    import tarfile
    from io import BytesIO
    from addons.mcp import deploy

    config, _ = settings(["--config", str(ROOT/"InnPREDMCP.json")])
    archive = BytesIO()
    deploy.bundle(config, archive)
    archive.seek(0)
    staging = tmp_path/"staging"
    staging.mkdir()
    with tarfile.open(fileobj=archive) as tar:
        tar.extractall(staging, filter="data")
    monkeypatch.chdir(staging)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    base = tmp_path/".local/share/innpred-mcp"
    monkeypatch.setattr(deploy, "BASE", base)
    old_mask = os.umask(0o077)
    try:
        deploy.install()
    finally:
        os.umask(old_mask)
    cfg = json.loads((base/"current/server.json").read_text())
    assert Operations(cfg["profile"]).profile_read()["profile"]["source"]["provider"] == "file"
    assert (base/"credentials.env").stat().st_mode & 0o777 == 0o600
    assert (tmp_path/".config/systemd/user/innpred-scrape.timer").is_file()


def test_deploy_wrapper_from_elsewhere_and_symlink(tmp_path):
    wrapper = ROOT / "bin" / "deploy-mcp.sh"
    config = tmp_path / "InnPREDMCP.json"
    shutil.copy(ROOT / "InnPREDMCP.json", config)
    env = {**os.environ, "PYTHON": sys.executable}

    def run(command):
        return subprocess.run([str(command), "--config", "InnPREDMCP.json", "--dry-run"],
                              cwd=tmp_path, env=env, text=True, capture_output=True)

    result = run(wrapper)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["mcp_port"] == 8888

    links = tmp_path / "links"
    links.mkdir()
    link = links / "deploy-mcp.sh"
    link.symlink_to(os.path.relpath(wrapper, links))
    result = run(link)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["type"] == "local"

    failure = subprocess.run([str(wrapper), "--config", "InnPREDMCP.json",
                              "--mcp-port", "0", "--dry-run"],
                             cwd=tmp_path, env=env, text=True, capture_output=True)
    assert failure.returncode != 0
    assert "invalid port" in failure.stderr
