"""Shared fixtures: in-memory Redis, a scripted fake LLM, and a fully wired service container."""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import fakeredis
import pytest

from src.config import Settings
from src.services import Services, build_services, set_services
from tests.fixtures import samples


class FakeLLM:
    """Implements StructuredLLM; returns a canned JSON document and records every call."""

    model = "fake-llm-1"

    def __init__(self, document: dict[str, Any] | None = None, tokens: tuple[int, int] = (2000, 800)) -> None:
        self.document = document or {}
        self.tokens = tokens
        self.calls: list[dict[str, Any]] = []

    async def complete_json(self, system, user_text, images, json_schema, name):
        self.calls.append({"user_text": user_text, "images": images, "schema": json_schema, "name": name})
        return json.dumps(self.document, default=_default), *self.tokens


def _default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return float(o)
    if hasattr(o, "isoformat"):
        return o.isoformat()
    raise TypeError(type(o))


class FakeGateway:
    """Stand-in for StripeGateway (no network)."""

    enabled = False

    def __init__(self) -> None:
        self.meter_events: list[tuple[str, int, str, int]] = []
        self.intents: dict[str, dict[str, Any]] = {}

    async def ready(self) -> bool:
        return bool(self.enabled)

    async def verify_payment_intent(self, pi_id: str) -> dict[str, Any]:
        if pi_id not in self.intents:
            raise RuntimeError("no such payment intent")
        return self.intents[pi_id]

    async def send_meter_event(self, customer_id: str, pages: int, identifier: str, ts: int) -> None:
        self.meter_events.append((customer_id, pages, identifier, ts))

    async def create_credit_checkout(self, key_id: str, pages: int) -> str:
        return f"https://checkout.stripe.test/{key_id}/{pages}"

    def construct_event(self, payload: bytes, signature: str) -> Any:
        import stripe

        return stripe.Webhook.construct_event(payload, signature, "whsec_test")


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        STRUCTURA_ADMIN_TOKEN="admin-secret",
        STRUCTURA_FAILURE_LOG=str(tmp_path / "failed.jsonl"),
        STRUCTURA_PUBLIC_BASE_URL="https://structura.test",
        STRIPE_WEBHOOK_SECRET="whsec_test",
        STRUCTURA_BREAKER_MIN_REVENUE_USD=1.0,
        # Pinned so these tests don't move when the default price or free pages change.
        STRUCTURA_PRICE_PER_PAGE_USD=0.08,
        STRUCTURA_FREE_TRIAL_PAGES=0,
    )


@pytest.fixture
def redis():
    return fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def make_services(settings, redis, gateway):
    def _make(llm: Any = None) -> Services:
        svc = build_services(settings, redis, llm=llm, gateway=gateway, proof_verifier=gateway.verify_payment_intent)
        set_services(svc)
        return svc

    yield _make
    set_services(None)


@pytest.fixture
def services(make_services) -> Iterator[Services]:
    yield make_services(None)


@pytest.fixture(scope="session")
def sample_pdfs() -> dict[str, tuple[bytes, str, dict[str, Any]]]:
    built = {name: builder() for name, builder in samples.SAMPLES.items()}
    built["boq_alien_headers"] = samples.boq_alien_headers()
    return built
