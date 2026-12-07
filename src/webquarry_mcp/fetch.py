"""Page fetching and page-to-LLM conversion shared by every tool."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import io
import ipaddress
import logging
import os
import re
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlsplit

import certifi
from curl_cffi import CurlOpt
from curl_cffi.const import CurlECode
from curl_cffi.requests import AsyncSession
from lxml import etree
from markdownify import markdownify
from protego import Protego

from . import __version__, dom

log = logging.getLogger("webquarry")

USER_AGENT = f"webquarry/{__version__} (+https://github.com/hoangnhat42/webquarry)"
ROBOTS_AGENT = "webquarry"
FORMATS = ("markdown", "html", "links", "metadata")
DEFAULT_FORMATS = ["markdown", "metadata", "links"]
MAX_LINKS = 500
MAX_BYTES = 20 * 1024 * 1024  # larger responses are refused (error code too_large)
MAX_PDF_PAGES = 300
PER_HOST_CONCURRENCY = 4  # across all tool calls in this process
BLOCKED_STATUSES = {403, 429}
CHALLENGE_MARKERS = (
    "_cf_chl_opt",
    "Just a moment...",
    "Attention Required! | Cloudflare",
    "captcha-delivery.com",  # DataDome
    "Pardon Our Interruption",  # Imperva / Distil
    "_Incapsula_Resource",
    "px-captcha",  # PerimeterX
    "errors.edgesuite.net",  # Akamai
    "KPSDK",  # Kasada
    "aws-waf-token",  # AWS WAF
    "Sucuri WebSite Firewall",
)
TRACKING_PARAMS = re.compile(r"^(?:utm_\w+|gclid|dclid|fbclid|msclkid|mc_cid|mc_eid|_ga|_gl|yclid|igshid)$")
_XML = etree.XMLParser(resolve_entities=False, no_network=True)  # for XML that came from the web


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


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def robots_on(requested: bool) -> bool:
    """WEBQUARRY_FORCE_ROBOTS=1 lets the user forbid agents from turning robots.txt off."""
    return requested or env_flag("WEBQUARRY_FORCE_ROBOTS")


def validate_url(url: str) -> str:
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise WebquarryError("invalid_url", f"Expected an absolute http(s) URL, got {url!r}")
    return parts.geturl()


def normalize_url(url: str) -> str:
    """Canonical form used for de-duplication only (never for fetching): no fragment, lowercase
    scheme/host, no default port, tracking parameters (utm_*, gclid, ...) removed, query sorted."""
    url, _ = urldefrag(url)
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    port = p.port
    if port and not ((p.scheme == "http" and port == 80) or (p.scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    query = sorted(
        (k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k)
    )
    return p._replace(
        scheme=p.scheme.lower(), netloc=host, path=p.path or "/", query=urlencode(query)
    ).geturl()


def same_site(a: str, b: str) -> bool:
    """Hosts equal, ignoring a leading www."""
    ha = (urlsplit(a).hostname or "").lower().removeprefix("www.")
    hb = (urlsplit(b).hostname or "").lower().removeprefix("www.")
    return ha == hb


# --- private-address guard ---------------------------------------------------------------


async def is_private_host(host: str) -> bool:
    """True if `host` is, or resolves to, a non-public address (loopback, private, link-local...)."""
    try:
        return not ipaddress.ip_address(host.strip("[]")).is_global
    except ValueError:
        pass
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except OSError:
        return False  # unresolvable: the request itself will fail
    return any(not ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in infos)


async def guard_private(url: str) -> None:
    """With WEBQUARRY_BLOCK_PRIVATE=1, refuse any URL on a private network, including the first one.

    Redirects to private addresses are always refused (curl "safe" mode, and the browser guard).
    The DNS answer can change between this check and the connection (DNS rebinding); curl's
    redirect check happens on the connected address, this pre-check does not.
    """
    if env_flag("WEBQUARRY_BLOCK_PRIVATE") and await is_private_host(urlsplit(url).hostname or ""):
        raise WebquarryError("private_address", f"{url} is on a private network (WEBQUARRY_BLOCK_PRIVATE=1)")


# --- HTTP ---------------------------------------------------------------------------------


@dataclass
class Response:
    status: int
    url: str
    body: bytes
    headers: dict[str, str]
    encoding: str | None  # charset from the Content-Type header, if any


def proxy_url() -> str | None:
    """Optional upstream proxy, set by the user (never by the agent)."""
    return os.environ.get("WEBQUARRY_PROXY") or None


def http_session(timeout: float, impersonate: str | None = None) -> AsyncSession:
    """HTTP session. TLS is always verified, no Referer is sent, and redirects to private or
    internal IP addresses are refused (curl's "safe" redirect mode). With `impersonate`, Chrome's
    TLS fingerprint and headers are used instead of the honest webquarry User-Agent."""
    return AsyncSession(
        impersonate=impersonate,
        # Real Chrome always sends Accept-Language; curl_cffi's Chrome profile does not.
        headers={"Accept-Language": "en-US,en;q=0.9"} if impersonate else {"User-Agent": USER_AGENT},
        timeout=timeout,
        # Verify against certifi's up-to-date CA bundle: the one built into curl_cffi lags behind
        # and rejects newer roots (e.g. example.com's SSL.com 2022 chain).
        verify=certifi.where(),
        allow_redirects="safe",
        max_redirects=10,
        proxy=proxy_url(),
        curl_options={CurlOpt.MAXFILESIZE_LARGE: MAX_BYTES},
    )


_host_slots: dict[tuple[int, str], asyncio.Semaphore] = {}


def _per_host_limit() -> int:
    """Requests in flight per host. WEBQUARRY_PER_HOST_CONCURRENCY overrides it (1 to 64)."""
    try:
        return max(1, min(64, int(os.environ.get("WEBQUARRY_PER_HOST_CONCURRENCY", PER_HOST_CONCURRENCY))))
    except ValueError:
        return PER_HOST_CONCURRENCY


def _slot(url: str) -> asyncio.Semaphore:
    """At most PER_HOST_CONCURRENCY requests in flight per host, across every tool call."""
    key = (id(asyncio.get_running_loop()), (urlsplit(url).hostname or "").lower())
    if key not in _host_slots:
        if len(_host_slots) > 1000:
            _host_slots.clear()
        _host_slots[key] = asyncio.Semaphore(_per_host_limit())
    return _host_slots[key]


def _too_large() -> WebquarryError:
    return WebquarryError("too_large", f"Response is larger than {MAX_BYTES // (1024 * 1024)} MB")


async def get(
    session: AsyncSession, url: str, timeout: float | None = None, headers: dict[str, str] | None = None
) -> Response:
    """GET that turns transport failures into WebquarryError."""
    await guard_private(url)
    kwargs: dict[str, Any] = {}
    if timeout:
        kwargs["timeout"] = timeout
    if headers:
        kwargs["headers"] = headers
    try:
        async with _slot(url):
            r = await session.get(url, **kwargs)
    except Exception as e:  # curl errors, timeouts, refused redirects
        code = getattr(e, "code", None)
        msg = (str(e) or e.__class__.__name__)[:500]
        log.info("GET %s failed: %s", url, msg)
        if code == CurlECode.FILESIZE_EXCEEDED:
            raise _too_large() from e
        if code == CurlECode.OPERATION_TIMEDOUT or "timed out" in msg.lower():
            raise WebquarryError("timeout", msg) from e
        raise WebquarryError("network_error", msg) from e
    log.info("GET %s -> %s", url, r.status_code)
    if len(r.content) > MAX_BYTES:  # no Content-Length and curl did not stop it
        raise _too_large()
    resp_headers = {k.lower(): v for k, v in r.headers.items()}
    return Response(r.status_code, str(r.url), r.content, resp_headers, r.charset_encoding)


# --- robots.txt ---------------------------------------------------------------------------

ROBOTS_TTL = 3600.0  # parsed robots.txt files are reused across tool calls for an hour
ROBOTS_FAILURE_TTL = 60.0  # a failed fetch is retried after a minute
_robots_cache: dict[str, tuple[float, Protego | None, str | None]] = {}


class Robots:
    """robots.txt checks with RFC 9309 error semantics, cached per origin across calls."""

    def __init__(self, session):
        self.session = session

    async def _fetch(self, origin: str) -> tuple[Protego | None, str | None]:
        failure = ""
        for attempt in range(2):  # one retry: a single network blip must not block a whole site
            try:
                r = await get(self.session, origin + "/robots.txt")
            except WebquarryError as e:
                failure = f"robots.txt unreachable ({e.code})"
            else:
                if 200 <= r.status < 300:
                    return Protego.parse(_text(r)), None
                if 400 <= r.status < 500:
                    return None, None  # no robots.txt: everything allowed
                failure = f"robots.txt returned HTTP {r.status}"
            if attempt == 0:
                await asyncio.sleep(1)
        return None, f"{failure} after 2 attempts; treating the site as disallowed (RFC 9309)"

    async def _load(self, url: str) -> tuple[Protego | None, str | None]:
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}".lower()
        cached = _robots_cache.get(origin)
        now = time.monotonic()
        if cached is None or now - cached[0] > (ROBOTS_FAILURE_TTL if cached[2] else ROBOTS_TTL):
            rules, failure = await self._fetch(origin)
            if len(_robots_cache) > 1000:
                _robots_cache.clear()
            cached = _robots_cache[origin] = (now, rules, failure)
        return cached[1], cached[2]

    async def check(self, url: str) -> str | None:
        """Return None when allowed, otherwise the reason the URL is blocked."""
        rules, failure = await self._load(url)
        if failure:
            return failure
        if rules is not None and not rules.can_fetch(url, ROBOTS_AGENT):
            return "Disallowed by robots.txt"
        return None

    async def crawl_delay(self, url: str) -> float:
        rules, _ = await self._load(url)
        if rules is None:
            return 0.0
        if delay := rules.crawl_delay(ROBOTS_AGENT):
            return float(delay)
        rate = rules.request_rate(ROBOTS_AGENT)
        return rate.seconds / rate.requests if rate and rate.requests else 0.0

    async def sitemaps(self, url: str) -> list[str]:
        rules, _ = await self._load(url)
        return list(rules.sitemaps) if rules is not None else []


async def check_robots(robots: Robots, url: str, final_url: str | None = None) -> None:
    """Raise robots_disallowed for the URL, and for the redirect target if it is on another site."""
    targets = [url] if final_url is None else []
    if final_url and normalize_url(final_url) != normalize_url(url):
        targets.append(final_url)
    for target in targets:
        reason = await robots.check(target)
        if reason:
            where = "" if target == url else f" (redirect target {target})"
            raise WebquarryError("robots_disallowed", reason + where)


# --- decoding and conversion --------------------------------------------------------------

_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([\w.:-]+)""", re.IGNORECASE)


