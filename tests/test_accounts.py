"""Card checkout option, Sign in with Google (key recovery) and key rotation."""

from __future__ import annotations

import time

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient

from src.billing.metering import email_hash_for
from src.main import create_app
from src.services import build_services, get_services, set_services
from tests.conftest import FakeGateway
from tests.test_paypal import PAYPAL_ENV, FakePayPal, _settings, balance, webhook

CLIENT_ID = "123-test.apps.googleusercontent.com"


class FakeGoogle:
    """Google's tokeninfo endpoint: maps a token string to its claims."""

    def __init__(self) -> None:
        self.tokens: dict[str, dict] = {}

    def issue(self, email: str, **over) -> str:
        token = f"tok-{len(self.tokens)}-{email}"
        self.tokens[token] = {"aud": CLIENT_ID, "iss": "https://accounts.google.com", "email": email,
                              "email_verified": "true", "exp": str(int(time.time()) + 600), **over}
        return token

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "oauth2.googleapis.com"
            claims = self.tokens.get(request.url.params.get("id_token", ""))
            return httpx.Response(200, json=claims) if claims else httpx.Response(400, json={"error": "invalid_token"})
        return httpx.MockTransport(handle)


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


def make_client(tmp_path, google: FakeGoogle, paypal: FakePayPal, google_id: str = CLIENT_ID, trial: int = 25):
    settings = _settings(tmp_path, **PAYPAL_ENV, GOOGLE_CLIENT_ID=google_id)
    settings.free_trial_pages = trial
    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    gateway = FakeGateway()
    svc = build_services(settings, redis, llm=None, gateway=gateway, proof_verifier=gateway.verify_payment_intent,
                         paypal_transport=paypal.transport(), google_transport=google.transport())
    set_services(svc)
    return TestClient(create_app(svc))


@pytest.fixture
def client(tmp_path, google):
    paypal = FakePayPal()
    with make_client(tmp_path, google, paypal) as c:
        c.paypal = paypal
        yield c
    set_services(None)


def hdr(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def test_card_method_opens_the_card_form(client):
    key = client.post("/v1/keys", json={"email": "card@example.com"}).json()
    card = client.post("/v1/credits/paypal/order", json={"pages": 100, "method": "card"}, headers=hdr(key["api_key"]))
    assert card.status_code == 200, card.text
    assert card.json()["method"] == "card"
    assert client.paypal.orders[card.json()["order_id"]]["body"]["application_context"]["landing_page"] == "BILLING"
    pp = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=hdr(key["api_key"])).json()
    assert pp["method"] == "paypal"
    assert client.paypal.orders[pp["order_id"]]["body"]["application_context"]["landing_page"] == "LOGIN"
    bad = client.post("/v1/credits/paypal/order", json={"pages": 100, "method": "cash"}, headers=hdr(key["api_key"]))
    assert bad.status_code == 422
    # Only orders and captures: nothing in the request moves money out.
    assert all(c[1].startswith(("/v1/oauth2/token", "/v2/checkout/orders")) for c in client.paypal.calls)


def test_auth_config_is_public(client):
    assert client.get("/v1/auth/config").json() == {"google": {"enabled": True, "client_id": CLIENT_ID}}


def test_auth_config_off_without_client_id(tmp_path, google):
    with make_client(tmp_path, google, FakePayPal(), google_id="") as c:
        assert c.get("/v1/auth/config").json() == {"google": {"enabled": False, "client_id": None}}
        r = c.post("/v1/keys/google", json={"credential": google.issue("a@example.com")})
        assert r.status_code == 503
    set_services(None)


def test_google_first_signin_gives_trial_key(client, google):
    r = client.post("/v1/keys/google", json={"credential": google.issue("New@Example.com")})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["recovered"] is False and d["credits_pages"] == 25 and d["email"] == "new@example.com"
    assert client.get("/v1/usage", headers=hdr(d["api_key"])).status_code == 200
    # The same email can't then take a second free key by email.
    assert client.post("/v1/keys", json={"email": "new@example.com"}).status_code == 409


@pytest.mark.parametrize("over", [{"aud": "someone-else"}, {"iss": "evil.example"}, {"email_verified": "false"},
                                  {"exp": "1000"}])
def test_google_rejects_bad_tokens(client, google, over):
    r = client.post("/v1/keys/google", json={"credential": google.issue("x@example.com", **over)})
    assert r.status_code == 401
    assert client.post("/v1/keys/google", json={"credential": "not-a-real-google-token"}).status_code == 401


def test_google_recovers_lost_email_key_with_pages(client, google):
    first = client.post("/v1/keys", json={"email": "lost@example.com"}).json()
    order = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=hdr(first["api_key"])).json()
    client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=hdr(first["api_key"]))
    assert balance(client, {"headers": hdr(first["api_key"])}) == 125

    r = client.post("/v1/keys/google", json={"credential": google.issue("lost@example.com")})
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["recovered"] is True and new["credits_pages"] == 125 and new["api_key"] != first["api_key"]
    old = client.get("/v1/usage", headers=hdr(first["api_key"]))
    assert old.status_code == 403 and old.json()["error"]["code"] == "key_replaced"
    receipts = client.get("/v1/credits/purchases", headers=hdr(new["api_key"])).json()
    assert len(receipts["purchases"]) == 1
    # Recovering again replaces the newest key, not the old one.
    again = client.post("/v1/keys/google", json={"credential": google.issue("lost@example.com")}).json()
    assert again["credits_pages"] == 125
    assert client.get("/v1/usage", headers=hdr(new["api_key"])).status_code == 403


def test_payment_started_before_rotation_lands_on_new_key(client):
    first = client.post("/v1/keys", json={"email": "mid@example.com"}).json()
    order = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=hdr(first["api_key"])).json()
    rotated = client.post("/v1/keys/rotate", headers=hdr(first["api_key"])).json()
    cap = client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=hdr(rotated["api_key"]))
    assert cap.status_code == 200, cap.text
    assert cap.json()["credit_balance_pages"] == 125


def test_webhook_after_rotation_credits_new_key(client):
    first = client.post("/v1/keys", json={"email": "hook@example.com"}).json()
    order = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=hdr(first["api_key"])).json()
    rotated = client.post("/v1/keys/rotate", headers=hdr(first["api_key"])).json()
    assert webhook(client, client.paypal.capture_event(order["order_id"])).json() == {"result": "credited"}
    assert balance(client, {"headers": hdr(rotated["api_key"])}) == 125


def test_rotate_moves_pages_and_kills_old_key(client):
    first = client.post("/v1/keys", json={"email": "rot@example.com"}).json()
    r = client.post("/v1/keys/rotate", headers=hdr(first["api_key"]))
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["credits_pages"] == 25 and new["replaced_key_id"] == first["key_id"]
    assert client.post("/v1/keys/rotate", headers=hdr(first["api_key"])).status_code == 403
    assert balance(client, {"headers": hdr(new["api_key"])}) == 25


def test_old_signup_without_mapping_is_not_recoverable(client, google):
    redis = get_services().redis
    client.portal.call(redis.set, f"structura:signup:email:{email_hash_for('legacy@example.com')}", "1")
    r = client.post("/v1/keys/google", json={"credential": google.issue("legacy@example.com")})
    assert r.status_code == 409 and r.json()["error"]["code"] == "key_not_recoverable"
