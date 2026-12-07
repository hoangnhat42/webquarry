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


PARAGRAPHS = "".join(
    f"<p>This is paragraph {i} of the real article body, long enough to count as running text.</p>"
    for i in range(12)
)
MENU = '<div class="topbar"><a href="/">Home</a> <a href="/a">About</a> <a href="/b">Blog</a></div>'


def main_text(html: str) -> str:
    return dom.text(dom.main_content(dom.parse(html)))


def test_main_content_finds_the_text_on_a_page_without_semantic_tags():
    """No <main> or <article>: the element with most of the running text wins. Menus, small side
    boxes and footers next to it are dropped."""
    page = (
        f"<body><div id='page'>{MENU}<div class='wrap'><div class='col-left'>{PARAGRAPHS}</div>"
        '<div class="col-right"><p>' + "Related teaser text " * 6 + "</p></div></div>"
        "<div class='foot'>Copyright</div></div></body>"
    )
    picked = main_text(page)
    assert picked.count("paragraph") == 12
    assert not any(noise in picked for noise in ("Home", "Related", "Copyright"))


def test_main_content_keeps_the_title_and_byline_beside_the_text():
    page = (
        "<body><div class='wrap'><h1>Page title</h1><div class='meta'>By Alice</div>"
        f"<div class='entry'>{PARAGRAPHS}</div></div></body>"
    )
    picked = main_text(page)
    assert "Page title" in picked and "By Alice" in picked and picked.count("paragraph") == 12


def test_main_content_leaves_a_named_sidebar_out():
    page = (
        f"<body><div id='page'>{MENU}<div id='content'>{PARAGRAPHS}</div>"
        f"<div id='sidebar'>{PARAGRAPHS}</div></div></body>"
    )
    assert main_text(page).count("paragraph") == 12


def test_main_content_keeps_the_header_of_an_article():
    root = dom.parse(
        f"<body><main><article><header><h1>My Title</h1><p>By Alice</p></header>{PARAGRAPHS}</article>"
        "<nav>MENU</nav></main></body>"
    )
    picked = dom.text(dom.main_content(root))
    assert "My Title" in picked and "By Alice" in picked and "MENU" not in picked


def test_main_content_cuts_nothing_when_the_text_is_spread_over_the_body():
    picked = main_text(f"<body>{PARAGRAPHS}<p>A last loose sentence.</p></body>")
    assert picked.count("paragraph") == 12 and "A last loose sentence." in picked


def test_noise_names_match_whole_words_only():
    """A class is boilerplate by its whole words: "site-nav" and "mainMenu" are, "shareholders" is not."""
    root = dom.parse(
        '<body><div id="site-nav"></div><div class="mainMenu"></div><p class="shareholders"></p></body>'
    )
    yes, yes2, no = root.iter("div", "div", "p")
    assert dom._named_like_noise(yes) and dom._named_like_noise(yes2)
    assert not dom._named_like_noise(no)
