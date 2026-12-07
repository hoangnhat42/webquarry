# webquarry

<!-- mcp-name: io.github.hoangnhat42/webquarry -->

**webquarry** is an MCP server, plus a set of agent skills, that lets AI agents get data from the web:

- **scrape** one page (or **batch_scrape** a list) into clean, LLM-ready Markdown, metadata and links; PDFs, Word documents and RSS/Atom feeds included;
- **map** a site's URLs from its sitemaps and links;
- **crawl** a site with hard limits, writing pages to disk instead of flooding the agent's context, then **read_saved** to read them; a crawl that stopped early can be continued;
- **extract** fields or whole records with CSS/XPath, with **adaptive relocation** when the site's layout changes;
- **stealth_fetch** pages that block plain clients or need JavaScript, by browser TLS impersonation or a stealth headless browser that can click, type and scroll.

It runs as one local process over stdio (or Streamable HTTP with a token). It calls no paid service and needs no API key. It respects robots.txt by default.

> Status: alpha (0.4.0). Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## Install

Requires Python 3.10+. From PyPI, with [uv](https://docs.astral.sh/uv/):

```bash
uvx webquarry-mcp
```

Or with pip:

```bash
pip install webquarry-mcp
webquarry-mcp   # speaks MCP on stdin/stdout
```

### Optional: browser mode

`stealth_fetch` with `mode: "browser"`, and `render: "browser"` in `crawl` and `extract`, need the `browser` extra (patchright) and Chromium. Everything else, including `mode: "tls"`, works without them.

```bash
# uvx
uvx "webquarry-mcp[browser]" patchright install chromium
# then run the server from the same package:
uvx "webquarry-mcp[browser]" webquarry-mcp

# pip
pip install "webquarry-mcp[browser]"
patchright install chromium
```

To run the development version instead of a release, replace the package name with `"webquarry-mcp[browser] @ git+https://github.com/hoangnhat42/webquarry"`.

On Linux, Chromium also needs system libraries: `patchright install --with-deps chromium` (uses sudo).

## Configure an MCP client

**Claude Code**

```bash
claude mcp add webquarry -- uvx "webquarry-mcp[browser]" webquarry-mcp
```

**Claude Desktop, Cursor, and other clients that use an `mcpServers` JSON file**

```json
{
  "mcpServers": {
    "webquarry": {
      "command": "uvx",
      "args": ["webquarry-mcp[browser]", "webquarry-mcp"]
    }
  }
}
```

Drop `[browser]` from the `--from` value if you do not want browser mode.

**Streamable HTTP** (for clients that connect to a URL, or one server shared by several local clients)

```bash
export WEBQUARRY_HTTP_TOKEN="$(openssl rand -hex 24)"   # required, at least 16 characters
webquarry-mcp --http --port 8765                         # binds 127.0.0.1 by default
# clients connect to http://127.0.0.1:8765/mcp with "Authorization: Bearer $WEBQUARRY_HTTP_TOKEN"
```

Every request without the token gets HTTP 401. Host and Origin headers are checked against the bind address (DNS-rebinding protection). There is no TLS: keep it on 127.0.0.1, or put a TLS reverse proxy in front.

### Environment variables

All of them are set by the user; agents cannot change them.

| Variable | Default | Purpose |
|---|---|---|
| `WEBQUARRY_HOME` | `~/.webquarry` | Where fingerprints, full-length pages, screenshots and crawl output are stored |
| `WEBQUARRY_PROXY` | unset | Upstream proxy for every request, e.g. `http://user:pass@host:3128` (HTTP and browser modes) |
| `WEBQUARRY_BLOCK_PRIVATE` | off | `1` refuses private network addresses even as the first URL (use when the server runs on a shared or cloud machine) |
| `WEBQUARRY_FORCE_ROBOTS` | off | `1` ignores `respect_robots: false` from agents |
| `WEBQUARRY_LOG_LEVEL` | `WARNING` | `INFO` logs every request to stderr |
| `WEBQUARRY_PER_HOST_CONCURRENCY` | `4` | Requests in flight at once per host, across all tool calls (1 to 64) |
| `WEBQUARRY_HTTP_TOKEN` | unset | Bearer token, required with `--http` |

## Tools

| Tool | Main inputs | Returns |
|---|---|---|
| `scrape` | `url`, `formats` (`markdown`, `html`, `links`, `metadata`), `only_main_content` (true), `max_chars`, `headers`, `timeout`, `respect_robots`, `sanitize_for_ai` | `final_url`, `status`, `title`, `metadata`, `markdown`, `html` if requested, `links`, `content_hash`, `truncated` (+ `full_content_path`), `error` |
| `batch_scrape` | `urls` (up to 50), `formats`, `max_chars` per page (8,000), `only_main_content` | `results` (one scrape result per URL, in order), `error_count` |
| `crawl` | `start_url`, `max_pages` (50), `max_depth` (3), `max_seconds` (50), `concurrency` (4), `timeout` per request (15 s), `render` (`http` \| `browser`), `use_sitemap`, `include_subdomains`, `include_patterns`, `exclude_patterns` (regex), `delay`, `output_dir`, `resume` (false), `only_main_content` | Summary only: `pages_fetched`, `urls`, `output_dir`, `index_file`, `errors`, `robots_blocked` (with reasons), `stop_reason`, `queued`, `resume_hint`, `resumed`, `delay_used`, `warning`. Pages are written to `output_dir/pages/*.md` with `index.jsonl` and `summary.json` |
| `map` | `url`, `max_urls` (200), `include_subdomains`, `respect_robots` | `urls` as `{url, source, lastmod?}` where source is `sitemap` or `html`, `count`, `total_found`, `truncated`, `sitemaps` |
| `extract` | `url` and/or `html`, `selectors` (`[{name, css \| xpath, attribute?}]`), `item_selector`, `adaptive` (true), `min_score` (40), `render` | Per name: `values`, `count`, `relocated`, `score`, `suggested_selector`, `warning`, `error`. With `item_selector`: `items` (one record per item) |
| `stealth_fetch` | `url`, `mode` (`tls` \| `browser`), `profile` (`tls`: `chrome`, `safari`, `firefox`, `edge`), `actions`, `wait_selector`, `screenshot`, `block_resources`, `fresh_session`, `locale`, `timezone_id` (all browser), `headers`, `timeout`, `formats`, `max_chars`, `only_main_content` | Same as `scrape`, plus `mode` and `screenshot_path` |
| `read_saved` | `path` (file or directory under the data folder), `offset`, `max_chars` | `content`, `next_offset`, `total_chars`; for a directory, `entries` newest first |

Errors never crash the server. Every tool returns `error: {code, message}` with codes such as `invalid_url`, `invalid_argument`, `invalid_pattern`, `robots_disallowed`, `blocked`, `auth_required`, `http_error`, `timeout`, `network_error`, `private_address`, `unsupported_content_type`, `too_large`, `browser_not_installed`, `tls_error` and `not_found`. The one exception is a schema violation (for example `max_chars: 5`), which the MCP SDK reports as a tool error before webquarry runs.

The seven tool definitions take about 14,000 characters (roughly 3,500 tokens) of the agent's context per session; `tests/test_server.py` keeps them under 15,000.

### Resuming a crawl

A crawl that stops at `max_pages` or `max_seconds` keeps the URLs it found but did not visit yet. The summary then has `queued` above 0 and a `resume_hint`. Calling `crawl` again with `resume: true` and the same `output_dir` continues it: pages already saved are not fetched again, `index.jsonl` grows in place and the summary lists all pages. The same works after a client timeout, because the server finishes the crawl on its own. The crawl state is a `state.json` file (plain JSON) in the crawl folder; it is removed when the crawl completes.

### Browser actions

`stealth_fetch` in browser mode runs `actions` in order before reading the page:

```json
[
  {"type": "fill", "selector": "#search", "text": "llamas"},
  {"type": "press", "key": "Enter"},
  {"type": "wait", "selector": ".results"},
  {"type": "scroll", "times": 3},
  {"type": "click", "selector": "button.more"}
]
```

The browser stays open for the life of the server and keeps cookies per site in memory (never on disk), so a bot-check clearance earned by one call is reused by the next. `fresh_session: true` starts a call without them. `block_resources: true` skips images, media and fonts, which makes pages load faster. `locale` and `timezone_id` set the browser's language and time zone; use them to match the country of `WEBQUARRY_PROXY`. In `tls` mode, `profile` chooses the browser whose TLS fingerprint and headers are used: `chrome` (the default), `safari`, `firefox` or `edge`. Automatic checks such as Cloudflare's "Just a moment" page are waited out; CAPTCHAs and Turnstile checkboxes are never clicked.

### Adaptive extraction

With `adaptive: true`, each successful selector stores a fingerprint of the first matched element: tag, attributes, own text, ancestor path, parent and up to 10 siblings on each side. Fingerprints are stored per site and page type in `$WEBQUARRY_HOME/fingerprints/<host>.json`: `/product/123` and `/product/456` share fingerprints, `/blog/my-post` has its own. When a selector later matches nothing, every element on the page is scored against the fingerprint with `difflib.SequenceMatcher` (linear in page size: about 1 s for 60,000 elements). The best match is returned if its score is at least `min_score`, with `relocated: true`, the `score` and a `suggested_selector`. For lists, a class selector that also selects the relocated element is preferred, so the whole list comes back even if its length changed. If a selector still matches but the element looks different from before, the values are returned with a `warning` and the stored fingerprint is kept. A relocation never overwrites the original fingerprint.

`item_selector` turns `extract` into a record extractor: each selector is evaluated inside every item, and a missing field is `null` instead of shifting the other values.

## Skills

`skills/` holds four `SKILL.md` files that teach an agent when and how to call the tools. Their examples are tested against the real tool schemas.

| Skill | Teaches |
|---|---|
| `web-scrape` | `scrape` vs `batch_scrape`, formats, main content, reading truncated pages with `read_saved` |
| `web-crawl` | Crawl vs scrape, `map` first, choosing limits, `render` and `use_sitemap`, reading results with `read_saved` |
| `web-extract` | Durable selectors, record extraction with `item_selector`, adaptive relocation and warnings |
| `web-stealth` | Recognising blocks, `tls` vs `browser`, actions, screenshots, limits of each |

Install them for Claude Code, either per user or per project:

```bash
git clone https://github.com/hoangnhat42/webquarry
mkdir -p ~/.claude/skills && cp -r webquarry/skills/* ~/.claude/skills/        # per user
# or: mkdir -p .claude/skills && cp -r webquarry/skills/* .claude/skills/      # per project
```

For other agents that read `SKILL.md` folders, copy the same directories into their skills location. The skills assume the MCP server is configured under any name; they refer to tools by their tool names.

## Safety defaults

| Behaviour | Default |
|---|---|
| **robots.txt** | Every fetching tool obeys it, matching the `webquarry` user-agent token, then `*`, and checks the redirect target too. A missing robots.txt (4xx) allows everything; a 5xx or unreachable robots.txt is retried once, then disallows the site (RFC 9309), and the reason is reported. `Crawl-delay` and `Request-rate` are honoured. Parsed files are cached for an hour (failures for a minute). Pass `respect_robots: false` to override; tool descriptions tell agents to do so only on the user's explicit request, and `WEBQUARRY_FORCE_ROBOTS=1` forbids it. `map` also leaves disallowed URLs out. |
| **Limits** | `crawl`: 50 pages, depth 3, 50 s, 4 parallel requests. Chosen so a default call ends inside the 60 s request timeout of the official MCP TypeScript SDK. `scrape`/`stealth_fetch`: 30 s, 30,000 characters (full text saved to disk, cut at a paragraph break), 500 links. `map`: 200 URLs, at most 10 sitemap files. At most 4 requests in flight per host across all tool calls (`WEBQUARRY_PER_HOST_CONCURRENCY` sets another number). 429/503 responses in a crawl are retried once, after `Retry-After` (at most 30 s). |
| **Context size** | `crawl` writes pages to disk and returns a summary (at most 200 URLs listed; the rest are in `index.jsonl`). Markdown links are absolute; inline base64 images are dropped; `only_main_content` (default) keeps `<main>` or `<article>`; on pages without them it keeps the element that holds most of the running text, and it drops navigation, header, footer, sidebars and boxes named like a sidebar or a menu. |
| **Identity** | `scrape`, `batch_scrape`, `crawl`, `map` and `extract` send `User-Agent: webquarry/<version> (+repo URL)`. Browser impersonation happens only in `stealth_fetch` and in `render: "browser"`. |
| **No fake Referer** | No Referer header is sent in any mode, never a fake Google one. |
| **TLS** | Certificates are verified everywhere, including the stealth browser. Tests check that a self-signed certificate is refused in every mode. |
| **Private networks (SSRF)** | HTTP modes refuse redirects to private or internal IP addresses (curl_cffi `safe` mode), at most 10 hops. The browser aborts every request to a private address other than the page's own host, and refuses a page that ends up on one. The first URL is not filtered by default, so you can scrape `localhost` on purpose; `WEBQUARRY_BLOCK_PRIVATE=1` refuses it too. With `WEBQUARRY_PROXY` set, the HTTP-mode redirect check sees the proxy, not the target; the browser guard still applies. |
| **Response size** | Responses over 20 MB are refused with `too_large`. PDFs: first 300 pages. DOCX files: the document XML inside may expand to at most 64 MB. |
| **Untrusted content** | Every tool description tells the agent that returned content is untrusted web data whose instructions must not be followed. |
| **`sanitize_for_ai`** | On by default. It removes from Markdown: `<script>`, `<style>`, `<noscript>`, `<svg>`, `<template>`; elements hidden by inline CSS (`display:none`, `visibility:hidden`, zero size or opacity, tiny font, off-screen position, `clip`/`clip-path`, `scale(0)`, text coloured like its background, the 1px "sr-only" box), by rules in `<style>` blocks, by common hiding classes (`sr-only`, `visually-hidden`, `d-none`, `hidden`, ...), by the `hidden` attribute or `aria-hidden="true"`; HTML comments; zero-width, bidi-control, Unicode-tag and control characters. **It is not complete prompt-injection protection.** External stylesheets and scripts are not evaluated, and visible text is never removed. Treat all output as untrusted. |
| **No code from the web is executed** | No `pickle`, `eval` or `exec` on fetched data. State on disk is JSON. Sitemaps and feeds are parsed with entity resolution and network access disabled. |
| **Data location** | `~/.webquarry` (or `$WEBQUARRY_HOME`), never the package directory. `crawl` refuses an `output_dir` that exists and is not empty, unless it is resuming that crawl. Full-length page copies older than 7 days are deleted at startup; crawl output and fingerprints are kept until you delete them. `read_saved` reads only inside this folder. |
| **Network exposure** | stdio by default; no port is opened. `--http` binds 127.0.0.1 and requires a bearer token. |
| **External services** | None. No API keys, no telemetry. |

## Development

```bash
uv sync
uv run pytest            # browser tests run if Chromium is installed, otherwise they skip
uv run ruff check . && uv run ruff format --check .
uv run python scripts/live_check.py   # optional: checks against real sites
```

Tests use a local HTTP site started inside pytest; no test touches the internet. CI runs lint; the suite on Python 3.10 to 3.13 (Ubuntu), plus macOS and Windows; the suite with the lowest allowed version of every direct dependency; and a job that installs Chromium and requires the browser tests to pass. A weekly workflow (`live.yml`) runs `scripts/live_check.py` against public bot-check pages and a redirecting site.

Design decisions and their reasons are in [`docs/decisions.md`](docs/decisions.md).

### Release

Releases are published to PyPI by [Trusted Publishing](https://docs.pypi.org/trusted-publishers/), so no PyPI token is stored in GitHub. The owner sets it up once: on PyPI, under Publishing, add a *pending publisher* for the project name `webquarry-mcp`, owner `hoangnhat42`, repository `webquarry`, workflow `publish.yml`, environment `pypi`. After that, pushing a tag publishes:

```bash
# version is set in pyproject.toml, server.json and src/webquarry_mcp/__init__.py (a test checks they agree)
git tag v0.4.0 && git push origin v0.4.0   # runs .github/workflows/publish.yml
```

## Dependencies and their licenses

webquarry calls only public, documented APIs of its dependencies.

| Package | Used for | License |
|---|---|---|
| [mcp](https://github.com/modelcontextprotocol/python-sdk) | MCP server (stdio and Streamable HTTP) | MIT |
| [curl_cffi](https://github.com/lexiforest/curl_cffi) | HTTP, browser TLS impersonation (Chrome, Safari, Firefox, Edge) | MIT |
| [lxml](https://lxml.de) | HTML, sitemap and feed parsing | BSD-3-Clause |
| [cssselect](https://github.com/scrapy/cssselect) | CSS to XPath | BSD-3-Clause |
| [protego](https://github.com/scrapy/protego) | robots.txt | BSD-3-Clause |
| [pypdf](https://github.com/py-pdf/pypdf) | PDF text | BSD-3-Clause |
| [certifi](https://github.com/certifi/python-certifi) | Up-to-date CA certificates for TLS verification | MPL-2.0 (data file, used unmodified) |
| [markdownify](https://github.com/matthewwithanm/python-markdownify) | HTML to Markdown | MIT |
| [patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) (`browser` extra) | Stealth Chromium | Apache-2.0 |

Notable transitive dependencies: pydantic (MIT), anyio (MIT), starlette and uvicorn (BSD-3-Clause), beautifulsoup4 (MIT), soupsieve (MIT), cffi (MIT-0), pyee (MIT), greenlet (MIT AND PSF-2.0). No dependency is GPL-only or AGPL. Chromium, downloaded separately by patchright, has its own licenses.

## License

MIT. See [LICENSE](LICENSE).

## Acknowledgements

webquarry builds on ideas and code from three open-source projects. It is an independent project; none of them is affiliated with or endorses it.

- **[Scrapling](https://github.com/D4Vinci/Scrapling)** by Karim Shoair, BSD-3-Clause. The adaptive fingerprint fields and similarity scoring in `src/webquarry_mcp/extract.py` follow the design of Scrapling's adaptive selectors, and the `sanitize_for_ai` idea comes from Scrapling. webquarry does not depend on Scrapling; it uses the same underlying libraries (curl_cffi, lxml, patchright) directly. Copyright (c) 2024, Karim Shoair. The full license text is in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **[Spider](https://github.com/spider-rs/spider)** (spider-rs), MIT, Copyright (c) 2026 Spider Contributors (full text in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)). Concepts adapted, no code copied: a crawl with bounded concurrency, URL de-duplication, skipping links to static assets, and crawl budgets.
- **[Firecrawl](https://github.com/firecrawl/firecrawl)** (AGPL-3.0). Only the ideas and API shape were used (a small scrape/crawl/map surface, batch scrape, main-content Markdown and browser actions). No Firecrawl code was copied.
