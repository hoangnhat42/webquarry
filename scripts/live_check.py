"""Check webquarry against real sites and print a Markdown report; exit 1 if a check fails.

Used by .github/workflows/live.yml. Sites change, so a failure means "look", not "broken":
compare with the table in docs/decisions.md.

On GitHub Actions two results are expected and do not fail the run: Cloudflare blocks the
runners' datacenter IP addresses (IP reputation; only a residential proxy would help), and the
GPU-less runner renders WebGL with SwiftShader, which bot.sannysoft.com flags.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time

from webquarry_mcp.crawl import crawl
from webquarry_mcp.stealth import close_browsers, stealth_fetch


def sannysoft_failures(html: str) -> list[str]:
    return re.findall(r'<tr>\s*<td[^>]*>([^<]+)</td>\s*<td[^>]*class="[^"]*failed', html)


IN_CI = os.environ.get("GITHUB_ACTIONS") == "true"
CI_EXPECTED_SANNYSOFT = {"WebGL Renderer"}


def sannysoft(html: str) -> bool:
    failures = {f.strip() for f in sannysoft_failures(html)}
    cells = len(re.findall(r'<td[^>]*class="[^"]*failed', html))
    if IN_CI:
        return failures <= CI_EXPECTED_SANNYSOFT and cells <= len(failures)
    return cells == 0


def bypassed(html: str) -> bool:
    return "you bypassed" in html.lower()


CHECKS = [
    ("bot.sannysoft.com: no failed checks", "https://bot.sannysoft.com/", sannysoft),
    ("scrapingcourse antibot (Cloudflare)", "https://www.scrapingcourse.com/antibot-challenge", bypassed),
    ("scrapingcourse cloudflare-challenge", "https://www.scrapingcourse.com/cloudflare-challenge", bypassed),
]


async def main() -> int:
    rows, failed = [], 0
    for name, url, ok in CHECKS:
        t = time.monotonic()
        r = await stealth_fetch(
            url, mode="browser", formats=["html"], max_chars=10**6, only_main_content=False
        )
        passed = r["error"] is None and ok(r.get("html", ""))
        expected = IN_CI and ok is bypassed and not passed
        failed += not passed and not expected
        note = r["error"]["code"] if r["error"] else ""
        if not passed and ok is sannysoft:
            failures = sannysoft_failures(r.get("html", ""))
            cells = len(re.findall(r'<td[^>]*class="[^"]*failed', r.get("html", "")))
            note = f"{cells} failed cells: {', '.join(f.strip() for f in failures)[:200]}"
        result = "pass" if passed else "blocked (expected from a CI datacenter IP)" if expected else "FAIL"
        rows.append(f"| {name} | {result} | {time.monotonic() - t:.1f} s | {note} |")
    await close_browsers()
    r = await crawl("https://python.org/", max_pages=5, max_depth=1)
    passed = r["pages_fetched"] == 5
    failed += not passed
    rows.append(f"| crawl python.org (redirects to www) | {'pass' if passed else 'FAIL'} | "
                f"{r['elapsed_seconds']} s | {r['pages_fetched']} pages, {r['stop_reason']} |")  # fmt: skip
    print("| Check | Result | Time | Note |\n|---|---|---|---|\n" + "\n".join(rows))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
