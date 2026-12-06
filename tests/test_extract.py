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
    assert "css:#p1 .price" in json.loads(store.read_text())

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
