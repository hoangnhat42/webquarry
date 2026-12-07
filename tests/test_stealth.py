import os
from pathlib import Path

import pytest

from webquarry_mcp.fetch import scrape
from webquarry_mcp.stealth import stealth_fetch

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
async def close_shared_browser():
    """The browser is shared per event loop; each test has its own loop, so close it afterwards."""
    yield
    from webquarry_mcp.stealth import close_browsers

    await close_browsers()


PAGE = """<html><head><title>Stealth</title></head><body><h1>Hi</h1>
<div id="late"></div>
<script>setTimeout(() => {
  document.getElementById('late').innerHTML = '<p class="js">rendered by js</p>' }, 300)</script>
</body></html>"""


def chromium_installed() -> bool:
    try:
        from patchright.sync_api import sync_playwright

        with sync_playwright() as p:
            return os.path.exists(p.chromium.executable_path)
    except Exception:
        return False


HAS_BROWSER = chromium_installed()
needs_browser = pytest.mark.skipif(
    not HAS_BROWSER and not os.environ.get("WEBQUARRY_REQUIRE_BROWSER"),
    reason="Chromium not installed (patchright install chromium)",
)


async def test_tls_mode_impersonates_chrome_without_google_referer(site):
    site.add("/", PAGE)
    r = await stealth_fetch(site.url("/"), mode="tls")
    assert r["error"] is None and r["mode"] == "tls"
    assert r["title"] == "Stealth" and "# Hi" in r["markdown"]
    assert "Chrome" in site.user_agents[-1]
    assert site.referers[-1] is None
    assert "rendered by js" not in r["markdown"]  # no JS in tls mode


async def test_tls_mode_respects_robots(site):
    site.add("/robots.txt", "User-agent: *\nDisallow: /\n", ctype="text/plain")
    site.add("/", PAGE)
    r = await stealth_fetch(site.url("/"))
    assert r["error"]["code"] == "robots_disallowed"
    assert site.hits == ["/robots.txt"]


async def test_argument_errors():
    assert (await stealth_fetch("https://x.test/", mode="magic"))["error"]["code"] == "invalid_argument"
    r = await stealth_fetch("https://x.test/", mode="tls", wait_selector="#a")
    assert r["error"]["code"] == "invalid_argument"
    assert (await stealth_fetch("x"))["error"]["code"] == "invalid_url"


async def test_blocked_hint_points_to_browser(site):
    site.add("/", "<html><body>Access denied</body></html>", status=403)
    r = await stealth_fetch(site.url("/"), mode="tls")
    assert r["error"]["code"] == "blocked" and "mode='browser'" in r["error"]["message"]


async def test_self_signed_certificate_is_rejected(https_site):
    https_site.add("/", PAGE)
    for r in (
        await scrape(https_site.url("/"), respect_robots=False),
        await stealth_fetch(https_site.url("/"), mode="tls", respect_robots=False),
    ):
        assert r["error"]["code"] == "network_error"
        assert "certificate" in r["error"]["message"].lower()
    assert "/" not in https_site.hits


@pytest.mark.browser
@needs_browser
async def test_browser_mode_rejects_self_signed_certificate(https_site):
    https_site.add("/", PAGE)
    r = await stealth_fetch(https_site.url("/"), mode="browser", respect_robots=False, timeout=20)
    assert r["error"]["code"] == "tls_error", r["error"]
    assert "/" not in https_site.hits


async def test_browser_mode_without_browser_is_a_structured_error(site, monkeypatch, tmp_path):
    # Simulate a machine without Chromium: an empty browser cache directory.
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "empty-browser-cache"))
    site.add("/", PAGE)
    r = await stealth_fetch(site.url("/"), mode="browser", timeout=20)
    assert r["error"]["code"] == "browser_not_installed"
    assert "patchright install chromium" in r["error"]["message"]


@pytest.mark.browser
@needs_browser
async def test_browser_mode_renders_javascript(site):
    site.add("/", PAGE)
    r = await stealth_fetch(site.url("/"), mode="browser", wait_selector="p.js", timeout=30)
    assert r["error"] is None, r["error"]
    assert r["mode"] == "browser" and r["status"] == 200
    assert "rendered by js" in r["markdown"]
    assert site.referers[site.hits.index("/")] is None
    assert not any("google" in (ref or "") for ref in site.referers)
    ua = site.user_agents[site.hits.index("/")]
    assert "Chrome/" in ua and "Headless" not in ua


