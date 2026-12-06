"""A local test site served from a thread, so no test touches the internet."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class Site:
    def __init__(self):
        # path -> (status, content_type, body, extra_headers)
        self.routes: dict[str, tuple[int, str, str, dict]] = {}
        self.hits: list[str] = []
        self.user_agents: list[str] = []
        self.referers: list[str | None] = []

    def add(self, path, body, status=200, ctype="text/html; charset=utf-8", headers=None):
        self.routes[path] = (status, ctype, body, headers or {})

    def url(self, path="/"):
        return f"{self.base}{path}"


def _handler(site: Site):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            site.hits.append(self.path)
            site.user_agents.append(self.headers.get("User-Agent", ""))
            site.referers.append(self.headers.get("Referer"))
            status, ctype, body, headers = site.routes.get(self.path, (404, "text/html", "<h1>404</h1>", {}))
            data = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    return Handler


@pytest.fixture
def site():
    s = Site()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(s))
    s.base = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield s
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def webquarry_home(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBQUARRY_HOME", str(tmp_path / "wq-home"))
    return tmp_path / "wq-home"


@pytest.fixture
def anyio_backend():
    return "asyncio"
