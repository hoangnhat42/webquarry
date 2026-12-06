# Decisions

Each entry records what was chosen and why. "Default" means the value proposed in the hand-off prompt was kept; "Changed" means it was replaced.

## Defaults kept

| Topic | Decision | Why |
|---|---|---|
| Language | Python >= 3.10 (CI: 3.10 to 3.13) | Reuses Scrapling's selector engine, fetchers and sanitiser directly. |
| Reuse | `scrapling[fetchers]` as a dependency; webquarry writes its own crawl loop, robots handling, sitemap reader and fingerprint store | Scrapling's own spider has no page cap and ignores robots.txt by default. |
| Browser | Optional. `stealth_fetch(mode="browser")` uses Scrapling's `AsyncStealthySession` (patchright Chromium). Without a browser installed the server still starts and that mode returns `browser_not_installed`. | Browsers are large and OS-dependent. |
| Transport | stdio only, no network port | Enough for MCP clients; avoids an unauthenticated network server. |
| License | MIT | Compatible with reusing MIT/BSD code. |
| Docs language | English for README, code comments and commits | Open-source audience. |

## Changed defaults

| Topic | Prompt default | Chosen | Why |
|---|---|---|---|
| `crawl` time budget | about 120 s | `max_seconds=50` | The official MCP TypeScript SDK times a request out after 60 s by default, and many clients use it. A 50 s budget lets a default call finish inside that window. Agents raise it when their client allows. Pages (50) and depth (3) kept. |

## Decisions taken during implementation

- **Honest User-Agent for `scrape`, `crawl`, `map`, `extract`.** These send `webquarry/<version> (+repo URL)` and no browser impersonation, and robots.txt is matched against the `webquarry` token. Impersonation lives only in `stealth_fetch`, so an agent (and a site owner) can tell the two apart. The `web-stealth` skill teaches when to switch.
- **Google Referer disabled.** Scrapling adds `referer: https://www.google.com/` whenever `stealthy_headers=True` (HTTP) or `google_search=True` (browser). webquarry always passes `stealthy_headers=False` / `google_search=False`. In `tls` mode curl_cffi still generates the Chrome header set through `impersonate="chrome"`, so nothing is lost.
- **Browser TLS errors.** Scrapling hard-codes `ignore_https_errors=True` in the stealth browser context after applying user `additional_args`, so it cannot be turned off through the public API. webquarry sets `session._context_options["ignore_https_errors"] = False` after constructing the session and before it starts. This touches a private attribute; a unit test asserts it so a Scrapling upgrade that breaks it fails CI.
- **Redirect safety.** Scrapling's HTTP default `follow_redirects="safe"` (curl_cffi rejects redirects to private/internal IPs) is kept. The first URL itself is not filtered, so an agent can still scrape `http://localhost:3000` on purpose.
- **Fingerprints are stored as JSON, not Scrapling's SQLite.** One JSON file per site under `$WEBQUARRY_HOME/fingerprints/`, written atomically. The hand-off rule asks for JSON state and a user data directory; Scrapling's default database lives inside the package directory. The fingerprint fields and the similarity score are re-implemented from Scrapling's `parser.py` (BSD-3-Clause, credited in the README) because the originals are private, name-mangled methods and do not expose the score.
- **Relocation keeps the original fingerprint.** After a relocation the stored fingerprint is not overwritten, so one wrong relocation cannot poison later calls. The result suggests a new selector; once the agent uses it, that selector stores its own fingerprint.
- **Sanitiser is reused from Scrapling.** `sanitize_for_ai` calls Scrapling's `Convertor._strip_noise_tags` and `Convertor._sanitize_for_ai` (hidden elements, `aria-hidden`, `<template>`, comments, zero-width characters). Script, style and noscript are always dropped from Markdown because they are never readable content.
- **Pattern syntax.** `include_patterns` / `exclude_patterns` in `crawl` are Python regular expressions matched with `re.search` against the full URL. Invalid patterns return `invalid_pattern` before any request is sent.
- **Crawl output directory must be new or empty.** Prevents a call from overwriting files the user cares about.
- **Size limits.** `scrape` / `stealth_fetch` cut `markdown` and `html` at `max_chars` (default 30,000) and return at most 500 links. The full content is written to `$WEBQUARRY_HOME/pages/` and the path is returned. `crawl` lists at most 200 URLs in its summary; the full list is in `index.jsonl`.
- **robots.txt failures.** 4xx means "no robots.txt, everything allowed". Any 5xx or network failure is treated as "disallow everything" for that origin, as RFC 9309 recommends, and the error message says so.
- **Blocked detection.** A response with status 401/403/429/503, or a body containing a known challenge marker, gets `error.code = "blocked"` with a hint to try `stealth_fetch`.
- **Test-only browser enforcement.** Browser tests skip when Chromium is missing, unless `WEBQUARRY_REQUIRE_BROWSER=1` (set in the CI browser job), where a missing browser fails the run.
- **Research notes are not published.** `docs/research/` and `docs/MASTER-PROMPT.md` stay local (git-ignored), at the owner's request.
