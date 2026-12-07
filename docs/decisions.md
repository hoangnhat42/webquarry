# Decisions

Each entry records what was chosen and why. "Default" means the value proposed in the hand-off prompt was kept; "Changed" means it was replaced.

## Defaults kept

| Topic | Decision | Why |
|---|---|---|
| Language | Python >= 3.10 (CI: 3.10 to 3.13) | The scraping building blocks (curl_cffi, lxml, patchright) are Python libraries. |
| Browser | Optional. `stealth_fetch(mode="browser")` drives patchright's Chromium directly. Without a browser installed the server still starts and that mode returns `browser_not_installed`. | Browsers are large and OS-dependent. |
| Transport | stdio only, no network port | Enough for MCP clients; avoids an unauthenticated network server. |
| License | MIT | Compatible with reusing MIT/BSD code. |
| Docs language | English for README, code comments and commits | Open-source audience. |

## Changed defaults

| Topic | Prompt default | Chosen | Why |
|---|---|---|---|
| Reuse | `scrapling[fetchers]` as a dependency | No Scrapling dependency. webquarry uses only the public APIs of the libraries Scrapling itself builds on: curl_cffi (HTTP, Chrome TLS impersonation), lxml + cssselect (parsing, CSS/XPath), patchright (stealth Chromium), protego (robots.txt), markdownify. Parsing, CSS pseudo-elements, the sanitiser, selector generation, fingerprints and the crawl loop are written in this repo. | Version 0.1.0 reached into Scrapling's private APIs (`Convertor._sanitize_for_ai`, `_strip_noise_tags`, a session's `_context_options`), which can break on any Scrapling release. The last one turned out to be unnecessary: Scrapling's public `additional_args={"ignore_https_errors": False}` does re-enable certificate checks (verified 2026-12-07), which 0.1.0 missed; its *default* still skips them. The owner asked for a repo that depends on no private API. The underlying libraries are small, stable and public. |
| `crawl` time budget | about 120 s | `max_seconds=50` | The official MCP TypeScript SDK times a request out after 60 s by default, and many clients use it. A 50 s budget lets a default call finish inside that window. Agents raise it when their client allows. Pages (50) and depth (3) kept. |

## Decisions taken during implementation

