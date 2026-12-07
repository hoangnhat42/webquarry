"""CSS/XPath extraction with adaptive relocation.

The fingerprint fields and the similarity score follow the design of Scrapling's
adaptive feature (BSD-3-Clause, Copyright (c) 2024, Karim Shoair). This is an
independent implementation on lxml; fingerprints are stored as JSON in the user
data directory.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from difflib import SequenceMatcher
from itertools import islice
from typing import Any
from urllib.parse import urlsplit

from lxml import etree

from . import dom
from .fetch import (
    Robots,
    WebquarryError,
    _text,
    check_robots,
    error,
    finish,
    get,
    home,
    http_session,
    robots_on,
    validate_url,
)

MAX_SIBLINGS = 10  # per side; bounds the cost of a fingerprint so relocation stays linear
MAX_TEXT = 200


def fingerprint(el) -> dict[str, Any]:
    parent = el.getparent()
    before = [s.tag for s in islice(el.itersiblings(preceding=True), MAX_SIBLINGS) if isinstance(s.tag, str)]
    after = [s.tag for s in islice(el.itersiblings(), MAX_SIBLINGS) if isinstance(s.tag, str)]
    return {
        "tag": el.tag,
        "attributes": {k: v for k, v in el.attrib.items()},
        "text": (el.text or "").strip()[:MAX_TEXT],
        "path": [a.tag for a in reversed(list(el.iterancestors()))],
        "parent_name": parent.tag if parent is not None else None,
        "parent_attribs": dict(parent.attrib) if parent is not None else {},
        "parent_text": (parent.text or "").strip()[:MAX_TEXT] if parent is not None else "",
        "siblings": before[::-1] + after,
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
        score += _ratio(orig["siblings"][: 2 * MAX_SIBLINGS], cand["siblings"])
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


DYNAMIC_SEGMENT = re.compile(r"[^/]*\d[^/]*|[a-z0-9]+(?:-[a-z0-9]+){2,}", re.IGNORECASE)


def site_key(url: str | None) -> str:
    if not url:
        return "default"
    p = urlsplit(url)
    return (p.netloc or "default").lower().removeprefix("www.")


def page_template(url: str | None) -> str:
    """URL path with ids and slugs replaced by *, so /p/123 and /p/456 share fingerprints,
    while a product page and a blog page of the same site do not."""
    if not url:
        return "/"
    parts = [("*" if DYNAMIC_SEGMENT.fullmatch(seg) else seg) for seg in urlsplit(url).path.split("/") if seg]
    return "/" + "/".join(parts)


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


def suggest_selector(root, elements: list, expected: int) -> tuple[str, list]:
    """A short CSS selector for the relocated element, plus the elements it selects.

    When the original selector matched a list, a class-based selector that also selects the
    relocated element is preferred, so the whole list comes back: first one matching the old
    count exactly, otherwise any that selects several elements of the same tag.
    """
    el = elements[0]
    want = max(expected, len(elements))
    candidates = []
    if el.get("id") and want == 1:
        candidates.append(f"#{el.get('id')}")
    classes = (el.get("class") or "").split()
    if classes:
        candidates.append(el.tag + "".join(f".{c}" for c in classes))
    loose = None
    for css in candidates:
        try:
            matched = dom.css(root, css)
        except dom.SelectorError:
            continue  # class names that are not valid CSS identifiers
        if el in matched and len(matched) == want:
            return css, matched
        if el in matched and want > 1 and len(matched) > 1 and loose is None:
            loose = (css, matched)
    return loose or (dom.css_path(el), elements)


def _value(el, attribute: str | None) -> str | None:
    if attribute:
        return el.get(attribute)
    return dom.text(el)


def _select(root, spec: dict[str, Any]) -> list:
    return dom.css(root, spec["css"]) if spec.get("css") else dom.xpath(root, spec["xpath"])


def _keys(spec: dict[str, Any], url: str | None) -> tuple[str, str]:
    """Storage key for a selector on this page template, and the pre-0.3 key (selector only)."""
    legacy = f"css:{spec['css']}" if spec.get("css") else f"xpath:{spec['xpath']}"
    return f"{page_template(url)} {legacy}", legacy


def _valid(spec: dict[str, Any]) -> bool:
    return bool(spec.get("name")) and bool(spec.get("css")) != bool(spec.get("xpath"))


def _match(page, spec, url, saved, adaptive: bool, min_score: float) -> tuple[dict[str, Any], list, bool]:
    """Run one selector with adaptive relocation. Returns (result, elements, fingerprints_changed)."""
    out: dict[str, Any] = {
        "values": [], "count": 0, "relocated": False, "score": None,
        "suggested_selector": None, "warning": None, "error": None,
    }  # fmt: skip
    try:
        found = _select(page, spec)
    except dom.SelectorError as e:
        out["error"] = error("invalid_selector", str(e)[:300])
        return out, [], False
    elements = [m for m in found if isinstance(m, etree._Element)]
    if not elements and found:  # ::text, ::attr(), text(), @href, count() select values
        out["values"] = [str(v) for v in found]
        out["count"] = len(out["values"])
        return out, [], False
    key, legacy = _keys(spec, url)
    stored = saved.get(key) or saved.get(legacy)
    changed = False
    if elements:
        score = similarity(stored, fingerprint(elements[0])) if adaptive and stored else None
        if score is not None and score < min_score:
            # The selector still matches, but something that looks different: maybe the layout
            # changed and it now hits the wrong element. Keep the old fingerprint and say so.
            out["score"] = score
            out["warning"] = (
                f"The selector matched, but the element looks different from before (similarity {score}). "
                "Check the values; the stored fingerprint was kept."
            )
        elif adaptive:
            saved[key] = {**fingerprint(elements[0]), "count": len(elements)}
            changed = True
    elif adaptive and stored:
        roots, score = relocate(page, stored, min_score)
        out["score"] = score
        if roots:
            css, elements = suggest_selector(page, roots, stored.get("count", 1))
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
    return out, elements, changed


def run_selectors(
    html: str,
    url: str | None,
    selectors: list[dict[str, Any]],
    adaptive: bool,
    min_score: float,
    item_selector: str | None = None,
) -> dict[str, Any]:
    """Without item_selector: {name: result}. With it: {"items": [{name: value}], "item_selector": result};
    each field selector is then evaluated inside each item (use relative XPath such as .//span)."""
    page = dom.parse(html)
    store = FingerprintStore(site_key(url))
    saved = store.load()
    changed = False
    results: dict[str, Any] = {}
    bad = error("invalid_selector", "Each selector needs a name and exactly one of css or xpath")
    if item_selector:
        meta, items, changed = _match(
            page, {"name": "item", "css": item_selector}, url, saved, adaptive, min_score
        )
        meta.pop("values")
        records = []
        for item in items:
            record: dict[str, Any] = {}
            for spec in selectors:
                if not _valid(spec):
                    meta["error"] = bad
                    continue
                try:
                    found = _select(item, spec)
                except dom.SelectorError as e:
                    meta["error"] = error("invalid_selector", f"{spec.get('name')}: {e}"[:300])
                    continue
                first = found[0] if found else None
                record[spec["name"]] = (
                    _value(first, spec.get("attribute")) if isinstance(first, etree._Element)
                    else None if first is None else str(first)
                )  # fmt: skip
            records.append(record)
        results = {"items": records, "item_selector": meta}
    else:
        for spec in selectors:
            name = spec.get("name") or f"selector_{len(results)}"
            if not _valid(spec):
                results[name] = {"values": [], "count": 0, "error": bad}
                continue
            results[name], _, did_change = _match(page, spec, url, saved, adaptive, min_score)
            changed = changed or did_change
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
    item_selector: str | None = None,
    render: str = "http",
) -> dict[str, Any]:
    try:
        if not selectors:
            raise WebquarryError("invalid_argument", "Pass at least one selector")
        if render not in ("http", "browser"):
            raise WebquarryError("invalid_argument", "render must be 'http' or 'browser'")
        if url:
            url = validate_url(url)
        if html is None:
            if not url:
                raise WebquarryError("invalid_argument", "Pass url, html, or both")
            async with http_session(timeout) as session:
                robots = Robots(session) if robots_on(respect_robots) else None
                if robots:
                    await check_robots(robots, url)
                if render == "browser":
                    from .stealth import render_page

                    status, final_url, html, _, _ = await render_page(url, timeout)
                else:
                    r = await get(session, url)
                    status, final_url, html = r.status, r.url, _text(r)
                if robots:
                    await check_robots(robots, url, final_url)
            problem = finish({"status": status, "error": None}, html)["error"]
            if problem:
                raise WebquarryError(problem["code"], problem["message"])
        return {
            "url": url,
            "site": site_key(url),
            "results": run_selectors(html, url, selectors, adaptive, min_score, item_selector),
            "error": None,
        }
    except WebquarryError as e:
        return {"url": url, "results": {}, "error": error(e.code, e.message)}
