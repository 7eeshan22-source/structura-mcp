"""Buying pages without an email, and the wording of the first screen."""

from __future__ import annotations

import re

from src.services import set_services
from tests.test_upgrade_features import EnabledGateway, _make


def test_a_key_made_at_checkout_is_empty_and_can_pay(tmp_path):
    _, client = _make(tmp_path, gateway=EnabledGateway())
    with client:
        made = client.post("/v1/keys/buyer")
        assert made.status_code == 200, made.text
        body = made.json()
        assert body["api_key"].startswith("sk_struct_") and body["credits_pages"] == 0
        headers = {"Authorization": f"Bearer {body['api_key']}"}
        pay = client.post("/v1/credits/checkout", json={"pages": 100}, headers=headers)
        assert pay.status_code == 200 and pay.json()["amount_usd"] == 8.0  # 100 pages at the test price
        assert client.get("/v1/usage", headers=headers).status_code == 200
    set_services(None)


def test_keys_made_at_checkout_are_limited_per_day(tmp_path):
    _, client = _make(tmp_path, gateway=EnabledGateway(), STRUCTURA_BUYER_KEYS_PER_IP_PER_DAY="2")
    with client:
        assert [client.post("/v1/keys/buyer").status_code for _ in range(3)] == [200, 200, 429]
        # The email sign-up has its own limit, so a buyer never uses up someone's free key.
        assert client.post("/v1/keys", json={"email": "someone@example.com"}).status_code == 200
    set_services(None)


def test_pages_offer_the_free_read_first(tmp_path):
    _, client = _make(tmp_path, gateway=EnabledGateway())
    with client:
        home = client.get("/", headers={"accept": "text/html"}).text
        assert "Read my file free" in home and "Leave empty to buy without signing up" in home
        assert len(re.findall(r"<h1[ >]", home)) == 1 and len(re.search(r"<title>(.*?)</title>", home).group(1)) <= 75
        for path in ("/boq-pdf-to-excel", "/check-boq-for-errors", "/compare-supplier-quotes-excel"):
            page = client.get(path, headers={"accept": "text/html"}).text
            assert 'class="cta"' in page and "Read a file free" in page, path
        done = client.get("/v1/credits/success", headers={"accept": "text/html"}).text
        assert "/app" in done and "Read your files" in done
    set_services(None)
