"""Site mapping (sitemaps + links) and a bounded breadth-first crawler."""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lxml import etree

from .fetch import (
    Robots,
    WebquarryError,
    _text,
    build_page,
    content_type,
    error,
    finish,
    get,
    home,
    http_session,
    is_html,
    normalize_url,
    validate_url,
)

# Links to these are not pages; skipping them saves requests (idea from Spider's link filter).
ASSET_EXT = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|ico|bmp|tiff?|avif|css|js|mjs|map|woff2?|ttf|otf|eot|"
    r"mp[34]|m4a|wav|ogg|webm|mov|avi|mkv|pdf|zip|gz|tgz|rar|7z|tar|exe|dmg|apk|iso|bin|"
    r"docx?|xlsx?|pptx?|csv|json|xml|rss|atom)$",
    re.IGNORECASE,
)
MAX_SITEMAPS = 10
SUMMARY_URL_LIMIT = 200


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def in_scope(url: str, root_host: str, include_subdomains: bool) -> bool:
    host = _host(url)
    if host == root_host:
        return True
    if include_subdomains:
        base = root_host.removeprefix("www.")
        return host == base or host.endswith("." + base)
    return False


def compile_patterns(patterns: list[str] | None) -> list[re.Pattern]:
    try:
        return [re.compile(p) for p in patterns or []]
    except re.error as e:
        raise WebquarryError("invalid_pattern", f"Invalid regular expression: {e}") from e


async def _sitemap_urls(session, sitemap_url: str, budget: list[int], limit: int) -> list[str]:
    """Read one sitemap (or sitemap index) and return page URLs, fetching at most `budget` files."""
    if budget[0] <= 0:
        return []
    budget[0] -= 1
    try:
        r = await get(session, sitemap_url)
    except WebquarryError:
        return []
    if r.status != 200:
        return []
    data = r.body
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except OSError:
            return []
    try:
        # resolve_entities/no_network guard against XXE in untrusted XML.
        parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
        root = etree.fromstring(data, parser=parser)  # noqa: S320
    except etree.XMLSyntaxError:
        return []
    if root is None:
        return []
    locs = [str(t).strip() for t in root.xpath("//*[local-name()='loc']/text()")]
    if etree.QName(root).localname == "sitemapindex":
        out: list[str] = []
        for child in locs:
            if len(out) >= limit:
                break
            out += await _sitemap_urls(session, child, budget, limit - len(out))
        return out
    return locs


async def site_map(
    url: str,
    max_urls: int = 200,
    include_subdomains: bool = False,
    respect_robots: bool = True,
    timeout: float = 20,
) -> dict[str, Any]:
    try:
        url = validate_url(url)
        root_host = _host(url)
        found: dict[str, str] = {}  # normalized url -> source
        sitemaps_used: list[str] = []
        async with http_session(timeout) as session:
            robots = Robots(session)
            origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
            candidates = await robots.sitemaps(url) or [origin + "/sitemap.xml"]
            budget = [MAX_SITEMAPS]
            for sm in candidates:
                urls = await _sitemap_urls(session, sm, budget, max_urls * 2)
                if urls:
                    sitemaps_used.append(sm)
                for u in urls:
                    if u.startswith(("http://", "https://")) and in_scope(u, root_host, include_subdomains):
                        found.setdefault(normalize_url(u), "sitemap")

            page_note = None
            reason = await robots.check(url) if respect_robots else None
            if reason:
                page_note = error("robots_disallowed", f"Start page not read: {reason}")
            else:
                try:
                    r = await get(session, url)
                    body = _text(r)
                    if r.status < 400 and is_html(content_type(r), body):
                        page = build_page(
                            url, r.status, str(r.url), body, content_type(r), ["links"], True, 1
                        )
                        found.setdefault(normalize_url(url), "html")
                        for link in page.get("links", []):
                            if in_scope(link, root_host, include_subdomains) and not ASSET_EXT.search(
                                urlsplit(link).path
                            ):
                                found.setdefault(normalize_url(link), "html")
                    else:
                        page_note = error("http_error", f"Start page returned HTTP {r.status}")
                except WebquarryError as e:
                    page_note = error(e.code, e.message)

            # robots.txt is cached per origin, so filtering every URL is cheap.
            allowed = [
                (u, s) for u, s in found.items() if not respect_robots or await robots.check(u) is None
            ]
        return {
            "url": url,
            "urls": [{"url": u, "source": s} for u, s in allowed[:max_urls]],
            "count": min(len(allowed), max_urls),
            "total_found": len(allowed),
            "truncated": len(allowed) > max_urls,
            "sitemaps": sitemaps_used,
            "error": page_note if not allowed else None,
            "warning": page_note if allowed else None,
        }
    except WebquarryError as e:
        return {"url": url, "urls": [], "count": 0, "error": error(e.code, e.message)}


class _RateLimiter:
    """Ensures at least `delay` seconds between request starts across all workers."""

    def __init__(self, delay: float):
        self.delay = delay
        self.lock = asyncio.Lock()
        self.last = 0.0

    async def wait(self):
        if self.delay <= 0:
            return
        async with self.lock:
            pause = self.last + self.delay - time.monotonic()
            if pause > 0:
                await asyncio.sleep(pause)
            self.last = time.monotonic()


