"""The December upgrade: free sample playground, background jobs with signed webhooks, payment options,
a plain message when PayPal refuses, and the pages that use them. No network: fake Redis, fake PayPal,
fake webhook receiver."""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient

from src import samples
from src.config import Settings
from src.jobs import verify_signature
from src.main import create_app
from src.services import build_services, set_services
from tests.conftest import FakeGateway

ADMIN = {"X-Admin-Token": "admin-secret"}


class Receiver:
    """A fake webhook endpoint: records each delivery; answers with the queued status codes."""

    def __init__(self, statuses: list[int] | None = None) -> None:
        self.statuses = list(statuses or [200])
        self.calls: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        code = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return httpx.Response(code, json={"ok": code < 300})


class EnabledGateway(FakeGateway):
    enabled = True


def _settings(tmp_path, **extra: Any) -> Settings:
    return Settings(
        STRUCTURA_ADMIN_TOKEN="admin-secret",
        STRUCTURA_FAILURE_LOG=str(tmp_path / "failed.jsonl"),
        STRUCTURA_PUBLIC_BASE_URL="https://structura.test",
        STRIPE_WEBHOOK_SECRET="whsec_test",
        STRUCTURA_PRICE_PER_PAGE_USD=0.08,
        STRUCTURA_FREE_TRIAL_PAGES=0,
        **extra,
    )


@pytest.fixture(autouse=True)
def _public_hosts(monkeypatch):
    """Webhook hosts in these tests are made up; treat them as public unless a test says otherwise."""
    async def ok(host: str, settings: Settings) -> None:
        if host.endswith(".internal"):
            from src.errors import AgentError

            raise AgentError("url_forbidden", f"Host '{host}' resolves to a non-public address.", "")

    monkeypatch.setattr("src.documents._assert_public_host", ok)
    samples.clear_cache()
    yield
    samples.clear_cache()


def _make(tmp_path, receiver: Receiver | None = None, gateway: FakeGateway | None = None, paypal: Any = None,
          **extra: Any):
    settings = _settings(tmp_path, **extra)
    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    gateway = gateway or FakeGateway()
    svc = build_services(settings, redis, llm=None, gateway=gateway, proof_verifier=gateway.verify_payment_intent,
                         webhook_transport=(receiver or Receiver()).transport(), paypal_transport=paypal)
    svc.jobs.webhook_delays = (0.0, 0.0, 0.0)
    set_services(svc)
    return svc, TestClient(create_app(svc))


@pytest.fixture
def receiver() -> Receiver:
    return Receiver()


@pytest.fixture
def env(tmp_path, receiver):
    svc, client = _make(tmp_path, receiver)
    with client:
        yield svc, client
    set_services(None)


