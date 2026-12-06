"""Every tool called through a real MCP client: in-process, and over stdio."""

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
TOOLS = {"scrape", "crawl", "map", "extract", "stealth_fetch"}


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