def _codec(name: str | None) -> str | None:
    try:
        return codecs.lookup(name).name if name else None
    except LookupError:
        return None


def _text(response: Response) -> str:
    """Decode the body: header charset, then <meta charset>, then UTF-8."""
    meta = _META_CHARSET.search(response.body[:4096])
    enc = _codec(response.encoding) or _codec(meta and meta.group(1).decode("ascii", "ignore")) or "utf-8"
    return response.body.decode(enc, errors="replace")


def content_type(response: Response) -> str:
    return str(response.headers.get("content-type", "")).lower()


def is_feed(ctype: str, body: str) -> bool:
    head = body.lstrip()[:500]
    return "rss" in ctype or "atom" in ctype or ("xml" in ctype and ("<rss" in head or "<feed" in head))


def is_pdf(ctype: str, raw: bytes | None) -> bool:
    return "application/pdf" in ctype or bool(raw and raw[:5] == b"%PDF-")


def is_html(ctype: str, body: str) -> bool:
    if "html" in ctype or "xml" in ctype:
        return True
    return not ctype and body.lstrip()[:15].lower().startswith(("<!doctype html", "<html"))


def detect_block(status: int, body: str) -> bool:
    head = body[:20000]
    return status in BLOCKED_STATUSES or any(m in head for m in CHALLENGE_MARKERS)


