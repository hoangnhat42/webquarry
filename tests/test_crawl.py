import json
import time
from pathlib import Path

import pytest

from webquarry_mcp.crawl import crawl, site_map

pytestmark = pytest.mark.anyio


def page(title, *links):
    anchors = "".join(f'<a href="{h}">{h}</a>' for h in links)
    return f"<html><head><title>{title}</title></head><body><h1>{title}</h1>{anchors}</body></html>"


def build_tree(site):
    site.add("/", page("Home", "/a", "/b", "/b#frag", "/logo.png", "https://elsewhere.test/"))
    site.add("/a", page("A", "/a/1", "/a/2", "/"))
    site.add("/b", page("B", "/b/1", "/private/x"))
    site.add("/a/1", page("A1", "/a/1/deep"))
    site.add("/a/2", page("A2"))
    site.add("/b/1", page("B1"))
    site.add("/a/1/deep", page("Deep"))
    site.add("/private/x", page("Secret"))


async def test_crawl_bfs_writes_pages_and_index(site, webquarry_home):
    build_tree(site)
    r = await crawl(site.url("/"), max_depth=3)
    assert r["error"] is None
    assert r["stop_reason"] == "completed"
    assert r["urls"][0] == site.url("/")
    assert set(r["urls"]) == {
        site.url(p) for p in ["/", "/a", "/b", "/a/1", "/a/2", "/b/1", "/private/x", "/a/1/deep"]
    }
    assert r["pages_fetched"] == 8
    out = Path(r["output_dir"])
    assert str(out).startswith(str(webquarry_home))
    index = [json.loads(line) for line in (out / "index.jsonl").read_text().splitlines()]
    assert len(index) == 8
    first = (out / index[0]["file"]).read_text()
    assert "# Home" in first and site.url("/") in first
    assert json.loads((out / "summary.json").read_text())["pages_fetched"] == 8
    # dedup: each page requested once; assets and external hosts never requested
    assert site.hits.count("/b") == 1
    assert "/logo.png" not in site.hits
    # the summary carries no page content
    assert "markdown" not in json.dumps(r)


async def test_crawl_max_pages(site):
    build_tree(site)
    r = await crawl(site.url("/"), max_pages=3)
    assert r["pages_fetched"] == 3
    assert r["stop_reason"] == "max_pages"
    page_hits = [h for h in site.hits if h != "/robots.txt"]
    assert len(page_hits) == 3


async def test_crawl_max_depth(site):
    build_tree(site)
    r = await crawl(site.url("/"), max_depth=1)
    assert set(r["urls"]) == {site.url("/"), site.url("/a"), site.url("/b")}
    assert r["stop_reason"] == "max_depth"


async def test_crawl_max_seconds(site):
    build_tree(site)
    t = time.monotonic()
    r = await crawl(site.url("/"), max_seconds=0.5, delay=0.4, concurrency=1)
    assert time.monotonic() - t < 3
    assert r["stop_reason"] == "max_seconds"
    assert r["pages_fetched"] < 8


async def test_crawl_delay_spaces_requests(site):
    build_tree(site)
    t = time.monotonic()
    r = await crawl(site.url("/"), max_pages=3, delay=0.3)
    assert r["pages_fetched"] == 3
    assert time.monotonic() - t >= 0.6


async def test_crawl_respects_robots(site):
    build_tree(site)
    site.add("/robots.txt", "User-agent: *\nDisallow: /private\n", ctype="text/plain")
    r = await crawl(site.url("/"))
    assert site.url("/private/x") in [b["url"] for b in r["robots_blocked"]]
    assert "/private/x" not in site.hits
    r2 = await crawl(site.url("/"), respect_robots=False)
    assert site.url("/private/x") in r2["urls"]


async def test_crawl_patterns(site):
    build_tree(site)
    r = await crawl(site.url("/"), include_patterns=[r"/a"], exclude_patterns=[r"/deep$"])
    assert set(r["urls"]) == {site.url("/"), site.url("/a"), site.url("/a/1"), site.url("/a/2")}
    bad = await crawl(site.url("/"), include_patterns=["("])
    assert bad["error"]["code"] == "invalid_pattern"


