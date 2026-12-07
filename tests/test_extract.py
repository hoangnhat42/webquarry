import json

import pytest

from webquarry_mcp.extract import extract

pytestmark = pytest.mark.anyio

OLD = """<html><body><div class="wrap">
<div class="product" id="p1"><h2 class="title">Laptop Pro</h2><span class="price">$999</span>
<a class="buy" href="/buy/1">Buy</a></div>
<div class="product" id="p2"><h2 class="title">Phone Max</h2><span class="price">$599</span>
<a class="buy" href="/buy/2">Buy</a></div>
</div></body></html>"""

# Redesign: wrapper added, ids dropped, classes renamed, prices changed; old selectors match nothing.
NEW = """<html><body><main><div class="grid">
<div class="card" data-id="p1"><h2 class="card-title">Laptop Pro</h2><span class="card-price">$1099</span>
<a class="cta" href="/buy/1">Buy</a></div>
<div class="card" data-id="p2"><h2 class="card-title">Phone Max</h2><span class="card-price">$549</span>
<a class="cta" href="/buy/2">Buy</a></div>
</div></main></body></html>"""

SELECTORS = [
    {"name": "first_price", "css": "#p1 .price"},
    {"name": "titles", "xpath": "//h2[@class='title']"},
    {"name": "buy_links", "css": "a.buy", "attribute": "href"},
]


async def test_css_xpath_attribute():
    r = await extract(SELECTORS, html=OLD, url="https://shop.test/list")
    res = r["results"]
    assert r["error"] is None and r["site"] == "shop.test"
    assert res["first_price"]["values"] == ["$999"]
    assert res["titles"]["values"] == ["Laptop Pro", "Phone Max"]
    assert res["buy_links"]["values"] == ["/buy/1", "/buy/2"]
    assert not any(v["relocated"] for v in res.values())


async def test_relocates_after_layout_change(webquarry_home):
    await extract(SELECTORS, html=OLD, url="https://shop.test/list")
    store = webquarry_home / "fingerprints" / "shop.test.json"
    assert "/list css:#p1 .price" in json.loads(store.read_text())

    r = await extract(SELECTORS, html=NEW, url="https://shop.test/list")
    price = r["results"]["first_price"]
    assert price["relocated"] is True
    assert price["values"] == ["$1099"]
    assert price["score"] >= 40
    assert price["suggested_selector"]
    # the suggested selector really selects the relocated element on the new page
    check = await extract([{"name": "x", "css": price["suggested_selector"]}], html=NEW, adaptive=False)
    assert check["results"]["x"]["values"][0] == "$1099"

    # lists come back whole, through a class selector that matches as many items as before
    title = r["results"]["titles"]
    assert title["relocated"] is True
    assert title["values"] == ["Laptop Pro", "Phone Max"]
    assert title["suggested_selector"] == "h2.card-title"
    link = r["results"]["buy_links"]
    assert link["relocated"] is True and link["values"] == ["/buy/1", "/buy/2"]


async def test_no_relocation_below_threshold():
    await extract([{"name": "price", "css": "#p1 .price"}], html=OLD, url="https://shop.test/")
    r = await extract(
        [{"name": "price", "css": "#p1 .price"}],
        html="<html><body><i>x</i></body></html>",
        url="https://shop.test/",
        min_score=90,
    )
    out = r["results"]["price"]
    assert out["relocated"] is False and out["values"] == []
    assert out["error"]["code"] == "not_found" and out["score"] < 90


async def test_adaptive_off_saves_nothing(webquarry_home):
    await extract(SELECTORS, html=OLD, url="https://shop.test/", adaptive=False)
    assert not (webquarry_home / "fingerprints").exists()
    r = await extract(SELECTORS, html=NEW, url="https://shop.test/", adaptive=False)
    assert r["results"]["first_price"]["error"]["code"] == "not_found"


async def test_sites_are_partitioned():
    await extract(SELECTORS, html=OLD, url="https://shop.test/")
    r = await extract(SELECTORS, html=NEW, url="https://other.test/")
    assert r["results"]["first_price"]["relocated"] is False


async def test_text_pseudo_and_errors():
    r = await extract(
        [
            {"name": "t", "css": "#p1 .title::text"},
            {"name": "bad", "css": "div[["},
            {"name": "both", "css": "a", "xpath": "//a"},
        ],
        html=OLD,
    )
    assert r["results"]["t"]["values"] == ["Laptop Pro"]
    assert r["results"]["bad"]["error"]["code"] == "invalid_selector"
    assert r["results"]["both"]["error"]["code"] == "invalid_selector"
    assert (await extract([], html=OLD))["error"]["code"] == "invalid_argument"
    assert (await extract(SELECTORS))["error"]["code"] == "invalid_argument"


