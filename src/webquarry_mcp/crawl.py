"""Site mapping (sitemaps + links) and a bounded crawler with a worker pool."""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from email.utils import parsedate_to_datetime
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
    robots_on,
    validate_url,
)

# Links to these are not pages; skipping them saves requests (idea from Spider's link filter).
# PDFs and DOCX files are not skipped: they are converted to text.
ASSET_EXT = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|ico|bmp|tiff?|avif|css|js|mjs|map|woff2?|ttf|otf|eot|"
    r"mp[34]|m4a|wav|ogg|webm|mov|avi|mkv|zip|gz|tgz|rar|7z|tar|exe|dmg|apk|iso|bin|"
    r"doc|xlsx?|pptx?|csv|json|xml|rss|atom)$",
    re.IGNORECASE,
)
MAX_SITEMAPS = 10
SUMMARY_URL_LIMIT = 200
MAX_RETRY_WAIT = 30.0
STATE_FILE = "state.json"  # lets an interrupted crawl continue where it stopped
STATE_EVERY = 25  # pages between two saves of the state


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def in_scope(url: str, root_hosts: set[str] | str, include_subdomains: bool) -> bool:
    """Same site as any root host. `www.` is ignored, so example.com and www.example.com match."""
    host = _host(url).removeprefix("www.")
    for root in {root_hosts} if isinstance(root_hosts, str) else root_hosts:
        base = root.lower().removeprefix("www.")
        if host == base or (include_subdomains and host.endswith("." + base)):
            return True
    return False


def compile_patterns(patterns: list[str] | None) -> list[re.Pattern]:
    try:
        return [re.compile(p) for p in patterns or []]
    except re.error as e:
        raise WebquarryError("invalid_pattern", f"Invalid regular expression: {e}") from e


async def _sitemap_urls(
    session, sitemap_url: str, budget: list[int], limit: int
) -> list[tuple[str, str | None]]:
    """Read one sitemap (or sitemap index): [(url, lastmod)], fetching at most `budget` files."""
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
    entries = []
    for loc in root.xpath("//*[local-name()='loc']"):
        lastmod = (
            loc.getparent().xpath("./*[local-name()='lastmod']/text()") if loc.getparent() is not None else []
        )
        entries.append((str(loc.text or "").strip(), str(lastmod[0]).strip() if lastmod else None))
    if etree.QName(root).localname == "sitemapindex":
        out: list[tuple[str, str | None]] = []
        for child, _ in entries:
            if len(out) >= limit:
                break
            out += await _sitemap_urls(session, child, budget, limit - len(out))
        return out
    return entries


