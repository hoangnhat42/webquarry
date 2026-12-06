"""CSS/XPath extraction with adaptive relocation.

The fingerprint fields and the similarity score follow Scrapling's adaptive feature
(scrapling/parser.py and scrapling/core/utils/_utils.py, BSD-3-Clause,
Copyright (c) 2024, Karim Shoair). Re-implemented here because the originals are
private methods that do not expose the score, and because webquarry stores
fingerprints as JSON in the user data directory.
"""

from __future__ import annotations

import json
import os
import tempfile
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import urlsplit

from lxml import etree
from scrapling.parser import Selector

from .fetch import Robots, WebquarryError, _text, error, get, home, http_session, validate_url


def fingerprint(el) -> dict[str, Any]:
    parent = el.getparent()
    return {
        "tag": el.tag,
        "attributes": {k: v for k, v in el.attrib.items()},
        "text": (el.text or "").strip(),
        "path": [a.tag for a in reversed(list(el.iterancestors()))],
        "parent_name": parent.tag if parent is not None else None,
        "parent_attribs": dict(parent.attrib) if parent is not None else {},
        "parent_text": (parent.text or "").strip() if parent is not None else "",
        "siblings": [s.tag for s in parent if s is not el and isinstance(s.tag, str)]
        if parent is not None
        else [],
    }


def _ratio(a, b) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _dict_diff(a: dict, b: dict) -> float:
    return _ratio(sorted(a), sorted(b)) * 0.5 + _ratio(sorted(a.values()), sorted(b.values())) * 0.5


def similarity(orig: dict[str, Any], cand: dict[str, Any]) -> float:
    """Unweighted mean of per-feature similarities, as a percentage (Scrapling's scheme)."""
    score, checks = 0.0, 0
    score += 1 if orig["tag"] == cand["tag"] else 0
    checks += 1
    if orig["text"]:
        score += _ratio(orig["text"], cand["text"])
        checks += 1
    score += _dict_diff(orig["attributes"], cand["attributes"])
    checks += 1
    for attrib in ("class", "id", "href", "src"):
        if orig["attributes"].get(attrib):
            score += _ratio(orig["attributes"][attrib], cand["attributes"].get(attrib, ""))
            checks += 1
    score += _ratio(orig["path"], cand["path"])
    checks += 1
    if orig.get("parent_name"):
        if cand.get("parent_name"):
            score += _ratio(orig["parent_name"], cand["parent_name"])
            score += _dict_diff(orig["parent_attribs"], cand["parent_attribs"])
            if orig["parent_text"]:
                score += _ratio(orig["parent_text"], cand["parent_text"])
        checks += 3 if orig["parent_text"] else 2
    if orig["siblings"]:
        score += _ratio(orig["siblings"], cand["siblings"])
        checks += 1
    return round(score / checks * 100, 2)


class FingerprintStore:
    """One JSON file per site under $WEBQUARRY_HOME/fingerprints."""

    def __init__(self, site: str):
        safe = "".join(c if c.isalnum() or c in ".-_" else "_" for c in site) or "default"
        self.path = home() / "fingerprints" / f"{safe}.json"

    def load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)


def site_key(url: str | None) -> str:
    if not url:
        return "default"
    p = urlsplit(url)
    return (p.netloc or "default").lower().removeprefix("www.")


def relocate(root, orig: dict[str, Any], min_score: float) -> tuple[list, float]:
    best, best_score = [], -1.0
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue  # comments, processing instructions
        s = similarity(orig, fingerprint(el))
        if s > best_score:
            best, best_score = [el], s
        elif s == best_score:
            best.append(el)
    return (best, best_score) if best_score >= min_score else ([], best_score)


def suggest_selector(page: Selector, elements: list, expected: int) -> tuple[str, list]:
    """A short CSS selector for the relocated element, plus the elements it selects.

    When the original selector matched a list of `expected` elements, a class-based selector
    that selects the same number of elements (including the relocated one) is preferred, so the
    whole list is recovered instead of only the fingerprinted first item.
    """
    el = elements[0]
    want = max(expected, len(elements))
    candidates = []
    if el.get("id") and want == 1:
        candidates.append(f"#{el.get('id')}")
    classes = (el.get("class") or "").split()
    if classes:
        candidates.append(el.tag + "".join(f".{c}" for c in classes))
    for css in candidates:
        try:
            matched = [m._root for m in page.css(css)]
        except Exception:  # noqa: S112 - class names that are not valid CSS identifiers
            continue
        if el in matched and len(matched) == want:
            return css, matched
    return str(Selector(root=el, url=page.url).generate_css_selector), elements


