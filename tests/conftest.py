"""A local test site served from a thread, so no test touches the internet."""

from __future__ import annotations

import shutil
import ssl
import subprocess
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
        self.headers: list[dict[str, str]] = []

    def add(self, path, body, status=200, ctype="text/html; charset=utf-8", headers=None):
        self.routes[path] = (status, ctype, body, headers or {})

    def add_sequence(self, path, responses):
        """Serve responses in order, then keep serving the last: [(status, body, headers), ...]."""
        self.routes[path] = [
            (st, "text/html; charset=utf-8", body, hdrs or {}) for st, body, hdrs in responses
        ]

    def url(self, path="/"):
        return f"{self.base}{path}"


def _handler(site: Site):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            site.hits.append(self.path)
            site.user_agents.append(self.headers.get("User-Agent", ""))
            site.referers.append(self.headers.get("Referer"))
            site.headers.append({k.lower(): v for k, v in self.headers.items()})
            route = site.routes.get(self.path, (404, "text/html", "<h1>404</h1>", {}))
            if isinstance(route, list):
                route = route.pop(0) if len(route) > 1 else route[0]
            status, ctype, body, headers = route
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


@pytest.fixture
def https_site(tmp_path):
    """The same local site over HTTPS with a self-signed certificate, which clients must reject."""
    if not shutil.which("openssl"):
        pytest.skip("openssl not available")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
         "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )  # fmt: skip
    s = Site()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(s))
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    s.base = f"https://127.0.0.1:{server.server_address[1]}"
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


@pytest.fixture(autouse=True)
def fresh_robots_cache():
    """robots.txt is cached per origin across calls; tests reuse ports, so start clean."""
    from webquarry_mcp import fetch

    fetch._robots_cache.clear()
    yield
    fetch._robots_cache.clear()