INTERSTITIAL = """<html><head><title>Just a moment...</title></head><body>Checking your browser
<script>window._cf_chl_opt = {cType: 'managed'};
setTimeout(() => { location.href = '/real' }, 1500)</script></body></html>"""


@pytest.mark.browser
@needs_browser
async def test_browser_mode_waits_out_an_automatic_challenge(site):
    # Like Cloudflare: a 403 "Just a moment" page that lets the browser through after a while.
    site.add("/", INTERSTITIAL, status=403)
    site.add("/real", "<html><head><title>Real</title></head><body><h1>Content</h1></body></html>")
    r = await stealth_fetch(site.url("/"), mode="browser", timeout=20)
    assert r["error"] is None, r["error"]
    assert r["status"] == 200 and r["title"] == "Real" and r["final_url"].endswith("/real")


@pytest.mark.browser
@needs_browser
async def test_browser_mode_reports_a_challenge_that_never_clears(site):
    site.add("/", INTERSTITIAL.replace("location.href = '/real'", "0"), status=403)
    r = await stealth_fetch(site.url("/"), mode="browser", timeout=4)
    assert r["error"]["code"] == "blocked"


async def test_tls_mode_sends_accept_language_and_custom_headers(site):
    site.add("/", PAGE)
    await stealth_fetch(site.url("/"), mode="tls", respect_robots=False, headers={"X-Extra": "yes"})
    sent = site.headers[-1]
    assert sent["accept-language"].startswith("en-US") and sent["x-extra"] == "yes"


async def test_browser_options_need_browser_mode():
    r = await stealth_fetch("https://x.test/", mode="tls", actions=[{"type": "scroll"}])
    assert r["error"]["code"] == "invalid_argument"
    r = await stealth_fetch("https://x.test/", mode="browser", actions=[{"type": "explode"}])
    assert r["error"]["code"] == "invalid_argument"


async def test_missing_patchright_is_a_structured_error(site, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "patchright.async_api", None)
    site.add("/", PAGE)
    r = await stealth_fetch(site.url("/"), mode="browser", respect_robots=False)
    assert r["error"]["code"] == "browser_not_installed" and "pip install patchright" in r["error"]["message"]


@pytest.mark.browser
@needs_browser
async def test_browser_blocks_other_private_hosts(site):
    # The page lives on 127.0.0.1 (allowed: it is the page's own host); "localhost" is another
    # private host, so the image request must be aborted before it reaches the server.
    port = site.url("/").split(":")[2].rstrip("/")
    site.add("/", f'<html><body><h1>Hi</h1><img src="http://localhost:{port}/secret.png"></body></html>')
    r = await stealth_fetch(site.url("/"), mode="browser", respect_robots=False, timeout=20)
    assert r["error"] is None and "/secret.png" not in site.hits


@pytest.mark.browser
@needs_browser
async def test_browser_respects_block_private_switch(site, monkeypatch):
    monkeypatch.setenv("WEBQUARRY_BLOCK_PRIVATE", "1")
    site.add("/", PAGE)
    r = await stealth_fetch(site.url("/"), mode="browser", respect_robots=False, timeout=20)
    assert r["error"]["code"] == "private_address" and "/" not in site.hits


@pytest.mark.browser
@needs_browser
async def test_browser_actions_screenshot_and_cookies(site):
    site.add(
        "/",
        """<html><body><input id="q"><button id="go" onclick="document.getElementById('out').textContent =
        'searched ' + document.getElementById('q').value">Go</button><p id="out"></p></body></html>""",
        headers={"Set-Cookie": "session=abc; Path=/"},
    )
    actions = [{"type": "fill", "selector": "#q", "text": "llamas"}, {"type": "click", "selector": "#go"}]
    r = await stealth_fetch(
        site.url("/"), mode="browser", respect_robots=False, actions=actions, screenshot=True
    )
    assert r["error"] is None, r["error"]
    assert "searched llamas" in r["markdown"]
    assert Path(r["screenshot_path"]).read_bytes()[:4] == b"\x89PNG"
    await stealth_fetch(site.url("/"), mode="browser", respect_robots=False)
    assert "session=abc" in site.headers[-1].get("cookie", "")  # cookie kept between calls


@pytest.mark.browser
@needs_browser
async def test_crawl_and_extract_can_render_javascript(site):
    from webquarry_mcp.crawl import crawl
    from webquarry_mcp.extract import extract

    js = """<html><body><div id="app"></div><script>
    document.getElementById('app').innerHTML = '<a href="/two">two</a><p class="v">from js</p>'
    </script></body></html>"""
    site.add("/", js)
    site.add("/two", "<html><body><p>second page</p></body></html>")
    r = await crawl(site.url("/"), render="browser", respect_robots=False)
    assert site.url("/two") in r["urls"]
    r = await extract([{"name": "v", "css": ".v"}], url=site.url("/"), render="browser", respect_robots=False)
    assert r["results"]["v"]["values"] == ["from js"]


@pytest.mark.browser
@needs_browser
async def test_browser_recovers_when_the_shared_browser_dies(site):
    import asyncio

    from webquarry_mcp import stealth

    site.add("/", PAGE)
    assert (await stealth_fetch(site.url("/"), mode="browser", respect_robots=False))["error"] is None
    _, browser, _ = stealth._browsers[id(asyncio.get_running_loop())]
    await browser.close()  # simulate a crash
    r = await stealth_fetch(site.url("/"), mode="browser", respect_robots=False)
    assert r["error"] is None and r["title"] == "Stealth"


async def test_tls_mode_can_impersonate_other_browsers(site):
    site.add("/", "<p>ok</p>")
    r = await stealth_fetch(site.url("/"), mode="tls", profile="safari", respect_robots=False)
    assert r["error"] is None
    assert "Safari" in site.user_agents[-1] and "Chrome/" not in site.user_agents[-1]
    r = await stealth_fetch(site.url("/"), mode="tls", profile="opera", respect_robots=False)
    assert r["error"]["code"] == "invalid_argument" and "profile" in r["error"]["message"]


async def test_browser_only_options_are_checked(site):
    r = await stealth_fetch(site.url("/"), fresh_session=True, respect_robots=False)
    assert r["error"]["code"] == "invalid_argument" and "fresh_session" in r["error"]["message"]
    r = await stealth_fetch(site.url("/"), mode="browser", profile="safari", respect_robots=False)
    assert r["error"]["code"] == "invalid_argument" and "profile" in r["error"]["message"]


@pytest.mark.browser
@needs_browser
async def test_browser_fresh_session_starts_without_kept_cookies(site):
    site.add("/", "<p>hi</p>", headers={"Set-Cookie": "session=abc; Path=/"})
    await stealth_fetch(site.url("/"), mode="browser", respect_robots=False)
    await stealth_fetch(site.url("/"), mode="browser", respect_robots=False)
    assert "session=abc" in site.headers[-1].get("cookie", "")  # kept between calls
    r = await stealth_fetch(site.url("/"), mode="browser", respect_robots=False, fresh_session=True)
    assert r["error"] is None and "session=abc" not in site.headers[-1].get("cookie", "")


@pytest.mark.browser
@needs_browser
async def test_browser_blocks_images_only_when_asked(site):
    site.add("/", '<p>text</p><img src="/pic.png">')
    site.add("/pic.png", b"not really a png", ctype="image/png")
    r = await stealth_fetch(site.url("/"), mode="browser", respect_robots=False)
    assert r["error"] is None and "/pic.png" in site.hits  # like a real browser
    site.hits.clear()
    r = await stealth_fetch(site.url("/"), mode="browser", respect_robots=False, block_resources=True)
    assert r["error"] is None and "/pic.png" not in site.hits


@pytest.mark.browser
@needs_browser
async def test_browser_locale_and_timezone_can_be_set(site):
    site.add("/", "<script>document.write(Intl.DateTimeFormat().resolvedOptions().timeZone)</script>")
    r = await stealth_fetch(site.url("/"), mode="browser", respect_robots=False)
    assert r["error"] is None and "Asia/Tokyo" not in r["markdown"]
    r = await stealth_fetch(
        site.url("/"),
        mode="browser",
        respect_robots=False,
        locale="de-DE",
        timezone_id="Asia/Tokyo",
    )
    assert r["error"] is None and "Asia/Tokyo" in r["markdown"]
    sent = site.headers[site.hits.index("/", 1)]  # the second request for the page
    assert sent["accept-language"].startswith("de")
