import pytest

from webquarry_mcp import dom


def test_css_pseudo_elements_and_groups():
    root = dom.parse('<p class="a">one <b>x</b></p><p>two</p><a href="/h">link</a>')
    assert dom.css(root, "p.a::text") == ["one "]
    assert dom.css(root, "a::attr(href)") == ["/h"]
    assert [str(t) for t in dom.css(root, "p.a::text, a::text")] == ["one ", "link"]
    assert [e.tag for e in dom.css(root, "p")] == ["p", "p"]
    with pytest.raises(dom.SelectorError):
        dom.css(root, "p::before")
    with pytest.raises(dom.SelectorError):
        dom.css(root, "p[")
    with pytest.raises(dom.SelectorError):
        dom.xpath(root, "//p[")
    assert dom.xpath(root, "count(//p)") == [2.0]


@pytest.mark.parametrize(
    "style",
    [
        "display:none",
        "DISPLAY : NONE !important",
        "visibility:hidden",
        "opacity:0",
        "font-size:0px",
        "height:0;overflow:hidden",
        "color:red; display: n\\one",  # CSS escape
        "display:\\6e one",  # hex escape
        "max-width:.0em",
    ],
)
def test_style_hides(style):
    assert dom.style_hides(style)


@pytest.mark.parametrize(
    "style",
    [
        "opacity:0.95",
        "line-height:0",
        "display:block",
        'background:url("x;display:none")',
        "content:'display:none'",
        "display:no/**/ne",
        "",
    ],
)
def test_style_does_not_hide(style):
    assert not dom.style_hides(style)


def test_clean_removes_noise_and_hidden_content():
    root = dom.parse(
        "<body><p>keep​</p><script>x()</script><svg><text>s</text></svg>"
        '<div hidden>h1</div><p aria-hidden="true">h2</p><slot hidden>h3</slot>'
        "<template>h4</template><!-- c --><p style='opacity:0'>h5</p></body>"
    )
    out = dom.to_html(dom.clean(root, sanitize=True))
    assert "keep" in out and "​" not in out
    for bad in ("x()", "<svg", "h1", "h2", "h3", "h4", "<!--", "h5"):
        assert bad not in out
    loose = dom.to_html(dom.clean(root, sanitize=False))
    assert "h1" in loose and "x()" not in loose


def test_css_path_is_unique():
    root = dom.parse(
        '<div id="main"><ul><li>a</li><li>b</li></ul><ul><li>c</li><li><span>d</span></li></ul></div>'
    )
    target = dom.css(root, "span")[0]
    path = dom.css_path(target)
    assert path.startswith("#main > ")
    assert dom.css(root, path) == [target]


def test_parse_edge_cases():
    xhtml = '<?xml version="1.0" encoding="utf-8"?><html><body><p>ok</p></body></html>'
    assert dom.text(dom.parse(xhtml)) == "ok"
    assert dom.parse("").tag == "html"
    assert dom.text(dom.parse("<p>a<script>b</script><style>c</style> d</p>")) == "a d"


@pytest.mark.parametrize(
    "style",
    [
        "position:absolute;left:-9999px",
        "text-indent:-9999px",
        "color:#fff;background-color:#fff",
        "font-size:1px",
        "clip-path:inset(50%)",
        "clip:rect(0 0 0 0)",
        "transform:scale(0)",
        "width:1px;height:1px;overflow:hidden",
    ],
)
def test_style_hides_more_tricks(style):
    assert dom.style_hides(style)


@pytest.mark.parametrize(
    "style", ["left:-10px", "font-size:12px", "color:#fff;background:#000", "transform:scale(0.9)"]
)
def test_style_keeps_visible_text(style):
    assert not dom.style_hides(style)


def test_clean_uses_style_blocks_classes_and_strips_invisible_characters():
    root = dom.parse(
        "<style>.x, #y {display:none} .h:hover{display:none} @media print{.p{display:none}}</style><body>"
        '<p class="x">A</p><p id="y">B</p><p class="p">print-only rule</p><p class="h">hover rule</p>'
        '<p class="sr-only">C</p><p class="d-none">D</p><p class="hidden md:block">wide screens</p>'
        "<p>tag\U000e0041\U000e0042 bidi‮ok</p></body>"
    )
    out = dom.text(dom.clean(root, sanitize=True))
    for gone in ("A", "B", "C", "D", "\U000e0041", "‮"):
        assert gone not in out.split() and gone not in out
    for kept in ("print-only rule", "hover rule", "wide screens", "tag", "bidiok"):
        assert kept in out


def test_main_content_falls_back_when_main_is_tiny():
    root = dom.parse("<body><nav>N</nav><main>x</main><p>" + "real content " * 20 + "</p></body>")
    picked = dom.text(dom.main_content(root))
    assert "real content" in picked and "N" not in picked.split()


def test_bare_table_rows_get_tbody():
    root = dom.parse(
        "<table><thead><tr><th>h</th></tr></thead><tr><td>1</td></tr><tr><td>2</td></tr></table>"
    )
    assert len(dom.css(root, "table > tbody > tr")) == 2 and len(dom.css(root, "thead > tr")) == 1