def new_key(client: TestClient, credits: int = 50) -> dict[str, Any]:
    resp = client.post("/admin/keys", json={"customer": "acme", "credits": credits}, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    key = resp.json()
    key["headers"] = {"Authorization": f"Bearer {key['api_key']}"}
    return key


def balance(client: TestClient, key: dict[str, Any]) -> int:
    return client.get("/v1/usage", headers=key["headers"]).json()["credit_balance_pages"]


def wait_job(client: TestClient, key: dict[str, Any], job_id: str, timeout: float = 20) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/v1/jobs/{job_id}", headers=key["headers"]).json()
        if job["status"] not in ("queued", "running") and job["webhook"]["status"] != "pending":
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish: {job}")


# -- samples --------------------------------------------------------------------------------
def test_samples_are_listed_and_downloadable_without_a_key(env):
    _, client = env
    listed = client.get("/v1/samples").json()["samples"]
    assert {s["name"] for s in listed} == {"boq", "invoice", "quote"}
    assert listed[0]["pdf_url"].startswith("https://structura.test/v1/samples/")
    pdf = client.get("/v1/samples/boq.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert pdf.headers["content-type"] == "application/pdf"
    png = client.get("/v1/samples/invoice/preview.png")
    assert png.status_code == 200 and png.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_sample_parse_is_free_and_shows_the_wrong_line(env):
    svc, client = env
    result = client.post("/v1/samples/boq/parse").json()
    assert result["billing"]["pages_charged"] == 0 and result["billing"]["sample"] is True
    assert result["method"] == "deterministic" and result["confidence"] >= 0.8
    items = result["document"]["items"]
    assert len(items) == 6
    wrong = [i for i in items if i["arithmetic_ok"] is False]
    assert [i["item_code"] for i in wrong] == ["A1.3"]
    assert result["document"]["totals_reconcile"] is True and "A1.3" in result["csv"]
    again = client.get("/v1/samples/boq/parse").json()
    assert again["cache_hit"] is True and again["document"] == result["document"]


@pytest.mark.parametrize("name,total_field,total", [("invoice", "total", 1826.4), ("quote", "total", 2180.2)])
def test_other_samples_read_cleanly(env, name, total_field, total):
    _, client = env
    result = client.post(f"/v1/samples/{name}/parse").json()
    assert result["confidence"] == 1.0 and not result["needs_review"]
    assert result["document"][total_field] == total and result["document"]["totals_reconcile"] is True


def test_unknown_sample_is_404_with_choices(env):
    _, client = env
    resp = client.post("/v1/samples/nope/parse")
    assert resp.status_code == 404
    assert resp.json()["error"]["valid_samples"] == ["boq", "invoice", "quote"]


def test_samples_cannot_read_a_visitor_file(env):
    _, client = env
    resp = client.post("/v1/samples/boq/parse", files={"file": ("x.pdf", b"%PDF-1.4 junk", "application/pdf")})
    # the upload is ignored: the built-in sample is what gets read
    assert resp.status_code == 200 and resp.json()["sample"]["name"] == "boq"


# -- jobs -----------------------------------------------------------------------------------
def test_job_reads_files_charges_once_and_sends_a_signed_webhook(env, receiver):
    svc, client = env
    key = new_key(client, credits=10)
    secret = client.post("/v1/webhooks/secret", headers=key["headers"]).json()["webhook_secret"]
    files = [("files", ("bill.pdf", samples.sample_pdf("boq"), "application/pdf")),
             ("files", ("broken.pdf", b"%PDF-1.4 not really", "application/pdf"))]
    resp = client.post("/v1/jobs", headers=key["headers"], files=files,
                       data={"schema": "boq", "webhook_url": "https://hooks.example.test/structura",
                             "metadata": json.dumps({"batch": "dec"})})
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    assert resp.json()["status"] in ("queued", "running") and resp.json()["metadata"] == {"batch": "dec"}

    job = wait_job(client, key, job_id)
    assert job["status"] == "partial"
    assert [f["status"] for f in job["files"]] == ["succeeded", "failed"]
    assert job["files"][0]["result"]["document"]["items"][2]["arithmetic_ok"] is False
    assert job["files"][1]["error"]["code"] in ("invalid_pdf", "corrupt_pdf", "empty_document")
    assert job["pages_charged"] == 1 and balance(client, key) == 9  # the broken file was refunded

    assert job["webhook"]["status"] == "delivered" and len(receiver.calls) == 1
    call = receiver.calls[0]
    assert str(call.url) == "https://hooks.example.test/structura"
    assert verify_signature(secret, call.headers["Structura-Signature"], call.content)
    assert not verify_signature("whsec_wrong", call.headers["Structura-Signature"], call.content)
    event = json.loads(call.content)
    assert event["type"] == "job.completed" and event["job"]["job_id"] == job_id
    assert call.headers["Structura-Event-Id"] == event["id"]
    assert event["job"]["files"][1]["error"]["code"]  # failures say why, inline


def test_job_by_url_body_with_base64_and_listing(env):
    _, client = env
    key = new_key(client, credits=5)
    body = {"schema": "invoice", "documents": [
        {"pdf_base64": base64.b64encode(samples.sample_pdf("invoice")).decode(), "file_name": "inv.pdf"}]}
    resp = client.post("/v1/jobs/url", headers=key["headers"], json=body)
    assert resp.status_code == 202, resp.text
    job = wait_job(client, key, resp.json()["job_id"])
    assert job["status"] == "succeeded" and job["files"][0]["name"] == "inv.pdf"
    assert job["files"][0]["result"]["document"]["total"] == 1826.4
    assert job["webhook"]["status"] == "none"
    listed = client.get("/v1/jobs", headers=key["headers"]).json()["jobs"]
    assert [j["job_id"] for j in listed] == [job["job_id"]] and "result" not in listed[0]["files"][0]


def test_same_file_twice_in_24h_is_free_in_jobs_too(env):
    _, client = env
    key = new_key(client, credits=5)
    files = [("files", ("a.pdf", samples.sample_pdf("quote"), "application/pdf"))]
    first = wait_job(client, key, client.post("/v1/jobs", headers=key["headers"], files=files,
                                              data={"schema": "quote"}).json()["job_id"])
    second = wait_job(client, key, client.post("/v1/jobs", headers=key["headers"], files=files,
                                               data={"schema": "quote"}).json()["job_id"])
    assert first["pages_charged"] == 1 and second["pages_charged"] == 0 and balance(client, key) == 4


def test_job_without_credit_fails_cleanly(env):
    _, client = env
    key = new_key(client, credits=0)
    files = [("files", ("a.pdf", samples.sample_pdf("boq"), "application/pdf"))]
    resp = client.post("/v1/jobs", headers=key["headers"], files=files, data={"schema": "boq"})
    if resp.status_code == 202:
        job = wait_job(client, key, resp.json()["job_id"])
        assert job["status"] == "failed" and job["files"][0]["error"]["code"] in ("insufficient_credits", "payment_required")
    else:
        assert resp.status_code == 402


def test_jobs_need_a_key_and_are_private(env):
    _, client = env
    files = [("files", ("a.pdf", samples.sample_pdf("boq"), "application/pdf"))]
    assert client.post("/v1/jobs", files=files, data={"schema": "boq"}).status_code in (401, 402)
    owner, other = new_key(client), new_key(client)
    job_id = client.post("/v1/jobs", headers=owner["headers"], files=files, data={"schema": "boq"}).json()["job_id"]
    wait_job(client, owner, job_id)
    assert client.get(f"/v1/jobs/{job_id}", headers=other["headers"]).status_code == 404
    assert client.get("/v1/jobs/job_doesnotexist", headers=owner["headers"]).status_code == 404


@pytest.mark.parametrize("url", ["http://hooks.example.test/x", "https://db.internal/x", "ftp://x.test/a", "not a url"])
def test_job_rejects_unsafe_webhook_urls(env, url):
    _, client = env
    key = new_key(client)
    files = [("files", ("a.pdf", samples.sample_pdf("boq"), "application/pdf"))]
    resp = client.post("/v1/jobs", headers=key["headers"], files=files, data={"schema": "boq", "webhook_url": url})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_webhook_url"
    assert balance(client, key) == 50  # nothing was read or charged


def test_job_rejects_bad_schema_and_too_many_files(env):
    _, client = env
    key = new_key(client)
    one = [("files", ("a.pdf", samples.sample_pdf("boq"), "application/pdf"))]
    resp = client.post("/v1/jobs", headers=key["headers"], files=one, data={"schema": "boqq"})
    assert resp.json()["error"]["code"] == "unsupported_schema" and resp.json()["error"]["did_you_mean"] == "boq"
    many = one * 21
    resp = client.post("/v1/jobs", headers=key["headers"], files=many, data={"schema": "boq"})
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "invalid_request"


def test_webhook_is_retried_then_marked(tmp_path):
    receiver = Receiver([500, 503, 200])
    svc, client = _make(tmp_path, receiver)
    with client:
        key = new_key(client)
        files = [("files", ("a.pdf", samples.sample_pdf("quote"), "application/pdf"))]
        job_id = client.post("/v1/jobs", headers=key["headers"], files=files,
                             data={"schema": "quote", "webhook_url": "https://hooks.example.test/a"}).json()["job_id"]
        job = wait_job(client, key, job_id)
        assert job["webhook"]["status"] == "delivered" and [a["status"] for a in job["webhook"]["attempts"]] == [500, 503, 200]
        # every retry carries the same event id, so the receiver can de-duplicate
        assert len({c.headers["Structura-Event-Id"] for c in receiver.calls}) == 1

        failing = Receiver([500])
        svc.jobs.transport = failing.transport()
        job_id = client.post("/v1/jobs", headers=key["headers"], files=files,
                             data={"schema": "quote", "webhook_url": "https://hooks.example.test/b"}).json()["job_id"]
        job = wait_job(client, key, job_id)
        assert job["status"] == "succeeded" and job["webhook"]["status"] == "failed" and len(failing.calls) == 3
    set_services(None)


def test_webhook_secret_is_stable_until_rotated(env):
    _, client = env
    key = new_key(client)
    a = client.post("/v1/webhooks/secret", headers=key["headers"]).json()["webhook_secret"]
    b = client.post("/v1/webhooks/secret", headers=key["headers"]).json()["webhook_secret"]
    c = client.post("/v1/webhooks/secret?rotate=true", headers=key["headers"]).json()["webhook_secret"]
    assert a == b != c and a.startswith("whsec_")
    assert client.post("/v1/webhooks/secret").status_code == 401


def test_stale_job_reads_as_interrupted(env):
    svc, client = env
    key = new_key(client)
    async def plant() -> None:
        await svc.redis.hset("structura:job:job_stale0000001", mapping={
            "job_id": "job_stale0000001", "key_id": key["key_id"], "status": "running", "schema": "boq",
            "created_at": "2026-12-01T00:00:00+00:00", "started_at": "", "finished_at": "", "heartbeat": "1",
            "files": "[]", "webhook": json.dumps({"status": "none"}), "metadata": "{}"})

    client.portal.call(plant)  # on the app's own event loop
    job = client.get("/v1/jobs/job_stale0000001", headers=key["headers"]).json()
    assert job["status"] == "interrupted" and "free the second time" in job["hint"]


# -- payment options and a plain PayPal failure --------------------------------------------
def test_credit_options_are_public_and_unchanged_prices(env):
    _, client = env
    opts = client.get("/v1/credits/options").json()
    assert opts["price_per_page_usd"] == 0.08 and opts["min_pages"] == 100 and opts["min_order_usd"] == 8.0
    assert opts["methods"] == {"paypal": False, "paypal_card": False, "stripe_card": False}


class RefusingPayPal:
    """PayPal answering 401 invalid_client to the sign-in, as it does with rejected credentials."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.calls.append(request.url.path)
            return httpx.Response(401, json={"error": "invalid_client", "error_description": "Client Authentication failed"})
        return httpx.MockTransport(handle)


PAYPAL_ENV = {"PAYPAL_CLIENT_ID": "test-client-id", "PAYPAL_CLIENT_SECRET": "test-client-secret",
              "PAYPAL_WEBHOOK_ID": "WH-ID-1", "PAYPAL_ENV": "sandbox", "PAYPAL_API_BASE": "https://paypal.test"}


@pytest.mark.parametrize("stripe_on", [False, True])
def test_paypal_refusal_is_a_plain_message_and_points_to_stripe(tmp_path, stripe_on):
    pp = RefusingPayPal()
    svc, client = _make(tmp_path, gateway=EnabledGateway() if stripe_on else FakeGateway(),
                        paypal=pp.transport(), **PAYPAL_ENV)
    with client:
        key = new_key(client, credits=0)
        resp = client.post("/v1/credits/paypal/order", json={"pages": 150, "method": "card"}, headers=key["headers"])
        err = resp.json()["error"]
        assert resp.status_code == 503 and err["code"] == "paypal_unavailable"
        assert "No money was taken" in err["message"] and err["provider"] == "paypal"
        assert "PAYPAL_CLIENT" not in json.dumps(err)  # no operator settings in what buyers see
        if stripe_on:
            assert err["alternatives"][0]["method"] == "stripe_card" and err["alternatives"][0]["body"] == {"pages": 150}
            checkout = client.post("/v1/credits/checkout", json={"pages": 150}, headers=key["headers"])
            assert checkout.status_code == 200 and checkout.json()["checkout_url"].startswith("https://checkout.stripe.test/")
        else:
            assert "alternatives" not in err
        assert balance(client, key) == 0 and pp.calls == ["/v1/oauth2/token"]
        opts = client.get("/v1/credits/options").json()["methods"]
        assert opts["paypal"] is True and opts["stripe_card"] is stripe_on
    set_services(None)


def test_paypal_order_rejected_by_paypal_is_plain_too(tmp_path):
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3000})
        return httpx.Response(422, json={"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "PAYEE_ACCOUNT_RESTRICTED"}]})

    svc, client = _make(tmp_path, paypal=httpx.MockTransport(handle), **PAYPAL_ENV)
    with client:
        key = new_key(client)
        resp = client.post("/v1/credits/paypal/order", json={"pages": 100}, headers=key["headers"])
        assert resp.status_code == 503 and resp.json()["error"]["code"] == "paypal_unavailable"
    set_services(None)


# -- pages ----------------------------------------------------------------------------------
def test_llms_txt_documents_jobs_and_samples(env):
    _, client = env
    text = client.get("/llms.txt").text
    for needle in ("/v1/jobs", "Structura-Signature", "/v1/samples", "paypal_unavailable", "/v1/credits/options"):
        assert needle in text, needle


async def test_mcp_sample_tool_needs_no_key(services):
    from fastmcp import Client

    from src.mcp_tools import mcp

    services.settings.stdio_api_key = ""
    async with Client(mcp) as c:
        out = await c.call_tool("read_sample_document", {"name": "invoice"})
    data = out.structured_content or json.loads(out.content[0].text)
    assert data["document"]["invoice_number"] == "NBS-2026-1182" and data["billing"]["pages_charged"] == 0


# -- one file of your own, without a key ----------------------------------------------------
def try_file(client: TestClient, data: bytes, schema: str = "boq", name: str = "bill.pdf") -> Any:
    return client.post("/v1/try", files={"file": (name, data, "application/pdf")}, data={"schema": schema})


def test_a_visitor_can_read_one_small_file_without_a_key(env):
    _, client = env
    resp = try_file(client, samples.sample_pdf("boq"))
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert len(result["document"]["items"]) == 6
    assert result["billing"] == {"pages_charged": 0, "amount_usd": 0.0, "free_try": True}


def test_the_free_try_is_limited_per_day_and_points_to_a_key(env):
    svc, client = env
    for _ in range(svc.settings.try_per_ip_per_day):
        assert try_file(client, samples.sample_pdf("boq")).status_code == 200
    resp = try_file(client, samples.sample_pdf("boq"))
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "try_limit_reached" and resp.json()["error"]["needs_key"] is True


def test_the_free_try_refuses_long_files_before_counting(env):
    svc, client = env
    svc.settings.try_max_pages = 0
    resp = try_file(client, samples.sample_pdf("boq"))
    assert resp.status_code == 402 and resp.json()["error"]["needs_key"] is True
    svc.settings.try_max_pages = 3
    assert try_file(client, samples.sample_pdf("boq")).status_code == 200


def test_the_free_try_never_uses_the_paid_reader(env):
    svc, client = env
    before = len(svc.pipeline.llm.calls) if svc.pipeline.llm else 0
    try_file(client, samples.sample_pdf("invoice"), "invoice")
    assert (len(svc.pipeline.llm.calls) if svc.pipeline.llm else 0) == before


def test_the_app_page_opens_without_a_key_and_signs_out_when_idle(env):
    _, client = env
    page = client.get("/app").text
    assert "Try one of your own files now. No sign-up." in page
    assert 'id="signout"' in page and "30 * 60 * 1000" in page
    assert "Enter your access key first.\", \"err\"" not in page