- **Honest User-Agent for `scrape`, `crawl`, `map`, `extract`.** These send `webquarry/<version> (+repo URL)` and no browser impersonation, and robots.txt is matched against the `webquarry` token. Impersonation lives only in `stealth_fetch`, so an agent (and a site owner) can tell the two apart. The `web-stealth` skill teaches when to switch.
- **No Referer is ever sent.** Neither mode adds a Referer, and in particular never a fake `https://www.google.com/` one. In `tls` mode curl_cffi generates Chrome's header set through `impersonate="chrome"`.
- **TLS is verified everywhere.** curl sessions verify against certifi's CA bundle (curl_cffi's built-in bundle is older and rejected example.com's SSL.com 2022 chain in a live check); the browser context uses `ignore_https_errors=False`. Tests serve a self-signed certificate and check that `scrape`, `stealth_fetch` `tls` and `browser` all refuse it.
- **Redirect safety.** curl_cffi's `allow_redirects="safe"` rejects redirects to private/internal IPs; at most 10 redirects. The first URL itself is not filtered, so an agent can still scrape `http://localhost:3000` on purpose.
- **Response size cap.** Responses over 20 MB are refused with `too_large` (curl's `MAXFILESIZE`, plus a check after download for bodies without a Content-Length).
- **Headless browser identity.** Headless Chromium reports `HeadlessChrome` in its User-Agent. webquarry reads the browser's own User-Agent and replaces only that word, so the version and platform stay consistent. `channel="chromium"` runs the full browser in new headless mode rather than the stripped headless shell.
- **Browser mode waits out automatic challenges, and solves nothing.** After the page loads, if it is Cloudflare's interstitial (`_cf_chl_opt`), webquarry polls until the browser is let through or `timeout` runs out, then waits for the real page to load (plus up to 5 s of network idle). Status and headers come from the last main-frame document, not the first 403. It never clicks a Turnstile checkbox or solves a CAPTCHA; that stays out of scope. Measured on 2026-12-07 against Scrapling 0.5.2's `StealthyFetcher` (same patchright 1.64.4 and Chromium build, two rounds each):

  | Page | webquarry | Scrapling |
  |---|---|---|
  | bot.sannysoft.com | 0 failed checks, 4 to 5 s | 0 failed checks, 4 to 5 s |
  | scrapingcourse.com/antibot-challenge (Cloudflare) | passes, 10 to 11 s | passes, 9 to 10 s |
  | scrapingcourse.com/cloudflare-challenge | passes, 9 to 10 s | passes, 9 s |
  | nowsecure.nl (page with an embedded Turnstile) | page loaded, 3 to 4 s | page loaded, 47 s |

  Two factors decided the Cloudflare results, found by toggling them one at a time: waiting for the interstitial to clear, and removing `HeadlessChrome` from the User-Agent. A persistent browser profile and Scrapling's extra Chromium flags made no difference on these pages, so they are not used.
- **Fingerprints are stored as JSON.** One JSON file per site under `$WEBQUARRY_HOME/fingerprints/`, written atomically. The fingerprint fields and the similarity score follow the design of Scrapling's adaptive feature (BSD-3-Clause, credited in the README and THIRD_PARTY_NOTICES.md), implemented independently on lxml so the score can be returned.
- **Relocation keeps the original fingerprint.** After a relocation the stored fingerprint is not overwritten, so one wrong relocation cannot poison later calls. The result suggests a new selector; once the agent uses it, that selector stores its own fingerprint.
- **Own sanitiser (`dom.clean`).** `script`, `style`, `noscript`, `svg` and `template` are always dropped from Markdown because they are never readable content; comments are dropped at parse time. With `sanitize_for_ai` it also removes elements with the `hidden` attribute, `aria-hidden="true"`, or an inline style that hides them (`display:none`, `visibility:hidden|collapse`, zero `opacity`/`font-size`/`width`/`height`/`max-*`), then zero-width and control characters. Inline styles are read declaration by declaration after removing strings and comments and decoding CSS escapes, so `display:n\\one` is caught and `opacity:0.95` or `line-height:0` is not.
- **CSS pseudo-elements.** `::text` and `::attr(name)` (Scrapy/parsel syntax) are supported at the end of each comma-separated selector. cssselect parses them; webquarry appends `/text()` or `/@name` to the translated XPath.
- **Pattern syntax.** `include_patterns` / `exclude_patterns` in `crawl` are Python regular expressions matched with `re.search` against the full URL. Invalid patterns return `invalid_pattern` before any request is sent.
- **Crawl output directory must be new or empty.** Prevents a call from overwriting files the user cares about.
- **Size limits.** `scrape` / `stealth_fetch` cut `markdown` and `html` at `max_chars` (default 30,000) and return at most 500 links. The full content is written to `$WEBQUARRY_HOME/pages/` and the path is returned. `crawl` lists at most 200 URLs in its summary; the full list is in `index.jsonl`.
- **robots.txt failures.** 4xx means "no robots.txt, everything allowed". Any 5xx or network failure is treated as "disallow everything" for that origin, as RFC 9309 recommends, and the error message says so.
- **Blocked detection.** A response with status 401/403/429/503, or a body containing a known challenge marker, gets `error.code = "blocked"` with a hint to try `stealth_fetch`. Markers are specific to block pages (`_cf_chl_opt`, "Just a moment...", DataDome, Incapsula, PerimeterX). Generic Cloudflare strings such as `challenge-platform` or `cf-chl-widget` are not markers: Cloudflare puts them on ordinary pages and embedded Turnstile widgets.
- **Test-only browser enforcement.** Browser tests skip when Chromium is missing, unless `WEBQUARRY_REQUIRE_BROWSER=1` (set in the CI browser job), where a missing browser fails the run.
- **Research notes are not published.** `docs/research/` and `docs/MASTER-PROMPT.md` stay local (git-ignored), at the owner's request.
