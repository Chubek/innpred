"""Loopback Telnet NVT control, one UTF-8 JSON request and response per line."""
import hmac
import json
import socketserver


def line(stream):
    data = bytearray()
    while len(data) <= 65536:
        c = stream.read(1)
        if not c:
            raise EOFError
        if c == b"\xff":  # Clients may negotiate options; this endpoint requests none.
            option = stream.read(1)
            if option in (b"\xfb", b"\xfc", b"\xfd", b"\xfe"):
                stream.read(1)
                continue
            if option != b"\xff":
                raise ValueError("unsupported Telnet command")
        if c == b"\n":
            return data.decode().strip()
        data.extend(c)
    raise ValueError("line too long")


def listener(port, ops, mode, secret):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(30)
            try:
                if mode != "none":
                    self.wfile.write(b"Control secret required\r\n")
                    if not secret or not hmac.compare_digest(line(self.rfile).encode(), secret.encode()):
                        return
                self.wfile.write(b'InnPRED ready. Enter {"command":"help"}\r\n')
                while True:
                    raw = line(self.rfile)
                    try:
                        msg = json.loads(raw)
                        value = ops.catalog() if msg == {"command": "help"} else ops.call(
                            msg["command"], msg.get("arguments", {}))
                    except (ValueError, KeyError, TypeError, OSError) as exc:
                        value = {"error": str(exc)}
                    self.wfile.write(json.dumps(value).encode() + b"\r\n")
            except (EOFError, OSError, ValueError):
                pass

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        allow_reuse_address = True
    return Server(("127.0.0.1", port), Handler)
