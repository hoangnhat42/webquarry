"""HTML parsing, CSS selection and AI-safety cleaning, on lxml and cssselect public APIs."""

from __future__ import annotations

import copy
import re
from functools import lru_cache

import cssselect
from lxml import etree, html

_PARSER = html.HTMLParser(encoding="utf-8", remove_comments=True, remove_pis=True, recover=True)
_TRANSLATOR = cssselect.HTMLTranslator()
_IDENT = re.compile(r"^-?[A-Za-z_][\w-]*$")

NOISE_TAGS = ("script", "style", "noscript", "svg", "template")
# Zero-width and invisible characters, bidi controls, invisible math operators and Unicode tag
# characters (U+E0000-E007F, used to smuggle hidden ASCII text).
_ZERO_WIDTH = re.compile(
    "[\u200b-\u200f\u2060-\u2064\u180e\ufeff\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]"
)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_CSS_ESCAPE = re.compile(r"\\([0-9a-fA-F]{1,6})\s?|\\(.)", re.DOTALL)
_CSS_STRING = re.compile(r"\"(?:[^\"\\]|\\.)*\"?|'(?:[^'\\]|\\.)*'?|/\*.*?(?:\*/|$)", re.DOTALL)
_ZERO = re.compile(r"^[+-]?(?:0+(?:\.0*)?|\.0+)(?:e[+-]?\d+)?[a-z%]*$")
_ZERO_HIDES = {"opacity", "font-size", "height", "width", "max-height", "max-width"}
_LENGTH = re.compile(r"^([+-]?\d*\.?\d+)(px|em|rem|%|pt|vw|vh)?$")
_OFFSCREEN_PROPS = {"left", "top", "right", "bottom", "text-indent", "margin-left", "margin-top"}
# Utility classes that hide content in common CSS frameworks (Bootstrap, Tailwind, WordPress).
HIDING_CLASSES = {
    "sr-only", "visually-hidden", "screen-reader-text", "hidden", "d-none", "invisible", "is-hidden",
}  # fmt: skip
MAIN_DROP = (
    "nav, header, footer, aside, [role=navigation], [role=banner], [role=contentinfo], [role=complementary]"
)


class SelectorError(ValueError):
    pass


def parse(text: str) -> etree._Element:
    """Parse an HTML document. Comments and processing instructions are dropped."""
    try:
        # Bytes, so a document with an <?xml encoding=...?> declaration still parses.
        root = html.document_fromstring(text.encode("utf-8", "replace"), parser=_PARSER)
    except (etree.ParserError, ValueError):
        root = None
    if root is None:
        return html.document_fromstring("<html></html>")
    for table in root.iter("table"):  # browsers wrap bare <tr> rows in <tbody>; do the same
        rows = [child for child in table if child.tag == "tr"]
        if rows:
            tbody = table.makeelement("tbody", {})
            table.insert(table.index(rows[0]), tbody)
            tbody.extend(rows)
    return root


@lru_cache(maxsize=256)
def css_to_xpath(css: str) -> str:
    """Translate CSS to XPath. Supports a trailing ::text or ::attr(name), as in Scrapy/parsel."""
    try:
        parts = []
        for sel in cssselect.parse(css):
            xpath = _TRANSLATOR.selector_to_xpath(sel)
            pseudo = sel.pseudo_element
            if pseudo == "text":
                xpath += "/text()"
            elif isinstance(pseudo, cssselect.parser.FunctionalPseudoElement) and pseudo.name == "attr":
                names = [a.value for a in pseudo.arguments if a.type in ("IDENT", "STRING")]
                if len(names) != 1:
                    raise SelectorError("::attr() takes exactly one attribute name")
                xpath += f"/@{names[0]}"
            elif pseudo:
                raise SelectorError(f"Unsupported pseudo-element ::{pseudo}")
            parts.append(xpath)
        return " | ".join(parts)
    except cssselect.SelectorError as e:
        raise SelectorError(f"Invalid CSS selector: {e}") from e


def xpath(root: etree._Element, expr: str) -> list:
    """Evaluate XPath; scalar results (count(), boolean()) come back as a one-item list."""
    try:
        result = root.xpath(expr)
    except etree.XPathError as e:
        raise SelectorError(f"Invalid XPath: {e}") from e
    return result if isinstance(result, list) else [result]


