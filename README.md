# webquarry

<!-- mcp-name: io.github.hoangnhat42/webquarry -->

**webquarry** is an MCP server, plus a set of agent skills, that lets AI agents get data from the web:

- **scrape** one page into clean, LLM-ready Markdown, metadata and links;
- **map** a site's URLs from its sitemaps and links;
- **crawl** a site breadth-first, with hard limits, writing pages to disk instead of flooding the agent's context;
- **extract** fields with CSS/XPath, with **adaptive relocation** when the site's layout changes;
- **stealth_fetch** pages that block plain clients, by Chrome TLS impersonation or a stealth headless browser.

It runs as one local process over stdio. It calls no paid service and needs no API key. It respects robots.txt by default.

> Status: alpha (0.1.0). Not yet published to PyPI; install from GitHub as shown below.

## Install

Requires Python 3.10+. With [uv](https://docs.astral.sh/uv/):

```bash
uvx --from git+https://github.com/hoangnhat42/webquarry webquarry-mcp
```

Or with pip:

```bash
pip install "git+https://github.com/hoangnhat42/webquarry"
webquarry-mcp   # speaks MCP on stdin/stdout
```

### Optional: browser mode

`stealth_fetch` with `mode: "browser"` needs Chromium. Everything else, including `mode: "tls"`, works without it. Install it into the same environment:

```bash
# pip install: run inside the environment where webquarry-mcp is installed
patchright install chromium
# uvx install
uvx --from git+https://github.com/hoangnhat42/webquarry patchright install chromium
```

On Linux, Chromium also needs system libraries: `patchright install --with-deps chromium` (uses sudo).

## Configure an MCP client

**Claude Code**

```bash
claude mcp add webquarry -- uvx --from git+https://github.com/hoangnhat42/webquarry webquarry-mcp
```

**Claude Desktop, Cursor, and other clients that use an `mcpServers` JSON file**

```json
{
  "mcpServers": {
    "webquarry": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/hoangnhat42/webquarry", "webquarry-mcp"]
    }
  }
}
```

Environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `WEBQUARRY_HOME` | `~/.webquarry` | Where fingerprints, full-length pages and crawl output are stored |

## Tools

| Tool | Main inputs | Returns |
|---|---|---|
| `scrape` | `url`, `formats` (`markdown`, `html`, `links`, `metadata`; default all but `html`), `timeout`, `max_chars`, `respect_robots`, `sanitize_for_ai` | `final_url`, `status`, `title`, `metadata`, `markdown`, `html` if requested, `links`, `truncated` (+ `full_content_path`), `error` |
| `crawl` | `start_url`, `max_pages` (50), `max_depth` (3), `max_seconds` (50), `include_subdomains`, `include_patterns`, `exclude_patterns` (regex), `delay`, `output_dir`, `respect_robots`, `sanitize_for_ai` | Summary only: `pages_fetched`, `urls`, `output_dir`, `index_file`, `errors`, `robots_blocked`, `stop_reason`, `elapsed_seconds`. Pages are written to `output_dir/pages/*.md` with `index.jsonl` and `summary.json` |
| `map` | `url`, `max_urls` (200), `include_subdomains`, `respect_robots` | `urls` as `{url, source}` where source is `sitemap` or `html`, `count`, `total_found`, `truncated`, `sitemaps` |
| `extract` | `url` and/or `html`, `selectors` (`[{name, css \| xpath, attribute?}]`), `adaptive` (true), `min_score` (40) | Per name: `values`, `count`, `relocated`, `score`, `suggested_selector`, `error` |
| `stealth_fetch` | `url`, `mode` (`tls` \| `browser`), `timeout`, `wait_selector` (browser), `formats`, `max_chars`, `respect_robots`, `sanitize_for_ai` | Same as `scrape`, plus `mode` |

Errors never crash the server. Every tool returns `error: {code, message}` with codes such as `invalid_url`, `invalid_argument`, `invalid_pattern`, `robots_disallowed`, `blocked`, `http_error`, `timeout`, `network_error`, `unsupported_content_type`, `browser_not_installed`, `tls_error` and `not_found`.

### Adaptive extraction

With `adaptive: true`, each successful selector stores a fingerprint of the first matched element: tag, attributes, own text, ancestor path, parent and siblings. Fingerprints are stored per site in `$WEBQUARRY_HOME/fingerprints/<host>.json`. When the same selector later matches nothing, every element on the page is scored against the fingerprint with `difflib.SequenceMatcher`. The best match is returned if its score is at least `min_score`, with `relocated: true`, the `score` and a `suggested_selector`. For lists, a class selector that matches as many items as the original is preferred, so the whole list comes back. The original fingerprint is never overwritten by a relocation.

## Skills

`skills/` holds four `SKILL.md` files that teach an agent when and how to call the tools. Their examples are tested against the real tool schemas.

| Skill | Teaches |
|---|---|
| `web-scrape` | When to use `scrape`, which formats to pick, how to read the result |
| `web-crawl` | Crawl vs scrape, `map` first, choosing limits, reading results from disk |
| `web-extract` | Durable selectors and adaptive relocation |
| `web-stealth` | Recognising blocks, `tls` vs `browser`, limits of each |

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
| **robots.txt** | Every fetching tool obeys it, matching the `webquarry` user-agent token, then `*`. A missing robots.txt (4xx) allows everything; a 5xx or unreachable robots.txt disallows the site (RFC 9309). Pass `respect_robots: false` to override; tool descriptions tell agents to do so only on the user's explicit request. `map` also leaves disallowed URLs out. |
| **Limits** | `crawl`: 50 pages, depth 3, 50 s. Chosen so a default call ends inside the 60 s request timeout of the official MCP TypeScript SDK. `scrape`/`stealth_fetch`: 30 s, 30,000 characters (full text saved to disk), 500 links. `map`: 200 URLs, at most 10 sitemap files. |
| **Context size** | `crawl` writes pages to disk and returns a summary (at most 200 URLs listed; the rest are in `index.jsonl`). |
| **Identity** | `scrape`, `crawl`, `map` and `extract` send `User-Agent: webquarry/<version> (+repo URL)`. Browser impersonation happens only in `stealth_fetch`. |
| **No fake Referer** | Scrapling's Google referer (`stealthy_headers` / `google_search`) is always off. |
| **TLS** | Certificates are verified everywhere, including the stealth browser. Scrapling hard-codes `ignore_https_errors=True`; webquarry turns it back off before the browser starts (see `docs/decisions.md`). |
| **Redirects** | Redirects to private or internal IP addresses are refused (curl_cffi `safe` mode). The first URL is not filtered, so you can scrape `localhost` on purpose. |
| **Untrusted content** | Every tool description tells the agent that returned content is untrusted web data whose instructions must not be followed. |
| **`sanitize_for_ai`** | On by default. It removes from Markdown: `<script>`, `<style>`, `<noscript>`, `<svg>`, `<template>`, elements hidden by inline CSS (`display:none`, `visibility:hidden`, zero size or opacity), `aria-hidden="true"` elements, hidden slots, HTML comments, zero-width characters and control characters. **It is not complete prompt-injection protection.** Text that is visible, hidden by external CSS, or styled to blend in still gets through. Treat all output as untrusted. |
| **No code from the web is executed** | No `pickle`, `eval` or `exec` on fetched data. State on disk is JSON. Sitemaps are parsed with entity resolution and network access disabled. |
| **Data location** | `~/.webquarry` (or `$WEBQUARRY_HOME`), never the package directory. `crawl` refuses an `output_dir` that exists and is not empty. |
| **Network exposure** | stdio only. No port is opened. |
| **External services** | None. No API keys, no telemetry. |

## Development

```bash
uv sync
uv run pytest            # browser tests run if Chromium is installed, otherwise they skip
uv run ruff check . && uv run ruff format --check .
```

Tests use a local HTTP site started inside pytest. No test touches the internet. CI runs lint, the full suite on Python 3.10 to 3.13, and a separate job that installs Chromium and requires the browser tests to pass.

Design decisions and their reasons are in [`docs/decisions.md`](docs/decisions.md).

## Dependencies and their licenses

Direct dependencies:

| Package | License |
|---|---|
| [scrapling](https://github.com/D4Vinci/Scrapling) (`[fetchers]` extra) | BSD-3-Clause |
| [mcp](https://github.com/modelcontextprotocol/python-sdk) | MIT |
| [markdownify](https://github.com/matthewwithanm/python-markdownify) | MIT |

Notable transitive dependencies: curl_cffi (MIT), patchright and playwright (Apache-2.0), browserforge (Apache-2.0), apify-fingerprint-datapoints (Apache-2.0), protego (BSD-3-Clause), lxml (BSD-3-Clause), cssselect (BSD-3-Clause), w3lib (BSD-3-Clause), msgspec (BSD-3-Clause), click (BSD-3-Clause), pydantic (MIT), anyio (MIT), beautifulsoup4 (MIT), soupsieve (MIT), orjson (Apache-2.0 OR MIT, with MPL-2.0 parts), and tld (MPL-1.1 OR GPL-2.0-only OR LGPL-2.1-or-later; usable under MPL-1.1). No dependency is GPL-only or AGPL. Chromium, downloaded separately by patchright, has its own licenses.

## License

MIT. See [LICENSE](LICENSE).

## Acknowledgements

webquarry builds on ideas and code from three open-source projects. It is an independent project; none of them is affiliated with or endorses it.

- **[Scrapling](https://github.com/D4Vinci/Scrapling)** by Karim Shoair, BSD-3-Clause. webquarry depends on Scrapling for HTML selection, HTTP fetching (curl_cffi), the stealth browser and the content sanitiser. The adaptive fingerprint fields and similarity scoring in `src/webquarry_mcp/extract.py` are re-implemented from Scrapling's `parser.py`. Copyright (c) 2024, Karim Shoair. The full license text is in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **[Spider](https://github.com/spider-rs/spider)** (spider-rs), MIT, Copyright (c) 2026 Spider Contributors (full text in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)). Concepts adapted, no code copied: a breadth-first crawl with bounded concurrency, URL de-duplication, skipping links to static assets, and crawl budgets.
- **[Firecrawl](https://github.com/firecrawl/firecrawl)** (AGPL-3.0). Only the ideas and API shape were used (a small scrape/crawl/map surface and LLM-ready Markdown). No Firecrawl code was copied.
