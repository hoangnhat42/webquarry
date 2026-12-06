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


def browser_session(timeout: float, wait_selector: str | None):
    """Scrapling stealth session with webquarry's safer defaults."""
    from scrapling.fetchers import AsyncStealthySession

    session = AsyncStealthySession(
        headless=True,
        google_search=False,  # no fake Google referer
        timeout=int(timeout * 1000),
        wait_selector=wait_selector,
        network_idle=False,
    )
    # Scrapling forces ignore_https_errors=True after applying user options, so the public
    # API cannot turn it off. Restore certificate checking before the browser starts.
    session._context_options["ignore_https_errors"] = False
    return session


async def _fetch_browser(url: str, timeout: float, wait_selector: str | None) -> tuple[int, str, str, str]:
    try:
        session = browser_session(timeout, wait_selector)
        async with session:
            page = await session.fetch(url)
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
    headers = {k.lower(): v for k, v in dict(page.headers or {}).items()}
    body = page.body.decode(page.encoding or "utf-8", errors="replace")
    return page.status, str(page.url), body, str(headers.get("content-type", "text/html")).lower()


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
            status, final_url, body, ctype = r.status, str(r.url), _text(r), content_type(r)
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
