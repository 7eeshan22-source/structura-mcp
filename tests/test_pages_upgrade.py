"""The pages: the free playground, copy-paste examples, the cost estimate, the mobile menu and a plain
message when PayPal refuses."""

from __future__ import annotations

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
    page = client.get("/", headers={"accept": "text/html"}).text
    # ".nav nav" sets display:flex, so the phone menu's own rule has to be at least as specific
    assert ".nav .mnav { display:none; }" in page
    assert ".pg-sum[hidden] { display:none; }" in page


def test_search_engines_get_a_page_list_and_the_guide(env):  # noqa: F811  (pytest fixture)
    _, client = env
    robots = client.get("/robots.txt").text
    assert "Sitemap: " in robots and "Disallow: /v1/" in robots
    listing = client.get("/sitemap.xml")
    assert listing.headers["content-type"].startswith("application/xml")
    assert listing.text.count("<loc>") == 3 and "/boq-pdf-to-excel</loc>" in listing.text
    for path in ("/", "/boq-pdf-to-excel", "/trust"):
        page = client.get(path, headers={"accept": "text/html"}).text
        assert 'rel="canonical"' in page and 'property="og:title"' in page and page.count("<h1") == 1, path
        assert "{BASE_URL}" not in page and "{MIN_PAGES}" not in page and "{PRICE_PER_PAGE}" not in page, path


def test_hidden_buttons_really_are_hidden(env):  # noqa: F811  (pytest fixture)
    _, client = env
    for path in ("/", "/app"):  # ".btn" sets display, which would otherwise win over the hidden attribute
        assert "[hidden] { display:none !important; }" in client.get(path, headers={"accept": "text/html"}).text
