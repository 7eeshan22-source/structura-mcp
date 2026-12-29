#!/usr/bin/env python
"""Deterministic, offline five-year simulation of StructuraMCP's money and abuse paths.

It drives the app's REAL code (``src.billing.metering``, ``src.billing.guardrails``,
``src.billing.paypal``, ``src.billing.google_auth``, ``src.extractors.pipeline`` and
``src.services.run_parse``) against fakeredis, a fake Stripe gateway (webhooks are signed and
checked by the real ``stripe`` library), a fake PayPal REST API (``httpx.MockTransport``), a fake
Google tokeninfo endpoint and a fake LLM. Nothing touches the network.

What is faked, and why:

* the clock: ``time.time`` and ``datetime.now`` in the app modules (and fakeredis' own clock, which
  reads ``time.time``) follow a simulated clock that steps from 2027-01-01 to 2031-12-31, through every
  month end, year end and the 2028-02-29 leap day, so TTLs, monthly caps and daily signup limits
  run on simulated time;
* PDF reading: the deterministic extractor, page counter and box locator are replaced by lookups in a
  synthetic document registry (each document has a page count, a confidence and an optional failure),
  so a single run fits in minutes. Everything after that (charge, dedupe, cache, single-flight lock,
  LLM budget, monthly cap, margin breaker, LLM cache, merge, refund on failure, usage metering) is the
  app's own code;
* Redis round trips yield to the event loop (``YieldingRedis``) like a real network client would, so
  ``asyncio.gather`` bursts interleave and check-then-act races can show up.

Usage::

    .venv/bin/python sim/simulate.py --scenario steady --seed 1 --out /tmp/sim-steady
    .venv/bin/python sim/simulate.py --scenario viral  --seed 2 --users 1000000 --requests 200000

The run prints progress and writes ``result.json`` (all counters, invariant results and the first
examples of every violation) into ``--out``. Exit status is 1 when any invariant was violated.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import copy
import gc
import hashlib
import hmac
import json
import logging
import math
import os
import random
import resource
import sys
import time as _time
import traceback
from array import array
from datetime import UTC, timedelta
from datetime import datetime as _datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# ---------------------------------------------------------------------------------------------
# Simulated clock (installed before the app is imported)
# ---------------------------------------------------------------------------------------------
START = _datetime(2027, 1, 1, tzinfo=UTC)
END = _datetime(2032, 1, 1, tzinfo=UTC)  # exclusive: five calendar years, 1826 days incl. 2028-02-29


class SimClock:
    def __init__(self) -> None:
        self.now = START.timestamp()


CLOCK = SimClock()
_time.time = lambda: CLOCK.now  # fakeredis, stripe signature checks and the app all read time.time()
perf = _time.perf_counter


class SimDatetime(_datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _datetime.fromtimestamp(CLOCK.now, tz) if tz else _datetime.fromtimestamp(CLOCK.now)


import fakeredis  # noqa: E402
import httpx  # noqa: E402

import src.billing.guardrails as g_mod  # noqa: E402
import src.billing.metering as m_mod  # noqa: E402
import src.billing.paypal as p_mod  # noqa: E402
import src.extractors.pipeline as pl  # noqa: E402
import src.services as s_mod  # noqa: E402
from src.billing.guardrails import MICRO, PREFIX  # noqa: E402
from src.billing.metering import Account, BillingError, key_id_for  # noqa: E402
from src.config import Settings  # noqa: E402
from src.errors import AgentError  # noqa: E402
from src.extractors import deterministic as det  # noqa: E402
from src.extractors.llm_fallback import PagePayload  # noqa: E402
from src.schemas import resolve_schema  # noqa: E402

for _mod in (g_mod, m_mod, p_mod, pl):
    _mod.datetime = SimDatetime  # type: ignore[attr-defined]

logging.getLogger().setLevel(logging.CRITICAL)  # the app logs every rotation/capture; keep the run quiet
for _name in ("src", "structura", "httpx"):
    logging.getLogger(_name).setLevel(logging.CRITICAL)


class SeededSecrets:
    """Deterministic stand-in for ``secrets`` inside the billing module (API keys, event ids)."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng

    def token_urlsafe(self, n: int = 32) -> str:
        return hashlib.sha256(self.rng.getrandbits(128).to_bytes(16, "big")).hexdigest()[: int(n * 1.3)]

    def token_hex(self, n: int = 16) -> str:
        return self.rng.getrandbits(n * 8).to_bytes(n, "big").hex()


class YieldingRedis(fakeredis.FakeAsyncRedis):
    """Every command yields to the loop first, like a networked client, so concurrent tasks interleave."""

    async def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0)
        return await super().execute_command(*args, **kwargs)


# ---------------------------------------------------------------------------------------------
# Fakes: Stripe, PayPal, Google, LLM, documents
# ---------------------------------------------------------------------------------------------
WEBHOOK_SECRET = "whsec_sim_only"


class SimStripe:
    """Stripe as seen by the app: checkout sessions, PaymentIntents (proofs), meter events, signed webhooks."""

    enabled = True

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.sessions: dict[str, dict[str, Any]] = {}
        self.intents: dict[str, dict[str, Any]] = {}
        self.meter_events: list[tuple[str, int, str, int]] = []
        self.meter_identifiers: set[str] = set()
        self.n = 0

    def _id(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}_sim{self.n:09d}"

    async def verify_payment_intent(self, pi_id: str) -> dict[str, Any]:
        if pi_id not in self.intents:
            raise BillingError("invalid_payment_proof", "No such PaymentIntent.", "")
        return dict(self.intents[pi_id])

    async def send_meter_event(self, customer_id: str, pages: int, identifier: str, ts: int) -> None:
        if identifier in self.meter_identifiers:  # Stripe dedupes on identifier
            return
        self.meter_identifiers.add(identifier)
        self.meter_events.append((customer_id, pages, identifier, ts))

    async def create_credit_checkout(self, key_id: str, pages: int) -> str:
        sid = self._id("cs")
        self.sessions[sid] = {"key_id": key_id, "pages": pages, "amount_total": pages * 3, "paid": False}
        return f"https://checkout.stripe.sim/{sid}"

    def construct_event(self, payload: bytes, signature: str) -> Any:
        import stripe

        return stripe.Webhook.construct_event(payload, signature, WEBHOOK_SECRET)

    # helpers used by the simulator (the "Stripe side")
    def new_intent(self, cents: int) -> str:
        pi = self._id("pi")
        self.intents[pi] = {"id": pi, "status": "succeeded", "currency": "usd", "amount_received": cents,
                            "metadata": {}}
        return pi

    def completed_event(self, sid: str) -> dict[str, Any]:
        s = self.sessions[sid]
        return {"id": self._id("evt"), "object": "event", "type": "checkout.session.completed",
                "data": {"object": {"id": sid, "object": "checkout.session", "payment_status": "paid",
                                    "amount_total": s["amount_total"], "currency": "usd",
                                    "metadata": {"structura_key_id": s["key_id"],
                                                 "structura_pages": str(s["pages"])}}}}

    @staticmethod
    def sign(payload: bytes) -> str:
        ts = int(CLOCK.now)
        mac = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
        return f"t={ts},v1={mac}"


