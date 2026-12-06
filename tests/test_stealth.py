import os

import pytest

from webquarry_mcp.stealth import browser_session, stealth_fetch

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


def test_browser_session_verifies_tls_and_sends_no_google_referer():
    s = browser_session(10, None)
    assert s._context_options["ignore_https_errors"] is False
    assert s._config.google_search is False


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