def css(root: etree._Element, selector: str) -> list:
    return xpath(root, css_to_xpath(selector))


def first(root: etree._Element, selector: str) -> str | None:
    found = css(root, selector)
    return str(found[0]) if found else None


def text(el: etree._Element) -> str:
    """Visible text of an element, whitespace collapsed (script/style content excluded)."""
    parts = el.xpath(".//text()[not(ancestor::script) and not(ancestor::style)]")
    return " ".join(" ".join(parts).split())


def css_path(el: etree._Element) -> str:
    """A CSS selector that uniquely locates `el`, anchored at the nearest ancestor with an id."""
    steps = []
    while el is not None and isinstance(el.tag, str):
        el_id = el.get("id")
        if el_id and _IDENT.match(el_id):
            steps.append(f"#{el_id}")
            break
        parent = el.getparent()
        step = el.tag
        if parent is not None:
            same = [s for s in parent if s.tag == el.tag]
            if len(same) > 1:
                step += f":nth-of-type({same.index(el) + 1})"
        steps.append(step)
        el = parent
    return " > ".join(reversed(steps))


def _decode_css(value: str) -> str:
    def unescape(m: re.Match) -> str:
        if m.group(1):
            code = int(m.group(1), 16)
            return chr(code) if 0 < code <= 0x10FFFF else "\ufffd"
        return m.group(2) if m.group(2) != "\n" else ""

    return _CSS_ESCAPE.sub(unescape, value)


def _declarations(style: str) -> dict[str, str]:
    # Drop strings, url("...") contents and comments first, so a ';' or 'none' inside them is not read
    # as a declaration, and a comment separates tokens (no/**/ne is not none).
    style = _CSS_STRING.sub(" ", style.replace("\r\n", "\n").replace("\f", "\n"))
    decls = {}
    for decl in style.split(";"):
        prop, sep, value = decl.partition(":")
        if sep:
            prop = _decode_css(prop).strip().lower()
            decls[prop] = " ".join(_decode_css(value).lower().replace("!important", "").split())
    return decls


def _length(value: str) -> tuple[float, str] | None:
    m = _LENGTH.match(value)
    return (float(m.group(1)), m.group(2) or "px") if m else None


def _declarations_hide(decls: dict[str, str]) -> bool:
    if decls.get("display") == "none" or decls.get("visibility") in ("hidden", "collapse"):
        return True
    for prop, value in decls.items():
        if prop in _ZERO_HIDES and _ZERO.match(value):
            return True
        if prop in _OFFSCREEN_PROPS and (n := _length(value)):  # pushed off screen
            num, unit = n
            if (unit == "px" and num <= -500) or (unit in ("em", "rem") and num <= -30) or num <= -100:
                return True
    size = _length(decls.get("font-size", ""))
    if size and size[1] == "px" and size[0] <= 1:
        return True
    if re.search(r"scale[xy]?\(\s*0(?:\.0*)?\s*[,)]", decls.get("transform", "")):
        return True
    clip = decls.get("clip", "") + decls.get("clip-path", "")
    if re.search(r"rect\(\s*0", clip) or re.search(r"inset\(\s*(?:[5-9]\d|100)%", clip) or "circle(0" in clip:
        return True
    tiny = [_length(decls.get(k, "")) for k in ("width", "height")]
    if decls.get("overflow") == "hidden" and any(t and t[1] == "px" and t[0] <= 1 for t in tiny):
        return True  # the "sr-only" pattern: 1px box with overflow hidden
    color, background = decls.get("color"), decls.get("background-color") or decls.get("background")
    return bool(color) and color == background  # text the same colour as its background


def style_hides(style: str) -> bool:
    """True if an inline style hides the element: display/visibility, zero size or opacity, tiny
    font, off-screen position, clipping, scale(0), or text coloured like its background."""
    return _declarations_hide(_declarations(style))


def _class_hides(el) -> bool:
    tokens = (el.get("class") or "").split()
    if not HIDING_CLASSES.intersection(tokens):
        return False
    # "hidden md:block" or "d-none d-md-block" is visible on larger screens: keep it.
    return not any(":" in t or (t.startswith("d-") and t != "d-none") for t in tokens)