async def test_extract_from_url_respects_robots(site):
    site.add("/robots.txt", "User-agent: *\nDisallow: /no\n", ctype="text/plain")
    site.add("/yes", OLD)
    site.add("/no", OLD)
    ok = await extract(SELECTORS, url=site.url("/yes"))
    assert ok["results"]["first_price"]["values"] == ["$999"]
    blocked = await extract(SELECTORS, url=site.url("/no"))
    assert blocked["error"]["code"] == "robots_disallowed"
    assert "/no" not in site.hits


HEAVY = NEW.replace('<span class="card-price">', '<p class="cost">').replace("</span>", "</p>")


async def test_min_score_knob_for_heavier_redesigns():
    spec = [{"name": "price", "css": "#p1 .price"}]
    await extract(spec, html=OLD, url="https://shop.test/")
    strict = await extract(spec, html=HEAVY, url="https://shop.test/", min_score=80)
    assert strict["results"]["price"]["relocated"] is False
    default = await extract(spec, html=HEAVY, url="https://shop.test/")
    assert default["results"]["price"]["values"] == ["$1099"]


async def test_relocation_scales_linearly_on_flat_pages():
    import time

    from webquarry_mcp import dom
    from webquarry_mcp.extract import fingerprint, relocate

    html = "<body>" + "".join(
        f'<div class="c{i % 50}"><span id="s{i}">item {i}</span></div>' for i in range(20000)
    )
    root = dom.parse(html + "</body>")
    fp = fingerprint(dom.css(root, "#s5")[0])
    t = time.monotonic()
    relocate(root, fp, 40)
    assert time.monotonic() - t < 5  # was 15 s before siblings were capped


async def test_fingerprints_are_kept_per_page_type(webquarry_home):
    product = '<div class="info"><h1 class="t">Phone</h1></div>'
    blog = '<article><h1 class="headline">Post</h1></article>'
    sel = [{"name": "title", "css": "h1"}]
    await extract(sel, html=product, url="https://s.test/product/123")
    await extract(sel, html=blog, url="https://s.test/blog/my-first-post")
    keys = json.loads((webquarry_home / "fingerprints" / "s.test.json").read_text())
    assert {"/product/* css:h1", "/blog/* css:h1"} <= set(keys)
    # another product page uses the product fingerprint
    r = await extract(
        sel, html='<div class="info"><h2 class="t">Tablet</h2></div>', url="https://s.test/product/9"
    )
    assert r["results"]["title"]["relocated"] and r["results"]["title"]["values"] == ["Tablet"]


async def test_warns_when_selector_now_hits_a_different_element(webquarry_home):
    sel = [{"name": "price", "css": ".price"}]
    await extract(sel, html='<div class="item"><span class="price">$5</span></div>', url="https://w.test/p")
    changed = '<header><div class="price banner big">SALE TODAY ONLY ON EVERYTHING</div></header>'
    r = (await extract(sel, html=changed, url="https://w.test/p"))["results"]["price"]
    assert r["warning"] and r["values"] == ["SALE TODAY ONLY ON EVERYTHING"]
    stored = json.loads((webquarry_home / "fingerprints" / "w.test.json").read_text())
    assert stored["/p css:.price"]["text"] == "$5"  # not overwritten


async def test_item_selector_returns_records():
    html = """<div class="card"><h3>A</h3><span class="price">$1</span><a href="/a">go</a></div>
    <div class="card"><h3>B</h3><a href="/b">go</a></div>"""
    sel = [
        {"name": "name", "css": "h3"},
        {"name": "price", "css": ".price"},
        {"name": "link", "css": "a", "attribute": "href"},
    ]
    r = await extract(sel, html=html, item_selector=".card")
    assert r["results"]["items"] == [
        {"name": "A", "price": "$1", "link": "/a"},
        {"name": "B", "price": None, "link": "/b"},
    ]
    assert r["results"]["item_selector"]["count"] == 2


async def test_list_recovered_when_item_count_changed(webquarry_home):
    sel = [{"name": "titles", "css": "ul.old li"}]
    await extract(
        sel, html="<ul class='old'><li class='it'>1</li><li class='it'>2</li></ul>", url="https://l.test/x"
    )
    new = "<ol class='new'><li class='it'>1</li><li class='it'>2</li><li class='it'>3</li></ol>"
    r = (await extract(sel, html=new, url="https://l.test/x"))["results"]["titles"]
    assert r["relocated"] and r["values"] == ["1", "2", "3"] and r["suggested_selector"] == "li.it"


async def test_extract_reports_blocked(site):
    site.add("/", "<p>denied</p>", status=403)
    r = await extract([{"name": "p", "css": "p"}], url=site.url("/"), respect_robots=False)
    assert r["error"]["code"] == "blocked"
