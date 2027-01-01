"""MCP tools (in-memory and over real Streamable HTTP) and the REST API, billing and discovery."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from src.main import create_app
from src.mcp_tools import TOOL_NAMES, mcp

ADMIN = {"X-Admin-Token": "admin-secret"}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture
def client(services):
    with TestClient(create_app(services)) as c:
        yield c


def new_key(client: TestClient, credits: int = 50, plan: str = "prepaid", **extra) -> dict:
    resp = client.post("/admin/keys", json={"customer": "acme", "plan": plan, "credits": credits, **extra}, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    return resp.json()


def bearer(key: dict) -> dict:
    return {"Authorization": f"Bearer {key['api_key']}"}


# ---------------------------------------------------------------------------
# MCP (in-memory transport; uses STRUCTURA_API_KEY like stdio)
# ---------------------------------------------------------------------------
async def _stdio_key(services, credits: int = 20) -> str:
    created = await services.billing.create_api_key("agent", credits=credits)
    services.settings.stdio_api_key = created["api_key"]
    return created["api_key"]


async def test_mcp_lists_tools(services):
    async with Client(mcp) as c:
        tools = {t.name: t for t in await c.list_tools()}
    assert set(TOOL_NAMES) == set(tools)
    params = tools["parse_document"].inputSchema["properties"]
    assert {"schema", "pdf_url", "pdf_base64", "output_format", "allow_llm"} <= set(params)


async def test_mcp_list_schemas(services):
    async with Client(mcp) as c:
        res = await c.call_tool("list_schemas", {"include_json_schema": True})
    names = {s["name"] for s in res.data["schemas"]}
    assert names == {"boq", "invoice", "quote", "spec_sheet"}
    assert res.data["pricing"]["usd_per_page"] == 0.08
    assert all("json_schema" in s for s in res.data["schemas"])


async def test_mcp_parse_document_base64(services, sample_pdfs):
    await _stdio_key(services)
    data, _, expected = sample_pdfs["invoice_grid"]
    async with Client(mcp) as c:
        res = await c.call_tool("parse_document", {"schema": "invoice", "pdf_base64": b64(data), "output_format": "both"})
    out = res.data
    assert out["document"]["invoice_number"] == "INV-2026-0417"
    assert len(out["document"]["line_items"]) == 4
    assert out["csv"].splitlines()[0].startswith("item_code,description")
    assert out["billing"] == {"pages_charged": 1, "amount_usd": 0.08, "repeat_within_24h_free": False,
                              "credit_balance_pages": 19}
    assert out["confidence"] >= 0.95


async def test_mcp_errors_are_actionable_json(services, sample_pdfs):
    await _stdio_key(services)
    data, _, _ = sample_pdfs["boq_grid_multipage"]
    async with Client(mcp) as c:
        with pytest.raises(ToolError) as exc:
            await c.call_tool("parse_document", {"schema": "bill-of-quantity", "pdf_base64": b64(data)})
        err = json.loads(str(exc.value))["error"]
        assert err["code"] == "unsupported_schema" and err["did_you_mean"] == "boq" and err["hint"]

        with pytest.raises(ToolError) as exc:
            await c.call_tool("parse_document", {"schema": "boq"})
        assert json.loads(str(exc.value))["error"]["code"] == "missing_document"

        with pytest.raises(ToolError) as exc:
            await c.call_tool("parse_document", {"schema": "boq", "pdf_base64": b64(b"<html>nope</html>")})
        assert json.loads(str(exc.value))["error"]["code"] == "invalid_pdf"

        with pytest.raises(ToolError) as exc:
            await c.call_tool("parse_document", {"schema": "boq", "pdf_url": "ftp://example.com/a.pdf"})
        assert json.loads(str(exc.value))["error"]["code"] == "invalid_url"

        with pytest.raises(ToolError) as exc:
            await c.call_tool("parse_document", {"schema": "boq", "pdf_url": "http://127.0.0.1:9/boq.pdf"})
        assert json.loads(str(exc.value))["error"]["code"] == "url_forbidden"


async def test_mcp_insufficient_credits_returns_payment_options(services, sample_pdfs):
    await _stdio_key(services, credits=1)
    data, _, _ = sample_pdfs["boq_grid_multipage"]  # 2 pages
    async with Client(mcp) as c:
        with pytest.raises(ToolError) as exc:
            await c.call_tool("parse_document", {"schema": "boq", "pdf_base64": b64(data)})
    err = json.loads(str(exc.value))["error"]
    assert err["code"] == "insufficient_credits"
    assert err["pages_required"] == 2 and err["amount_due_usd"] == 0.16 and err["credit_balance_pages"] == 1
    assert {o["type"] for o in err["payment_options"]} == {"credits_topup", "x_payment_proof"}


async def test_mcp_validate_boq_schema(services):
    doc = {"items": [
        {"item_code": "1", "description": "Concrete", "unit": "m3", "qty": 10, "rate": 100, "amount": 1000},
        {"item_code": "2", "description": "Rebar", "unit": "t", "qty": 2, "rate": 900, "amount": 1900},
    ], "stated_total": 2800, "arithmetic_ok": True}
    async with Client(mcp) as c:
        ok = (await c.call_tool("validate_boq_schema", {"document": doc})).data
        bad = (await c.call_tool("validate_boq_schema", {"document": {"items": [{"qty": "ten"}]}})).data
    assert ok["valid"] and ok["totals_reconcile"] is False
    assert ok["arithmetic_issues"] == [{"index": 1, "item_code": "2", "qty": 2.0, "rate": 900.0, "amount": 1900.0,
                                        "expected_amount": 1800.0}]
    assert not bad["valid"] and {e["loc"] for e in bad["errors"]} >= {"items.0.description", "items.0.qty"}


async def test_mcp_compare_quotes(services):
    q = lambda name, price: {"supplier": {"name": name}, "currency": "AED",  # noqa: E731
                             "items": [{"item_code": "V1", "description": "Valve", "qty": 2, "unit_price": price, "amount": 2 * price}]}
    async with Client(mcp) as c:
        res = (await c.call_tool("compare_supplier_quotes", {"quotes": [q("A", 10), q("B", 8)]})).data
    assert res["cheapest_supplier"] == "B" and res["rows"][0]["best_supplier"] == "B"


# ---------------------------------------------------------------------------
# MCP over real Streamable HTTP (uvicorn) with Bearer auth
# ---------------------------------------------------------------------------
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_streamable_http_end_to_end(services, sample_pdfs):
    key = await services.billing.create_api_key("http-agent", credits=10)
    app = create_app(services)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        data, _, _ = sample_pdfs["spec_sheet_grid"]
        transport = StreamableHttpTransport(f"http://127.0.0.1:{port}/mcp",
                                            headers={"Authorization": f"Bearer {key['api_key']}"})
        async with Client(transport) as c:
            names = {t.name for t in await c.list_tools()}
            res = await c.call_tool("parse_document", {"schema": "spec_sheet", "pdf_base64": b64(data)})
        assert set(TOOL_NAMES) == names
        assert res.data["document"]["manufacturer"] == "AVK International"
        assert res.data["billing"]["credit_balance_pages"] == 9

        bad = StreamableHttpTransport(f"http://127.0.0.1:{port}/mcp", headers={"Authorization": "Bearer sk_struct_wrong"})
        async with Client(bad) as c:
            with pytest.raises(ToolError) as exc:
                await c.call_tool("parse_document", {"schema": "spec_sheet", "pdf_base64": b64(data)})
        assert json.loads(str(exc.value))["error"]["code"] == "invalid_api_key"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------
def test_discovery_endpoints(client):
    llms = client.get("/llms.txt")
    assert llms.status_code == 200 and "https://structura.test/mcp" in llms.text and "$0.08" in llms.text
    assert "{BASE_URL}" not in llms.text
    openapi = client.get("/openapi.json").json()
    assert {"/v1/parse", "/v1/parse/url", "/v1/schemas"} <= set(openapi["paths"])
    root = client.get("/").json()
    assert root["mcp"]["endpoint"] == "https://structura.test/mcp"
    manifest = client.get("/.well-known/mcp.json").json()
    assert {t["name"] for t in manifest["tools"]} == set(TOOL_NAMES)
    assert client.get("/healthz").json()["status"] == "ok"
    assert client.get("/readyz").json()["status"] == "ready"


def test_browsers_get_landing_page_agents_get_json(client):
    page = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "https://structura.test/mcp" in page.text and "$0.08" in page.text
    assert "{BASE_URL}" not in page.text and "{FREE_TRIAL_PAGES}" not in page.text
    assert client.get("/", headers={"Accept": "application/json"}).json()["name"] == "StructuraMCP"
    thanks = client.get("/v1/credits/success", headers={"Accept": "text/html"})
    assert thanks.headers["content-type"].startswith("text/html")
    assert "status" in client.get("/v1/credits/success").json()


def test_landing_page_buys_with_paypal_first_and_offers_key_saving(client):
    page = client.get("/", headers={"Accept": "text/html"}).text
    assert page.index("/v1/credits/paypal/order") < page.index("/v1/credits/checkout")
    assert 'id="download-key"' in page and 'id="copy-key"' in page
    assert "totals_reconcile" in page and 'href="/app"' in page
    assert "{PRICE_PER_PAGE}" not in page
    assert "{MIN_PAGES}" not in page and "{MIN_ORDER_USD}" not in page
    assert "Smallest order is 100 pages ($8.00)" in page  # 100 x the pinned test price


def test_landing_page_add_files_box_hands_files_to_the_app(client):
    page = client.get("/", headers={"Accept": "text/html"}).text
    assert 'id="add-files"' in page and 'name="doctype"' in page and 'id="stage"' in page
    for schema in ("boq", "quote", "invoice", "spec_sheet", "takeoff", "markups"):
        assert f'value="{schema}"' in page
    assert 'indexedDB.open("structura", 1)' in page and "/app#from-home" in page
    app = client.get("/app").text
    assert 'indexedDB.open("structura", 1)' in app and "from the home page" in app


def test_browser_app_offers_free_key_signup(client):
    page = client.get("/app").text
    assert 'id="signupform"' in page and "/v1/keys" in page
    assert 'id="downloadkey"' in page and 'id="copykey"' in page
    for path in ("/v1/compare/boq", "/v1/compare/quote-vs-boq", "/v1/export/custom", "/v1/schemas/"):
        assert path in page
    assert "{MIN_PAGES}" not in page and "{MIN_ORDER_USD}" not in page


def test_payment_gate_returns_402_before_upload(client, sample_pdfs):
    data, _, _ = sample_pdfs["boq_grid_multipage"]
    resp = client.post("/v1/parse", files={"file": ("b.pdf", data)}, data={"schema": "boq"})
    assert resp.status_code == 402
    assert resp.headers["X-Price-Per-Page-USD"] == "0.08" and resp.headers["WWW-Authenticate"].startswith("Payment")
    err = resp.json()["error"]
    assert err["code"] == "payment_required" and err["payment_options"]

    resp = client.post("/v1/parse", files={"file": ("b.pdf", data)}, data={"schema": "boq"},
                       headers={"Authorization": "Bearer sk_struct_nope"})
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "invalid_api_key"


def test_parse_upload_charges_pages_and_repeat_is_free(client, sample_pdfs):
    key = new_key(client, credits=5)
    data, _, _ = sample_pdfs["boq_grid_multipage"]
    first = client.post("/v1/parse", files={"file": ("b.pdf", data)}, data={"schema": "boq"}, headers=bearer(key))
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["billing"] == {"pages_charged": 2, "amount_usd": 0.16, "repeat_within_24h_free": False,
                               "credit_balance_pages": 3}
    assert len(body["document"]["items"]) == 14 and body["document"]["totals_reconcile"] is True

    repeat = client.post("/v1/parse", files={"file": ("b.pdf", data)}, data={"schema": "boq"}, headers=bearer(key)).json()
    assert repeat["cache_hit"] and repeat["billing"]["repeat_within_24h_free"] and repeat["billing"]["pages_charged"] == 0

    usage = client.get("/v1/usage", headers=bearer(key)).json()
    assert usage["pages_billed"] == 2 and usage["amount_usd"] == 0.16 and usage["free_repeats"] == 1
    assert usage["credit_balance_pages"] == 3

    history = client.get("/v1/usage/history?months=3", headers=bearer(key)).json()
    assert [m["pages_billed"] for m in history["months"]] == [2, 0, 0]
    assert history["months"][0]["amount_usd"] == 0.16 and history["months"][0]["free_repeats"] == 1
    assert history["credit_balance_pages"] == 3
    assert client.get("/v1/usage/history").status_code == 401
    assert client.get("/v1/usage/history?months=99", headers=bearer(key)).status_code == 422


def test_default_price_and_free_pages():
    from src.config import Settings

    fresh = Settings()
    assert fresh.price_per_page_usd == 0.03 and fresh.free_trial_pages == 25


def test_parse_csv_output(client, sample_pdfs):
    key = new_key(client)
    data, _, _ = sample_pdfs["quote_borderless"]
    resp = client.post("/v1/parse/url", json={"schema": "quote", "pdf_base64": b64(data), "output_format": "csv"},
                       headers={"X-API-Key": key["api_key"]})
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
    assert resp.headers["X-Structura-Pages-Charged"] == "1"
    rows = resp.text.strip().splitlines()
    assert rows[0].startswith("item_code,description,brand_model") and len(rows) == 5


def test_insufficient_credits_402_and_refund_on_bad_pdf(client, sample_pdfs):
    key = new_key(client, credits=1)
    data, _, _ = sample_pdfs["boq_grid_multipage"]
    resp = client.post("/v1/parse/url", json={"schema": "boq", "pdf_base64": b64(data)}, headers=bearer(key))
    assert resp.status_code == 402
    err = resp.json()["error"]
    assert err["code"] == "insufficient_credits" and err["pages_required"] == 2 and err["credit_balance_pages"] == 1

    resp = client.post("/v1/parse/url", json={"schema": "boq", "pdf_base64": b64(b"%PDF-1.4 broken")}, headers=bearer(key))
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "corrupt_pdf"
    assert client.get("/v1/usage", headers=bearer(key)).json()["credit_balance_pages"] == 1


def test_agent_error_hints(client):
    key = new_key(client)
    resp = client.post("/v1/parse/url", json={"schema": "invoices", "pdf_url": "https://example.com/a.pdf"}, headers=bearer(key))
    err = resp.json()["error"]
    assert resp.status_code == 422 and err["code"] == "unsupported_schema" and err["did_you_mean"] == "invoice"

    resp = client.post("/v1/parse/url", json={"schema": "boq", "pdf_url": "x", "pdf_base64": "y"}, headers=bearer(key))
    assert resp.json()["error"]["code"] == "ambiguous_document"

    resp = client.post("/v1/parse/url", json={"pdf_url": "https://example.com/a.pdf"}, headers=bearer(key))
    err = resp.json()["error"]
    assert resp.status_code == 422 and err["code"] == "invalid_request" and err["fields"][0]["loc"].endswith("schema")

    resp = client.post("/v1/parse/url", json={"schema": "boq", "pdf_url": "http://localhost/boq.pdf"}, headers=bearer(key))
    assert resp.json()["error"]["code"] == "url_forbidden"

    resp = client.get("/v1/schemas/boqq")
    assert resp.status_code == 404 and resp.json()["error"]["did_you_mean"] == "boq"


def test_payment_proof_anonymous_and_replay(client, gateway, sample_pdfs):
    gateway.intents["pi_123"] = {"id": "pi_123", "status": "succeeded", "currency": "usd", "amount_received": 50}
    gateway.intents["pi_pending"] = {"id": "pi_pending", "status": "processing", "currency": "usd", "amount_received": 0}
    data, _, _ = sample_pdfs["boq_grid_multipage"]  # 2 pages = $0.16; $0.50 buys 6 pages
    resp = client.post("/v1/parse/url", json={"schema": "boq", "pdf_base64": b64(data)}, headers={"X-Payment-Proof": "pi_123"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["billing"]["credit_balance_pages"] == 4

    data2, _, _ = sample_pdfs["invoice_grid"]
    resp = client.post("/v1/parse/url", json={"schema": "invoice", "pdf_base64": b64(data2)}, headers={"X-Payment-Proof": "pi_123"})
    assert resp.status_code == 200 and resp.json()["billing"]["credit_balance_pages"] == 3  # balance reused, not re-credited

    key = new_key(client)
    resp = client.post("/v1/parse/url", json={"schema": "invoice", "pdf_base64": b64(data2)},
                       headers={**bearer(key), "X-Payment-Proof": "pi_pending"})
    assert resp.status_code == 402 and resp.json()["error"]["code"] == "payment_not_settled"

    resp = client.post("/v1/parse/url", json={"schema": "invoice", "pdf_base64": b64(data2)}, headers={"X-Payment-Proof": "abc"})
    assert resp.json()["error"]["code"] == "invalid_payment_proof"


def test_payment_proof_credits_api_key_once(client, gateway):
    gateway.intents["pi_key"] = {"id": "pi_key", "status": "succeeded", "currency": "usd", "amount_received": 800}
    a, b = new_key(client, credits=0), new_key(client, credits=0)
    data_file = b64(_one_page_pdf())
    resp = client.post("/v1/parse/url", json={"schema": "spec_sheet", "pdf_base64": data_file},
                       headers={**bearer(a), "X-Payment-Proof": "pi_key"})
    assert resp.status_code == 200 and resp.json()["billing"]["credit_balance_pages"] == 99
    resp = client.post("/v1/parse/url", json={"schema": "spec_sheet", "pdf_base64": data_file},
                       headers={**bearer(b), "X-Payment-Proof": "pi_key"})
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "payment_proof_reused"


def _one_page_pdf() -> bytes:
    import pymupdf

    doc = pymupdf.open()
    doc.new_page().insert_text((50, 60), "Product: Widget\nWeight: 5 kg")
    return doc.tobytes()


async def test_metered_plan_queues_and_flushes_stripe_meter_events(client, services, gateway, sample_pdfs):
    key = new_key(client, credits=0, plan="metered", stripe_customer_id="cus_123")
    data, _, _ = sample_pdfs["boq_grid_multipage"]
    resp = client.post("/v1/parse/url", json={"schema": "boq", "pdf_base64": b64(data)}, headers=bearer(key))
    assert resp.status_code == 200 and resp.json()["billing"]["credit_balance_pages"] is None
    assert await services.redis.llen("structura:stripe:pending") == 1
    assert await services.reporter.flush() == 1
    customer, pages, identifier, _ = gateway.meter_events[0]
    assert (customer, pages) == ("cus_123", 2) and identifier


def _stripe_sig(payload: bytes, secret: str = "whsec_test") -> str:
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def test_stripe_webhooks(client):
    key = new_key(client, credits=0, plan="metered", stripe_customer_id="cus_9")
    checkout_key = new_key(client, credits=0)

    def send(event: dict) -> dict:
        payload = json.dumps(event).encode()
        resp = client.post("/billing/stripe/webhook", content=payload, headers={"Stripe-Signature": _stripe_sig(payload)})
        assert resp.status_code == 200, resp.text
        return resp.json()

    assert send({"id": "evt_1", "object": "event", "type": "invoice.payment_failed",
                 "data": {"object": {"customer": "cus_9"}}})["result"] == "suspended"
    resp = client.post("/v1/parse/url", json={"schema": "boq", "pdf_url": "https://example.com/x.pdf"}, headers=bearer(key))
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "account_suspended"
    assert send({"id": "evt_1", "object": "event", "type": "invoice.payment_failed",
                 "data": {"object": {"customer": "cus_9"}}})["result"] == "duplicate"
    assert send({"id": "evt_2", "object": "event", "type": "invoice.paid",
                 "data": {"object": {"customer": "cus_9"}}})["result"] == "activated"
    result = send({"id": "evt_3", "object": "event", "type": "checkout.session.completed",
                   "data": {"object": {"payment_status": "paid",
                                       "metadata": {"structura_key_id": checkout_key["key_id"], "structura_pages": "250"}}}})
    assert result["result"] == "credited 250 pages"
    assert client.get("/v1/usage", headers=bearer(checkout_key)).json()["credit_balance_pages"] == 250
    receipt = client.get("/v1/credits/purchases", headers=bearer(checkout_key)).json()["purchases"][0]
    assert receipt["provider"] == "stripe" and receipt["pages"] == 250

    bad = client.post("/billing/stripe/webhook", content=b"{}", headers={"Stripe-Signature": "t=1,v1=00"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_signature"


def test_credits_checkout_and_admin(client):
    key = new_key(client, credits=0)
    resp = client.post("/v1/credits/checkout", json={"pages": 500}, headers=bearer(key))
    assert resp.json() == {"checkout_url": f"https://checkout.stripe.test/{key['key_id']}/500", "pages": 500, "amount_usd": 40.0}
    small = client.post("/v1/credits/checkout", json={"pages": 30}, headers=bearer(key)).json()
    assert small["pages"] == 100 and small["amount_usd"] == 8.0 and "rounded up" in small["notice"]
    assert client.post("/admin/keys", json={"customer": "x"}).status_code == 403
    resp = client.post(f"/admin/keys/{key['key_id']}/credits", params={"pages": 7}, headers=ADMIN)
    assert resp.json()["credit_balance_pages"] == 7
    state = client.get("/admin/breaker", headers=ADMIN).json()
    assert state["tripped"] is False


def test_validate_and_compare_rest(client):
    resp = client.post("/v1/validate/boq", json={"items": [{"description": "a", "qty": 2, "rate": 3, "amount": 6}]})
    assert resp.json()["valid"] and resp.json()["arithmetic_issues"] == []
    resp = client.post("/v1/compare/quotes", json=[{"items": []}])
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "invalid_request"


# ---------------------------------------------------------------------------
# Sleep-friendly mode (STRUCTURA_IDLE_SLEEP) for serverless hosts
# ---------------------------------------------------------------------------
async def test_idle_tracker_fires_only_after_quiet_period():
    import asyncio

    from src.idle import IdleTracker

    calls: list[int] = []

    async def hook() -> None:
        calls.append(1)

    tracker = IdleTracker(0.05, hook)
    tracker.enter()
    tracker.exit()
    await asyncio.sleep(0.02)
    tracker.enter()  # a new request arrives before the quiet period ends
    await asyncio.sleep(0.08)
    assert calls == []  # still busy: nothing closed
    tracker.exit()
    await asyncio.sleep(0.08)
    assert calls == [1]
    await tracker.close()


def test_idle_sleep_mode_closes_redis_and_skips_reporter_loop(settings, make_services, monkeypatch):
    import time

    settings = settings.model_copy(update={"idle_sleep": True, "idle_disconnect_s": 0.05})
    svc = make_services(None)
    svc.settings = settings
    svc.billing.settings = settings
    disconnects: list[int] = []
    flushes: list[int] = []
    real_disconnect = svc.redis.connection_pool.disconnect

    async def counting_disconnect(*args, **kwargs):
        disconnects.append(1)
        return await real_disconnect(*args, **kwargs)

    async def counting_flush(*args, **kwargs):
        flushes.append(1)
        return 0

    async def never(*args, **kwargs):  # the background loop must not start in idle mode
        raise AssertionError("reporter loop started")

    monkeypatch.setattr(svc.redis.connection_pool, "disconnect", counting_disconnect)
    monkeypatch.setattr(svc.reporter, "flush", counting_flush)
    monkeypatch.setattr(svc.reporter, "run_forever", never)
    with TestClient(create_app(svc)) as c:
        assert c.get("/healthz").status_code == 200
        assert c.get("/v1/schemas").status_code == 200
        time.sleep(0.3)
        assert disconnects == [1]
        assert flushes == ([1] if svc.billing.gateway.enabled else [])
        assert c.get("/v1/schemas").status_code == 200  # reconnects on demand after idling


# ---------------------------------------------------------------------------
# Self-serve signup (POST /v1/keys)
# ---------------------------------------------------------------------------
def test_signup_issues_trial_key_once_per_email(settings, make_services):
    svc = make_services(None)
    svc.billing.settings = settings.model_copy(update={"free_trial_pages": 20, "signup_per_ip_per_day": 2})
    with TestClient(create_app(svc)) as c:
        first = c.post("/v1/keys", json={"email": "Buyer@Example.com"})
        assert first.status_code == 200, first.text
        key = first.json()["api_key"]
        assert key.startswith("sk_struct_") and first.json()["credits_pages"] == 20
        usage = c.get("/v1/usage", headers={"Authorization": f"Bearer {key}"})
        assert usage.status_code == 200 and usage.json()["credit_balance_pages"] == 20

        again = c.post("/v1/keys", json={"email": "buyer@example.com"})
        assert again.status_code == 409 and again.json()["error"]["code"] == "email_already_registered"

        bad = c.post("/v1/keys", json={"email": "not-an-email"})
        assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_email"

        assert c.post("/v1/keys", json={"email": "second@example.com"}).status_code == 200
        limited = c.post("/v1/keys", json={"email": "third@example.com"})
        assert limited.status_code == 429 and limited.json()["error"]["code"] == "signup_rate_limited"


def test_admin_keys_do_not_get_trial_pages(settings, make_services):
    svc = make_services(None)
    svc.billing.settings = settings.model_copy(update={"free_trial_pages": 20})
    with TestClient(create_app(svc)) as c:
        resp = c.post("/admin/keys", json={"customer": "acme", "credits": 5}, headers=ADMIN)
        assert resp.status_code == 200 and resp.json()["credits_pages"] == 5
