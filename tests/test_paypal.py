"""PayPal checkout for prepaid page credits, against a fake PayPal API (httpx.MockTransport, no network)."""

from __future__ import annotations

import json
from typing import Any

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient

from src.billing.paypal import amount_value
from src.config import Settings
from src.main import create_app
from src.services import build_services, set_services
from tests.conftest import FakeGateway

API = "https://paypal.test"
ADMIN = {"X-Admin-Token": "admin-secret"}


class FakePayPal:
    """Just enough of PayPal's REST API: OAuth, orders, capture and webhook signature checks."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.request_ids: list[str] = []
        self.token_calls = 0
        self.verify_ok = True
        self.verify_bodies: list[bytes] = []
        self.capture_amount: dict[str, str] | None = None  # override the captured amount
        self.capture_status = "COMPLETED"
        self.already_captured = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        if path == "/v1/oauth2/token":
            assert request.headers["authorization"].startswith("Basic ")
            self.token_calls += 1
            return httpx.Response(200, json={"access_token": "A21-test-token", "expires_in": 32000})
        assert request.headers.get("authorization") == "Bearer A21-test-token"
        if "paypal-request-id" in request.headers:
            self.request_ids.append(request.headers["paypal-request-id"])
        if path == "/v2/checkout/orders" and method == "POST":
            body = json.loads(request.content)
            order_id = f"ORDER{len(self.orders) + 1:04d}"
            self.orders[order_id] = {"body": body, "captured": False}
            return httpx.Response(201, json={"id": order_id, "status": "CREATED", "links": [
                {"rel": "self", "href": f"{API}/v2/checkout/orders/{order_id}"},
                {"rel": "approve", "href": f"https://www.sandbox.paypal.test/checkoutnow?token={order_id}"},
            ]})
        if path.startswith("/v2/checkout/orders/"):
            order_id = path.split("/")[4]
            order = self.orders.get(order_id)
            if order is None:
                return httpx.Response(404, json={"name": "RESOURCE_NOT_FOUND"})
            if path.endswith("/capture"):
                if order["captured"] or self.already_captured:
                    order["captured"] = True
                    return httpx.Response(422, json={"name": "UNPROCESSABLE_ENTITY",
                                                     "details": [{"issue": "ORDER_ALREADY_CAPTURED"}]})
                order["captured"] = True
                return httpx.Response(201, json=self._order_view(order_id))
            return httpx.Response(200, json=self._order_view(order_id))
        if path == "/v1/notifications/verify-webhook-signature":
            self.verify_bodies.append(request.content)
            json.loads(request.content)  # must be valid JSON with the event spliced in
            return httpx.Response(200, json={"verification_status": "SUCCESS" if self.verify_ok else "FAILURE"})
        return httpx.Response(404, json={"name": "NOT_FOUND"})

    def _order_view(self, order_id: str) -> dict[str, Any]:
        unit = self.orders[order_id]["body"]["purchase_units"][0]
        return {"id": order_id, "status": "COMPLETED", "purchase_units": [{
            "reference_id": unit["reference_id"],
            "payments": {"captures": [{"id": f"CAP-{order_id}", "status": self.capture_status,
                                       "amount": self.capture_amount or unit["amount"]}]},
        }]}

    def capture_event(self, order_id: str, value: str | None = None) -> dict[str, Any]:
        amount = self.orders[order_id]["body"]["purchase_units"][0]["amount"]
        return {"id": f"WH-{order_id}", "event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {
            "id": f"CAP-{order_id}", "status": "COMPLETED",
            "amount": {"currency_code": amount["currency_code"], "value": value or amount["value"]},
            "supplementary_data": {"related_ids": {"order_id": order_id}},
        }}


def _settings(tmp_path, **paypal: str) -> Settings:
    return Settings(
        STRUCTURA_ADMIN_TOKEN="admin-secret",
        STRUCTURA_FAILURE_LOG=str(tmp_path / "failed.jsonl"),
        STRUCTURA_PUBLIC_BASE_URL="https://structura.test",
        STRIPE_WEBHOOK_SECRET="whsec_test",
        STRUCTURA_PRICE_PER_PAGE_USD=0.08,
        STRUCTURA_FREE_TRIAL_PAGES=0,
        **paypal,
    )


PAYPAL_ENV = {"PAYPAL_CLIENT_ID": "test-client-id", "PAYPAL_CLIENT_SECRET": "test-client-secret",
              "PAYPAL_WEBHOOK_ID": "WH-ID-1", "PAYPAL_ENV": "sandbox", "PAYPAL_API_BASE": API}


@pytest.fixture
def paypal() -> FakePayPal:
    return FakePayPal()


def _client(tmp_path, paypal: FakePayPal, env: dict[str, str] | None = None):
    settings = _settings(tmp_path, **(PAYPAL_ENV if env is None else env))
    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    gateway = FakeGateway()
    svc = build_services(settings, redis, llm=None, gateway=gateway, proof_verifier=gateway.verify_payment_intent,
                         paypal_transport=paypal.transport())
    set_services(svc)
    return TestClient(create_app(svc))


@pytest.fixture
def client(tmp_path, paypal):
    with _client(tmp_path, paypal) as c:
        yield c
    set_services(None)


def new_key(client: TestClient, credits: int = 0) -> dict:
    resp = client.post("/admin/keys", json={"customer": "acme", "credits": credits}, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    key = resp.json()
    key["headers"] = {"Authorization": f"Bearer {key['api_key']}"}
    return key


def balance(client: TestClient, key: dict) -> int:
    return client.get("/v1/usage", headers=key["headers"]).json()["credit_balance_pages"]


def webhook(client: TestClient, event: dict[str, Any]):
    return client.post("/billing/paypal/webhook", content=json.dumps(event).encode(), headers={
        "Content-Type": "application/json", "PAYPAL-TRANSMISSION-ID": "t-1", "PAYPAL-TRANSMISSION-TIME": "2026-12-12T00:00:00Z",
        "PAYPAL-TRANSMISSION-SIG": "sig", "PAYPAL-CERT-URL": "https://api.sandbox.paypal.test/cert", "PAYPAL-AUTH-ALGO": "SHA256withRSA",
    })


def test_amount_value_rounds_to_two_decimals():
    assert amount_value(500, 0.08) == "40.00"
    assert amount_value(10, 0.08) == "0.80"
    assert amount_value(3, 0.125) == "0.38"
    assert amount_value(7, 0.1) == "0.70"


def test_config_requires_key_and_exposes_only_public_id(client):
    assert client.get("/v1/credits/paypal/config").status_code == 401
    key = new_key(client)
    cfg = client.get("/v1/credits/paypal/config", headers=key["headers"]).json()
    assert cfg == {"enabled": True, "client_id": "test-client-id", "sandbox": True, "currency": "USD",
                   "price_per_page_usd": 0.08, "min_pages": 100, "max_pages": 100_000}
    assert "test-client-secret" not in json.dumps(cfg)


def test_order_then_capture_credits_once(client, paypal):
    key = new_key(client, credits=5)
    resp = client.post("/v1/credits/paypal/order", json={"pages": 500}, headers=key["headers"])
    assert resp.status_code == 200, resp.text
    order = resp.json()
    assert order["amount_usd"] == "40.00" and order["pages"] == 500
    assert order["approve_url"].endswith(order["order_id"])
    sent = paypal.orders[order["order_id"]]["body"]
    assert sent["intent"] == "CAPTURE"
    assert sent["purchase_units"][0]["amount"] == {"currency_code": "USD", "value": "40.00"}
    assert sent["purchase_units"][0]["custom_id"] == key["key_id"]
    assert paypal.request_ids  # PayPal-Request-Id idempotency header on order creation

    first = client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=key["headers"])
    assert first.status_code == 200, first.text
    assert first.json() == {"status": "credited", "order_id": order["order_id"], "pages_added": 500,
                            "credit_balance_pages": 505}
    assert f"cap-{order['order_id']}" in paypal.request_ids

    again = client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=key["headers"])
    assert again.json()["status"] == "already_credited" and again.json()["pages_added"] == 0
    # The webhook for the same capture arriving later doesn't credit again either.
    assert webhook(client, paypal.capture_event(order["order_id"])).json() == {"result": "already_credited"}
    assert balance(client, key) == 505
    assert paypal.token_calls == 1  # OAuth token is cached
    receipts = client.get("/v1/credits/purchases", headers=key["headers"]).json()
    assert len(receipts["purchases"]) == 1  # one receipt, even after the repeat capture and webhook
    assert {k: receipts["purchases"][0][k] for k in ("provider", "order_id", "pages", "amount", "currency")} == {
        "provider": "paypal", "order_id": order["order_id"], "pages": 500, "amount": "40.00", "currency": "USD"}
    assert receipts["credit_balance_pages"] == 505


def test_capture_by_another_key_is_404(client):
    owner, other = new_key(client), new_key(client)
    order = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=owner["headers"]).json()
    resp = client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=other["headers"])
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    unknown = client.post("/v1/credits/paypal/capture", json={"order_id": "NOPE"}, headers=owner["headers"])
    assert unknown.status_code == 404
    assert balance(client, owner) == 0 and balance(client, other) == 0


def test_amount_mismatch_is_not_credited(client, paypal):
    key = new_key(client)
    order = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=key["headers"]).json()
    paypal.capture_amount = {"currency_code": "USD", "value": "0.01"}
    resp = client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=key["headers"])
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "payment_amount_mismatch"
    assert balance(client, key) == 0
    # A webhook with the wrong currency is refused too.
    event = paypal.capture_event(order["order_id"])
    event["resource"]["amount"]["currency_code"] = "EUR"
    assert webhook(client, event).json() == {"result": "payment_amount_mismatch"}
    assert balance(client, key) == 0


def test_already_captured_reads_the_order(client, paypal):
    key = new_key(client)
    order = client.post("/v1/credits/paypal/order", json={"pages": 250}, headers=key["headers"]).json()
    paypal.already_captured = True  # e.g. captured from another tab before our call
    resp = client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=key["headers"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "credited" and resp.json()["pages_added"] == 250
    assert ("GET", f"/v2/checkout/orders/{order['order_id']}") in paypal.calls
    assert balance(client, key) == 250


def test_pending_and_failed_captures_add_nothing(client, paypal):
    key = new_key(client)
    order = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=key["headers"]).json()
    paypal.capture_status = "PENDING"
    resp = client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=key["headers"])
    assert resp.json()["status"] == "pending" and resp.json()["pages_added"] == 0
    # When the pending payment clears, PayPal's webhook adds the pages.
    assert webhook(client, paypal.capture_event(order["order_id"])).json() == {"result": "credited"}
    assert balance(client, key) == 100
    order2 = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=key["headers"]).json()
    paypal.capture_status = "DECLINED"
    resp = client.post("/v1/credits/paypal/capture", json={"order_id": order2["order_id"]}, headers=key["headers"])
    assert resp.status_code == 402 and resp.json()["error"]["code"] == "payment_not_completed"
    assert balance(client, key) == 100


def test_webhook_verified_credits_once(client, paypal):
    key = new_key(client)
    order = client.post("/v1/credits/paypal/order", json={"pages": 300}, headers=key["headers"]).json()
    event = paypal.capture_event(order["order_id"])
    assert webhook(client, event).json() == {"result": "credited"}
    assert webhook(client, event).json() == {"result": "already_credited"}
    assert balance(client, key) == 300
    verify = json.loads(paypal.verify_bodies[0])
    assert verify["webhook_id"] == "WH-ID-1" and verify["webhook_event"] == event
    assert verify["transmission_id"] == "t-1" and verify["auth_algo"] == "SHA256withRSA"
    # The buyer's own capture call afterwards reports it as already credited.
    resp = client.post("/v1/credits/paypal/capture", json={"order_id": order["order_id"]}, headers=key["headers"])
    assert resp.json()["status"] == "already_credited" and resp.json()["credit_balance_pages"] == 300
    # Events for orders this server never created are acknowledged and ignored.
    stranger = {"event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {"supplementary_data": {"related_ids": {"order_id": "X"}}}}
    assert webhook(client, stranger).json() == {"result": "ignored"}


def test_webhook_order_approved_captures_for_closed_tabs(client, paypal):
    key = new_key(client)
    order = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=key["headers"]).json()
    event = {"id": "WH-A", "event_type": "CHECKOUT.ORDER.APPROVED", "resource": {"id": order["order_id"]}}
    assert webhook(client, event).json() == {"result": "credited"}
    assert balance(client, key) == 100


def test_webhook_bad_signature_rejected(client, paypal):
    key = new_key(client)
    order = client.post("/v1/credits/paypal/order", json={"pages": 300}, headers=key["headers"]).json()
    paypal.verify_ok = False
    resp = webhook(client, paypal.capture_event(order["order_id"]))
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_signature"
    bad = client.post("/billing/paypal/webhook", content=b"not json")
    assert bad.status_code == 400
    assert balance(client, key) == 0


def test_disabled_returns_503(tmp_path, paypal):
    with _client(tmp_path, paypal, env={}) as client:
        key = new_key(client)
        cfg = client.get("/v1/credits/paypal/config", headers=key["headers"]).json()
        assert cfg["enabled"] is False and cfg["client_id"] is None
        resp = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=key["headers"])
        assert resp.status_code == 503 and resp.json()["error"]["code"] == "paypal_disabled"
        resp = client.post("/v1/credits/paypal/capture", json={"order_id": "ORDER0001"}, headers=key["headers"])
        assert resp.status_code == 503 and resp.json()["error"]["code"] == "paypal_disabled"
        resp = webhook(client, {"event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {}})
        assert resp.status_code == 503 and resp.json()["error"]["code"] == "webhook_disabled"
        assert paypal.calls == []
    set_services(None)


def test_order_validation(client):
    key = new_key(client)
    assert client.post("/v1/credits/paypal/order", json={"pages": 0}, headers=key["headers"]).status_code == 422
    small = client.post("/v1/credits/paypal/order", json={"pages": 50}, headers=key["headers"])
    assert small.status_code == 200, small.text
    assert small.json()["pages"] == 100 and small.json()["amount_usd"] == "8.00" and "rounded up" in small.json()["notice"]
    assert client.post("/v1/credits/paypal/order", json={"pages": 100}).status_code == 401


def test_payment_options_list_paypal(client):
    from src.services import get_services

    opts = get_services().billing.payment_options(pages=3)["payment_options"]
    assert opts[0]["type"] == "paypal_topup"  # first, because Stripe isn't configured here
    assert opts[0]["url"] == "https://structura.test/v1/credits/paypal/order"
    assert {o["type"] for o in opts} == {"paypal_topup", "credits_topup", "x_payment_proof"}


class _NoStripeGateway(FakeGateway):
    async def create_credit_checkout(self, key_id: str, pages: int) -> str:
        from src.billing.metering import BillingError

        raise BillingError("payments_unavailable", "Stripe is not configured on this server.", "")


def test_stripe_checkout_points_to_paypal_when_stripe_missing(tmp_path, paypal):
    settings = _settings(tmp_path, **PAYPAL_ENV)
    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    gateway = _NoStripeGateway()
    svc = build_services(settings, redis, llm=None, gateway=gateway, paypal_transport=paypal.transport())
    with TestClient(create_app(svc)) as client:
        key = new_key(client)
        resp = client.post("/v1/credits/checkout", json={"pages": 500}, headers=key["headers"])
        err = resp.json()["error"]
        assert resp.status_code == 400 and err["code"] == "use_paypal"
        assert err["paypal"]["order"] == "https://structura.test/v1/credits/paypal/order"
    set_services(None)


def test_stripe_checkout_unchanged_when_stripe_missing_and_no_paypal(tmp_path, paypal):
    settings = _settings(tmp_path)
    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    svc = build_services(settings, redis, llm=None, gateway=_NoStripeGateway())
    with TestClient(create_app(svc)) as client:
        key = new_key(client)
        resp = client.post("/v1/credits/checkout", json={"pages": 500}, headers=key["headers"])
        assert resp.status_code == 400 and resp.json()["error"]["code"] == "payments_unavailable"
    set_services(None)


def test_options_say_whether_paypal_accepts_the_credentials(tmp_path, paypal, client):
    assert client.get("/v1/credits/options").json()["paypal_ready"] is True
    client.get("/v1/credits/options")
    assert paypal.token_calls == 1  # the answer is kept, PayPal isn't asked on every page view

    class Refusing(FakePayPal):
        def handle(self, request):
            self.token_calls += 1
            return httpx.Response(401, json={"error": "invalid_client"})

    refusing = Refusing()
    with _client(tmp_path, refusing) as c:
        options = c.get("/v1/credits/options").json()
        assert options["paypal_ready"] is False and options["methods"]["paypal"] is True
        c.get("/v1/credits/options")
        assert refusing.token_calls == 1
    with _client(tmp_path, paypal, env={}) as c:
        assert c.get("/v1/credits/options").json()["paypal_ready"] is False


@pytest.mark.parametrize("answer, expected", [("live", True), ("test", False), ("refused", False)])
async def test_stripe_ready_only_with_a_working_live_key(tmp_path, answer, expected):
    from types import SimpleNamespace

    import stripe

    from src.billing.metering import StripeGateway

    calls = []

    def retrieve():
        calls.append(1)
        if answer == "refused":
            raise stripe.AuthenticationError("Invalid API Key provided")
        return SimpleNamespace(livemode=answer == "live")

    gateway = StripeGateway(_settings(tmp_path))
    assert await gateway.ready() is False  # no key at all
    gateway.client = SimpleNamespace(v1=SimpleNamespace(balance=SimpleNamespace(retrieve=retrieve)))
    assert await gateway.ready() is expected
    assert await gateway.ready() is expected and len(calls) == 1
