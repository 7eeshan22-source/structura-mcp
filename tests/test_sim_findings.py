"""Regression tests for the bugs the five-year simulation (sim/simulate.py) found.

Each test failed on 3ef99b9 and passes with the fix. Concurrency tests use a Redis client that yields to the
event loop before every command, as a networked client does, so ``asyncio.gather`` interleaves the calls.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

import fakeredis
import pytest

import src.billing.guardrails as guardrails_mod
import src.billing.metering as metering
from src.billing.guardrails import PREFIX
from src.billing.metering import BillingError, Forbidden
from src.services import build_services, set_services


class YieldingRedis(fakeredis.FakeAsyncRedis):
    async def execute_command(self, *args, **kwargs):
        await asyncio.sleep(0)
        return await super().execute_command(*args, **kwargs)


@pytest.fixture
def ysvc(settings, gateway):
    svc = build_services(settings, YieldingRedis(server=fakeredis.FakeServer()), llm=None, gateway=gateway,
                         proof_verifier=gateway.verify_payment_intent)
    set_services(svc)
    yield svc
    set_services(None)


@pytest.fixture
def clock(monkeypatch):
    """Moves time.time (fakeredis TTLs) and datetime.now (month keys) together."""
    state = {"now": datetime(2027, 3, 15, 12, tzinfo=UTC).timestamp()}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(state["now"], tz)

    monkeypatch.setattr(time, "time", lambda: state["now"])
    monkeypatch.setattr(metering, "datetime", Clock)
    monkeypatch.setattr(guardrails_mod, "datetime", Clock)
    return state


def _checkout_event(event_id: str, session_id: str, key_id: str, pages: int) -> dict:
    return {"id": event_id, "type": "checkout.session.completed", "data": {"object": {
        "id": session_id, "payment_status": "paid", "amount_total": pages * 8, "currency": "usd",
        "metadata": {"structura_key_id": key_id, "structura_pages": str(pages)}}}}


async def _balance(svc, kid: str) -> int:
    return int(await svc.redis.get(f"{PREFIX}credits:{kid}") or 0)


# 1. Stripe resends an event after the 7-day event-id window: the session must not be credited twice.
async def test_stripe_event_resent_after_a_week_credits_once(services, clock):
    key = await services.billing.create_api_key("c")
    event = _checkout_event("evt_1", "cs_1", key["key_id"], 500)
    assert (await services.billing.handle_stripe_event(event)).startswith("credited")
    clock["now"] += 9 * 86400  # the dashboard "Resend" works for events up to 30 days old
    assert await services.billing.handle_stripe_event(event) == "duplicate"
    assert await _balance(services, key["key_id"]) == 500
    # a different, genuinely new session is still credited
    assert (await services.billing.handle_stripe_event(_checkout_event("evt_2", "cs_2", key["key_id"], 100))
            ).startswith("credited")
    assert await _balance(services, key["key_id"]) == 600
    assert len((await services.billing.purchases(
        metering.Account(key_id=key["key_id"], plan="prepaid", status="active")))["purchases"]) == 2


# 2. A burst of concurrent signups from one address must not pass the per-IP (or global) limit.
async def test_concurrent_signups_respect_the_ip_limit(ysvc):
    limit = ysvc.settings.signup_per_ip_per_day
    results = await asyncio.gather(*(ysvc.billing.signup(f"farm+{i}@gmail.com", "203.0.113.9") for i in range(20)),
                                   return_exceptions=True)
    ok = [r for r in results if isinstance(r, dict)]
    limited = [r for r in results if isinstance(r, BillingError) and r.code == "signup_rate_limited"]
    assert len(ok) == limit and len(limited) == 20 - limit
    # an email turned away by the limit is not left reserved: it can sign up from elsewhere
    turned_away = next(f"farm+{i}@gmail.com" for i, r in enumerate(results) if isinstance(r, BillingError))
    assert (await ysvc.billing.signup(turned_away, "198.51.100.1"))["credits_pages"] == ysvc.settings.free_trial_pages


async def test_concurrent_signups_respect_the_daily_global_limit(ysvc):
    ysvc.settings.signup_global_per_day = 5
    results = await asyncio.gather(*(ysvc.billing.signup(f"u{i}@example.com", f"192.0.2.{i}") for i in range(30)),
                                   return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 5


# 3. Two replacements of the same key at once (double click) must leave one live key holding the pages.
async def test_double_rotate_leaves_one_active_key_with_the_pages(ysvc):
    key = await ysvc.billing.create_api_key("c", credits=40)
    await ysvc.billing.record_purchase(key["key_id"], "paypal", "O1", 40, "1.20", "USD")
    results = await asyncio.gather(ysvc.billing.rotate_key(key["key_id"]), ysvc.billing.rotate_key(key["key_id"]),
                                   return_exceptions=True)
    ok = [r for r in results if isinstance(r, dict)]
    assert len(ok) == 1, results
    assert isinstance(next(r for r in results if not isinstance(r, dict)), Forbidden)
    new = ok[0]
    assert new["credits_pages"] == 40 and await _balance(ysvc, new["key_id"]) == 40
    assert await _balance(ysvc, key["key_id"]) == 0
    statuses = [await ysvc.redis.hget(f"{PREFIX}key:{k}", "status") for k in (key["key_id"], new["key_id"])]
    assert statuses == [b"revoked", b"active"]
    assert await ysvc.redis.llen(f"{PREFIX}purchases:{new['key_id']}") == 1
    # still only one active key: no orphan record was written by the replacement that lost
    keys = [k async for k in ysvc.redis.scan_iter(match=f"{PREFIX}key:*")]
    assert len(keys) == 2


# 4. An agent retrying the same document while the first call is still running is charged once.
async def test_in_flight_retry_of_same_document_is_charged_once(ysvc):
    key = await ysvc.billing.create_api_key("c", credits=50)
    acct = await ysvc.billing.resolve_account(key["api_key"], None)
    a, b = await asyncio.gather(ysvc.billing.charge(acct, 7, "sha1", "boq"), ysvc.billing.charge(acct, 7, "sha1", "boq"))
    assert sorted([a.free, b.free]) == [False, True]
    assert await _balance(ysvc, key["key_id"]) == 43


async def test_insufficient_credits_does_not_mark_the_document_as_paid(services):
    key = await services.billing.create_api_key("c", credits=2)
    acct = await services.billing.resolve_account(key["api_key"], None)
    with pytest.raises(BillingError):
        await services.billing.charge(acct, 7, "sha1", "boq")
    await services.billing.add_credits(key["key_id"], 10)
    charge = await services.billing.charge(acct, 7, "sha1", "boq")
    assert not charge.free and await _balance(services, key["key_id"]) == 5


# 5. The usage event log must not grow without bound (it had no TTL and no trim).
async def test_usage_event_log_is_bounded(services, monkeypatch):
    monkeypatch.setattr(metering, "USAGE_EVENTS_KEPT", 5, raising=False)
    key = await services.billing.create_api_key("c", credits=100)
    acct = await services.billing.resolve_account(key["api_key"], None)
    for i in range(12):
        await services.billing.record_usage(await services.billing.charge(acct, 1, f"s{i}", "boq"), 0.0, 0, False)
    assert await services.redis.llen(f"{PREFIX}usage_events") == 5


# 6. /v1/usage/history promises up to 24 months, but usage hashes expired after 400 days.
async def test_usage_history_still_shows_a_month_from_20_months_ago(services, clock):
    key = await services.billing.create_api_key("c", credits=100)
    acct = await services.billing.resolve_account(key["api_key"], None)
    await services.billing.record_usage(await services.billing.charge(acct, 9, "s", "boq"), 0.0, 0, False)
    clock["now"] = datetime(2028, 11, 15, 12, tzinfo=UTC).timestamp()
    rows = (await services.billing.usage_history(acct, 24))["months"]
    row = next(r for r in rows if r["month"] == "2027-03")
    assert row["pages_billed"] == 9


# 7. The schema fingerprint is part of every cache key; it rebuilt the pydantic JSON schema on each access.
def test_schema_fingerprint_is_built_once(monkeypatch):
    from src.schemas import SchemaSpec, boq

    spec = SchemaSpec(name="boq", version=boq.SCHEMA_VERSION, description="", root_model=boq.ROOT_MODEL,
                      line_item_model=boq.LINE_ITEM_MODEL, line_items_field=boq.LINE_ITEMS_FIELD, csv_columns=[])
    calls = []
    original = spec.input_json_schema
    monkeypatch.setattr(SchemaSpec, "input_json_schema", lambda self: calls.append(1) or original())
    first = spec.fingerprint
    assert all(spec.fingerprint == first for _ in range(5))
    assert len(calls) == 1


# 8. A payment (or a page refund) that looked up the key just before the key was replaced must still reach the
#    new key, not the replaced one, where nobody can spend it.
@pytest.fixture
def rotate_after_lookup(monkeypatch):
    """The first key lookup returns the old key and then replaces it, as a rotation landing right there would."""
    state = {"svc": None, "done": False, "new": None}
    real = metering.current_key_id

    async def lookup(redis, key_id, hops=10):
        found = await real(redis, key_id, hops)
        if not state["done"]:
            state["done"] = True
            state["new"] = await state["svc"].billing.rotate_key(found)
        return found

    import src.billing.paypal as paypal_mod

    monkeypatch.setattr(metering, "current_key_id", lookup)
    monkeypatch.setattr(paypal_mod, "current_key_id", lookup)
    return state


async def test_paypal_credit_follows_a_key_replaced_mid_credit(services, rotate_after_lookup):
    rotate_after_lookup["svc"] = services
    key = await services.billing.create_api_key("c", credits=10)
    record = {"key_id": key["key_id"], "pages": "100", "amount": "8.00", "currency": "USD"}
    await services.redis.hset(f"{PREFIX}paypal:order:O1", mapping=record)
    out = await services.paypal._credit("O1", record, {"id": "CAP1", "amount": {"currency_code": "USD", "value": "8.00"}},
                                        "test")
    new = rotate_after_lookup["new"]["key_id"]
    assert out["status"] == "credited" and out["credit_balance_pages"] == 110
    assert await _balance(services, new) == 110 and await _balance(services, key["key_id"]) == 0


async def test_stripe_credit_follows_a_key_replaced_mid_credit(services, rotate_after_lookup):
    rotate_after_lookup["svc"] = services
    key = await services.billing.create_api_key("c", credits=10)
    assert (await services.billing.handle_stripe_event(_checkout_event("evt_9", "cs_9", key["key_id"], 100))
            ).startswith("credited")
    new = rotate_after_lookup["new"]["key_id"]
    assert await _balance(services, new) == 110 and await _balance(services, key["key_id"]) == 0


async def test_page_refund_follows_a_key_replaced_while_reading(services):
    key = await services.billing.create_api_key("c", credits=10)
    acct = await services.billing.resolve_account(key["api_key"], None)
    charge = await services.billing.charge(acct, 4, "sha", "boq")
    new = await services.billing.rotate_key(key["key_id"])  # replaced while the document is being read
    await services.billing.refund(charge)  # the read failed
    assert await _balance(services, new["key_id"]) == 10 and await _balance(services, key["key_id"]) == 0
