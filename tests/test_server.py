"""Every tool called through a real MCP client: in-process, and over stdio."""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from webquarry_mcp.server import server

pytestmark = pytest.mark.anyio

HOME = """<html><head><title>Shop</title><meta name="description" content="Test shop"></head><body>
<h1>Shop</h1><a href="/p/1">One</a><a href="/p/2">Two</a>
<div class="item" id="i1"><span class="price">$10</span></div></body></html>"""
PRODUCT = "<html><head><title>P{n}</title></head><body><h1>Product {n}</h1></body></html>"
TOOLS = {"scrape", "batch_scrape", "crawl", "map", "extract", "stealth_fetch", "read_saved"}


def serve_shop(site):
    site.add("/", HOME)
    site.add("/p/1", PRODUCT.format(n=1))
    site.add("/p/2", PRODUCT.format(n=2))
    site.add("/sitemap.xml", f"<urlset><url><loc>{site.url('/p/3')}</loc></url></urlset>", ctype="text/xml")


async def call(client, name, args):
    r = await client.call_tool(name, args)
    assert not r.is_error, r.content
    return r.structured_content


async def exercise_all_tools(client, site):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == TOOLS
    for t in tools.values():
        assert "untrusted" in t.description
        if t.name != "read_saved":  # reads local files only
            assert "robots.txt" in t.description
            assert "respect_robots" in t.input_schema["properties"]

    r = await call(client, "scrape", {"url": site.url("/")})
    assert r["error"] is None and r["title"] == "Shop" and "# Shop" in r["markdown"]
    assert r["metadata"]["description"] == "Test shop"

    r = await call(client, "map", {"url": site.url("/")})
    sources = {u["url"]: u["source"] for u in r["urls"]}
    assert sources[site.url("/p/3")] == "sitemap" and sources[site.url("/p/1")] == "html"

    r = await call(client, "crawl", {"start_url": site.url("/"), "max_pages": 3})
    assert r["pages_fetched"] == 3 and r["stop_reason"] in ("completed", "max_pages")
    assert Path(r["index_file"]).exists()

    sel = [{"name": "price", "css": "#i1 .price"}]
    r = await call(client, "extract", {"url": site.url("/"), "selectors": sel})
    assert r["results"]["price"]["values"] == ["$10"]
    moved = HOME.replace('class="item" id="i1"', 'class="product-card"').replace("price", "cost")
    r = await call(client, "extract", {"url": site.url("/"), "html": moved, "selectors": sel})
    assert r["results"]["price"]["relocated"] is True and r["results"]["price"]["values"] == ["$10"]

    r = await call(client, "stealth_fetch", {"url": site.url("/p/1"), "mode": "tls"})
    assert r["error"] is None and r["title"] == "P1"

    r = await call(client, "batch_scrape", {"urls": [site.url("/p/1"), site.url("/p/2"), "nope"]})
    assert [x.get("title") for x in r["results"]] == ["P1", "P2", None] and r["error_count"] == 1

    r = await call(client, "crawl", {"start_url": site.url("/"), "max_pages": 2})
    assert r["queued"] == 1 and r["resume_hint"]  # one product page was left for a resumed call
    again = await call(
        client,
        "crawl",
        {"start_url": site.url("/"), "output_dir": r["output_dir"], "resume": True, "max_pages": 5},
    )
    assert again["resumed"] and again["pages_fetched"] == 3 and again["queued"] == 0
    page = await call(client, "read_saved", {"path": r["output_dir"] + "/pages/00001.md"})
    assert "# Shop" in page["content"] and page["next_offset"] is None
    listing = await call(client, "read_saved", {"path": "crawls"})
    assert listing["entries"][0]["path"] == r["output_dir"]
    outside = await call(client, "read_saved", {"path": "/etc/hosts"})
    assert outside["error"]["code"] == "invalid_argument"


async def test_all_tools_in_process(site):
    serve_shop(site)
    async with Client(server) as client:
        await exercise_all_tools(client, site)