def extract_links(root, base_url: str) -> list[str]:
    base = dom.first(root, "base::attr(href)")
    base_url = urljoin(base_url, base.strip()) if base else base_url
    seen: dict[str, None] = {}
    for href in dom.css(root, "a::attr(href)"):
        href = str(href).strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "data:", "#")):
            continue
        absolute, _ = urldefrag(urljoin(base_url, href))
        if absolute.startswith(("http://", "https://")):
            seen.setdefault(absolute)
    return list(seen)


def extract_metadata(root) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    lang = dom.first(root, "html::attr(lang)")
    if lang:
        meta["language"] = lang
    for el in dom.css(root, "meta"):
        key = el.get("name") or el.get("property") or el.get("itemprop")
        value = el.get("content")
        if key and value is not None and key.lower() != "viewport":
            meta[key.lower()] = value
    canonical = dom.first(root, 'link[rel="canonical"]::attr(href)')
    if canonical:
        meta["canonical"] = canonical
    return meta


def to_markdown(root, sanitize: bool, base_url: str = "", main_only: bool = False) -> str:
    clean = dom.clean(root, sanitize)
    if base_url:
        clean.make_links_absolute(base_url, resolve_base_href=True, handle_failures="ignore")
    for img in list(clean.iter("img")):  # inline base64 images are noise to an LLM
        if (img.get("src") or "").startswith("data:"):
            img.drop_tree()
    body = dom.main_content(clean) if main_only else clean.find("body")
    md = markdownify(dom.to_html(body if body is not None else clean), heading_style="ATX")
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def feed_to_markdown(body: str) -> tuple[str | None, str]:
    """RSS/Atom feed -> (title, Markdown list of entries)."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    root = etree.fromstring(body.encode("utf-8", "replace"), parser=parser)  # noqa: S320 - hardened parser
    if root is None:
        return None, ""

    def first(el, *names: str) -> str:
        for name in names:
            for child in el.iter():
                if isinstance(child.tag, str) and etree.QName(child).localname == name:
                    if name == "link" and child.get("href"):
                        return child.get("href")
                    if child.text and child.text.strip():
                        return " ".join(child.text.split())
        return ""

    items = [
        el for el in root.iter() if isinstance(el.tag, str) and etree.QName(el).localname in ("item", "entry")
    ]
    title = first(root, "title") or None
    lines = [f"# {title}", ""] if title else []
    for item in items:
        name, link = first(item, "title") or "(untitled)", first(item, "link")
        date = first(item, "pubDate", "published", "updated", "date")
        lines.append(f"- [{name}]({link})" + (f" ({date})" if date else "") if link else f"- {name}")
        summary = first(item, "description", "summary")
        if summary:
            lines.append(f"  {dom.text(dom.parse(summary))[:300]}")
    return title, "\n".join(lines)


def pdf_to_text(raw: bytes) -> tuple[str | None, str]:
    """PDF -> (title, plain text). Text layer only: scanned PDFs have no text and come back empty."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(raw))
        title = str(reader.metadata.title) if reader.metadata and reader.metadata.title else None
        pages = [page.extract_text() or "" for page in reader.pages[:MAX_PDF_PAGES]]
    except Exception as e:
        raise WebquarryError("unsupported_content_type", f"Could not read the PDF: {e}"[:300]) from e
    text = "\n\n".join(p.strip() for p in pages if p.strip())
    if len(reader.pages) > MAX_PDF_PAGES:
        text += f"\n\n[Only the first {MAX_PDF_PAGES} of {len(reader.pages)} pages were read.]"
    return title, text


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"  # DOCX namespace
_DC_TITLE = "{http://purl.org/dc/elements/1.1/}title"
MAX_DOCX_XML = 64 * 1024 * 1024  # uncompressed word/document.xml above this is refused (zip bombs)