class SimPayPal:
    """Enough of PayPal's REST API for orders, approval, capture (incl. pending eChecks) and webhooks."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.n = 0
        self.http_calls = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.http_calls += 1
        path, method = request.url.path, request.method
        if path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "sim-token", "expires_in": 32400})
        if path == "/v1/notifications/verify-webhook-signature":
            json.loads(request.content)
            return httpx.Response(200, json={"verification_status": "SUCCESS"})
        if path == "/v2/checkout/orders" and method == "POST":
            body = json.loads(request.content)
            self.n += 1
            oid = f"PPSIM{self.n:010d}"
            unit = body["purchase_units"][0]
            self.orders[oid] = {"amount": unit["amount"], "approved": False, "captured": False,
                                "capture_status": None, "capture_id": None, "pending": False}
            return httpx.Response(201, json={"id": oid, "status": "CREATED", "links": [
                {"rel": "approve", "href": f"https://paypal.sim/checkoutnow?token={oid}"}]})
        if path.startswith("/v2/checkout/orders/"):
            oid = path.split("/")[4]
            order = self.orders.get(oid)
            if order is None:
                return httpx.Response(404, json={"name": "RESOURCE_NOT_FOUND"})
            if path.endswith("/capture"):
                if order["captured"]:
                    return httpx.Response(422, json={"name": "UNPROCESSABLE_ENTITY",
                                                     "details": [{"issue": "ORDER_ALREADY_CAPTURED"}]})
                if not order["approved"]:
                    return httpx.Response(422, json={"name": "UNPROCESSABLE_ENTITY",
                                                     "details": [{"issue": "ORDER_NOT_APPROVED"}]})
                order["captured"] = True
                order["capture_id"] = f"CAP{oid}"
                order["capture_status"] = "PENDING" if order["pending"] else "COMPLETED"
                return httpx.Response(201, json=self.view(oid))
            return httpx.Response(200, json=self.view(oid))
        return httpx.Response(404, json={"name": "NOT_FOUND"})

    def view(self, oid: str) -> dict[str, Any]:
        o = self.orders[oid]
        caps = [{"id": o["capture_id"], "status": o["capture_status"], "amount": o["amount"]}] if o["captured"] else []
        return {"id": oid, "status": "COMPLETED" if o["captured"] else "APPROVED",
                "purchase_units": [{"payments": {"captures": caps}}]}

    def capture_event(self, oid: str) -> bytes:
        o = self.orders[oid]
        return json.dumps({"id": f"WH-{oid}", "event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {
            "id": o["capture_id"], "status": "COMPLETED", "amount": o["amount"],
            "supplementary_data": {"related_ids": {"order_id": oid}}}}).encode()

    @staticmethod
    def approved_event(oid: str) -> bytes:
        return json.dumps({"id": f"WHA-{oid}", "event_type": "CHECKOUT.ORDER.APPROVED",
                           "resource": {"id": oid, "status": "APPROVED"}}).encode()


GOOGLE_CLIENT = "sim-client.apps.googleusercontent.com"


def google_transport() -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("id_token", "")
        if not token.startswith("tok:"):
            return httpx.Response(400, json={"error": "invalid_token"})
        return httpx.Response(200, json={"aud": GOOGLE_CLIENT, "iss": "https://accounts.google.com",
                                         "exp": str(int(CLOCK.now) + 3600), "email_verified": "true",
                                         "email": token[4:]})

    return httpx.MockTransport(handle)


class SimLLM:
    """Structured-output LLM stand-in. Tokens grow with the pages in the prompt; ``spike`` multiplies them."""

    model = "sim-llm-1"

    def __init__(self, docs: dict[str, dict[str, Any]], guardrails_ref: list[Any]) -> None:
        self.docs = docs
        self.guardrails_ref = guardrails_ref
        self.spike = 1
        self.calls = 0
        self.calls_while_tripped = 0

    async def complete_json(self, system, user_text, images, json_schema, name):
        self.calls += 1
        st = await self.guardrails_ref[0].breaker.state()
        if st.tripped:
            self.calls_while_tripped += 1
        pages = max(1, user_text.count("--- page "))
        return json.dumps(self.docs[name]), (1300 * pages + 2000) * self.spike, 600 * pages * self.spike


class Doc:
    __slots__ = ("pdf", "sha", "pages", "schema", "conf", "fail")

    def __init__(self, ident: str, pages: int, schema: str, conf: float, fail: str | None) -> None:
        self.pdf = f"SIMPDF:{ident}".encode()
        self.sha = hashlib.sha256(self.pdf).hexdigest()
        self.pages, self.schema, self.conf, self.fail = pages, schema, conf, fail


DOCS: dict[str, Doc] = {}


class _PipelineAsyncio:
    """The pipeline's view of ``asyncio``: work runs inline instead of in a thread pool, and the
    single-flight lock's 0.25 s poll only yields (simulated time does not pass while a request waits)."""

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    @staticmethod
    async def to_thread(func, /, *args, **kwargs):
        await asyncio.sleep(0)
        return func(*args, **kwargs)

    @staticmethod
    async def sleep(_seconds: float) -> None:
        await asyncio.sleep(0)


def install_document_fakes(base_docs: dict[str, dict[str, Any]]) -> None:
    import src.extractors.llm_fallback as lf

    base_json = {k: json.dumps(v) for k, v in base_docs.items()}
    pl.asyncio = _PipelineAsyncio()  # type: ignore[assignment]
    # The JSON schema sent to the LLM is rebuilt by pydantic on every call (~5 ms); it only depends on the
    # schema, so cache it to keep the run short. Same output, called fewer times.
    original_schema = lf.to_llm_schema
    schema_cache: dict[str, Any] = {}

    def cached_schema(spec):
        if spec.name not in schema_cache:
            schema_cache[spec.name] = original_schema(spec)
        return copy.deepcopy(schema_cache[spec.name])

    lf.to_llm_schema = cached_schema
    # SchemaSpec.fingerprint rebuilds the pydantic JSON schema on every access (2-3 times per parse). On the
    # unfixed code, memoise it here so a run stays within minutes; the fixed code caches it itself.
    from src.schemas import SCHEMAS, SchemaSpec

    if isinstance(SchemaSpec.__dict__.get("fingerprint"), property):
        prints = {name: spec.fingerprint for name, spec in SCHEMAS.items()}
        SchemaSpec.fingerprint = property(lambda self: prints.get(self.name) or SchemaSpec._fp(self))  # type: ignore
        SchemaSpec._fp = SCHEMAS["boq"].__class__.__dict__["fingerprint"].fget  # type: ignore[attr-defined]

    def fake_det(self, pdf: bytes, spec, sha: str):
        d = DOCS[sha]
        if d.fail == "unreadable":
            raise det.ExtractionError("unreadable_pdf", "Simulated unreadable PDF.", "Send another file.")
        if d.fail == "crash":
            raise RuntimeError("simulated extractor crash")
        weak = list(range(1, min(d.pages, 6) + 1)) if d.conf < 0.8 else []
        return pl.ParseOutcome(
            schema=spec.name, schema_version=spec.version, sha256=sha, pages=d.pages, method="deterministic",
            confidence=d.conf, confidence_breakdown={}, needs_review=d.conf < 0.8,
            document=json.loads(base_json[spec.name]), warnings=[],
            stats={"weak_pages": weak, "scanned_pages": []}, region={})

    pl.ExtractionPipeline._deterministic = fake_det
    pl.ExtractionPipeline._locate = staticmethod(lambda pdf, schema, document: [])
    pl.build_page_payloads = lambda pdf, target, scanned: [PagePayload(n, "x" * 3600) for n in target]
    s_mod.count_pages = lambda pdf, settings: DOCS[hashlib.sha256(pdf).hexdigest()].pages

    async def no_failure_log(self, outcome) -> None:  # the file log is I/O only; keep the Redis list part
        pipe = self.redis.pipeline()
        pipe.lpush(f"{PREFIX}failures", "x")
        pipe.ltrim(f"{PREFIX}failures", 0, 999)
        await pipe.execute()

    pl.ExtractionPipeline._log_failure = no_failure_log


def real_base_documents(settings: Settings) -> dict[str, dict[str, Any]]:
    """One real deterministic read per schema, from the repo's synthetic sample PDFs."""
    from tests.fixtures import samples

    pipe = pl.ExtractionPipeline(None, settings, None, None)  # type: ignore[arg-type]
    out: dict[str, dict[str, Any]] = {}
    for builder in samples.SAMPLES.values():
        pdf, schema, _ = builder()
        if schema in out:
            continue
        spec = resolve_schema(schema)
        outcome = pl.ExtractionPipeline._deterministic(pipe, pdf, spec, det.sha256_bytes(pdf))
        out[schema] = outcome.document
    return out


# ---------------------------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------------------------
IDLE, STEADY, HEAVY, FARMER, REPLAYER, SPENDER, PROOF_ABUSER = range(7)
CLASS_NAMES = ["idle", "steady", "heavy", "farmer", "replayer", "spender", "proof_abuser"]

SCENARIOS = {
    "steady": {"mix": [0.80, 0.15, 0.02, 0.01, 0.005, 0.01, 0.005], "spike": None, "llm_spike_days": 1,
               "growth": "linear"},
    "viral": {"mix": [0.78, 0.15, 0.03, 0.015, 0.005, 0.015, 0.005], "spike": (420, 10, 0.35),
              "llm_spike_days": 2, "growth": "linear"},
    "abuse": {"mix": [0.73, 0.12, 0.02, 0.02, 0.03, 0.05, 0.03], "spike": None, "llm_spike_days": 3,
              "growth": "flat"},
}
REQUEST_WEIGHT = {IDLE: 0.05, STEADY: 1.0, HEAVY: 12.0, FARMER: 0.3, REPLAYER: 1.0, SPENDER: 4.0, PROOF_ABUSER: 1.0}


class Violations:
    def __init__(self) -> None:
        self.counts: collections.Counter[str] = collections.Counter()
        self.examples: dict[str, list[Any]] = collections.defaultdict(list)

    def add(self, kind: str, example: Any, n: int = 1) -> None:
        self.counts[kind] += n
        if len(self.examples[kind]) < 5:
            self.examples[kind].append(example)


def day_str(ts: float) -> str:
    return _datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S")


def month_of(ts: float) -> str:
    return _datetime.fromtimestamp(ts, UTC).strftime("%Y-%m")