async def site_map(
    url: str,
    max_urls: int = 200,
    include_subdomains: bool = False,
    respect_robots: bool = True,
    timeout: float = 20,
) -> dict[str, Any]:
    try:
        url = validate_url(url)
        respect_robots = robots_on(respect_robots)
        root_host = _host(url)
        found: dict[str, dict[str, Any]] = {}  # normalized url -> entry
        sitemaps_used: list[str] = []
        async with http_session(timeout) as session:
            robots = Robots(session)
            origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
            candidates = await robots.sitemaps(url) or [origin + "/sitemap.xml"]
            budget = [MAX_SITEMAPS]
            for sm in candidates:
                entries = await _sitemap_urls(session, sm, budget, max_urls * 2)
                if entries:
                    sitemaps_used.append(sm)
                for u, lastmod in entries:
                    if u.startswith(("http://", "https://")) and in_scope(u, root_host, include_subdomains):
                        entry = {"url": u, "source": "sitemap"}
                        if lastmod:
                            entry["lastmod"] = lastmod
                        found.setdefault(normalize_url(u), entry)

            page_note = None
            reason = await robots.check(url) if respect_robots else None
            if reason:
                page_note = error("robots_disallowed", f"Start page not read: {reason}")
            else:
                try:
                    r = await get(session, url)
                    body = _text(r)
                    if r.status < 400 and is_html(content_type(r), body):
                        page = build_page(url, r.status, r.url, body, content_type(r), ["links"], True, 1)
                        scope = {root_host, _host(r.url)}
                        found.setdefault(normalize_url(url), {"url": url, "source": "html"})
                        for link in page.get("links", []):
                            if in_scope(link, scope, include_subdomains) and not ASSET_EXT.search(
                                urlsplit(link).path
                            ):
                                found.setdefault(normalize_url(link), {"url": link, "source": "html"})
                    else:
                        page_note = error("http_error", f"Start page returned HTTP {r.status}")
                except WebquarryError as e:
                    page_note = error(e.code, e.message)

            # robots.txt is cached per origin, so filtering every URL is cheap.
            allowed = [
                e for e in found.values() if not respect_robots or await robots.check(e["url"]) is None
            ]
        return {
            "url": url,
            "urls": allowed[:max_urls],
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


def _no_state(out: Path) -> WebquarryError:
    return WebquarryError(
        "invalid_argument", f"{out} has no crawl to resume: {STATE_FILE} is missing or unreadable"
    )


def _prepare_output_dir(output_dir: str | None, host: str, resume: bool) -> tuple[Path, list[Any]]:
    """The crawl folder, and (when resuming) the index records written by earlier runs.

    A new crawl needs a new or empty directory. A resumed crawl needs its earlier directory, with
    `state.json` and `index.jsonl` from the same start URL."""
    if not output_dir:
        if resume:
            raise WebquarryError("invalid_argument", "resume needs the output_dir of the crawl to continue")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        out = home() / "crawls" / f"{host.replace(':', '_')}-{stamp}"
    else:
        out = Path(output_dir).expanduser()
        if resume:
            if not (out / STATE_FILE).is_file() or not (out / "index.jsonl").is_file():
                raise _no_state(out)
        elif out.exists() and (not out.is_dir() or any(out.iterdir())):
            raise WebquarryError("invalid_argument", f"output_dir {out} exists and is not an empty directory")
    previous: list[Any] = []
    if resume:
        try:
            previous = [json.loads(line) for line in (out / "index.jsonl").read_text().splitlines() if line]
        except ValueError as e:
            raise _no_state(out) from e
    (out / "pages").mkdir(parents=True, exist_ok=True)
    return out, previous


def _retry_after(headers: dict[str, str]) -> float:
    value = headers.get("retry-after", "")
    try:
        return float(value)
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return 2.0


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
    render: str = "http",
    use_sitemap: bool = False,
    only_main_content: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    """Crawl from `start_url`. A crawl that stops early (a limit was reached) leaves `state.json` in
    its folder; `resume=True` with the same `output_dir` then continues it without fetching the
    pages already saved. State is JSON: nothing here runs code that came from a website."""
    started = time.monotonic()
    respect_robots = robots_on(respect_robots)
    try:
        start_url = validate_url(start_url)
        include = compile_patterns(include_patterns)
        exclude = compile_patterns(exclude_patterns)
        if render not in ("http", "browser"):
            raise WebquarryError("invalid_argument", "render must be 'http' or 'browser'")
        out, previous = _prepare_output_dir(output_dir, urlsplit(start_url).netloc, resume)
    except WebquarryError as e:
        return {"start_url": start_url, "pages_fetched": 0, "error": error(e.code, e.message)}

    deadline = started + max_seconds
    scope = {_host(start_url)}
    seen = {normalize_url(start_url)}
    fetched_finals: set[str] = set()
    queued: dict[str, int] = {}  # URLs in the queue or being visited; what a resumed crawl continues with
    if resume:
        try:
            state = json.loads((out / STATE_FILE).read_text(encoding="utf-8"))
            scope = set(state["scope"])
            seen = set(state["seen"])
            fetched_finals = set(state["fetched_finals"])
            queued = {u: d for u, d in state["queued"]}
        except (OSError, ValueError, KeyError, TypeError):
            state = None
        if state and state.get("start_url") != start_url:
            other = state.get("start_url")
            failed = error(
                "invalid_argument",
                f"{STATE_FILE} in {out} belongs to a crawl of {other}, not of {start_url}",
            )
        elif not state:
            bad = _no_state(out)
            failed = error(bad.code, bad.message)
        else:
            failed = None
        if failed:
            return {"start_url": start_url, "pages_fetched": 0, "error": failed}

    done = len(previous)  # pages saved by earlier runs
    records: list[dict[str, Any]] = []  # pages saved by this run
    errors: list[dict[str, Any]] = []
    robots_blocked: list[dict[str, str]] = []
    hit = {"max_pages": False, "max_seconds": False, "max_depth": False}
    workers = max(1, min(concurrency, 2 if render == "browser" else 16))
    queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
    index = (out / "index.jsonl").open("a" if resume else "w", encoding="utf-8")

    def total() -> int:
        return done + len(records)

    def write_state() -> None:
        """Plain JSON, written through a temporary file so an interrupted write leaves the old state."""
        data = {
            "version": 1,
            "start_url": start_url,
            "scope": sorted(scope),
            "seen": sorted(seen),
            "fetched_finals": sorted(fetched_finals),
            "queued": [[u, d] for u, d in queued.items()],
            "records": total(),
        }
        tmp = out / (STATE_FILE + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(out / STATE_FILE)

    def wanted(link: str) -> bool:
        if not in_scope(link, scope, include_subdomains) or ASSET_EXT.search(urlsplit(link).path):
            return False
        if include and not any(p.search(link) for p in include):
            return False
        return not any(p.search(link) for p in exclude)

    def enqueue(link: str, depth: int) -> None:
        key = normalize_url(link)
        if key in seen or not wanted(link):
            return
        if depth > max_depth:
            hit["max_depth"] = True
            return
        seen.add(key)
        queued[link] = depth
        queue.put_nowait((link, depth))

    async with http_session(timeout) as session:
        robots = Robots(session)
        if respect_robots:
            # robots.txt Crawl-delay / Request-rate raise the delay (capped at 60 s), never lower it.
            delay = max(delay, min(await robots.crawl_delay(start_url), 60.0))
        limiter = _RateLimiter(delay)

        async def fetch(url: str) -> tuple[int, str, str, str, bytes | None, dict[str, str]]:
            for attempt in range(2):
                await limiter.wait()
                left = max(1.0, min(timeout, deadline - time.monotonic()))
                if render == "browser":
                    from .stealth import render_page

                    status, final, body, ctype, _ = await render_page(url, left)
                    return status, final, body, ctype, None, {}
                r = await get(session, url, timeout=left)
                if r.status in (429, 503) and attempt == 0:
                    wait = min(_retry_after(r.headers), MAX_RETRY_WAIT)
                    if time.monotonic() + wait < deadline - 1:
                        await asyncio.sleep(wait)
                        continue
                return r.status, r.url, _text(r), content_type(r), r.body, r.headers
            raise AssertionError("unreachable")

        async def visit(url: str, depth: int) -> list[str]:
            # A URL stays in `queued` until it has been dealt with, so a crawl that stops early
            # (or a crash) can continue with everything that was not visited yet.
            if time.monotonic() >= deadline:
                hit["max_seconds"] = True
                return []
            if total() >= max_pages:
                hit["max_pages"] = True
                return []
            if respect_robots:
                reason = await robots.check(url)
                if reason:
                    robots_blocked.append({"url": url, "reason": reason})
                    queued.pop(url, None)
                    return []
            if total() >= max_pages:
                hit["max_pages"] = True
                return []
            n = total() + 1
            record: dict[str, Any] = {"url": url, "depth": depth}
            records.append(record)  # reserve the slot before awaiting the network
            try:
                status, final_url, body, ctype, raw, _ = await fetch(url)
            except WebquarryError as e:
                record["error"] = error(e.code, e.message)
                errors.append({"url": url, "error": record["error"]})
                index.write(json.dumps(record) + "\n")
                queued.pop(url, None)
                return []
            if depth == 0:  # follow a redirect of the start page, e.g. example.com -> www.example.com
                scope.add(_host(final_url))
            final_key = normalize_url(final_url)
            seen.add(final_key)
            if final_key in fetched_finals:
                record.update(final_url=final_url, status=status, duplicate=True, error=None)
                index.write(json.dumps(record) + "\n")
                queued.pop(url, None)
                return []
            fetched_finals.add(final_key)
            page = finish(
                build_page(
                    url, status, final_url, body, ctype, ["markdown", "links", "metadata"],
                    sanitize_for_ai, 10**9, raw=raw, main_only=only_main_content,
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
            queued.pop(url, None)
            if on_progress:
                await on_progress(total(), max_pages)
            if len(records) % STATE_EVERY == 0:  # a crash loses at most this much
                index.flush()
                write_state()
            return page.get("links", []) if not page["error"] else []

        async def worker() -> None:
            while True:
                url, depth = await queue.get()
                try:
                    for link in await visit(url, depth):
                        enqueue(link, depth + 1)
                finally:
                    queue.task_done()

        if resume:
            for url, depth in queued.items():
                queue.put_nowait((url, depth))
        else:
            queue.put_nowait((start_url, 0))
            queued[start_url] = 0
        if use_sitemap:
            sm = await site_map(start_url, max_pages * 2, include_subdomains, respect_robots, timeout)
            for entry in sm.get("urls", []):
                enqueue(entry["url"], 1)
        tasks = [asyncio.create_task(worker()) for _ in range(workers)]
        try:
            await queue.join()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            index.close()

    left = len(queued)  # URLs that were queued but not visited when a limit stopped the crawl
    if left:
        write_state()
    elif (out / STATE_FILE).exists():
        (out / STATE_FILE).unlink()
    if total() >= max_pages:
        stop_reason = "max_pages"
    elif hit["max_seconds"]:
        stop_reason = "max_seconds"
    elif not total() and robots_blocked:
        stop_reason = "robots_blocked"
    elif hit["max_depth"]:
        stop_reason = "max_depth"
    else:
        stop_reason = "completed"
    elapsed = round(time.monotonic() - started, 2)
    urls = [r["url"] for r in previous] + [r["url"] for r in records]
    warning = None
    if stop_reason == "robots_blocked":
        warning = (
            f"No page was fetched: {robots_blocked[0]['url']} is blocked ({robots_blocked[0]['reason']})"
        )
    summary = {
        "start_url": start_url,
        "output_dir": str(out),
        "index_file": str(out / "index.jsonl"),
        "pages_fetched": total(),
        "urls": urls[:SUMMARY_URL_LIMIT],
        "urls_truncated": len(urls) > SUMMARY_URL_LIMIT,
        "errors": errors[:50],
        "error_count": len(errors),
        "robots_blocked": robots_blocked[:50],
        "stop_reason": stop_reason,
        "elapsed_seconds": elapsed,
        "delay_used": delay,
        "resumed": resume,
        "queued": left,
        "resume_hint": (
            f"{left} URLs are queued but not visited. To continue, call crawl again with resume=true, "
            f"this output_dir and a higher limit."
            if left
            else None
        ),
        "error": None,
        "warning": warning,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary
