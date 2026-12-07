import os

import pytest

from webquarry_mcp.fetch import scrape
from webquarry_mcp.stealth import stealth_fetch

pytestmark = pytest.mark.anyio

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