async def test_crawl_output_dir_must_be_empty(site, tmp_path):
    build_tree(site)
    (tmp_path / "busy").mkdir()
    (tmp_path / "busy" / "keep.txt").write_text("x")
    r = await crawl(site.url("/"), output_dir=str(tmp_path / "busy"))
    assert r["error"]["code"] == "invalid_argument"
    r = await crawl(site.url("/"), output_dir=str(tmp_path / "fresh"), max_pages=2)
    assert r["output_dir"] == str(tmp_path / "fresh") and r["pages_fetched"] == 2


async def test_crawl_records_errors(site):
    site.add("/", page("Home", "/gone"))
    r = await crawl(site.url("/"))
    assert r["error_count"] == 1 and r["errors"][0]["error"]["code"] == "http_error"


SITEMAP_INDEX = """<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>{base}/sm1.xml</loc></sitemap></sitemapindex>"""
SITEMAP = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>{base}/from-sitemap</loc></url><url><loc>{base}/private/s</loc></url>
<url><loc>https://elsewhere.test/x</loc></url></urlset>"""


async def test_map_sitemap_and_html(site):
    build_tree(site)
    site.add(
        "/robots.txt",
        f"User-agent: *\nDisallow: /private\nSitemap: {site.url('/index.xml')}\n",
        ctype="text/plain",
    )
    site.add("/index.xml", SITEMAP_INDEX.format(base=site.base), ctype="application/xml")
    site.add("/sm1.xml", SITEMAP.format(base=site.base), ctype="application/xml")
    r = await site_map(site.url("/"))
    got = {u["url"]: u["source"] for u in r["urls"]}
    assert got[site.url("/from-sitemap")] == "sitemap"
    assert got[site.url("/a")] == "html"
    assert site.url("/private/s") not in got  # robots.txt filters map output too
    assert not any("elsewhere" in u for u in got)
    assert r["sitemaps"] == [site.url("/index.xml")]
    small = await site_map(site.url("/"), max_urls=2)
    assert small["count"] == 2 and small["truncated"] is True


async def test_map_default_sitemap_location(site):
    site.add("/", page("Home"))
    site.add("/sitemap.xml", SITEMAP.format(base=site.base), ctype="application/xml")
    r = await site_map(site.url("/"))
    assert site.url("/from-sitemap") in [u["url"] for u in r["urls"]]


async def test_map_errors(site):
    assert (await site_map("nope"))["error"]["code"] == "invalid_url"
    r = await site_map(site.url("/"))  # nothing served: 404 home, no sitemap
    assert r["urls"] == [] and r["error"]["code"] == "http_error"


def test_scope_ignores_www():
    from webquarry_mcp.crawl import in_scope

    assert in_scope("https://www.a.test/x", {"a.test"}, False)
    assert in_scope("https://a.test/x", "www.a.test", False)
    assert not in_scope("https://b.a.test/x", {"a.test"}, False)
    assert in_scope("https://b.a.test/x", {"www.a.test"}, True)


async def test_crawl_explains_a_robots_block(site):
    build_tree(site)
    site.add("/robots.txt", "User-agent: *\nDisallow: /\n", ctype="text/plain")
    r = await crawl(site.url("/"))
    assert r["pages_fetched"] == 0 and r["stop_reason"] == "robots_blocked"
    assert "Disallowed by robots.txt" in r["warning"]


async def test_crawl_honours_robots_crawl_delay(site):
    site.add("/robots.txt", "User-agent: *\nCrawl-delay: 0.3\n", ctype="text/plain")
    site.add("/", page("Home", "/a", "/b"))
    site.add("/a", page("A"))
    site.add("/b", page("B"))
    started = time.monotonic()
    r = await crawl(site.url("/"))
    assert r["delay_used"] == 0.3 and r["pages_fetched"] == 3
    assert time.monotonic() - started >= 0.6


async def test_crawl_dedupes_tracking_params(site):
    site.add("/", page("Home", "/a?utm_source=x", "/a", "/a?utm_medium=y"))
    site.add("/a", page("A"))
    await crawl(site.url("/"))
    assert len([h for h in site.hits if h.startswith("/a")]) == 1