def is_docx(ctype: str, url: str = "") -> bool:
    return "wordprocessingml" in ctype or urlsplit(url).path.lower().endswith(".docx")


def _docx_headings(z: zipfile.ZipFile) -> dict[str, int]:
    """styleId -> heading level. The style name is "heading N" in every language, even when the
    styleId is a localised one ("berschrift1")."""
    levels: dict[str, int] = {}
    try:
        styles = etree.fromstring(z.read("word/styles.xml"), parser=_XML)
    except (KeyError, etree.XMLSyntaxError):
        return levels
    for style in styles.iter(_W + "style"):
        name = style.find(_W + "name")
        m = re.fullmatch(r"heading\s*(\d)", name.get(_W + "val", "") if name is not None else "", re.I)
        if m:
            levels[style.get(_W + "styleId")] = int(m.group(1))
    return levels


def docx_to_text(raw: bytes) -> tuple[str | None, str]:
    """DOCX -> (title, Markdown-ish text): paragraphs become lines, headings get '#', table rows
    become '| a | b |' lines. Images, comments and tracked changes are not read."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if z.getinfo("word/document.xml").file_size > MAX_DOCX_XML:
                raise WebquarryError("too_large", "The document expands to more than 64 MB of XML")
            levels = _docx_headings(z)
            document = etree.fromstring(z.read("word/document.xml"), parser=_XML)
            title = None
            try:
                core = etree.fromstring(z.read("docProps/core.xml"), parser=_XML)
                found = core.find(_DC_TITLE)
                title = (found.text or "").strip() or None if found is not None else None
            except (KeyError, etree.XMLSyntaxError):
                pass
    except WebquarryError:
        raise
    except (KeyError, zipfile.BadZipFile, etree.XMLSyntaxError) as e:
        raise WebquarryError("unsupported_content_type", f"Could not read the DOCX: {e}"[:300]) from e

    def words(el) -> str:
        return "".join(t.text or "" for t in el.iter(_W + "t"))

    lines: list[str] = []

    def paragraph(p) -> None:
        line = words(p).strip()
        if not line:
            return
        style = p.find(f"{_W}pPr/{_W}pStyle")
        level = levels.get(style.get(_W + "val")) if style is not None else None
        lines.append(f"{'#' * level} {line}" if level else line)

    def walk(container) -> None:  # keeps the order of paragraphs and tables
        for child in container:
            if child.tag == _W + "p":
                paragraph(child)
            elif child.tag == _W + "tbl":
                for row in child.iter(_W + "tr"):
                    cells = [" ".join(words(cell).split()) for cell in row.iter(_W + "tc")]
                    if any(cells):
                        lines.append("| " + " | ".join(cells) + " |")
            else:
                walk(child)

    body = document.find(_W + "body")
    walk(body if body is not None else document)
    return title, "\n\n".join(lines)


def cut(text: str, max_chars: int) -> str:
    """Cut at a paragraph or line break near the limit rather than mid-sentence."""
    if len(text) <= max_chars:
        return text
    for sep in ("\n\n", "\n"):
        at = text.rfind(sep, 0, max_chars)
        if at > max_chars * 0.8:
            return text[:at]
    return text[:max_chars]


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
    *,
    raw: bytes | None = None,
    main_only: bool = False,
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
    if is_pdf(ctype, raw) and status < 400:
        try:
            result["title"], text = pdf_to_text(raw or body.encode())
        except WebquarryError as e:
            result["error"] = error(e.code, e.message)
            return result
        texts = {"markdown": lambda: text, "html": lambda: text}
        result.update({"links": []} if "links" in formats else {})
        result.update({"metadata": {"content_type": "application/pdf"}} if "metadata" in formats else {})
    elif is_docx(ctype, final_url) and status < 400 and raw is not None:
        try:
            result["title"], text = docx_to_text(raw)
        except WebquarryError as e:
            result["error"] = error(e.code, e.message)
            return result
        texts = {"markdown": lambda: text, "html": lambda: text}
        result.update({"links": []} if "links" in formats else {})
        result.update({"metadata": {"content_type": "application/docx"}} if "metadata" in formats else {})
    elif is_feed(ctype, body):
        result["title"], feed_md = feed_to_markdown(body)
        texts = {"markdown": lambda: feed_md, "html": lambda: body}
        result.update({"links": []} if "links" in formats else {})
        result.update({"metadata": {"content_type": "feed"}} if "metadata" in formats else {})
    elif is_html(ctype, body):
        page = dom.parse(body)
        title = dom.first(page, "title::text")
        result["title"] = " ".join(title.split()) if title else None
        if "metadata" in formats:
            result["metadata"] = extract_metadata(page)
        if "links" in formats:
            links = extract_links(page, final_url)
            result["links"] = links[:MAX_LINKS]
            if len(links) > MAX_LINKS:
                result["links_total"] = len(links)
                result["truncated"] = True
        texts = {
            "markdown": lambda: to_markdown(page, sanitize, final_url, main_only),
            "html": lambda: body,
        }
    elif ctype.startswith("text/") or "json" in ctype or not ctype:
        texts = {"markdown": lambda: body, "html": lambda: body}
        result.update({"links": []} if "links" in formats else {})
        result.update({"metadata": {}} if "metadata" in formats else {})
    else:
        result["error"] = error("unsupported_content_type", f"Cannot convert {ctype!r} to text")
        return result

    for fmt in ("markdown", "html"):
        if fmt in formats:
            text = texts[fmt]()
            if fmt == "markdown":
                result["content_hash"] = hashlib.sha256(text.encode()).hexdigest()[:16]
            if len(text) > max_chars:
                full_paths[fmt] = _save_full(final_url, "md" if fmt == "markdown" else "html", text)
                text = cut(text, max_chars)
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
    if result["error"] is not None:
        return result
    if detect_block(status, body):
        result["error"] = error(
            "blocked",
            f"The site likely blocked this request (HTTP {status}). Try stealth_fetch "
            "with mode='tls', then mode='browser'.",
        )
    elif status == 401:
        result["error"] = error(
            "auth_required", "HTTP 401: the page needs a login; stealth_fetch will not help"
        )
    elif status >= 400:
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
    only_main_content: bool = False,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    try:
        url = validate_url(url)
        formats = check_formats(formats)
        async with http_session(timeout) as session:
            robots = Robots(session) if robots_on(respect_robots) else None
            if robots:
                await check_robots(robots, url)
            r = await get(session, url, headers=headers)
            if robots:
                await check_robots(robots, url, r.url)
        body = _text(r)
        result = build_page(
            url, r.status, r.url, body, content_type(r), formats, sanitize_for_ai, max_chars,
            raw=r.body, main_only=only_main_content,
        )  # fmt: skip
        return finish(result, body)
    except WebquarryError as e:
        return {"url": url, "error": error(e.code, e.message)}
