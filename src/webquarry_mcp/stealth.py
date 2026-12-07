"""stealth_fetch: Chrome TLS impersonation (curl_cffi) or a stealth Chromium (patchright)."""

from __future__ import annotations

import re
import time
from typing import Any

from .fetch import (
    Robots,
    WebquarryError,
    _text,
    build_page,
    check_formats,
    content_type,
    error,
    finish,
    get,
    http_session,
    validate_url,
)

MODES = ("tls", "browser")
# Chromium flags: hide the automation switch and skip first-run work. patchright already removes
# the CDP leaks (Runtime.enable, navigator.webdriver) that give plain Playwright away.
BROWSER_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]

# Cloudflare's "Just a moment..." interstitial carries this config object until the browser is let through.
INTERSTITIAL = re.compile(r"_cf_chl_opt|cType: '(?:non-interactive|managed|interactive)'")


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
    # Let the real page that replaced the challenge finish loading and rendering.
    for state, cap in (("load", 60.0), ("networkidle", 5.0)):
        left = min(cap, deadline - time.monotonic())
        if left <= 0:
            break
        try:
            await page.wait_for_load_state(state, timeout=int(left * 1000))
        except Exception:  # noqa: S110 - best effort; return what has loaded
            pass
    return await _content(page)


async def _fetch_browser(url: str, timeout: float, wait_selector: str | None) -> tuple[int, str, str, str]:
    """Load `url` in a fresh headless Chromium and return (status, final_url, html, content_type).

    Certificates are verified (ignore_https_errors=False) and no Referer is set.
    """
    from patchright.async_api import async_playwright

    deadline = time.monotonic() + timeout
    ms = int(timeout * 1000)
    try:
        async with async_playwright() as pw:
            # channel="chromium" runs the full browser in new headless mode, not headless-shell.
            browser = await pw.chromium.launch(headless=True, channel="chromium", args=BROWSER_ARGS)
            try:
                probe = await browser.new_page()
                ua = (await probe.evaluate("navigator.userAgent")).replace("HeadlessChrome", "Chrome")
                await probe.close()
                context = await browser.new_context(ignore_https_errors=False, user_agent=ua)
                page = await context.new_page()
                # Status and headers come from the last main-frame document, not the first one:
                # after a challenge passes, the page navigates to the real content.
                docs: list = []
                page.on(
                    "response",
                    lambda r: (
                        docs.append(r)
                        if r.request.is_navigation_request() and r.frame == page.main_frame
                        else None
                    ),
                )
                response = await page.goto(url, timeout=ms, wait_until="load")
                body = await _wait_out_interstitial(page, deadline)
                if wait_selector:
                    left = max(1000, int((deadline - time.monotonic()) * 1000))
                    await page.wait_for_selector(wait_selector, timeout=left)
                    body = await _content(page)
                final = docs[-1] if docs else response
                status = final.status if final else 200
                headers = await final.all_headers() if final else {}
                final_url = page.url
            finally:
                await browser.close()
    except Exception as e:
        msg = str(e) or e.__class__.__name__
        missing = ("Executable doesn't exist", "executable path not found", "playwright install")
        if any(m in msg for m in missing):
            raise WebquarryError(
                "browser_not_installed",
                "No Chromium found for browser mode. Ask the user to run `patchright install chromium` "
                "in the environment where webquarry-mcp is installed, or use mode='tls'.",
            ) from e
        if "ERR_CERT" in msg or "SSL" in msg:
            raise WebquarryError("tls_error", msg.splitlines()[0][:300]) from e
        code = "timeout" if "Timeout" in msg else "browser_error"
        raise WebquarryError(code, msg.splitlines()[0][:300]) from e
    return status, final_url, body, str(headers.get("content-type", "text/html")).lower()


async def stealth_fetch(
    url: str,
    mode: str = "tls",
    timeout: float = 30,
    wait_selector: str | None = None,
    formats: list[str] | None = None,
    respect_robots: bool = True,
    sanitize_for_ai: bool = True,
    max_chars: int = 30000,
) -> dict[str, Any]:
    try:
        url = validate_url(url)
        formats = check_formats(formats)
        if mode not in MODES:
            raise WebquarryError("invalid_argument", f"mode must be one of {list(MODES)}")
        if wait_selector and mode != "browser":
            raise WebquarryError("invalid_argument", "wait_selector only works with mode='browser'")
        if respect_robots:
            async with http_session(timeout) as plain:
                reason = await Robots(plain).check(url)
            if reason:
                raise WebquarryError("robots_disallowed", reason)
        if mode == "tls":
            async with http_session(timeout, impersonate="chrome") as session:
                r = await get(session, url)
            status, final_url, body, ctype = r.status, r.url, _text(r), content_type(r)
        else:
            status, final_url, body, ctype = await _fetch_browser(url, timeout, wait_selector)
        result = build_page(url, status, final_url, body, ctype, formats, sanitize_for_ai, max_chars)
        result["mode"] = mode
        result = finish(result, body)
        if result["error"] and result["error"]["code"] == "blocked":
            nxt = "Retry with mode='browser'." if mode == "tls" else "The stealth browser was blocked too."
            result["error"]["message"] = f"The site likely blocked this request (HTTP {status}). {nxt}"
        return result
    except WebquarryError as e:
        return {"url": url, "mode": mode, "error": error(e.code, e.message)}
