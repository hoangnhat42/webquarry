"""stealth_fetch: Chrome TLS impersonation (curl_cffi) or a stealth Chromium (patchright)."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from typing import Any
from urllib.parse import urlsplit

from .fetch import (
    Robots,
    WebquarryError,
    _text,
    build_page,
    check_formats,
    check_robots,
    content_type,
    env_flag,
    error,
    finish,
    get,
    home,
    http_session,
    is_private_host,
    proxy_url,
    robots_on,
    validate_url,
)

MODES = ("tls", "browser")
# Browser fingerprints curl_cffi can imitate in `tls` mode. Each brings its own TLS handshake and headers.
PROFILES = ("chrome", "safari", "firefox", "edge")
# Chromium flags: hide the automation switch and skip first-run work. patchright already removes
# the CDP leaks (Runtime.enable, navigator.webdriver) that give plain Playwright away.
BROWSER_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]
# Cloudflare's "Just a moment..." interstitial carries this config object until the browser is let through.
INTERSTITIAL = re.compile(r"_cf_chl_opt|cType: '(?:non-interactive|managed|interactive)'")
ACTION_TYPES = ("click", "fill", "press", "scroll", "wait")
MAX_ACTIONS = 20
INSTALL_HINT = (
    "Browser mode needs patchright and Chromium. Ask the user to run, in the environment where "
    "webquarry-mcp is installed: `pip install patchright` (or install webquarry-mcp[browser]) and then "
    "`patchright install chromium`. Or use mode='tls'."
)

# One Chromium per event loop, reused across calls; each call gets a fresh context.
_browsers: dict[int, tuple[Any, Any, str]] = {}
_locks: dict[int, asyncio.Lock] = {}
# Cookies per site, kept in memory for the life of the server (never written to disk), so a
# Cloudflare clearance cookie earned by one call is reused by the next.
_cookies: dict[str, list[dict]] = {}


def _proxy_option() -> dict[str, str] | None:
    url = proxy_url()
    if not url:
        return None
    p = urlsplit(url)
    opt = {"server": f"{p.scheme}://{p.hostname}" + (f":{p.port}" if p.port else "")}
    if p.username:
        opt.update(username=p.username, password=p.password or "")
    return opt


async def _browser() -> tuple[Any, str]:
    loop = id(asyncio.get_running_loop())
    lock = _locks.setdefault(loop, asyncio.Lock())
    async with lock:
        state = _browsers.get(loop)
        if state and state[1].is_connected():
            return state[1], state[2]
        try:
            from patchright.async_api import async_playwright
        except ImportError as e:
            raise WebquarryError("browser_not_installed", INSTALL_HINT) from e
        pw = await async_playwright().start()
        try:
            # channel="chromium" runs the full browser in new headless mode, not headless-shell.
            browser = await pw.chromium.launch(
                headless=True, channel="chromium", args=BROWSER_ARGS, proxy=_proxy_option()
            )
            probe = await browser.new_page()
            ua = (await probe.evaluate("navigator.userAgent")).replace("HeadlessChrome", "Chrome")
            await probe.close()
        except BaseException:
            await pw.stop()
            raise
        _browsers[loop] = (pw, browser, ua)
        return browser, ua


async def close_browsers() -> None:
    """Close the browser of the running event loop (used by tests and on shutdown)."""
    state = _browsers.pop(id(asyncio.get_running_loop()), None)
    if state:
        try:
            await state[1].close()
        finally:
            await state[0].stop()


async def _content(page) -> str:
    """page.content(), retried while the page is navigating (a challenge redirecting, for example)."""
    for _ in range(40):
        try:
            return await page.content()
        except Exception as e:
            if "navigating" not in str(e):
                raise
            await page.wait_for_timeout(250)
    return await page.content()


async def _settle(page, deadline: float) -> None:
    """Let the page finish loading and rendering (load, then up to 5 s of network idle)."""
    for state, cap in (("load", 60.0), ("networkidle", 5.0)):
        left = min(cap, deadline - time.monotonic())
        if left <= 0:
            break
        try:
            await page.wait_for_load_state(state, timeout=int(left * 1000))
        except Exception:  # noqa: S110 - best effort; return what has loaded
            pass


async def _wait_out_interstitial(page, deadline: float) -> str:
    """Wait, as a person would, for an automatic bot check to let the browser through.

    Nothing is clicked: interactive challenges (CAPTCHAs, Turnstile checkboxes) are not solved.
    """
    body = await _content(page)
    if not INTERSTITIAL.search(body):
        return body
    while INTERSTITIAL.search(body) and time.monotonic() < deadline:
        await page.wait_for_timeout(500)
        body = await _content(page)
    await _settle(page, deadline)
    return await _content(page)


def check_actions(actions: list[dict] | None) -> list[dict]:
    actions = list(actions or [])
    if len(actions) > MAX_ACTIONS:
        raise WebquarryError("invalid_argument", f"At most {MAX_ACTIONS} actions")
    for a in actions:
        kind = a.get("type")
        if kind not in ACTION_TYPES:
            raise WebquarryError("invalid_argument", f"Action type must be one of {list(ACTION_TYPES)}")
        if kind in ("click", "fill") and not a.get("selector"):
            raise WebquarryError("invalid_argument", f"'{kind}' needs a selector")
        if kind == "press" and not a.get("key"):
            raise WebquarryError("invalid_argument", "'press' needs a key, e.g. 'Enter'")
    return actions


async def _run_actions(page, actions: list[dict], deadline: float) -> None:
    for a in actions:
        left = max(1000, int((deadline - time.monotonic()) * 1000))
        kind = a["type"]
        if kind == "click":
            await page.click(a["selector"], timeout=left)
        elif kind == "fill":
            await page.fill(a["selector"], str(a.get("text", "")), timeout=left)
        elif kind == "press":
            await page.keyboard.press(str(a["key"]))
        elif kind == "scroll":  # to the bottom, `times` times, to trigger lazy loading
            for _ in range(max(1, min(int(a.get("times", 1)), 20))):
                await page.mouse.wheel(0, 20000)
                await page.wait_for_timeout(600)
        elif kind == "wait":
            if a.get("selector"):
                await page.wait_for_selector(a["selector"], timeout=left)
            else:
                await page.wait_for_timeout(min(int(a.get("ms", 1000)), 10000))
        await _settle(page, min(deadline, time.monotonic() + 5))


async def render_page(
    url: str,
    timeout: float,
    wait_selector: str | None = None,
    actions: list[dict] | None = None,
    headers: dict[str, str] | None = None,
    screenshot: bool = False,
    *,
    fresh: bool = False,
    block_resources: bool = False,
    locale: str | None = None,
    timezone_id: str | None = None,
) -> tuple[int, str, str, str, str | None]:
    """Load `url` in headless Chromium; see _render. A crashed or closed shared browser is
    discarded, so one failure does not break every later call; a call that hit a closed browser
    is retried once on a fresh one."""
    for attempt in range(2):
        try:
            return await _render(
                url,
                timeout,
                wait_selector,
                actions,
                headers,
                screenshot,
                fresh,
                block_resources,
                locale,
                timezone_id,
            )
        except WebquarryError as e:
            if e.code != "browser_error":
                raise
            await _discard_browser()
            if attempt or "closed" not in e.message.lower():
                raise
    raise AssertionError("unreachable")


async def _discard_browser() -> None:
    try:
        await close_browsers()
    except Exception:  # noqa: S110 - it is already broken; just forget it
        _browsers.pop(id(asyncio.get_running_loop()), None)


async def _render(
    url: str,
    timeout: float,
    wait_selector: str | None,
    actions: list[dict] | None,
    headers: dict[str, str] | None,
    screenshot: bool,
    fresh: bool = False,
    block_resources: bool = False,
    locale: str | None = None,
    timezone_id: str | None = None,
) -> tuple[int, str, str, str, str | None]:
    """Load `url`: (status, final_url, html, content_type, screenshot_path).

    Certificates are verified and no Referer is set. Requests to private network addresses are
    aborted, except to the page's own host when the page itself is local (a dev server), and
    unless WEBQUARRY_BLOCK_PRIVATE=1. Chromium does not let redirect hops be intercepted, so the
    final address is checked as well: a page that ends up on a private address is refused.
    `fresh` starts without the cookies kept for the site; `locale` and `timezone_id` make the
    browser match a proxy's country.
    """
    deadline = time.monotonic() + timeout
    ms = int(timeout * 1000)
    site = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    allowed = None if env_flag("WEBQUARRY_BLOCK_PRIVATE") else urlsplit(url).hostname
    blocked: list[str] = []

    async def guard(route):
        host = urlsplit(route.request.url).hostname or ""
        if block_resources and route.request.resource_type in ("image", "media", "font"):
            await route.abort()  # faster, and less traffic; the layout is otherwise the same
        elif host and host != allowed and await is_private_host(host):
            blocked.append(route.request.url)
            await route.abort("blockedbyclient")
        else:
            await route.continue_()

    def on_response(r):
        if r.request.is_navigation_request() and r.frame == page.main_frame:
            docs.append(r)

    try:
        browser, ua = await _browser()
        context = await browser.new_context(
            ignore_https_errors=False, user_agent=ua, extra_http_headers=headers or None,
            locale=locale, timezone_id=timezone_id,
        )  # fmt: skip
        try:
            if not fresh and _cookies.get(site):
                await context.add_cookies(_cookies[site])
            await context.route("**/*", guard)
            page = await context.new_page()
            # Status and headers come from the last main-frame document, not the first one:
            # after a challenge passes, the page navigates to the real content.
            docs: list = []
            page.on("response", on_response)
            response = await page.goto(url, timeout=ms, wait_until="load")
            body = await _wait_out_interstitial(page, deadline)
            if actions:
                await _run_actions(page, actions, deadline)
                body = await _content(page)
            if wait_selector:
                left = max(1000, int((deadline - time.monotonic()) * 1000))
                await page.wait_for_selector(wait_selector, timeout=left)
                body = await _content(page)
            final_host = urlsplit(page.url).hostname or ""
            if final_host != allowed and await is_private_host(final_host):
                raise WebquarryError(
                    "private_address", f"The page led to a private address ({page.url}); refused"
                )
            final = docs[-1] if docs else response
            status = final.status if final else 200
            resp_headers = await final.all_headers() if final else {}
            final_url = page.url
            shot = None
            if screenshot:
                folder = home() / "screenshots"
                folder.mkdir(parents=True, exist_ok=True)
                shot = str(folder / f"{hashlib.sha256(final_url.encode()).hexdigest()[:16]}.png")
                await page.screenshot(path=shot, full_page=True)
            if len(_cookies) > 200:
                _cookies.clear()
            _cookies[site] = await context.cookies()
        finally:
            await context.close()
    except WebquarryError:
        raise
    except Exception as e:
        msg = str(e) or e.__class__.__name__
        missing = ("Executable doesn't exist", "executable path not found", "playwright install")
        if any(m in msg for m in missing):
            raise WebquarryError("browser_not_installed", INSTALL_HINT) from e
        if "ERR_CERT" in msg or "SSL" in msg:
            raise WebquarryError("tls_error", msg.splitlines()[0][:300]) from e
        if "ERR_BLOCKED_BY_CLIENT" in msg and blocked:
            raise WebquarryError(
                "private_address", f"Refused a private network address ({blocked[0]})"
            ) from e
        code = "timeout" if "Timeout" in msg else "browser_error"
        raise WebquarryError(code, msg.splitlines()[0][:300]) from e
    return status, final_url, body, str(resp_headers.get("content-type", "text/html")).lower(), shot


async def stealth_fetch(
    url: str,
    mode: str = "tls",
    timeout: float = 30,
    wait_selector: str | None = None,
    formats: list[str] | None = None,
    respect_robots: bool = True,
    sanitize_for_ai: bool = True,
    max_chars: int = 30000,
    only_main_content: bool = False,
    actions: list[dict] | None = None,
    headers: dict[str, str] | None = None,
    screenshot: bool = False,
    profile: str = "chrome",
    fresh_session: bool = False,
    block_resources: bool = False,
    locale: str | None = None,
    timezone_id: str | None = None,
) -> dict[str, Any]:
    try:
        url = validate_url(url)
        formats = check_formats(formats)
        if mode not in MODES:
            raise WebquarryError("invalid_argument", f"mode must be one of {list(MODES)}")
        if profile not in PROFILES:
            raise WebquarryError("invalid_argument", f"profile must be one of {list(PROFILES)}")
        browser_only = [name for name, on in (
            ("wait_selector", wait_selector), ("actions", actions), ("screenshot", screenshot),
            ("fresh_session", fresh_session), ("block_resources", block_resources), ("locale", locale),
            ("timezone_id", timezone_id),
        ) if on]  # fmt: skip
        if mode != "browser" and browser_only:
            raise WebquarryError("invalid_argument", f"{', '.join(browser_only)} need mode='browser'")
        if mode == "browser" and profile != "chrome":
            raise WebquarryError(
                "invalid_argument", "profile applies to mode='tls'; the browser mode is always Chromium"
            )
        actions = check_actions(actions)
        site = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        if fresh_session:
            _cookies.pop(site, None)
        raw = shot = None
        async with http_session(timeout) as plain:
            robots = Robots(plain) if robots_on(respect_robots) else None
            if robots:
                await check_robots(robots, url)
            if mode == "tls":
                async with http_session(timeout, impersonate=profile) as session:
                    r = await get(session, url, headers=headers)
                status, final_url, body, ctype, raw = r.status, r.url, _text(r), content_type(r), r.body
            else:
                status, final_url, body, ctype, shot = await render_page(
                    url,
                    timeout,
                    wait_selector,
                    actions,
                    headers,
                    screenshot,
                    fresh=fresh_session,
                    block_resources=block_resources,
                    locale=locale,
                    timezone_id=timezone_id,
                )
            if robots:
                await check_robots(robots, url, final_url)
        result = build_page(
            url, status, final_url, body, ctype, formats, sanitize_for_ai, max_chars,
            raw=raw, main_only=only_main_content,
        )  # fmt: skip
        result["mode"] = mode
        if shot:
            result["screenshot_path"] = shot
        result = finish(result, body)
        if result["error"] and result["error"]["code"] == "blocked":
            nxt = "Retry with mode='browser'." if mode == "tls" else "The stealth browser was blocked too."
            result["error"]["message"] = f"The site likely blocked this request (HTTP {status}). {nxt}"
        return result
    except WebquarryError as e:
        return {"url": url, "mode": mode, "error": error(e.code, e.message)}