async def test_crawl_retries_429_with_retry_after(site):
    site.add("/", page("Home", "/slow"))
    site.add_sequence("/slow", [(429, "busy", {"Retry-After": "1"}), (200, page("Slow"), None)])
    r = await crawl(site.url("/"))
    assert r["error_count"] == 0 and site.hits.count("/slow") == 2


async def test_crawl_can_start_from_sitemap(site):
    site.add("/", page("Home"))
    site.add("/orphan", page("Orphan"))
    site.add(
        "/sitemap.xml", f"<urlset><url><loc>{site.url('/orphan')}</loc></url></urlset>", ctype="text/xml"
    )
    r = await crawl(site.url("/"), use_sitemap=True)
    assert site.url("/orphan") in r["urls"]


async def test_crawl_concurrency_one_still_completes(site):
    build_tree(site)
    r = await crawl(site.url("/"), concurrency=1)
    assert r["pages_fetched"] == 8 and r["stop_reason"] == "completed"


async def test_map_reports_lastmod(site):
    site.add("/", page("Home"))
    site.add(
        "/sitemap.xml",
        f"<urlset><url><loc>{site.url('/p')}</loc><lastmod>2026-12-01</lastmod></url></urlset>",
        ctype="text/xml",
    )
    r = await site_map(site.url("/"))
    assert {"url": site.url("/p"), "source": "sitemap", "lastmod": "2026-12-01"} in r["urls"]


async def test_crawl_resumes_after_stopping_at_a_limit(site, tmp_path):
    build_tree(site)
    out = str(tmp_path / "crawl")
    first = await crawl(site.url("/"), max_pages=3, output_dir=out)
    assert first["stop_reason"] == "max_pages" and first["queued"] > 0 and first["resume_hint"]
    assert (Path(out) / "state.json").is_file()
    second = await crawl(site.url("/"), max_pages=20, output_dir=out, resume=True)
    assert second["error"] is None and second["resumed"] is True
    assert second["pages_fetched"] == 8 and second["stop_reason"] == "completed"
    assert second["queued"] == 0 and second["resume_hint"] is None
    assert second["urls"][:3] == first["urls"]  # the earlier pages are still listed
    index = [json.loads(line) for line in (Path(out) / "index.jsonl").read_text().splitlines()]
    assert len(index) == 8 and not (Path(out) / "state.json").exists()
    for record in index:
        assert (Path(out) / record["file"]).exists()
    # no page was fetched twice across the two runs
    page_hits = [h for h in site.hits if h != "/robots.txt"]
    assert len(page_hits) == len(set(page_hits)) == 8


async def test_resume_needs_the_folder_of_an_earlier_crawl(site, tmp_path):
    build_tree(site)
    r = await crawl(site.url("/"), resume=True)
    assert r["error"]["code"] == "invalid_argument" and "output_dir" in r["error"]["message"]
    empty = tmp_path / "empty"
    empty.mkdir()
    r = await crawl(site.url("/"), resume=True, output_dir=str(empty))
    assert r["error"]["code"] == "invalid_argument" and "resume" in r["error"]["message"]
    finished = str(tmp_path / "finished")
    assert (await crawl(site.url("/"), output_dir=finished))["stop_reason"] == "completed"
    r = await crawl(site.url("/"), resume=True, output_dir=finished)  # nothing left to continue
    assert r["error"]["code"] == "invalid_argument"
    stopped = str(tmp_path / "stopped")
    await crawl(site.url("/"), max_pages=1, output_dir=stopped)
    r = await crawl(site.url("/a"), resume=True, output_dir=stopped)  # another start URL
    assert r["error"]["code"] == "invalid_argument" and "belongs to a crawl" in r["error"]["message"]


async def test_crawl_reads_linked_docx_files(site, docx):
    site.add("/", page("Home", "/report.docx", "/logo.png"))
    site.add(
        "/report.docx",
        docx,
        ctype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    r = await crawl(site.url("/"))
    assert r["error"] is None and r["stop_reason"] == "completed"
    index = [json.loads(line) for line in Path(r["index_file"]).read_text().splitlines()]
    assert site.url("/report.docx") in r["urls"] and "/logo.png" not in site.hits
    saved = (Path(r["output_dir"]) / index[1]["file"]).read_text()
    assert "# Report" in saved and "After the table." in saved