def _value(el: Selector, attribute: str | None) -> str | None:
    if attribute:
        v = el.attrib.get(attribute)
        return None if v is None else str(v)
    return " ".join(str(el.get_all_text(separator=" ")).split())


def _key(spec: dict[str, Any]) -> str:
    return f"css:{spec['css']}" if spec.get("css") else f"xpath:{spec['xpath']}"


def run_selectors(
    html: str, url: str | None, selectors: list[dict[str, Any]], adaptive: bool, min_score: float
) -> dict[str, Any]:
    page = Selector(html, url=url or "")
    store = FingerprintStore(site_key(url))
    saved = store.load()
    changed = False
    results: dict[str, Any] = {}
    for spec in selectors:
        name = spec.get("name")
        out: dict[str, Any] = {
            "values": [],
            "count": 0,
            "relocated": False,
            "score": None,
            "suggested_selector": None,
            "error": None,
        }
        results[name or f"selector_{len(results)}"] = out
        if not name or bool(spec.get("css")) == bool(spec.get("xpath")):
            out["error"] = error(
                "invalid_selector", "Each selector needs a name and exactly one of css or xpath"
            )
            continue
        try:
            found = page.css(spec["css"]) if spec.get("css") else page.xpath(spec["xpath"])
        except Exception as e:
            out["error"] = error("invalid_selector", f"{e.__class__.__name__}: {e}"[:300])
            continue
        elements = [m for m in found if isinstance(getattr(m, "_root", None), etree._Element)]
        if not elements and found:  # ::text, ::attr(), text(), @href select strings, not elements
            out["values"] = [str(v.get() if isinstance(v, Selector) else v) for v in found]
            out["count"] = len(out["values"])
            continue
        key = _key(spec)
        if elements:
            if adaptive:
                saved[key] = {**fingerprint(elements[0]._root), "count": len(elements)}
                changed = True
        elif adaptive and key in saved:
            roots, score = relocate(page._root, saved[key], min_score)
            out["score"] = score
            if roots:
                css, roots = suggest_selector(page, roots, saved[key].get("count", 1))
                elements = [Selector(root=r, url=page.url) for r in roots]
                out["relocated"] = True
                out["suggested_selector"] = css
            else:
                out["error"] = error(
                    "not_found",
                    f"Selector matched nothing; best relocation score {score} is below min_score {min_score}",
                )
        else:
            why = " (adaptive is off)" if not adaptive else "; no fingerprint is stored for it yet"
            out["error"] = error("not_found", "Selector matched nothing" + why)
        out["values"] = [_value(e, spec.get("attribute")) for e in elements]
        out["count"] = len(out["values"])
    if changed:
        store.save(saved)
    return results


async def extract(
    selectors: list[dict[str, Any]],
    url: str | None = None,
    html: str | None = None,
    adaptive: bool = True,
    min_score: float = 40,
    timeout: float = 30,
    respect_robots: bool = True,
) -> dict[str, Any]:
    try:
        if not selectors:
            raise WebquarryError("invalid_argument", "Pass at least one selector")
        if url:
            url = validate_url(url)
        if html is None:
            if not url:
                raise WebquarryError("invalid_argument", "Pass url, html, or both")
            async with http_session(timeout) as session:
                if respect_robots:
                    reason = await Robots(session).check(url)
                    if reason:
                        raise WebquarryError("robots_disallowed", reason)
                r = await get(session, url)
            html = _text(r)
            if r.status >= 400:
                raise WebquarryError("http_error", f"HTTP {r.status}")
        return {
            "url": url,
            "site": site_key(url),
            "results": run_selectors(html, url, selectors, adaptive, min_score),
            "error": None,
        }
    except WebquarryError as e:
        return {"url": url, "results": {}, "error": error(e.code, e.message)}
