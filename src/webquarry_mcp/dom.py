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
_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\u2060\u180e\ufeff]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_CSS_ESCAPE = re.compile(r"\\([0-9a-fA-F]{1,6})\s?|\\(.)", re.DOTALL)
_CSS_STRING = re.compile(r"\"(?:[^\"\\]|\\.)*\"?|'(?:[^'\\]|\\.)*'?|/\*.*?(?:\*/|$)", re.DOTALL)
_ZERO = re.compile(r"^[+-]?(?:0+(?:\.0*)?|\.0+)(?:e[+-]?\d+)?[a-z%]*$")
_ZERO_HIDES = {"opacity", "font-size", "height", "width", "max-height", "max-width"}


class SelectorError(ValueError):
    pass


def parse(text: str) -> etree._Element:
    """Parse an HTML document. Comments and processing instructions are dropped."""
    try:
        # Bytes, so a document with an <?xml encoding=...?> declaration still parses.
        root = html.document_fromstring(text.encode("utf-8", "replace"), parser=_PARSER)
    except (etree.ParserError, ValueError):
        root = None
    return root if root is not None else html.document_fromstring("<html></html>")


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


def style_hides(style: str) -> bool:
    """True if an inline style hides the element (display:none, visibility:hidden, zero size/opacity)."""
    # Drop strings, url("...") contents and comments first, so a ';' or 'none' inside them is not read
    # as a declaration, and a comment separates tokens (no/**/ne is not none).
    style = _CSS_STRING.sub(" ", style.replace("\r\n", "\n").replace("\f", "\n"))
    for decl in style.split(";"):
        prop, sep, value = decl.partition(":")
        if not sep:
            continue
        prop = _decode_css(prop).strip().lower()
        value = _decode_css(value).lower().replace("!important", "").strip()
        if (prop, value) in (("display", "none"), ("visibility", "hidden"), ("visibility", "collapse")):
            return True
        if prop in _ZERO_HIDES and _ZERO.match(value):
            return True
    return False


def _hidden(el: etree._Element) -> bool:
    if el.tag == "template" or el.get("aria-hidden", "").strip().lower() == "true":
        return True
    if el.get("hidden") is not None:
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

    `sanitize` removes elements hidden by inline CSS, the `hidden` attribute or aria-hidden="true",
    zero-width and control characters. Comments are already gone at parse time. This reduces, but
    does not prevent, prompt injection: text hidden by external CSS still gets through.
    """
    root = copy.deepcopy(root)
    _drop(list(root.iter(*NOISE_TAGS)))
    if sanitize:
        _drop([el for el in root.iter() if isinstance(el.tag, str) and _hidden(el)])
        for el in root.iter():
            if el.text:
                el.text = _CONTROL.sub("", _ZERO_WIDTH.sub("", el.text))
            if el.tail:
                el.tail = _CONTROL.sub("", _ZERO_WIDTH.sub("", el.tail))
    return root


def to_html(el: etree._Element) -> str:
    return html.tostring(el, encoding="unicode")