async def test_errors_are_results_not_crashes(site):
    async with Client(server) as client:
        r = await call(client, "scrape", {"url": "not-a-url"})
        assert r["error"]["code"] == "invalid_url"
        r = await call(client, "crawl", {"start_url": "http://127.0.0.1:1/", "respect_robots": False})
        assert r["error_count"] == 1
        bad = await client.call_tool("scrape", {"url": site.url("/"), "max_chars": 5})
        assert bad.is_error  # schema validation, reported to the agent
        r = await call(client, "scrape", {"url": site.url("/")})  # server still alive
        assert r["status"] == 404


async def test_all_tools_over_stdio(site, webquarry_home):
    serve_shop(site)
    # Prefer the installed console script, the way MCP clients launch the server.
    script = shutil.which("webquarry-mcp", path=str(Path(sys.executable).parent))
    params = StdioServerParameters(
        command=script or sys.executable,
        args=[] if script else ["-m", "webquarry_mcp.server"],
        env={**os.environ, "WEBQUARRY_HOME": str(webquarry_home)},
    )
    async with Client(params) as client:
        await exercise_all_tools(client, site)


def _post(url: str, token: str | None) -> tuple[int, str]:
    import json
    import urllib.error
    import urllib.request

    params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    }
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - local test server
            return r.status, r.read(4000).decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_http_transport_requires_a_bearer_token(tmp_path):
    import socket
    import subprocess
    import time

    script = shutil.which("webquarry-mcp", path=str(Path(sys.executable).parent))
    cmd = [script] if script else [sys.executable, "-m", "webquarry_mcp.server"]
    env = {**os.environ, "WEBQUARRY_HOME": str(tmp_path)}
    weak = subprocess.run(
        [*cmd, "--http"], env={**env, "WEBQUARRY_HTTP_TOKEN": "short"}, capture_output=True, timeout=30
    )
    assert weak.returncode != 0 and b"WEBQUARRY_HTTP_TOKEN" in weak.stderr

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = "t" * 32
    proc = subprocess.Popen([*cmd, "--http", "--port", str(port)], env={**env, "WEBQUARRY_HTTP_TOKEN": token})
    try:
        url = f"http://127.0.0.1:{port}/mcp"
        for _ in range(100):
            try:
                status, _ = _post(url, None)
                break
            except OSError:
                time.sleep(0.1)
        assert status == 401
        assert _post(url, "wrong" * 8)[0] == 401
        status, text = _post(url, token)
        assert status == 200 and "webquarry" in text
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_request_log_is_quiet_by_default(tmp_path, site):
    import subprocess

    site.add("/", "<p>hi</p>")
    code = (
        "import asyncio\nfrom webquarry_mcp import server, fetch\nserver.configure_logging()\n"
        f"asyncio.run(fetch.scrape('{site.url('/')}', respect_robots=False))\n"
    )
    for level, expect in (("", False), ("INFO", True)):
        env = {**os.environ, "WEBQUARRY_HOME": str(tmp_path), "WEBQUARRY_LOG_LEVEL": level or "WARNING"}
        out = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
        )
        assert ("GET " in out.stderr) is expect, out.stderr


def _definition_chars() -> int:
    """What the tool definitions cost in the agent's context: names, descriptions and schemas."""
    tools = asyncio.run(server.list_tools())
    return sum(
        len(t.name)
        + len(t.description or "")
        + len(json.dumps(t.model_dump(by_alias=True, exclude_none=True)["inputSchema"]))
        for t in tools
    )


def test_tool_definitions_stay_small():
    """Every session loads the tool definitions into the agent's context. 0.3.1 used 16,762
    characters for fewer options; keep the total below 15,000."""
    assert _definition_chars() < 15_000


def test_new_options_are_in_the_tool_schemas():
    from webquarry_mcp.stealth import PROFILES

    tools = {t.name: t.input_schema["properties"] for t in asyncio.run(server.list_tools())}
    assert {"resume", "timeout"} <= set(tools["crawl"])
    assert {"profile", "fresh_session", "block_resources", "locale", "timezone_id"} <= set(
        tools["stealth_fetch"]
    )
    assert set(tools["stealth_fetch"]["profile"]["enum"]) == set(PROFILES)