def _prepare_output_dir(output_dir: str | None, host: str) -> Path:
    if output_dir:
        out = Path(output_dir).expanduser()
        if out.exists() and (not out.is_dir() or any(out.iterdir())):
            raise WebquarryError("invalid_argument", f"output_dir {out} exists and is not an empty directory")
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        out = home() / "crawls" / f"{host.replace(':', '_')}-{stamp}"
    (out / "pages").mkdir(parents=True, exist_ok=True)
    return out


async def crawl(
    start_url: str,
    max_pages: int = 50,
    max_depth: int = 3,
    include_subdomains: bool = False,
    include_patterns: list[str] | None = None,
    exclude_patterns: list[str] | None = None,
    delay: float = 0.0,
    output_dir: str | None = None,
    max_seconds: float = 50,
    respect_robots: bool = True,
    sanitize_for_ai: bool = True,
    concurrency: int = 4,
    timeout: float = 15,
    on_progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        start_url = validate_url(start_url)
        include = compile_patterns(include_patterns)
        exclude = compile_patterns(exclude_patterns)
        root_host = _host(start_url)
        out = _prepare_output_dir(output_dir, urlsplit(start_url).netloc)
    except WebquarryError as e:
        return {"start_url": start_url, "pages_fetched": 0, "error": error(e.code, e.message)}

    deadline = started + max_seconds
    seen = {normalize_url(start_url)}
    frontier = [start_url]
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    robots_blocked: list[str] = []
    stop_reason = "completed"
    limiter = _RateLimiter(delay)
    sem = asyncio.Semaphore(max(1, concurrency))
    index = (out / "index.jsonl").open("w", encoding="utf-8")

    def wanted(link: str) -> bool:
        if not in_scope(link, root_host, include_subdomains) or ASSET_EXT.search(urlsplit(link).path):
            return False
        if include and not any(p.search(link) for p in include):
            return False
        return not any(p.search(link) for p in exclude)

    async with http_session(timeout) as session:
        robots = Robots(session)

        async def visit(url: str, depth: int) -> list[str]:
            async with sem:
                if time.monotonic() >= deadline or len(records) >= max_pages:
                    return []
                if respect_robots:
                    reason = await robots.check(url)
                    if reason:
                        robots_blocked.append(url)
                        return []
                if len(records) >= max_pages:
                    return []
                n = len(records) + 1
                record: dict[str, Any] = {"url": url, "depth": depth}
                records.append(record)  # reserve the slot before awaiting the network
                await limiter.wait()
                try:
                    r = await get(session, url, timeout=max(1.0, min(timeout, deadline - time.monotonic())))
                except WebquarryError as e:
                    record["error"] = error(e.code, e.message)
                    errors.append({"url": url, "error": record["error"]})
                    index.write(json.dumps(record) + "\n")
                    return []
                body = _text(r)
                page = finish(
                    build_page(
                        url, r.status, str(r.url), body, content_type(r),
                        ["markdown", "links", "metadata"], sanitize_for_ai, 10**9,
                    ),
                    body,
                )  # fmt: skip
                file = f"pages/{n:05d}.md"
                header = f"<!-- source: {page['final_url']} | status: {page['status']} -->\n\n"
                (out / file).write_text(header + page.get("markdown", ""), encoding="utf-8")
                record.update(
                    file=file,
                    final_url=page["final_url"],
                    status=page["status"],
                    title=page["title"],
                    description=page.get("metadata", {}).get("description"),
                    error=page["error"],
                )
                if page["error"]:
                    errors.append({"url": url, "error": page["error"]})
                index.write(json.dumps(record) + "\n")
                if on_progress:
                    await on_progress(len(records), max_pages)
                return page.get("links", []) if not page["error"] else []

        try:
            for depth in range(max_depth + 1):
                results = await asyncio.gather(*(visit(u, depth) for u in frontier))
                next_frontier = []
                for links in results:
                    for link in links:
                        key = normalize_url(link)
                        if key not in seen and wanted(link):
                            seen.add(key)
                            next_frontier.append(link)
                if len(records) >= max_pages:
                    stop_reason = "max_pages"
                    break
                if time.monotonic() >= deadline:
                    stop_reason = "max_seconds"
                    break
                if not next_frontier:
                    break
                if depth == max_depth:
                    stop_reason = "max_depth"
                    break
                frontier = next_frontier
        finally:
            index.close()

    elapsed = round(time.monotonic() - started, 2)
    urls = [r["url"] for r in records]
    summary = {
        "start_url": start_url,
        "output_dir": str(out),
        "index_file": str(out / "index.jsonl"),
        "pages_fetched": len(records),
        "urls": urls[:SUMMARY_URL_LIMIT],
        "urls_truncated": len(urls) > SUMMARY_URL_LIMIT,
        "errors": errors[:50],
        "error_count": len(errors),
        "robots_blocked": robots_blocked[:50],
        "stop_reason": stop_reason,
        "elapsed_seconds": elapsed,
        "error": None,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary
