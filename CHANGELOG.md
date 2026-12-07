# Changelog

## 0.3.1 (2026-12-07)

- Request logs were printed to stderr at INFO even though the default is WARNING: the MCP SDK configures the root logger itself. webquarry's logger now gets `WEBQUARRY_LOG_LEVEL` explicitly.
- The weekly live check names failed bot checks and treats the two results expected on GitHub runners (Cloudflare blocking datacenter IPs, SwiftShader WebGL) as known.

## 0.3.0 (2026-12-07)

Fixes the limitations found in a full audit (most of them measured on real sites), and adds the missing features agents asked for most.

### Fixed

- **Crawl scope after a redirect:** a start URL that redirects (`python.org` to `www.python.org`) used to stop the crawl after one page. `www.` is now ignored when comparing hosts, and the start page's final host joins the scope.
- **robots.txt failures:** a failed fetch is retried once; the reason is reported (`robots_blocked` entries now carry `{url, reason}`, the summary has a `warning`, and `stop_reason` is `robots_blocked` when nothing could be fetched). The redirect target is checked too.
- **Browser SSRF:** browser mode aborts requests to private network addresses (except the page's own host when the page is local) and refuses a page that ends up on one.
- **Adaptive relocation speed:** fingerprints keep at most 10 siblings per side, so relocation is linear: 60,000 elements now take about 1 s instead of 138 s.
- **Prompt-injection sanitiser:** also removes text hidden by `<style>` rules, common hiding classes, off-screen positioning, `clip`/`clip-path`, tiny fonts, `scale(0)`, text coloured like its background, the sr-only pattern, and bidi/Unicode-tag characters.
- **Markdown:** links are absolute, inline base64 images are dropped, and truncation cuts at a paragraph or line break.
- **Block detection:** 401 is `auth_required`; 503 is `blocked` only with a challenge marker; Akamai, Kasada, AWS WAF and Sucuri markers added; `extract` reports `blocked` too.
- **Selectors copied from browser DevTools:** bare `<tr>` rows are wrapped in `<tbody>` like browsers do, so `table > tbody > tr` matches.
- **Crawl politeness:** robots.txt `Crawl-delay`/`Request-rate` are honoured; 429/503 are retried once after `Retry-After`; tracking parameters and query order no longer create duplicate URLs; at most 4 requests per host are in flight across all tool calls.
- **TLS mode fingerprint:** sends `Accept-Language` like real Chrome.
- Network errors are classified by curl error code instead of message text.

### Added

- `batch_scrape` (up to 50 URLs) and `read_saved` (read truncated pages and crawl output through MCP, with paging; lists folders such as `crawls`).
- `only_main_content` (default on) for `scrape`, `batch_scrape`, `crawl` and `stealth_fetch`.
- PDF (text layer, via pypdf) and RSS/Atom feed support; `content_hash` on every Markdown result.
- `stealth_fetch` browser mode: `actions` (click, fill, press, scroll, wait), `screenshot`, a browser kept open between calls with per-site cookies in memory, and recovery when that browser dies.
- `headers` for `scrape` and `stealth_fetch`.
- `crawl`: worker pool instead of level-by-level waves, `concurrency`, `render: "browser"`, `use_sitemap`, `delay_used`; duplicates after redirects are skipped.
- `extract`: `item_selector` for one record per item, `render: "browser"`, a `warning` when a selector still matches but the element looks different (the fingerprint is then kept), fingerprints per page type, list recovery when the list length changed.
- `map`: `lastmod` from sitemaps.
- Streamable HTTP transport: `webquarry-mcp --http`, bound to 127.0.0.1, bearer token required (`WEBQUARRY_HTTP_TOKEN`).
- Environment switches: `WEBQUARRY_PROXY`, `WEBQUARRY_BLOCK_PRIVATE`, `WEBQUARRY_FORCE_ROBOTS`, `WEBQUARRY_LOG_LEVEL`.
- Full-length page copies older than 7 days are deleted at startup.
- CI on macOS and Windows, a job with the lowest allowed dependency versions, and a weekly live check against real sites (`scripts/live_check.py`).

### Changed

- patchright is now the optional `browser` extra (`webquarry-mcp[browser]`): a plain install is about 145 MB smaller.
- Fingerprint keys include the page type; fingerprints saved by 0.2 are still read.
- `lxml>=5.1` (the oldest version with wheels everywhere CI runs).

## 0.2.0 (2026-12-06)

- Dropped the Scrapling dependency; only public APIs of curl_cffi, lxml, cssselect, patchright and protego are used.
- Browser mode waits out automatic bot checks and reports the final status.
- 20 MB response cap, certifi CA bundle.

## 0.1.0 (2026-12-06)

- First release: `scrape`, `crawl`, `map`, `extract`, `stealth_fetch` and four skills.
