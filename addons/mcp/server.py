"""Stateless JSON-response Streamable HTTP, stdio MCP and a curl control endpoint."""
import argparse
import base64
import hmac
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from innml import InnMLError

from .operations import Operations

VERSION = "2025-06-18"
LIMIT = 4 * 1024 * 1024


def rpc(ops, msg):
    def error(code, message):
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}
    ident = msg.get("id") if isinstance(msg, dict) else None
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return error(-32600, "invalid request")
    if "id" not in msg:
        return None
    method = msg["method"]
    params = msg.get("params", {})
    if not isinstance(params, dict):
        return error(-32602, "expected object parameters")
    if method == "initialize":
        result = {"protocolVersion": VERSION, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "innpred", "version": "1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": ops.catalog()}
    elif method == "tools/call":
        try:
            value = ops.call(params["name"], params.get("arguments", {}))
            result = {"content": [{"type": "text", "text": json.dumps(value, allow_nan=False)}]}
        except Exception as exc:
            result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
            if isinstance(exc, InnMLError):
                result["structuredContent"] = {"diagnostic": exc.as_dict()}
    else:
        return error(-32601, "method not found")
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def handler(ops, cfg, control):
    prefix = "control" if control else "mcp"
    mode = cfg[prefix + "_auth"]
    path = cfg["control_endpoint" if control else "endpoint"]
    secret = os.environ.get("INNPRED_" + prefix.upper() + "_SECRET", "")
    if mode not in {"none", "password", "bearer"} or (mode != "none" and not secret):
        raise ValueError(f"invalid or missing {prefix} credentials")
    if mode == "password":
        credential = "Basic " + base64.b64encode(("innpred:" + secret).encode()).decode()
    else:
        credential = "Bearer " + secret

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def reply(self, status, value=None):
            data = json.dumps(value, allow_nan=False).encode() if value is not None else b""
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="innpred"' if mode == "password" else "Bearer")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path != path:
                return self.reply(404)
            if self.headers.get("Origin") is not None:
                return self.reply(403)
            if mode == "none" and self.headers.get("Host", "").split(":")[0] not in {"localhost", "127.0.0.1"}:
                return self.reply(403)
            if mode != "none" and not hmac.compare_digest(self.headers.get("Authorization", "").encode(),
                                                          credential.encode()):
                return self.reply(401)
            if self.headers.get_content_type() != "application/json":
                return self.reply(415)
            if not re.fullmatch(r"[0-9]{1,9}", self.headers.get("Content-Length", "")):
                return self.reply(411)
            length = int(self.headers["Content-Length"])
            if length > LIMIT:
                return self.reply(413)
            try:
                msg = json.loads(self.rfile.read(length))
            except ValueError:
                return self.reply(400, {"error": "invalid JSON"})
            if control:
                try:
                    if msg == {"command": "help"}:
                        return self.reply(200, ops.catalog())
                    return self.reply(200, ops.call(msg["command"], msg.get("arguments", {})))
                except Exception as exc:
                    error = {"error": str(exc)}
                    if isinstance(exc, InnMLError):
                        error["diagnostic"] = exc.as_dict()
                    return self.reply(400, error)
            if self.headers.get("MCP-Protocol-Version", VERSION) != VERSION:
                return self.reply(400, {"error": "unsupported MCP protocol version"})
            result = rpc(ops, msg)
            self.reply(202 if result is None else 200, result)

        def do_GET(self):
            self.reply(405 if self.path == path else 404)
    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--stdio", action="store_true")
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text()) if args.config else {}
    if cfg.get("innml_reader"):
        os.environ["INNML_READER"] = cfg["innml_reader"]
    ops = Operations(args.profile or cfg["profile"])
    if args.stdio:
        try:
            for line in sys.stdin.buffer:
                try:
                    response = rpc(ops, json.loads(line))
                except ValueError:
                    response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "invalid JSON"}}
                if response is not None:
                    print(json.dumps(response), flush=True)
        finally:
            ops.service_stop()
        return
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    servers = []
    try:
        for prefix in ("mcp", "control"):
            bind = cfg[prefix + "_bind"]
            if cfg[prefix + "_auth"] == "none" and bind != "127.0.0.1":
                raise ValueError("unauthenticated listeners require loopback")
            server = ThreadingHTTPServer((bind, cfg[prefix + "_port"]), handler(ops, cfg, prefix == "control"))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append(server)
        if cfg.get("telnet_control"):
            from .telnet import listener
            server = listener(cfg["telnet_port"], ops, cfg["control_auth"], os.environ.get("INNPRED_CONTROL_SECRET", ""))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append(server)
        stop.wait()
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        ops.service_stop()


if __name__ == "__main__":
    main()
