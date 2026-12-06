"""Page fetching and page-to-LLM conversion shared by every tool."""

from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

from markdownify import markdownify
from protego import Protego
from scrapling.core.shell import Convertor
from scrapling.fetchers import FetcherSession
from scrapling.parser import Selector

from . import __version__

# Scrapling logs every fetch at INFO on stderr; keep the MCP server's stderr quiet.
logging.getLogger("scrapling").setLevel(logging.WARNING)

USER_AGENT = f"webquarry/{__version__} (+https://github.com/hoangnhat42/webquarry)"
ROBOTS_AGENT = "webquarry"
FORMATS = ("markdown", "html", "links", "metadata")
DEFAULT_FORMATS = ["markdown", "metadata", "links"]
MAX_LINKS = 500
BLOCKED_STATUSES = {401, 403, 429, 503}
CHALLENGE_MARKERS = (
    "cf-chl-",
    "challenge-platform",
    "Just a moment...",
    "Attention Required! | Cloudflare",
    "captcha-delivery.com",
    "Pardon Our Interruption",
    "_Incapsula_Resource",
    "px-captcha",
)


class WebquarryError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def error(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def home() -> Path:
    """User data directory; never inside the package."""
    return Path(os.environ.get("WEBQUARRY_HOME") or "~/.webquarry").expanduser()


def validate_url(url: str) -> str:
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise WebquarryError("invalid_url", f"Expected an absolute http(s) URL, got {url!r}")
    return parts.geturl()


def normalize_url(url: str) -> str:
    """Canonical form used for de-duplication: no fragment, lowercase scheme/host, no default port."""
    url, _ = urldefrag(url)
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    port = p.port
    if port and not ((p.scheme == "http" and port == 80) or (p.scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    return p._replace(scheme=p.scheme.lower(), netloc=host, path=p.path or "/").geturl()


def http_session(timeout: float, impersonate: str | None = None) -> FetcherSession:
    """Plain HTTP session. Never sends a fake Google referer; TLS is always verified."""
    headers = {} if impersonate else {"User-Agent": USER_AGENT}
    return FetcherSession(
        impersonate=impersonate,
        stealthy_headers=False,
        headers=headers,
        timeout=timeout,
        retries=1,
        follow_redirects="safe",
        verify=True,
    )


async def get(session, url: str, timeout: float | None = None):
    """GET that turns transport failures into WebquarryError."""
    try:
        return await session.get(url, **({"timeout": timeout} if timeout else {}))
    except Exception as e:  # curl errors, timeouts, refused redirects
        msg = str(e) or e.__class__.__name__
        code = "timeout" if "timed out" in msg.lower() or "timeout" in msg.lower() else "network_error"
        raise WebquarryError(code, msg[:500]) from e


class Robots:
    """Per-origin robots.txt cache (RFC 9309 semantics for errors)."""

    def __init__(self, session):
        self.session = session
        self._cache: dict[str, tuple[Protego | None, str | None]] = {}

    async def _load(self, url: str) -> tuple[Protego | None, str | None]:
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self._cache:
            try:
                r = await get(self.session, origin + "/robots.txt")
                if 200 <= r.status < 300:
                    entry = (Protego.parse(_text(r)), None)
                elif 400 <= r.status < 500:
                    entry = (None, None)  # no robots.txt: everything allowed
                else:
                    entry = (None, f"robots.txt returned HTTP {r.status}; treating the site as disallowed")
            except WebquarryError as e:
                entry = (None, f"robots.txt unreachable ({e.code}); treating the site as disallowed")
            self._cache[origin] = entry
        return self._cache[origin]

    async def check(self, url: str) -> str | None:
        """Return None when allowed, otherwise the reason the URL is blocked."""
        rules, failure = await self._load(url)
        if failure:
            return failure
        if rules is not None and not rules.can_fetch(url, ROBOTS_AGENT):
            return "Disallowed by robots.txt"
        return None

    async def sitemaps(self, url: str) -> list[str]:
        rules, _ = await self._load(url)
        return list(rules.sitemaps) if rules is not None else []


def _text(response) -> str:
    return response.body.decode(response.encoding or "utf-8", errors="replace")


def content_type(response) -> str:
    headers = {k.lower(): v for k, v in dict(response.headers or {}).items()}
    return str(headers.get("content-type", "")).lower()


def is_html(ctype: str, body: str) -> bool:
    if "html" in ctype or "xml" in ctype:
        return True
    return not ctype and body.lstrip()[:15].lower().startswith(("<!doctype html", "<html"))


def detect_block(status: int, body: str) -> bool:
    head = body[:20000]
    return status in BLOCKED_STATUSES or any(m in head for m in CHALLENGE_MARKERS)


def extract_links(page: Selector, base_url: str) -> list[str]:
    base = page.css("base::attr(href)").get()
    base_url = urljoin(base_url, str(base)) if base else base_url
    seen: dict[str, None] = {}
    for href in page.css("a::attr(href)").getall():
        href = str(href).strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "data:", "#")):
            continue
        absolute, _ = urldefrag(urljoin(base_url, href))
        if absolute.startswith(("http://", "https://")):
            seen.setdefault(absolute)
    return list(seen)


def extract_metadata(page: Selector) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    lang = page.css("html::attr(lang)").get()
    if lang:
        meta["language"] = str(lang)
    for el in page.css("meta"):
        key = el.attrib.get("name") or el.attrib.get("property") or el.attrib.get("itemprop")
        value = el.attrib.get("content")
        if key and value is not None and str(key).lower() not in ("viewport",):
            meta[str(key).lower()] = str(value)
    canonical = page.css('link[rel="canonical"]::attr(href)').get()
    if canonical:
        meta["canonical"] = str(canonical)
    return meta


def to_markdown(page: Selector, sanitize: bool) -> str:
    clean = Convertor._strip_noise_tags(page)
    if sanitize:
        clean = Convertor._sanitize_for_ai(clean)
    body = clean.css("body").first or clean
    md = markdownify(str(body.html_content), heading_style="ATX", strip=["script", "style", "noscript"])
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def _save_full(url: str, suffix: str, content: str) -> str:
    folder = home() / "pages"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.{suffix}"
    path.write_text(content, encoding="utf-8")
    return str(path)


def build_page(
    url: str,
    status: int,
    final_url: str,
    body: str,
    ctype: str,
    formats: list[str],
    sanitize: bool,
    max_chars: int,
) -> dict[str, Any]:
    """Turn a response body into the agent-facing result dict."""
    result: dict[str, Any] = {
        "url": url,
        "final_url": final_url,
        "status": status,
        "title": None,
        "truncated": False,
        "error": None,
    }
    full_paths: dict[str, str] = {}
    if is_html(ctype, body):
        page = Selector(body, url=final_url)
        title = page.css("title::text").get()
        result["title"] = " ".join(str(title).split()) if title else None
        if "metadata" in formats:
            result["metadata"] = extract_metadata(page)
        if "links" in formats:
            links = extract_links(page, final_url)
            result["links"] = links[:MAX_LINKS]
            if len(links) > MAX_LINKS:
                result["links_total"] = len(links)
                result["truncated"] = True
        texts = {"markdown": lambda: to_markdown(page, sanitize), "html": lambda: body}
    elif ctype.startswith("text/") or "json" in ctype or not ctype:
        texts = {"markdown": lambda: body, "html": lambda: body}
        if "links" in formats:
            result["links"] = []
        if "metadata" in formats:
            result["metadata"] = {}
    else:
        result["error"] = error("unsupported_content_type", f"Cannot convert {ctype!r} to text")
        return result

    for fmt in ("markdown", "html"):
        if fmt in formats:
            text = texts[fmt]()
            if len(text) > max_chars:
                full_paths[fmt] = _save_full(final_url, "md" if fmt == "markdown" else "html", text)
                text = text[:max_chars]
                result["truncated"] = True
            result[fmt] = text
    if full_paths:
        result["full_content_path"] = full_paths.get("markdown") or full_paths["html"]
        if len(full_paths) > 1:
            result["full_html_path"] = full_paths["html"]
    return result


def finish(result: dict[str, Any], body: str) -> dict[str, Any]:
    """Attach HTTP-level errors (blocked / 4xx / 5xx) without discarding the content."""
    status = result["status"]
    if result["error"] is None and detect_block(status, body):
        result["error"] = error(
            "blocked",
            f"The site likely blocked this request (HTTP {status}). Try stealth_fetch "
            "with mode='tls', then mode='browser'.",
        )
    elif result["error"] is None and status >= 400:
        result["error"] = error("http_error", f"HTTP {status}")
    return result


def check_formats(formats: list[str] | None) -> list[str]:
    formats = list(formats) if formats else list(DEFAULT_FORMATS)
    bad = [f for f in formats if f not in FORMATS]
    if bad:
        raise WebquarryError("invalid_argument", f"Unknown formats {bad}; allowed: {list(FORMATS)}")
    return formats


async def scrape(
    url: str,
    formats: list[str] | None = None,
    timeout: float = 30,
    respect_robots: bool = True,
    sanitize_for_ai: bool = True,
    max_chars: int = 30000,
) -> dict[str, Any]:
    try:
        url = validate_url(url)
        formats = check_formats(formats)
        async with http_session(timeout) as session:
            if respect_robots:
                reason = await Robots(session).check(url)
                if reason:
                    raise WebquarryError("robots_disallowed", reason)
            r = await get(session, url)
        body = _text(r)
        result = build_page(
            url, r.status, str(r.url), body, content_type(r), formats, sanitize_for_ai, max_chars
        )
        return finish(result, body)
    except WebquarryError as e:
        return {"url": url, "error": error(e.code, e.message)}
