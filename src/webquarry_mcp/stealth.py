"""stealth_fetch: Chrome TLS impersonation (curl_cffi) or a stealth Chromium (patchright)."""

from __future__ import annotations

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


async def _fetch_browser(url: str, timeout: float, wait_selector: str | None) -> tuple[int, str, str, str]:
    """Load `url` in a fresh headless Chromium and return (status, final_url, html, content_type).

    Certificates are verified (ignore_https_errors=False) and no Referer is set.
    """
    from patchright.async_api import async_playwright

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
                response = await page.goto(url, timeout=ms, wait_until="load")
                if wait_selector:
                    await page.wait_for_selector(wait_selector, timeout=ms)
                body = await page.content()
                status = response.status if response else 200
                headers = await response.all_headers() if response else {}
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