def _stylesheet_selectors(root) -> list[str]:
    """Selectors that <style> blocks hide (outside @media rules). External stylesheets are not read."""
    selectors = []
    for style in root.iter("style"):
        css = re.sub(r"/\*.*?\*/", " ", style.text or "", flags=re.S)
        css = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", " ", css)
        for sel, body in re.findall(r"([^{}@]+)\{([^{}]*)\}", css):
            if _declarations_hide(_declarations(body)):
                selectors.extend(x.strip() for x in sel.split(",") if x.strip())
    return selectors


def _hidden(el: etree._Element) -> bool:
    if el.tag == "template" or el.get("aria-hidden", "").strip().lower() == "true":
        return True
    if el.get("hidden") is not None or _class_hides(el):
        return True
    style = el.get("style")
    return bool(style) and style_hides(style)


def _drop(elements: list) -> None:
    # Collect first, then drop: removing while iterating walks into the detached subtree.
    for el in elements:
        if el.getparent() is not None:
            el.drop_tree()


def clean(root: etree._Element, sanitize: bool) -> etree._Element:
    """Copy of the tree without noise tags; with `sanitize`, also without hidden content.

    `sanitize` removes elements hidden by inline CSS, by rules in <style> blocks, by common hiding
    classes (sr-only, d-none, ...), by the `hidden` attribute or aria-hidden="true", plus zero-width,
    bidi, tag and control characters. Comments are already gone at parse time. This reduces, but
    does not prevent, prompt injection: external stylesheets and scripts are not evaluated.
    """
    root = copy.deepcopy(root)
    hidden_by_stylesheet = _stylesheet_selectors(root) if sanitize else []
    _drop(list(root.iter(*NOISE_TAGS)))
    if sanitize:
        for sel in hidden_by_stylesheet:
            try:
                _drop(css(root, sel))
            except SelectorError:
                continue  # pseudo-classes such as :hover cannot be evaluated statically
        _drop([el for el in root.iter() if isinstance(el.tag, str) and _hidden(el)])
        for el in root.iter():
            if el.text:
                el.text = _CONTROL.sub("", _ZERO_WIDTH.sub("", el.text))
            if el.tail:
                el.tail = _CONTROL.sub("", _ZERO_WIDTH.sub("", el.tail))
    return root


