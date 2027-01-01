"""The pages: the free playground, copy-paste examples, the cost estimate, the mobile menu and a plain
message when PayPal refuses."""

from __future__ import annotations

import io
import json
import re
import zipfile

from src.guides import FILES, guides
from tests.test_upgrade_features import _public_hosts, env, receiver  # noqa: F401  (fixtures)


def test_home_page_has_playground_docs_and_mobile_menu(env):  # noqa: F811  (pytest fixture)
    _, client = env
    html = client.get("/", headers={"accept": "text/html"}).text
    for needle in ('id="playground"', 'id="pg-run"', "/v1/samples/", 'class="skip"', 'id="menu-btn"',
                   'data-tab="python"', 'data-tab="node"', 'data-tab="jobs"', 'id="est-docs"', "paypal_unavailable"):
        assert needle in html, needle
    assert "{PRICE_PER_PAGE}" not in html and "{FREE_TRIAL_PAGES}" not in html


def test_app_page_handles_a_paypal_refusal(env):  # noqa: F811  (pytest fixture)
    _, client = env
    html = client.get("/app").text
    assert "paypal_unavailable" in html and "/v1/credits/options" in html and 'class="skip"' in html


def test_phone_menu_and_empty_summary_stay_hidden(env):  # noqa: F811  (pytest fixture)
    _, client = env
    css = client.get("/site.css").text
    # ".top nav" sets display:flex, so the phone menu's own rule has to be at least as specific
    assert ".top .mnav { display:none; }" in css


def test_shared_look_and_tools_are_served_with_a_version(env):  # noqa: F811  (pytest fixture)
    _, client = env
    for name, kind in (("site.css", "text/css"), ("tools.js", "javascript"), ("menu.js", "javascript")):
        resp = client.get(f"/{name}")
        assert resp.status_code == 200 and kind in resp.headers["content-type"], name
    for path in ("/", "/app", "/trust", *guides()):
        page = client.get(path, headers={"accept": "text/html"}).text
        assert re.search(r'href="/site\.css\?v=[0-9a-f]+"', page), path
        assert "{PART:" not in page and "{ASSET:" not in page, path


def test_free_tools_open_with_an_example_on_the_page(env):  # noqa: F811  (pytest fixture)
    _, client = env
    for path, needle in (("/check-boq-for-errors", 'id="bt"'), ("/compare-supplier-quotes-excel", 'id="cq"'), ("/quantity-calculator", 'id="qt"')):
        page = client.get(path).text
        assert needle in page and re.search(r'src="/tools\.js\?v=', page), path


def test_search_engines_get_a_page_list_and_the_guide(env):  # noqa: F811  (pytest fixture)
    _, client = env
    robots = client.get("/robots.txt").text
    assert "Sitemap: " in robots and "Disallow: /v1/" in robots
    listing = client.get("/sitemap.xml")
    assert listing.headers["content-type"].startswith("application/xml")
    assert listing.text.count("<loc>") == 3 + len(guides()) and "/boq-pdf-to-excel</loc>" in listing.text
    for path in ("/", "/app", *guides(), "/trust"):
        page = client.get(path, headers={"accept": "text/html"}).text
        assert "noindex" not in page, path  # a page in the list must be allowed in search results
        assert 'rel="canonical"' in page and 'property="og:title"' in page and len(re.findall(r"<h1[ >]", re.sub(r"<script.*?</script>", "", page, flags=re.S))) == 1, path
        assert "{BASE_URL}" not in page and "{MIN_PAGES}" not in page and "{PRICE_PER_PAGE}" not in page, path


def test_hidden_buttons_really_are_hidden(env):  # noqa: F811  (pytest fixture)
    _, client = env
    for path in ("/", "/app"):  # ".btn" sets display, which would otherwise win over the hidden attribute
        assert "/site.css?v=" in client.get(path, headers={"accept": "text/html"}).text
    assert "[hidden] { display:none !important; }" in client.get("/site.css").text


def test_paypal_is_named_only_where_it_can_be_hidden(env):  # noqa: F811  (pytest fixture)
    """Until the page knows PayPal works, no visible sentence promises it."""
    _, client = env
    for path in ("/", "/app"):
        page = client.get(path, headers={"accept": "text/html"}).text
        body = page[page.index("<body"):]
        body = re.sub(r"<script.*?</script>", "", body, flags=re.S)
        body = re.sub(r'<(g|b|span) data-pay="paypal" hidden>.*?</\1>', "", body, flags=re.S)
        body = re.sub(r'<button[^>]*(?:pay-pp|buy-btn).*?</button>', "", body, flags=re.S)  # hidden by the script
        body = re.sub(r'<p[^>]*payfine.*?</p>', "", body, flags=re.S)  # rewritten by the script
        assert "PayPal" not in body, path
        assert 'data-pay="card"' in page and "showPayWords(!!pp)" in page
    assert "Stripe for cards" in client.get("/trust").text


def test_guides_are_complete_and_their_links_work(env):  # noqa: F811  (pytest fixture)
    _, client = env
    assert len(guides()) == 7
    titles = [g["title"] for g in guides().values()]
    assert len(set(titles)) == len(titles)
    for path, g in guides().items():
        page = client.get(path).text
        assert len(g["title"]) <= 60 and 70 <= len(g["desc"]) <= 165, path
        data = re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)
        assert data and len(json.loads(data.group(1))["mainEntity"]) == len(g["faq"]), path
        for link in set(re.findall(r'href="(/[^"#]*)', page)):
            if link not in ("/docs",):
                assert client.get(link, headers={"accept": "text/html"}).status_code == 200, (path, link)


def test_the_upload_box_comes_first_and_results_come_right_under_it(env):  # noqa: F811  (pytest fixture)
    _, client = env
    page = client.get("/app").text
    order = [page.index(x) for x in ('id="drop"', 'id="compare"', 'id="results"', 'id="tools"', 'id="signup"', 'id="buy"', 'class="appsteps"')]
    assert order == sorted(order)


def test_quote_calculator_page_and_shared_picture(env):  # noqa: F811  (pytest fixture)
    _, client = env
    page = client.get("/compare-supplier-quotes-excel").text
    for needle in ('id="cq"', "supplier-quote-comparison-template.xlsx", "BreadcrumbList", "<time datetime="):
        assert needle in page, needle
    assert "/v1/export/xlsx/compare" in client.get("/tools.js").text
    png = client.get("/share.png")
    assert png.headers["content-type"] == "image/png" and png.content[:4] == b"\x89PNG" and len(png.content) < 120_000
    for path in ("/", "/app", "/trust", *guides()):
        html = client.get(path, headers={"accept": "text/html"}).text
        assert re.search(r'property="og:image" content="http[^"{]*/share.png"', html), path
        assert html.count('name="twitter:card"') == 1, path
    assert "<lastmod>2027-" in client.get("/sitemap.xml").text


def test_templates_download_as_working_workbooks(env):  # noqa: F811  (pytest fixture)
    _, client = env
    for name in FILES:
        resp = client.get(f"/files/{name}")
        assert resp.status_code == 200 and name in resp.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(resp.content)) as book:
            sheets = [n for n in book.namelist() if n.startswith("xl/worksheets/sheet")]
            text = "".join(book.read(n).decode() for n in sheets)
        assert "<f" in text and "#REF!" not in text and "#VALUE!" not in text
    assert client.get("/files/../config.py").status_code == 404
    assert client.get("/files/secret.txt").status_code == 404