class Sim:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.rng = random.Random(args.seed)
        self.sc = SCENARIOS[args.scenario]
        m_mod.secrets = SeededSecrets(random.Random(args.seed + 1000))  # type: ignore[attr-defined]
        self.settings = Settings(
            _env_file=None,
            STRUCTURA_ADMIN_TOKEN="sim-admin", STRUCTURA_PUBLIC_BASE_URL="https://structura.sim",
            STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET, PAYPAL_CLIENT_ID="sim-pp", PAYPAL_CLIENT_SECRET="sim-pp-secret",
            PAYPAL_WEBHOOK_ID="WH-SIM", PAYPAL_API_BASE="https://paypal.sim", GOOGLE_CLIENT_ID=GOOGLE_CLIENT,
            STRUCTURA_FAILURE_LOG=str(Path(args.out) / "failed.jsonl"),
        )
        self.price_micro = int(round(self.settings.price_per_page_usd * MICRO))
        self.trial_pages = self.settings.free_trial_pages
        self.redis = YieldingRedis(server=fakeredis.FakeServer())
        self.stripe = SimStripe(self.rng)
        self.paypal = SimPayPal()
        base_docs = real_base_documents(self.settings)
        install_document_fakes(base_docs)
        gref: list[Any] = []
        self.llm = SimLLM(base_docs, gref)
        self.svc = s_mod.build_services(self.settings, self.redis, llm=self.llm, gateway=self.stripe,  # type: ignore[arg-type]
                                        proof_verifier=self.stripe.verify_payment_intent,
                                        paypal_transport=self.paypal.transport(),
                                        google_transport=google_transport())
        gref.append(self.svc.guardrails)
        self.v = Violations()
        self.c: collections.Counter[str] = collections.Counter()
        self.unexpected: collections.Counter[str] = collections.Counter()
        self.unexpected_tb: dict[str, str] = {}
        # schedule of future events: (ts, seq, kind, payload)
        self.queue: list[tuple[float, int, str, Any]] = []
        self.seq = 0
        # ---- users
        n = args.users
        self.n_users = n
        self.cls = bytearray(n)
        self.arrival = array("H", [0]) * n
        self.ip = array("I", [0]) * n
        self.api_key: list[str | None] = [None] * n
        self.proof: list[str | None] = [None] * n
        self.attempts = bytearray(n)
        self.last_doc: list[Doc | None] = [None] * n
        self.pools: dict[int, list[int]] = {c: [] for c in range(7)}
        # ---- shadow ledger
        self.exp_bal: dict[str, int] = collections.defaultdict(int)  # credit key suffix -> expected pages
        self.kid_owner: dict[str, int] = {}
        self.usage: dict[tuple[str, str], list[int]] = collections.defaultdict(lambda: [0, 0, 0, 0])
        self.charged_at: dict[tuple[str, str, str], float] = {}
        self.signups_ip_day: collections.Counter[tuple[int, str]] = collections.Counter()
        self.signups_day: collections.Counter[str] = collections.Counter()
        self.low_cap_keys: set[str] = set()
        self.metered_kids: list[str] = []
        self.metered_pages = 0
        self.stripe_paid_pages = 0
        self.stripe_credited: collections.Counter[str] = collections.Counter()
        self.paypal_paid: dict[str, int] = {}  # order -> pages (money taken by PayPal)
        self.paypal_credited: collections.Counter[str] = collections.Counter()
        self.proof_pages_paid = 0
        self.memory: list[dict[str, Any]] = []
        self.monthly: list[dict[str, Any]] = []
        self.public_docs = [Doc(f"pub:{i}", self.rng.randint(1, 30),
                                self.rng.choice(["boq", "invoice", "quote", "spec_sheet"]),
                                self.rng.choice([0.92, 0.88, 0.6]), None) for i in range(2000)]
        for d in self.public_docs:
            DOCS[d.sha] = d
        self.doc_counter = 0
        self.timing: collections.Counter[str] = collections.Counter()
        self.timing_n: collections.Counter[str] = collections.Counter()

    # ------------------------------------------------------------------ helpers
    def schedule(self, ts: float, kind: str, payload: Any) -> None:
        self.seq += 1
        self.queue.append((ts, self.seq, kind, payload))

    def record_unexpected(self, where: str, exc: BaseException) -> None:
        key = f"{where}: {type(exc).__name__}: {str(exc)[:120]}"
        self.unexpected[key] += 1
        if key not in self.unexpected_tb:
            self.unexpected_tb[key] = traceback.format_exc()[-2500:]

    def new_doc(self, uid: int) -> Doc:
        self.doc_counter += 1
        c = self.cls[uid]
        r = self.rng.random
        if c == HEAVY:
            pages = min(500, int(self.rng.paretovariate(1.2) * 4))
        elif c == SPENDER:
            pages = self.rng.randint(1, 8)
        else:
            pages = min(60, int(self.rng.paretovariate(1.6) * 2))
        x = r()
        fail = "unreadable" if x < 0.015 else ("crash" if x < 0.0155 else None)
        conf = self.rng.uniform(0.82, 0.99) if r() < 0.85 else self.rng.uniform(0.3, 0.79)
        d = Doc(f"u{uid}:{self.doc_counter}", max(1, pages), self.rng.choice(["boq", "invoice", "quote", "spec_sheet"]),
                round(conf, 3), fail)
        DOCS[d.sha] = d
        return d

    def credit_target(self, uid: int) -> str | None:
        if self.api_key[uid]:
            return key_id_for(self.api_key[uid])  # type: ignore[arg-type]
        if self.proof[uid]:
            return "proof:" + self.proof[uid]  # type: ignore[operator]
        return None

    # ------------------------------------------------------------------ users
    def build_users(self) -> None:
        days = (END - START).days
        mix = self.sc["mix"]
        cum = [sum(mix[: i + 1]) for i in range(len(mix))]
        rng = self.rng
        spike = self.sc["spike"]
        for u in range(self.n_users):
            x = rng.random()
            c = next(i for i, b in enumerate(cum) if x < b) if x < cum[-1] else IDLE
            self.cls[u] = c
            if spike and rng.random() < spike[2]:
                d = spike[0] + rng.randrange(spike[1])
            elif self.sc["growth"] == "linear":
                d = int(days * math.sqrt(rng.random()))  # arrivals grow linearly with time
            else:
                d = rng.randrange(days)
            self.arrival[u] = min(d, days - 1)
            if c == FARMER:
                self.ip[u] = 900_000 + rng.randrange(400)  # a few hundred farm IPs, shared by many fake users
            else:
                self.ip[u] = rng.randrange(700_000)  # NAT: some legit users share an address
        self.by_day: dict[int, list[int]] = collections.defaultdict(list)
        for u in range(self.n_users):
            self.by_day[self.arrival[u]].append(u)

    # ------------------------------------------------------------------ operations
    async def op_signup(self, uid: int, email: str | None = None, ip: int | None = None) -> str | None:
        email = email or f"user{uid}@example.com"
        ip_s = f"10.{(ip or self.ip[uid]) >> 16 & 255}.{(ip or self.ip[uid]) >> 8 & 255}.{(ip or self.ip[uid]) & 255}"
        self.c["signup_attempts"] += 1
        try:
            created = await self.svc.billing.signup(email, ip_s)
        except BillingError as exc:
            self.c[f"signup_{exc.code}"] += 1
            return exc.code
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("signup", exc)
            return "error"
        day = day_str(CLOCK.now)[:10]
        self.signups_ip_day[(ip if ip is not None else self.ip[uid], day)] += 1
        self.signups_day[day] += 1
        kid = created["key_id"]
        if created["credits_pages"] != self.trial_pages:
            self.v.add("trial_pages_wrong", created)
        self.exp_bal[kid] += self.trial_pages
        self.c["trial_pages_granted"] += self.trial_pages
        self.c["trial_keys"] += 1
        self.kid_owner[kid] = uid
        if self.api_key[uid] is None:
            self.api_key[uid] = created["api_key"]
        return "ok"

    async def arrive(self, uid: int) -> None:
        c = self.cls[uid]
        if c == FARMER:
            await self.farm(uid)
            return
        res = await self.op_signup(uid)
        self.attempts[uid] += 1
        if res == "ok":
            self.activate(uid)
            if c == HEAVY and self.rng.random() < 0.3:
                kid = key_id_for(self.api_key[uid])  # type: ignore[arg-type]
                await self.redis.hset(f"{PREFIX}key:{kid}", "monthly_llm_cap_usd", "0.20")
                self.low_cap_keys.add(kid)
        elif res == "signup_rate_limited" and self.attempts[uid] < 2:
            self.schedule(CLOCK.now + 86400 + self.rng.uniform(-3600, 3600), "arrive", uid)
        elif c in (STEADY, HEAVY, SPENDER, PROOF_ABUSER, REPLAYER):
            # No trial key: pay per request with X-Payment-Proof (a succeeded Stripe PaymentIntent) instead.
            self.c["users_without_key_to_proofs"] += 1
            self.buy_proof(uid)
            self.activate(uid)
        else:
            self.c["users_lost_no_key"] += 1

    def activate(self, uid: int) -> None:
        self.pools[self.cls[uid]].append(uid)

    def buy_proof(self, uid: int) -> None:
        cents = self.rng.choice([300, 900, 1500, 3000, 3001, 10000])
        pi = self.stripe.new_intent(cents)
        pages = math.floor(cents / 3)
        self.proof[uid] = pi
        self.exp_bal["proof:" + pi] += 0  # credited on first use (anonymous claim)
        self.proof_pending = getattr(self, "proof_pending", {})
        self.proof_pending[pi] = pages
        self.proof_pages_paid += pages

    async def farm(self, uid: int) -> None:
        """A farmer fires a burst of concurrent signups from one IP with throwaway aliases."""
        n = self.rng.randint(5, 15)
        base = f"farm{uid}"
        emails = [f"{base}+{i}@gmail.com" for i in range(n)]
        if self.rng.random() < 0.2:
            emails += ["not-an-email", f"{base}+0@gmail.com", "x@y", "a" * 300 + "@example.com"]
        self.c["farm_bursts"] += 1
        await asyncio.gather(*(self.op_signup(uid, e, self.ip[uid]) for e in emails))
        if self.api_key[uid]:
            self.activate(uid)

    async def op_parse(self, uid: int, doc: Doc | None = None, concurrent: bool = False) -> str:
        if doc is None:
            r = self.rng.random()
            last = self.last_doc[uid]
            if last is not None and r < 0.10:
                doc = last
            elif r < 0.25:
                doc = self.rng.choice(self.public_docs)
            else:
                doc = self.new_doc(uid)
        self.last_doc[uid] = doc
        api_key, proof = self.api_key[uid], (None if self.api_key[uid] else self.proof[uid])
        if not api_key and not proof:
            return "no_credentials"
        target = self.credit_target(uid)
        self.c["parse_requests"] += 1
        try:
            account = await self.svc.billing.resolve_account(api_key, proof)
            if proof and getattr(self, "proof_pending", {}).get(proof):
                self.exp_bal["proof:" + proof] += self.proof_pending.pop(proof)
            res = await s_mod.run_parse(self.svc, doc.pdf, doc.schema, account, "json", True)
        except (BillingError, AgentError) as exc:
            self.c[f"parse_{exc.code}"] += 1
            if exc.code == "insufficient_credits":
                self.on_empty(uid)
            return exc.code
        except RuntimeError as exc:
            if "simulated extractor crash" in str(exc):
                self.c["parse_injected_crash"] += 1
                return "crash"
            self.record_unexpected("parse", exc)
            return "error"
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("parse", exc)
            return "error"
        b = res["billing"]
        pages, free = b["pages_charged"], b["repeat_within_24h_free"]
        kid = account.key_id
        dk = (kid, doc.sha, doc.schema)
        prev = self.charged_at.get(dk)
        expect_free = prev is not None and CLOCK.now - prev < 86400
        if free != expect_free and not concurrent:
            ttl = await self.redis.ttl(f"{PREFIX}charged:{kid}:{doc.sha}:{doc.schema}")
            self.v.add("repeat_free_mismatch", {"at": day_str(CLOCK.now), "kid": kid[:10], "free": free,
                                                "expected": expect_free, "prev": day_str(prev) if prev else None,
                                                "dedupe_ttl_now": ttl, "plan": account.plan})
        if not free:
            self.charged_at[dk] = CLOCK.now
            if pages != doc.pages:
                self.v.add("pages_charged_wrong", {"doc": doc.pages, "charged": pages})
            if int(round(b["amount_usd"] * MICRO)) != pages * self.price_micro:
                self.v.add("amount_not_exact", {"pages": pages, "amount": b["amount_usd"]})
            if account.plan != "metered":
                self.exp_bal[target] -= pages  # type: ignore[index]
                if b["credit_balance_pages"] is not None and b["credit_balance_pages"] < 0:
                    self.v.add("negative_balance_after_charge", b)
            else:
                self.metered_pages += pages
        u = self.usage[(kid, month_of(CLOCK.now))]
        u[0] += 1
        u[1] += 0 if free else pages
        u[2] += 1 if free else 0
        u[3] += 0 if free else pages * self.price_micro
        self.c["parse_ok"] += 1
        self.c["pages_billed"] += 0 if free else pages
        self.c["revenue_micro"] += 0 if free else pages * self.price_micro
        if any("margin_circuit_breaker_open" in w for w in res.get("warnings", [])):
            self.c["parse_llm_skipped_breaker_open"] += 1
        if any("monthly_llm_spend_cap_reached" in w for w in res.get("warnings", [])):
            self.c["parse_llm_skipped_monthly_cap"] += 1
        if res["method"] != "deterministic":
            self.c["parse_llm_used"] += 1
        if res["cache_hit"]:
            self.c["parse_cache_hit"] += 1
        return "ok"

    def on_empty(self, uid: int) -> None:
        c = self.cls[uid]
        p = {STEADY: 0.6, HEAVY: 0.95, SPENDER: 0.3, REPLAYER: 0.9, PROOF_ABUSER: 0.5}.get(c, 0.02)
        if self.rng.random() >= p:
            return
        if self.api_key[uid]:
            kind = "buy_stripe" if self.rng.random() < 0.6 else "buy_paypal"
            self.schedule(CLOCK.now + self.rng.uniform(30, 600), kind, uid)
        else:
            self.buy_proof(uid)

    # ---- Stripe purchases
    async def buy_stripe(self, uid: int) -> None:
        pages = self.rng.choice([100, 100, 500, 1000, 2500, 10000, 50])
        kid = key_id_for(self.api_key[uid])  # type: ignore[arg-type]
        try:
            url = await self.svc.billing.gateway.create_credit_checkout(kid, max(pages, p_mod.MIN_PAGES))
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("stripe_checkout", exc)
            return
        sid = url.rsplit("/", 1)[1]
        self.c["stripe_checkouts"] += 1
        if self.rng.random() < 0.9:  # buyer pays
            self.stripe.sessions[sid]["paid"] = True
            self.stripe_paid_pages += self.stripe.sessions[sid]["pages"]
            event = self.stripe.completed_event(sid)
            t = CLOCK.now + self.rng.uniform(20, 300)
            self.schedule(t, "stripe_webhook", (sid, event, False))
            replay_p = 0.25 if self.cls[uid] == REPLAYER else 0.04
            if self.rng.random() < replay_p:  # Stripe redelivers the same event (same id) later
                r = self.rng.random()
                delay = (self.rng.uniform(60, 3600) if r < 0.6 else
                         self.rng.uniform(3600, 3 * 86400) if r < 0.85 else
                         self.rng.uniform(8 * 86400, 30 * 86400))  # manual "Resend" from the dashboard
                self.schedule(t + delay, "stripe_webhook", (sid, event, True))

    async def stripe_webhook(self, payload: tuple[str, dict[str, Any], bool]) -> None:
        sid, event, replay = payload
        body = json.dumps(event).encode()
        try:
            ev = self.svc.billing.gateway.construct_event(body, SimStripe.sign(body))
            result = await self.svc.billing.handle_stripe_event(ev.to_dict() if hasattr(ev, "to_dict") else dict(ev))
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("stripe_webhook", exc)
            return
        self.c["stripe_webhooks_replayed" if replay else "stripe_webhooks"] += 1
        if result.startswith("credited"):
            self.stripe_credited[sid] += 1
            s = self.stripe.sessions[sid]
            if self.stripe_credited[sid] == 1:
                s["credited_at"] = CLOCK.now
            else:
                self.v.add("stripe_double_credit", {"session": sid, "event": event["id"], "at": day_str(CLOCK.now),
                                                    "days_after_first": round((CLOCK.now - s["credited_at"]) / 86400, 2),
                                                    "pages": s["pages"]})
            # the shadow follows the key that holds the pages now (and mirrors a double credit, so one bug
            # is reported once instead of as a balance mismatch every month after)
            kid = await m_mod.current_key_id(self.redis, s["key_id"])
            self.exp_bal[kid] += s["pages"]
        self.c[f"stripe_result_{result.split(' ')[0]}"] += 1

    # ---- PayPal purchases
    async def buy_paypal(self, uid: int) -> None:
        pages = self.rng.choice([100, 100, 300, 1000, 5000, 20])
        kid = key_id_for(self.api_key[uid])  # type: ignore[arg-type]
        try:
            order = await self.svc.paypal.create_order(kid, pages, self.rng.choice(["paypal", "card"]))
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("paypal_order", exc)
            return
        oid = order["order_id"]
        self.c["paypal_orders"] += 1
        r = self.rng.random()
        if r < 0.05:
            self.c["paypal_abandoned"] += 1
            return
        self.paypal.orders[oid]["approved"] = True
        self.paypal.orders[oid]["pending"] = self.rng.random() < 0.01
        t = CLOCK.now + self.rng.uniform(60, 900)
        mode = self.rng.random()
        if mode < 0.65:
            self.schedule(t, "pp_capture", (uid, oid, False))
        elif mode < 0.80:
            self.schedule(t, "pp_capture", (uid, oid, True))  # return-capture races the APPROVED webhook
        else:
            self.schedule(t + 30, "pp_webhook", (oid, "approved"))  # buyer closed the tab

    async def pp_capture(self, payload: tuple[int, str, bool]) -> None:
        uid, oid, race = payload
        kid = key_id_for(self.api_key[uid])  # type: ignore[arg-type]
        tasks = [self._pp_capture_once(oid, kid)]
        if race:
            tasks.append(self._pp_webhook_once(oid, "approved"))
        await asyncio.gather(*tasks)
        self.after_capture(oid)

    def after_capture(self, oid: str) -> None:
        o = self.paypal.orders[oid]
        if not o["captured"] or o.get("followed"):
            return
        o["followed"] = True
        if o["capture_status"] == "PENDING":
            # the eCheck clears a few days later
            self.schedule(CLOCK.now + self.rng.uniform(3, 6) * 86400, "pp_clear", oid)
            return
        self.paypal_paid[oid] = int(float(o["amount"]["value"]) / 0.03 + 0.5)
        self.schedule(CLOCK.now + self.rng.uniform(5, 120), "pp_webhook", (oid, "capture"))
        if self.rng.random() < 0.04:
            delay = self.rng.choice([3600, 86400, 3 * 86400, 20 * 86400])
            self.schedule(CLOCK.now + delay, "pp_webhook", (oid, "capture"))

    async def pp_clear(self, oid: str) -> None:
        o = self.paypal.orders[oid]
        o["capture_status"] = "COMPLETED"
        self.paypal_paid[oid] = int(float(o["amount"]["value"]) / 0.03 + 0.5)
        await self._pp_webhook_once(oid, "capture")

    async def _pp_capture_once(self, oid: str, kid: str) -> None:
        try:
            out = await self.svc.paypal.capture(oid, kid)
        except BillingError as exc:
            self.c[f"paypal_capture_{exc.code}"] += 1
            return
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("paypal_capture", exc)
            return
        await self._pp_result(oid, out.get("status", ""), out.get("pages_added", 0))

    async def _pp_webhook_once(self, oid: str, kind: str) -> None:
        body = self.paypal.approved_event(oid) if kind == "approved" else self.paypal.capture_event(oid)
        headers = {"paypal-transmission-id": "sim", "paypal-auth-algo": "SHA256withRSA"}
        try:
            out = await self.svc.paypal.handle_webhook(headers, body)
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("paypal_webhook", exc)
            return
        self.c["paypal_webhooks"] += 1
        await self._pp_result(oid, out.get("result", ""), None)

    async def pp_webhook(self, payload: tuple[str, str]) -> None:
        oid, kind = payload
        await self._pp_webhook_once(oid, kind)
        self.after_capture(oid)

    async def _pp_result(self, oid: str, status: str, pages_added: int | None) -> None:
        self.c[f"paypal_status_{status}"] += 1
        if status != "credited":
            return
        self.paypal_credited[oid] += 1
        rec = await self.redis.hgetall(f"{PREFIX}paypal:order:{oid}")
        pages = int(rec.get(b"pages", b"0"))
        kid = await m_mod.current_key_id(self.redis, rec[b"key_id"].decode())
        self.exp_bal[kid] += pages
        if self.paypal_credited[oid] > 1:
            self.v.add("paypal_double_credit", {"order": oid, "at": day_str(CLOCK.now)})

    # ---- keys: rotation, Google recovery
    async def op_rotate(self, uid: int, double: bool = False, during_payment: bool = False) -> None:
        old = self.api_key[uid]
        if not old:
            return
        old_kid = key_id_for(old)
        before = await self._bal(old_kid)
        try:
            acct = await self.svc.billing.resolve_account(old, None)
        except BillingError:
            return
        n = 2 if double else 1
        results = await asyncio.gather(*(self.svc.billing.rotate_key(acct.key_id) for _ in range(n)),
                                       return_exceptions=True)
        ok = [r for r in results if isinstance(r, dict)]
        for r in results:
            if isinstance(r, BillingError):
                self.c[f"rotate_{r.code}"] += 1
            elif isinstance(r, BaseException):
                self.record_unexpected("rotate", r)
        if not ok:
            return
        self.c["rotations"] += 1
        self.c["double_rotations"] += 1 if double else 0
        new_bal = {r["key_id"]: await self._bal(r["key_id"]) for r in ok}
        active = [k for k in new_bal if (await self.redis.hget(f"{PREFIX}key:{k}", "status")) == b"active"]
        if len(active) > 1:
            self.v.add("rotation_left_two_active_keys", {"old": old_kid[:10], "new": [k[:10] for k in active],
                                                         "balances": list(new_bal.values())})
        kept = ok[-1]  # the user keeps the key from the last response they saw
        if not during_payment and sum(new_bal.values()) + await self._bal(old_kid) != before:
            self.v.add("rotation_changed_total_pages", {"before": before, "after": new_bal})
        if not during_payment and new_bal.get(kept["key_id"], 0) != before:
            self.v.add("rotation_pages_not_on_kept_key", {"before": before, "kept": new_bal.get(kept["key_id"]),
                                                          "others": new_bal})
        self.exp_bal.pop(old_kid, None)
        for k, b in new_bal.items():
            self.exp_bal[k] = b
        self.api_key[uid] = kept["api_key"]

    async def op_google(self, uid: int) -> None:
        email = f"user{uid}@example.com"
        try:
            token = await self.svc.google.verified_email("tok:" + email)
            ip = self.ip[uid]
            out = await self.svc.billing.google_signin(token, f"10.{ip >> 16 & 255}.{ip >> 8 & 255}.{ip & 255}")
        except (BillingError, AgentError) as exc:
            self.c[f"google_{exc.code}"] += 1
            return
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("google", exc)
            return
        self.c["google_recovered" if out.get("recovered") else "google_new"] += 1
        if out.get("recovered"):
            old = out["replaced_key_id"]
            moved = self.exp_bal.pop(old, 0)
            self.exp_bal[out["key_id"]] += moved
            if out["credits_pages"] != moved:
                self.v.add("google_recovery_pages_mismatch", {"expected": moved, "got": out["credits_pages"]})
        else:
            self.exp_bal[out["key_id"]] += self.trial_pages
            self.c["trial_pages_granted"] += self.trial_pages
            self.c["trial_keys"] += 1
            day = day_str(CLOCK.now)[:10]
            self.signups_ip_day[(self.ip[uid], day)] += 1
            self.signups_day[day] += 1
        self.api_key[uid] = out["api_key"]

    async def _bal(self, kid: str) -> int:
        return int(await self.redis.get(f"{PREFIX}credits:{kid}") or 0)

    # ---- race probes
    async def probe_concurrent_spend(self, uid: int) -> None:
        if not self.api_key[uid]:
            return
        kid = key_id_for(self.api_key[uid])  # type: ignore[arg-type]
        docs = [self.new_doc(uid) for _ in range(self.rng.randint(8, 20))]
        for d in docs:
            d.fail = None
        self.c["concurrent_spend_bursts"] += 1
        await asyncio.gather(*(self.op_parse(uid, d, concurrent=True) for d in docs))
        if await self._bal(kid) < 0:
            self.v.add("negative_balance", {"kid": kid[:10], "at": day_str(CLOCK.now)})

    async def probe_same_doc_twice(self, uid: int) -> None:
        """An agent retries the same document while the first call is still in flight."""
        if not self.api_key[uid]:
            return
        d = self.new_doc(uid)
        d.fail = None
        self.c["same_doc_concurrent_probes"] += 1
        before = self.c["pages_billed"]
        await asyncio.gather(self.op_parse(uid, d, concurrent=True), self.op_parse(uid, d, concurrent=True))
        if self.c["pages_billed"] - before > d.pages:
            self.v.add("same_doc_in_flight_retry_charged_twice",
                       {"pages": d.pages, "charged": self.c["pages_billed"] - before})

    async def probe_proof_abuse(self, uid: int) -> None:
        """One PaymentIntent sent at once by two different keys and by an anonymous caller."""
        a, b = self.rng.choice(self.pools[STEADY] or [uid]), self.rng.choice(self.pools[HEAVY] or [uid])
        if not (self.api_key[a] and self.api_key[b]) or a == b:
            return
        pi = self.stripe.new_intent(self.rng.choice([300, 3000]))
        pages = math.floor(self.stripe.intents[pi]["amount_received"] / 3)
        self.proof_pages_paid += pages
        self.c["proof_abuse_probes"] += 1

        async def claim(api_key: str | None) -> str | None:
            try:
                acct = await self.svc.billing.resolve_account(api_key, pi)
                return acct.key_id
            except BillingError as exc:
                self.c[f"proof_{exc.code}"] += 1
                return None
            except Exception as exc:  # noqa: BLE001
                self.record_unexpected("proof", exc)
                return None

        await asyncio.gather(claim(self.api_key[a]), claim(self.api_key[b]), claim(None))
        owner = (await self.redis.get(f"{PREFIX}proof:{pi}")).decode()
        target = owner if owner != "anonymous" else "proof:" + pi
        self.exp_bal[target] += pages
        total = sum([await self._bal(key_id_for(self.api_key[a])), await self._bal(key_id_for(self.api_key[b])),
                     int(await self.redis.get(f"{PREFIX}credits:proof:{pi}") or 0)])
        exp = self.exp_bal[key_id_for(self.api_key[a])] + self.exp_bal[key_id_for(self.api_key[b])] + \
            self.exp_bal["proof:" + pi]
        if total != exp:
            self.v.add("proof_claimed_twice", {"pi": pi, "total": total, "expected": exp})
            for k in (key_id_for(self.api_key[a]), key_id_for(self.api_key[b])):
                self.exp_bal[k] = await self._bal(k)

    async def probe_rotate_during_payment(self, uid: int) -> None:
        """The buyer replaces their key while a PayPal capture for an earlier order is being credited."""
        if not self.api_key[uid]:
            return
        kid = key_id_for(self.api_key[uid])  # type: ignore[arg-type]
        try:
            order = await self.svc.paypal.create_order(kid, 100)
        except Exception as exc:  # noqa: BLE001
            self.record_unexpected("paypal_order", exc)
            return
        oid = order["order_id"]
        self.paypal.orders[oid]["approved"] = True
        self.c["rotate_during_payment_probes"] += 1
        before = await self._bal(kid)
        api_key = self.api_key[uid]
        await asyncio.gather(self._pp_capture_once(oid, kid), self.op_rotate(uid, during_payment=True))
        self.after_capture(oid)
        new_kid = key_id_for(self.api_key[uid]) if self.api_key[uid] != api_key else kid
        after_new = await self._bal(new_kid)
        stranded = await self._bal(kid) if new_kid != kid else 0
        credited = 100 if self.paypal_credited.get(oid) else 0
        if new_kid != kid and after_new + stranded != before + credited:
            self.v.add("pages_vanished_rotation_vs_payment", {"before": before, "credited": credited,
                                                              "new": after_new, "old_left": stranded})
        if stranded:
            self.v.add("pages_stranded_on_replaced_key", {"pages": stranded})
        self.exp_bal[new_kid] = after_new
        if new_kid != kid:
            self.exp_bal.pop(kid, None)

    # ------------------------------------------------------------------ checks
    async def check_balances(self, kids: list[str], label: str) -> int:
        bad = 0
        for kid in kids:
            real = int(await self.redis.get(f"{PREFIX}credits:{kid}") or 0)
            exp = self.exp_bal.get(kid, 0)
            if real != exp:
                bad += 1
                self.v.add("balance_mismatch", {"when": label, "kid": kid[:16], "real": real, "expected": exp})
                self.exp_bal[kid] = real  # resync so one bug is not counted every month
            if real < 0:
                self.v.add("negative_balance", {"when": label, "kid": kid[:16], "real": real})
        return bad

    async def month_end(self, month: str) -> None:
        # usage hashes vs shadow, for a sample of the keys active this month
        keys = [k for (k, m) in self.usage if m == month]
        sample = self.rng.sample(keys, min(len(keys), 1500))
        bad = 0
        for kid in sample:
            acct = Account(key_id=kid, plan="prepaid", status="active")
            u = await self.svc.billing.usage(acct, month)
            s = self.usage[(kid, month)]
            raw = await self.redis.hget(f"{PREFIX}usage:{kid}:{month}", "revenue_micro_usd")
            if (u["requests"], u["pages_billed"], u["free_repeats"]) != (s[0], s[1], s[2]) or int(raw or 0) != s[3] \
                    or u["amount_usd"] != round(s[3] / MICRO, 2):
                bad += 1
                self.v.add("usage_mismatch", {"month": month, "kid": kid[:10], "real": u, "shadow": s})
        # balances of a random sample
        kid_sample = self.rng.sample(sorted(self.exp_bal), min(len(self.exp_bal), 2000))
        bbad = await self.check_balances(kid_sample, month)
        # monthly LLM caps: spend within cap (+ one call's overshoot) and reset on the 1st
        over = 0
        max_over = 0.0
        for kid in list(self.low_cap_keys)[:3000]:
            spent = await self.svc.guardrails.caps.spent(kid)
            cap = await self.svc.guardrails.caps.cap(kid)
            if spent > cap:
                over += 1
                max_over = max(max_over, spent - cap)
        self.monthly.append({"month": month, "usage_checked": len(sample), "usage_bad": bad,
                             "balances_checked": len(kid_sample), "balances_bad": bbad,
                             "low_cap_keys": len(self.low_cap_keys), "low_cap_over_cap": over,
                             "max_overshoot_usd": round(max_over, 4)})
        await self.redis.dbsize()  # lets fakeredis drop expired keys, like Redis' active expiry
        gc.collect()

    async def month_start(self) -> None:
        bad = 0
        for kid in list(self.low_cap_keys)[:3000]:
            if await self.svc.guardrails.caps.spent(kid) != 0:
                bad += 1
        if bad:
            self.v.add("llm_cap_not_reset", {"at": day_str(CLOCK.now), "keys": bad}, bad)

    async def memory_snapshot(self, label: str) -> None:
        cats: collections.Counter[str] = collections.Counter()
        no_ttl: collections.Counter[str] = collections.Counter()
        sample_for_ttl: dict[str, list[bytes]] = collections.defaultdict(list)
        async for key in self.redis.scan_iter(match="structura:*", count=5000):
            parts = key.decode().split(":")
            cat = parts[1] + (":" + parts[2] if parts[1] in ("signup", "paypal", "credits") and len(parts) > 3 else "")
            if parts[1] == "credits" and len(parts) == 3:
                cat = "credits"
            cats[cat] += 1
            if len(sample_for_ttl[cat]) < 20:
                sample_for_ttl[cat].append(key)
        for cat, ks in sample_for_ttl.items():
            for k in ks:
                if await self.redis.ttl(k) == -1:
                    no_ttl[cat] += 1
        lists = {name: await self.redis.llen(f"{PREFIX}{name}") for name in ("usage_events", "failures", "stripe:pending")}
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
        self.memory.append({"at": label, "keys_total": await self.redis.dbsize(), "by_category": dict(cats),
                            "categories_without_ttl": sorted(c for c, n in no_ttl.items() if n),
                            "list_lengths": lists, "rss_mb": rss})

    async def final_checks(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        # every balance
        kids = []
        async for key in self.redis.scan_iter(match=f"{PREFIX}credits:*", count=5000):
            kids.append(key.decode()[len(PREFIX) + 8:])
        real_total = 0
        negatives = 0
        for kid in kids:
            b = int(await self.redis.get(f"{PREFIX}credits:{kid}") or 0)
            real_total += b
            negatives += b < 0
        out["credit_keys"] = len(kids)
        out["negative_balances"] = negatives
        if negatives:
            self.v.add("negative_balance", {"count": negatives}, negatives)
        all_kids = set(kids) | {k for k in self.exp_bal if self.exp_bal[k]}
        out["balance_mismatches_final"] = await self.check_balances(sorted(all_kids), "final")
        out["sum_real_balances"] = real_total
        # pages in == pages out + pages left (conservation)
        pages_in = self.c["trial_pages_granted"] + sum(
            self.stripe.sessions[s]["pages"] for s, n in self.stripe_credited.items() if n) + \
            sum(self.paypal_paid.get(o, 0) for o, n in self.paypal_credited.items() if n) + \
            self.proof_pages_paid - sum(getattr(self, "proof_pending", {}).values())
        out["pages_in_paid_and_trial"] = pages_in
        out["pages_billed_prepaid_and_proof"] = self.c["pages_billed"] - self.metered_pages
        out["conservation_gap_pages"] = pages_in - (self.c["pages_billed"] - self.metered_pages) - real_total
        if out["conservation_gap_pages"]:
            self.v.add("pages_not_conserved", {"pages_in": pages_in, "billed": self.c["pages_billed"] - self.metered_pages,
                                               "left": real_total, "gap": out["conservation_gap_pages"]})
        # money taken by a provider but no pages (paid, not credited)
        out["stripe_paid_not_credited"] = sum(1 for s, v in self.stripe.sessions.items()
                                              if v["paid"] and not self.stripe_credited.get(s))
        out["paypal_paid_not_credited"] = sum(1 for o in self.paypal_paid if not self.paypal_credited.get(o))
        if out["stripe_paid_not_credited"]:
            self.v.add("stripe_paid_not_credited", out["stripe_paid_not_credited"])
        if out["paypal_paid_not_credited"]:
            self.v.add("paypal_paid_not_credited", out["paypal_paid_not_credited"])
        # free-trial farming limits
        per_ip = self.settings.signup_per_ip_per_day
        over_ip = {k: n for k, n in self.signups_ip_day.items() if n > per_ip}
        over_day = {k: n for k, n in self.signups_day.items() if n > self.settings.signup_global_per_day}
        if over_ip:
            self.v.add("signup_ip_limit_exceeded", {"ip_days": len(over_ip), "max": max(over_ip.values()),
                                                    "extra_keys": sum(n - per_ip for n in over_ip.values())},
                       len(over_ip))
        if over_day:
            self.v.add("signup_global_limit_exceeded", {"days": len(over_day), "max": max(over_day.values())},
                       len(over_day))
        out["trial_keys"] = self.c["trial_keys"]
        out["trial_pages_granted"] = self.c["trial_pages_granted"]
        out["extra_trial_keys_over_ip_limit"] = sum(n - per_ip for n in over_ip.values())
        out["days_signup_cap_reached"] = sum(1 for n in self.signups_day.values()
                                             if n >= self.settings.signup_global_per_day)
        # usage history: up to 24 months back must match what was billed
        acct_months: dict[str, list[str]] = collections.defaultdict(list)
        for (kid, m) in self.usage:
            acct_months[kid].append(m)
        now_m = month_of(CLOCK.now - 1)
        hist_bad, hist_checked, hist_missing_months = 0, 0, collections.Counter()
        cands = [k for k, ms in acct_months.items() if len(ms) >= 6 and not k.startswith("proof_")]
        for kid in self.rng.sample(cands, min(400, len(cands))):
            acct = Account(key_id=kid, plan="prepaid", status="active")
            hist = await self.svc.billing.usage_history(acct, 24)
            hist_checked += 1
            for i, row in enumerate(hist["months"]):
                s = self.usage.get((kid, row["month"]))
                if s and row["pages_billed"] != s[1]:
                    hist_bad += 1
                    hist_missing_months[i] += 1
                    self.v.add("usage_history_wrong", {"kid": kid[:10], "month": row["month"], "months_back": i,
                                                       "shown": row["pages_billed"], "billed": s[1], "now": now_m})
        out["usage_history_checked_keys"] = hist_checked
        out["usage_history_wrong_rows"] = hist_bad
        out["usage_history_wrong_by_months_back"] = dict(sorted(hist_missing_months.items()))
        # metered usage reached Stripe exactly once
        await self.svc.reporter.flush(batch=10**7)
        sent = sum(p for _, p, _, _ in self.stripe.meter_events)
        out["metered_pages_charged"] = self.metered_pages
        out["metered_pages_reported_to_stripe"] = sent
        if sent != self.metered_pages:
            self.v.add("meter_events_mismatch", {"charged": self.metered_pages, "sent": sent})
        out["llm_calls"] = self.llm.calls
        out["llm_calls_while_breaker_tripped"] = self.llm.calls_while_tripped
        if self.llm.calls_while_tripped:
            self.v.add("llm_called_while_breaker_open", self.llm.calls_while_tripped, self.llm.calls_while_tripped)
        return out

    # ------------------------------------------------------------------ main loop
    async def handle(self, kind: str, payload: Any) -> None:
        if kind == "arrive":
            await self.arrive(payload)
        elif kind == "parse":
            await self.op_parse(payload)
        elif kind == "buy_stripe":
            await self.buy_stripe(payload)
        elif kind == "buy_paypal":
            await self.buy_paypal(payload)
        elif kind == "stripe_webhook":
            await self.stripe_webhook(payload)
        elif kind == "pp_capture":
            await self.pp_capture(payload)
        elif kind == "pp_webhook":
            await self.pp_webhook(payload)
        elif kind == "pp_clear":
            await self.pp_clear(payload)
        elif kind == "rotate":
            await self.op_rotate(payload, double=self.rng.random() < 0.1)
        elif kind == "google":
            await self.op_google(payload)
        elif kind == "probe_spend":
            await self.probe_concurrent_spend(payload)
        elif kind == "probe_same_doc":
            await self.probe_same_doc_twice(payload)
        elif kind == "probe_proof":
            await self.probe_proof_abuse(payload)
        elif kind == "probe_rotate_pay":
            await self.probe_rotate_during_payment(payload)
        elif kind == "farm":
            await self.farm(payload)
        elif kind == "meter_flush":
            await self.svc.reporter.flush(batch=100000)
        else:
            raise ValueError(kind)

    def pick_user(self) -> int | None:
        weights = [REQUEST_WEIGHT[c] * len(self.pools[c]) for c in range(7)]
        tot = sum(weights)
        if tot <= 0:
            return None
        x = self.rng.random() * tot
        for c in range(7):
            if x < weights[c]:
                return self.rng.choice(self.pools[c])
            x -= weights[c]
        return None

    async def run(self) -> dict[str, Any]:
        t0 = perf()
        self.build_users()
        days = self.args.days or (END - START).days
        total_req = self.args.requests
        # requests per day follow the active population (cumulative arrivals), so growth shows up in volume
        cum = 0
        cum_by_day = []
        for d in range(days):
            cum += len(self.by_day.get(d, ()))
            cum_by_day.append(cum)
        total_weight = sum(cum_by_day)
        llm_spike_days = set(self.rng.sample(range(min(30, days - 3), days), min(days - min(30, days - 3), self.sc["llm_spike_days"])))
        # metered B2B customers (postpaid via Stripe meters)
        for i in range(50):
            created = await self.svc.billing.create_api_key(f"b2b{i}", "metered", stripe_customer_id=f"cus_sim{i}")
            self.metered_kids.append(created["key_id"])
        abuse = self.args.scenario == "abuse"
        last_month = month_of(CLOCK.now)
        req_carry = 0.0
        for d in range(days):
            day_start = (START + timedelta(days=d)).timestamp()
            CLOCK.now = day_start
            m = month_of(day_start)
            if m != last_month:
                await self.month_start()
                last_month = m
            self.llm.spike = 200 if d in llm_spike_days else 1
            events: list[tuple[float, int, str, Any]] = []
            for u in self.by_day.get(d, ()):
                self.seq += 1
                events.append((day_start + self.rng.random() * 86400, self.seq, "arrive", u))
            req_carry += total_req * cum_by_day[d] / max(total_weight, 1)
            n_req = int(req_carry)
            req_carry -= n_req
            for _ in range(n_req):
                u = self.pick_user()
                if u is None:
                    break
                self.seq += 1
                events.append((day_start + self.rng.random() * 86400, self.seq, "parse", u))
            # occasional account events and race probes
            active = sum(len(p) for p in self.pools.values())
            if active:
                for kind, per_day in (("rotate", 1.5), ("google", 1.0), ("probe_spend", 0.5 + 2 * abuse),
                                      ("probe_same_doc", 0.5 + 2 * abuse), ("probe_proof", 0.2 + 1 * abuse),
                                      ("probe_rotate_pay", 0.1 + 0.5 * abuse)):
                    for _ in range(int(per_day) + (self.rng.random() < per_day % 1)):
                        pool = self.pools[SPENDER] if kind.startswith("probe") and self.pools[SPENDER] \
                            and self.rng.random() < 0.5 else (self.pools[STEADY] or self.pools[HEAVY])
                        if pool:
                            self.seq += 1
                            events.append((day_start + self.rng.random() * 86400, self.seq, kind,
                                           self.rng.choice(pool)))
            # farmers come back every day
            for u in self.rng.sample(self.pools[FARMER], min(len(self.pools[FARMER]), 2 + 8 * abuse)):
                self.seq += 1
                events.append((day_start + self.rng.random() * 86400, self.seq, "farm", u))
            self.seq += 1
            events.append((day_start + 86399, self.seq, "meter_flush", None))
            # due scheduled events
            due = [e for e in self.queue if e[0] < day_start + 86400]
            self.queue = [e for e in self.queue if e[0] >= day_start + 86400]
            events.extend(due)
            events.sort()
            for ts, _, kind, payload in events:
                CLOCK.now = max(ts, day_start)
                t_op = perf()
                try:
                    await self.handle(kind, payload)
                except Exception as exc:  # noqa: BLE001
                    self.record_unexpected(f"handle:{kind}", exc)
                self.timing[kind] += perf() - t_op
                self.timing_n[kind] += 1
            # metered B2B traffic, through the same run_parse
            await self.metered_day(d)
            CLOCK.now = day_start + 86399.5
            next_day = START + timedelta(days=d + 1)
            if next_day.month != (START + timedelta(days=d)).month:
                await self.month_end(m)
            if next_day.year != (START + timedelta(days=d)).year or d == 0:
                await self.memory_snapshot(day_str(CLOCK.now))
            if d % 30 == 0:
                el = perf() - t0
                print(f"[{self.args.scenario}] {day_str(day_start)[:10]} day {d}/{days} elapsed {el:.0f}s "
                      f"parses {self.c['parse_requests']} signups {self.c['signup_attempts']} "
                      f"violations {sum(self.v.counts.values())} unexpected {sum(self.unexpected.values())} "
                      f"{dict(self.v.counts) or ''}", flush=True)
        # drain: webhooks, captures and eCheck clearances still queued after the last day
        self.queue.sort()
        drained = 0
        while self.queue:
            ts, _, kind, payload = self.queue.pop(0)
            if kind in ("parse", "arrive", "farm", "rotate", "google") or kind.startswith("probe"):
                continue
            CLOCK.now = ts
            try:
                await self.handle(kind, payload)
            except Exception as exc:  # noqa: BLE001
                self.record_unexpected(f"handle:{kind}", exc)
            drained += 1
        self.c["drained_after_end"] = drained
        CLOCK.now = max(CLOCK.now, (START + timedelta(days=days)).timestamp() - 1)
        final = await self.final_checks()
        final["http_slice"] = await asyncio.to_thread(http_slice, self.args)
        # run the queue that is still due inside the window? (anything left is after the end)
        result = {
            "scenario": self.args.scenario, "seed": self.args.seed, "users": self.n_users,
            "simulated_days": days, "period": [START.isoformat(), END.isoformat()],
            "wall_seconds": round(perf() - t0, 1),
            "class_counts": {CLASS_NAMES[c]: self.cls.count(c) for c in range(7)},
            "counters": dict(sorted(self.c.items())),
            "final": final,
            "violations": dict(self.v.counts),
            "violation_examples": self.v.examples,
            "unexpected_exceptions": dict(self.unexpected),
            "unexpected_tracebacks": self.unexpected_tb,
            "monthly_checks": self.monthly,
            "memory": self.memory,
            "fakeredis_keys_end": await self.redis.dbsize(),
            "seconds_by_event": {k: [self.timing_n[k], round(v, 1)] for k, v in self.timing.most_common()},
        }
        return result

    async def metered_day(self, d: int) -> None:
        n = self.rng.randint(0, 3)
        for _ in range(n):
            kid = self.rng.choice(self.metered_kids)
            doc = Doc(f"m{d}:{self.rng.random()}", self.rng.randint(1, 40), "invoice", 0.95, None)
            DOCS[doc.sha] = doc
            acct = Account(key_id=kid, plan="metered", status="active", stripe_customer_id=f"cus_sim{self.metered_kids.index(kid)}")
            try:
                res = await s_mod.run_parse(self.svc, doc.pdf, doc.schema, acct)
            except Exception as exc:  # noqa: BLE001
                self.record_unexpected("metered_parse", exc)
                continue
            p = res["billing"]["pages_charged"]
            self.metered_pages += p
            self.c["pages_billed"] += p


def http_slice(args: argparse.Namespace) -> dict[str, Any]:
    """Out-of-range and malformed inputs through the real FastAPI app (own fakeredis, same offline fakes).

    No request here makes the app fetch a URL: every document is inline base64, every provider is a fake.
    """
    from fastapi.testclient import TestClient

    from src.main import create_app

    settings = Settings(
        _env_file=None, STRUCTURA_ADMIN_TOKEN="sim-admin", STRUCTURA_PUBLIC_BASE_URL="https://structura.sim",
        STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET, PAYPAL_CLIENT_ID="sim-pp", PAYPAL_CLIENT_SECRET="sim-pp-secret",
        PAYPAL_WEBHOOK_ID="WH-SIM", PAYPAL_API_BASE="https://paypal.sim", GOOGLE_CLIENT_ID=GOOGLE_CLIENT,
        STRUCTURA_FAILURE_LOG=str(Path(args.out) / "failed-http.jsonl"))
    rng = random.Random(args.seed + 7)
    stripe_fake, pp = SimStripe(rng), SimPayPal()
    svc = s_mod.build_services(settings, fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer()), llm=None,
                               gateway=stripe_fake, proof_verifier=stripe_fake.verify_payment_intent,  # type: ignore
                               paypal_transport=pp.transport(), google_transport=google_transport())
    client = TestClient(create_app(svc), raise_server_exceptions=False)
    admin = {"X-Admin-Token": "sim-admin"}
    out: dict[str, Any] = {"requests": 0, "server_errors": [], "status_counts": collections.Counter()}

    def call(method: str, url: str, **kw: Any) -> Any:
        r = client.request(method, url, **kw)
        out["requests"] += 1
        out["status_counts"][str(r.status_code)] += 1
        if r.status_code >= 500 and r.status_code not in (502, 503):
            out["server_errors"].append({"call": f"{method} {url}", "status": r.status_code, "body": r.text[:200]})
        return r

    key = call("POST", "/v1/keys", json={"email": "http-slice@example.com"}).json()
    auth = {"Authorization": f"Bearer {key['api_key']}"}

    def balance() -> int:
        return call("GET", "/v1/usage", headers=auth).json()["credit_balance_pages"]

    start = balance()
    for email in ["", "x", "a@b", "@@", "a" * 10_000 + "@example.com", "ü@ü.de", None, 5, ["a@b.co"]]:
        call("POST", "/v1/keys", json={"email": email})
    call("POST", "/v1/keys", content=b"not json", headers={"content-type": "application/json"})
    for pages in [-1, 0, 1, 99, 1_000_000, 1_000_001, 10**18, "abc", 1.5, None]:
        call("POST", "/v1/credits/checkout", json={"pages": pages}, headers=auth)
    for pages in [-5, 0, 100_001, 10**12, "x"]:
        call("POST", "/v1/credits/paypal/order", json={"pages": pages}, headers=auth)
    call("POST", "/v1/credits/paypal/order", json={"pages": 100, "method": "crypto"}, headers=auth)
    for oid in ["", "x" * 65, "PPSIM_unknown", "ORDER/with/slashes"]:
        call("POST", "/v1/credits/paypal/capture", json={"order_id": oid}, headers=auth)
    call("POST", "/admin/keys", json={"customer": "c", "credits": -5}, headers=admin)
    call("POST", "/admin/keys", json={"customer": "c", "monthly_llm_cap_usd": -1}, headers=admin)
    call("POST", "/admin/keys", json={"customer": "c", "plan": "free_forever"}, headers=admin)
    call("POST", f"/admin/keys/{key['key_id']}/credits?pages=5", headers={"X-Admin-Token": "wrong"})
    for proof in ["not_pi", "pi_" + "x" * 5000, "pi_unknown", " pi_ "]:
        call("POST", "/v1/parse/url", json={"schema": "boq", "pdf_base64": "AAAA"}, headers={"X-Payment-Proof": proof})
    call("POST", "/v1/parse/url", json={"schema": "boq", "pdf_base64": "%%%not-base64"}, headers=auth)
    call("POST", "/v1/parse/url", json={"schema": "nope", "pdf_base64": "AAAA"}, headers=auth)
    call("GET", "/v1/usage/history?months=0", headers=auth)
    call("GET", "/v1/usage/history?months=10000", headers=auth)
    call("GET", "/v1/usage?month=not-a-month", headers=auth)
    # Stripe webhooks: bad signature, a stale signature (a captured request sent again an hour later), unsigned
    stripe_fake.sessions["cs_http"] = {"key_id": key["key_id"], "pages": 100, "amount_total": 300, "paid": True}
    body = json.dumps(stripe_fake.completed_event("cs_http")).encode()
    call("POST", "/billing/stripe/webhook", content=body, headers={"stripe-signature": "t=1,v1=deadbeef"})
    stale = SimStripe.sign(body)
    CLOCK.now += 3600
    call("POST", "/billing/stripe/webhook", content=body, headers={"stripe-signature": stale})
    call("POST", "/billing/stripe/webhook", content=body)
    for raw in [b"not json", b"[1,2]", b"{}", json.dumps({"event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {
            "supplementary_data": {"related_ids": {"order_id": "PPSIM_unknown"}}}}).encode()]:
        call("POST", "/billing/paypal/webhook", content=raw)
    end = balance()
    out["balance_unchanged_by_bad_input"] = start == end
    out["balance_start"], out["balance_end"] = start, end
    # an admin adjustment can take a balance below zero (admin-only); measured, not counted as a violation
    k2 = call("POST", "/admin/keys", json={"customer": "neg"}, headers=admin).json()
    r = call("POST", f"/admin/keys/{k2['key_id']}/credits?pages=-100", headers=admin)
    out["admin_negative_adjustment_balance"] = r.json().get("credit_balance_pages")
    out["status_counts"] = dict(out["status_counts"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), default="steady")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--users", type=int, default=1_000_000)
    ap.add_argument("--requests", type=int, default=200_000, help="parse requests executed over the five years")
    ap.add_argument("--out", default="sim-out")
    ap.add_argument("--days", type=int, default=0, help="stop early (profiling); 0 = the full five years")
    args = ap.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    args.out = str(out)
    os.chdir(out)  # Settings never reads the repo's .env: the working directory has none
    # Millions of long-lived objects (users, documents, the fake Redis store) make every full GC pass slow;
    # collect young objects as usual and leave full passes to the monthly gc.collect() in the main loop.
    gc.set_threshold(50_000, 50, 10**9)
    result = asyncio.run(Sim(args).run())
    (out / "result.json").write_text(json.dumps(result, indent=2, default=str))
    bad = sum(result["violations"].values()) + sum(result["unexpected_exceptions"].values())
    print(json.dumps({k: result[k] for k in ("scenario", "seed", "users", "wall_seconds", "violations",
                                             "unexpected_exceptions")}, indent=2))
    print(json.dumps(result["final"], indent=2))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