# --- main content --------------------------------------------------------------------------
# Scoring for pages without <main> or <article>, after Mozilla's Readability: running text gives
# points to the elements around it, and id/class names raise or lower them.
TEXT_BLOCKS = ("p", "pre", "blockquote", "li", "td", "dd", "dt", "figcaption")
BLOCKISH = {
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt", "fieldset", "figcaption",
    "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "li", "main", "nav",
    "ol", "p", "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}  # fmt: skip
_POSITIVE_ID = re.compile(r"article|body|content|entry|main|page|post|text|blog|story", re.IGNORECASE)
_NEGATIVE_ID = re.compile(
    r"banner|combx|comment|com-|contact|foot|footer|masthead|media|meta|outbrain|promo|related|"
    r"scroll|shoutbox|sidebar|sponsor|shopping|tags|tool|widget",
    re.IGNORECASE,
)
# Words in an id or class name that mark boilerplate. They are matched as whole words ("site-nav",
# "mainMenu"), so "shareholders" is not taken for a share bar.
_NOISE_WORDS = frozenset(
    (
        "sidebar related promo sponsor sponsored advert ads advertisement share sharing social comment "
        "comments footer foot copyright banner nav navbar navigation menu submenu breadcrumb breadcrumbs"
    ).split()
)
_NAME_PARTS = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+")


def _named_like_noise(el: etree._Element) -> bool:
    for value in (el.get("id", ""), el.get("class", "")):
        if _NOISE_WORDS.intersection(p.lower() for p in _NAME_PARTS.findall(value)):
            return True
    return False


def _link_density(el: etree._Element) -> float:
    """Share of an element's text that sits inside links. Menus and link lists are close to 1."""
    n = len(text(el))
    return sum(len(text(a)) for a in el.iter("a")) / n if n else 0.0


def _text_scores(body: etree._Element) -> dict:
    """Points per element: each block of running text credits its parent fully, the grandparent
    with half, the great-grandparent with a quarter."""
    scores: dict = {}
    for el in body.iter(*TEXT_BLOCKS, "div"):
        # Text inside a menu, sidebar, banner or footer does not say where the article is.
        if any(a.tag in ("nav", "aside", "header", "footer") for a in el.iterancestors()):
            continue
        n = len(text(el))
        # A <div> counts only when it is a paragraph of its own: long text, no block elements inside.
        if n < 25 or (el.tag == "div" and (n < 80 or any(c.tag in BLOCKISH for c in el))):
            continue
        weight, node = 1.0, el.getparent()
        while node is not None and node is not body and weight >= 0.25:
            scores[node] = scores.get(node, 0.0) + n * weight
            weight, node = weight / 2, node.getparent()
    return scores


def _rank(scores: dict, node: etree._Element) -> float:
    name = f"{node.get('id', '')} {node.get('class', '')}"
    score = scores[node] * (1.5 if _POSITIVE_ID.search(name) else 1)
    return score * 0.3 if _NEGATIVE_ID.search(name) else score


def _drop_noise(el: etree._Element) -> None:
    """Drop named sidebars, related-link boxes, share buttons and the like, when they hold less than
    a quarter of the text: they are boilerplate inside the content container."""
    size = len(text(el))
    for node in css(el, "[id], [class]"):
        if node.getparent() is not None and _named_like_noise(node) and len(text(node)) <= 0.25 * size:
            _drop([node])


def _widen(best: etree._Element, body: etree._Element, scores: dict) -> etree._Element:
    """Move up to the surrounding wrapper so that what belongs with `best` is kept too: a title, a
    byline, intro paragraphs. The boilerplate next to it is dropped instead: named sidebars, menus
    (short text, mostly links) and small boxes of their own. A wrapper that holds more other text
    than half of `best` (a large unnamed sidebar) is not entered."""
    top_score = scores[best]
    for _ in range(3):
        parent = best.getparent()
        if parent is None or parent is body:
            break
        size, kept, boiler = len(text(best)), 0, []
        for s in parent:
            if s is best or not isinstance(s.tag, str):
                continue
            n = len(text(s))
            if _named_like_noise(s):
                boiler.append(s)
            elif n < 25:
                if _link_density(s) >= 0.5:
                    boiler.append(s)
                else:
                    kept += n
            elif s.tag not in ("p", "pre", "blockquote", "ul", "ol", "table", "figure") and (
                scores.get(s, 0) < 0.2 * top_score
            ):
                boiler.append(s)
            else:
                kept += n
        if kept > 0.5 * size:
            break
        _drop(boiler)
        best = parent
    return best


def _densest(body: etree._Element, total: int) -> etree._Element | None:
    """The element that holds most of the page's running text, or None when no element stands out
    (a page with almost no text, or whose text is spread over the whole body)."""
    scores = _text_scores(body)
    if not scores:
        return None
    best = _widen(max(scores, key=lambda node: _rank(scores, node)), body, scores)
    if best is body or len(text(best)) < 0.4 * total:
        return None
    return best


def _drop_chrome(el: etree._Element) -> None:
    """Drop navigation, banners, footers and sidebars. The <header> of an <article> stays: it holds
    the title and the byline."""
    for node in css(el, MAIN_DROP):
        if node.tag in ("header", "footer") and any(a.tag == "article" for a in node.iterancestors()):
            continue
        _drop([node])


def main_content(root: etree._Element) -> etree._Element:
    """The page's main content: <main>/[role=main], else a single <article>, else the element that
    holds most of the running text, else <body> without navigation, header, footer and sidebars.
    A candidate with less than a quarter of the page's text is not used."""
    body = root.find("body")
    body = body if body is not None else root
    total = len(text(body))
    candidates = css(body, "main, [role=main]") or (
        articles if len(articles := css(body, "article")) == 1 else []
    )
    if candidates and len(text(candidates[0])) >= 0.25 * total:
        chosen = candidates[0]
    else:
        densest = _densest(body, total)
        chosen = densest if densest is not None else body
    _drop_chrome(chosen)
    _drop_noise(chosen)
    return chosen


def to_html(el: etree._Element) -> str:
    return html.tostring(el, encoding="unicode")
