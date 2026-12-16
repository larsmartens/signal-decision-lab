"""One loopback HTTP server per test class that replays queued wire responses."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import unittest


class Stub:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.replies: list[tuple] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                stub.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                      "bytes": len(raw), "body": json.loads(raw) if raw else None})
                status, payload, headers, delay = (stub.replies.pop(0) if stub.replies
                                                   else (500, b"unexpected request", {}, 0))
                time.sleep(delay)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = do_POST

            def log_message(self, *_):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self._thread.start()

    def reply(self, body=None, *, status=200, raw: bytes | None = None, headers=None, delay: float = 0) -> None:
        self.replies.append((status, json.dumps(body).encode() if raw is None else raw, headers or {}, delay))

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class StubTestCase(unittest.TestCase):
    stub: Stub

    @classmethod
    def setUpClass(cls):
        cls.stub = Stub()
        cls.addClassCleanup(cls.stub.close)

    def setUp(self):
        self.stub.requests.clear()
        self.stub.replies.clear()
