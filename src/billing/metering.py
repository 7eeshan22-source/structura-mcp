"""Per-page usage metering, prepaid credits, payment proofs and Stripe metered billing.

Billing modes (per API key, field ``plan``):

* ``prepaid`` - pages are deducted atomically (Redis Lua) from ``credits:{key_id}``.
  Top up via Stripe Checkout (``POST /v1/credits/checkout``), PayPal (``/v1/credits/paypal/*``,
  see ``src/billing/paypal.py``) or an ``X-Payment-Proof``.
* ``metered`` - postpaid. Usage is pushed as Stripe Billing Meter events
  (``event_name=STRIPE_METER_EVENT_NAME``, ``payload.value=pages``) by ``StripeReporter``.

Agents without an API key can pay per request with ``X-Payment-Proof: pi_...`` (a
succeeded Stripe PaymentIntent). The proof is verified once with Stripe, converted
to a page balance at $0.03/page and is single-use per PaymentIntent (replay safe);
any unspent pages stay attached to that proof for later calls.

Every charge records revenue in the margin circuit-breaker and the per-key monthly
usage hash. Re-parsing the same document+schema with the same key within 24h is free.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

from src.billing.guardrails import MICRO, PREFIX, Guardrails, month_key
from src.config import Settings

logger = logging.getLogger(__name__)
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[a-z]{2,}")

API_KEY_PREFIX = "sk_struct_"

_DEDUCT_LUA = """
local bal = tonumber(redis.call('GET', KEYS[1]) or '0')
local need = tonumber(ARGV[1])
if bal < need then return {0, bal} end
local left = redis.call('DECRBY', KEYS[1], need)
return {1, left}
"""

_CLAIM_PROOF_LUA = """
if redis.call('SET', KEYS[1], ARGV[1], 'NX') then
  redis.call('INCRBY', KEYS[2], tonumber(ARGV[2]))
  return 1
end
return 0
"""


# Counts one signup against every limit, or against none if any is already full (atomic, so a burst of
# concurrent signups from one address can't all pass a check made before any of them was counted).
_RESERVE_SIGNUP_LUA = """
for i = 1, #KEYS do
  if tonumber(redis.call('GET', KEYS[i]) or '0') >= tonumber(ARGV[i]) then return 0 end
end
for i = 1, #KEYS do
  redis.call('INCR', KEYS[i])
  redis.call('EXPIRE', KEYS[i], tonumber(ARGV[#KEYS + 1]))
end
return 1
"""

# Replaces a key in one step: only an active key can be replaced, and its pages and receipts move with it, so
# two replacements of the same key at once (a double click) can't both succeed, and no page is lost mid-way.
_ROTATE_LUA = """
if redis.call('HGET', KEYS[1], 'status') ~= 'active' then return {-1, 0} end
redis.call('HSET', KEYS[2], unpack(ARGV, 4))
redis.call('HSET', KEYS[1], 'status', 'revoked', 'replaced_by', ARGV[1], 'replaced_at', ARGV[2],
           'revoked_reason', ARGV[3])
local moved = tonumber(redis.call('GET', KEYS[3]) or '0')
redis.call('DEL', KEYS[3])
local balance = redis.call('INCRBY', KEYS[4], moved)
if redis.call('EXISTS', KEYS[5]) == 1 then redis.call('RENAME', KEYS[5], KEYS[6]) end
return {moved, balance}
"""

# Adds pages to a key unless it has been replaced (-2: the caller follows the replacement and tries again,
# so pages never land on a dead key). With a third key, adds at most once per marker (-1: already added),
# e.g. once per Stripe Checkout session or PayPal order, however many times or how late the event comes.
CREDIT_LIVE_KEY_LUA = """
if redis.call('HEXISTS', KEYS[1], 'replaced_by') == 1 then return -2 end
if #KEYS > 2 and not redis.call('SET', KEYS[3], ARGV[2], 'NX', 'EX', tonumber(ARGV[3])) then return -1 end
return redis.call('INCRBY', KEYS[2], tonumber(ARGV[1]))
"""

STRIPE_SESSION_CREDITED_TTL_S = 60 * 60 * 24 * 400
# Usage history goes back up to 24 months, so the monthly usage hashes must outlive that.
USAGE_TTL_S = 60 * 60 * 24 * 31 * 25
USAGE_EVENTS_KEPT = 100_000


def key_id_for(api_key: str) -> str:
    """Raw keys are never stored; Redis holds sha256 prefixes."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:24]


class BillingError(Exception):
    status_code = 400

    def __init__(self, code: str, message: str, hint: str = "", **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.hint, self.extra = code, message, hint, extra


class AuthError(BillingError):
    status_code = 401


class PaymentRequired(BillingError):
    status_code = 402


class Forbidden(BillingError):
    status_code = 403


PURCHASES_KEPT = 200


async def record_purchase(redis: Any, key_id: str, provider: str, order_id: str, pages: int, amount: str,
                          currency: str) -> None:
    """Keeps a receipt line for each credited payment (newest first, last 200)."""
    line = json.dumps({"at": datetime.now(UTC).isoformat(timespec="seconds"), "provider": provider,
                       "order_id": order_id, "pages": pages, "amount": amount, "currency": currency})
    key = f"{PREFIX}purchases:{key_id}"
    await redis.lpush(key, line)
    await redis.ltrim(key, 0, PURCHASES_KEPT - 1)


def email_hash_for(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:32]


async def current_key_id(redis: Any, key_id: str, hops: int = 10) -> str:
    """Follows a replaced key to the key that holds its pages now (keys are replaced by rotation or recovery)."""
    for _ in range(hops):
        nxt = await redis.hget(f"{PREFIX}key:{key_id}", "replaced_by")
        if not nxt:
            return key_id
        key_id = nxt.decode() if isinstance(nxt, bytes) else nxt
    return key_id


async def credit_live_key(script: Any, redis: Any, key_id: str, pages: int, once_key: str | None = None,
                          once_value: str = "1", once_ttl_s: int = 0) -> tuple[str, int]:
    """Adds ``pages`` to the key that holds the pages now and returns (that key, new balance), or -1 as the
    balance when ``once_key`` was already used. A key replaced between the lookup and the add is followed,
    instead of the pages being added to the replaced key, where nobody can spend them."""
    for _ in range(10):
        key_id = await current_key_id(redis, key_id)
        keys = [f"{PREFIX}key:{key_id}", f"{PREFIX}credits:{key_id}", *([once_key] if once_key else [])]
        result = int(await script(keys=keys, args=[pages, once_value, once_ttl_s]))
        if result != -2:
            return key_id, result
    raise BillingError("key_busy", "This key is being replaced; nothing was added yet.", "Retry in a moment.")


@dataclass
class Account:
    key_id: str
    plan: str  # prepaid | metered | proof
    status: str
    customer: str | None = None
    stripe_customer_id: str | None = None
    proof_id: str | None = None

    @property
    def credit_key(self) -> str:
        if self.plan == "proof" and self.proof_id:
            return f"{PREFIX}credits:proof:{self.proof_id}"
        return f"{PREFIX}credits:{self.key_id}"


@dataclass
class Charge:
    account: Account
    pages: int
    amount_usd: float
    free: bool
    balance_after: int | None
    dedupe_key: str | None


ProofVerifier = Callable[[str], Awaitable[dict[str, Any]]]


class StripeGateway:
    """Thin wrapper around the official ``stripe`` SDK (StripeClient, v1 namespace)."""

    def __init__(self, settings: Settings) -> None:
        import stripe

        self.settings = settings
        self.client = stripe.StripeClient(settings.stripe_secret_key) if settings.stripe_secret_key else None
        self._ready: tuple[bool, float] | None = None  # (key works for real payments, checked at)

    @property
    def enabled(self) -> bool:
        return self.client is not None

    async def ready(self) -> bool:
        """Whether Stripe accepts this server's key for real payments: a refused or test-mode key can't take
        money. Nothing is charged; the answer is kept for ten minutes (one minute after a refusal)."""
        if not self.client:
            return False
        if self._ready and time.time() - self._ready[1] < (600 if self._ready[0] else 60):
            return self._ready[0]
        import stripe

        try:
            balance = await asyncio.to_thread(self.client.v1.balance.retrieve)
            ok = bool(balance.livemode)
            if not ok:
                logger.warning("stripe key is in test mode: card checkout can't take real payments")
        except stripe.PermissionError:
            ok = True  # a restricted key that may still create checkouts
        except stripe.StripeError as exc:
            logger.warning("stripe key check failed: %s", type(exc).__name__)
            ok = False
        self._ready = (ok, time.time())
        return ok

    async def verify_payment_intent(self, pi_id: str) -> dict[str, Any]:
        if not self.client:
            raise BillingError("payments_unavailable", "Payment proofs are not enabled on this server.",
                               "Use an API key with prepaid credits instead.")
        pi = await asyncio.to_thread(self.client.v1.payment_intents.retrieve, pi_id)
        return {"id": pi.id, "status": pi.status, "currency": pi.currency,
                "amount_received": pi.amount_received, "metadata": dict(pi.metadata or {})}

    async def send_meter_event(self, customer_id: str, pages: int, identifier: str, ts: int) -> None:
        if not self.client:
            return
        await asyncio.to_thread(
            self.client.v1.billing.meter_events.create,
            {
                "event_name": self.settings.stripe_meter_event_name,
                "payload": {"stripe_customer_id": customer_id, "value": str(pages)},
                "identifier": identifier,
                "timestamp": ts,
            },
        )

    async def create_credit_checkout(self, key_id: str, pages: int) -> str:
        if not self.client:
            raise BillingError("payments_unavailable", "Stripe is not configured on this server.",
                               "Ask the operator to set STRIPE_SECRET_KEY.")
        import stripe

        unit_cents = int(round(self.settings.price_per_page_usd * 100))
        try:
            session = await self._create_checkout_session(key_id, pages, unit_cents)
        except stripe.StripeError as exc:
            logger.warning("stripe checkout failed: %s", exc)
            err = BillingError("payment_provider_error", "Stripe rejected the checkout request.",
                               "Retry later. If it persists, the operator should check the server logs: "
                               "STRIPE_SECRET_KEY must be a secret sk_ key and card payments must be enabled.")
            err.status_code = 502
            raise err from exc
        return session.url

    async def _create_checkout_session(self, key_id: str, pages: int, unit_cents: int) -> Any:
        return await asyncio.to_thread(
            self.client.v1.checkout.sessions.create,
            {
                "mode": "payment",
                "allowed_payment_method_types": ["card"],
                "success_url": self.settings.stripe_credit_success_url,
                "cancel_url": self.settings.stripe_credit_cancel_url,
                "line_items": [{
                    "quantity": pages,
                    "price_data": {"currency": "usd", "unit_amount": unit_cents,
                                   "product_data": {"name": "StructuraMCP parsed page credit"}},
                }],
                "metadata": {"structura_key_id": key_id, "structura_pages": str(pages)},
            },
        )

    def construct_event(self, payload: bytes, signature: str) -> Any:
        import stripe

        return stripe.Webhook.construct_event(payload, signature, self.settings.stripe_webhook_secret)


class BillingService:
    def __init__(self, redis: Redis, settings: Settings, guardrails: Guardrails,
                 gateway: StripeGateway | None = None, proof_verifier: ProofVerifier | None = None) -> None:
        self.redis = redis
        self.settings = settings
        self.guardrails = guardrails
        self.gateway = gateway or StripeGateway(settings)
        self.proof_verifier = proof_verifier or self.gateway.verify_payment_intent
        self._deduct = redis.register_script(_DEDUCT_LUA)
        self._claim = redis.register_script(_CLAIM_PROOF_LUA)
        self._reserve_signup = redis.register_script(_RESERVE_SIGNUP_LUA)
        self._rotate = redis.register_script(_ROTATE_LUA)
        self._credit_live = redis.register_script(CREDIT_LIVE_KEY_LUA)

    # -- keys ------------------------------------------------------------------
    async def create_api_key(self, customer: str, plan: str = "prepaid", credits: int = 0,
                             monthly_llm_cap_usd: float | None = None, stripe_customer_id: str | None = None) -> dict[str, Any]:
        if plan not in {"prepaid", "metered"}:
            raise BillingError("invalid_plan", f"Unknown plan '{plan}'.", "Use 'prepaid' or 'metered'.")
        api_key = API_KEY_PREFIX + secrets.token_urlsafe(32)
        kid = key_id_for(api_key)
        record = {"customer": customer, "plan": plan, "status": "active", "created_at": datetime.now(UTC).isoformat(),
                  "monthly_llm_cap_usd": str(monthly_llm_cap_usd if monthly_llm_cap_usd is not None
                                             else self.settings.default_monthly_llm_cap_usd)}
        if stripe_customer_id:
            record["stripe_customer_id"] = stripe_customer_id
            await self.redis.hset(f"{PREFIX}stripe_customers", stripe_customer_id, kid)
        await self.redis.hset(f"{PREFIX}key:{kid}", mapping=record)
        initial = credits
        if initial:
            await self.redis.incrby(f"{PREFIX}credits:{kid}", initial)
        return {"api_key": api_key, "key_id": kid, "plan": plan, "credits_pages": initial}

    async def _check_signup_limits(self, client_ip: str) -> list[tuple[str, int]]:
        day = datetime.now(UTC).strftime("%Y%m%d")
        limits = [
            (f"{PREFIX}signup:ip:{day}:{client_ip}", self.settings.signup_per_ip_per_day),
            (f"{PREFIX}signup:all:{day}", self.settings.signup_global_per_day),
        ]
        for key, limit in limits:
            if int(await self.redis.get(key) or 0) >= limit:
                err = BillingError("signup_rate_limited", "Too many new keys today.",
                                   "Try again tomorrow, or buy credits with an existing key via POST /v1/credits/checkout.")
                err.status_code = 429
                raise err
        return limits

    async def _count_signup(self, limits: list[tuple[str, int]], email_hash: str) -> None:
        """Counts the signup against the limits atomically; if a concurrent signup filled them first, gives
        the email back and answers 429 like the check above."""
        ok = await self._reserve_signup(keys=[k for k, _ in limits], args=[n for _, n in limits] + [60 * 60 * 26])
        if not int(ok):
            await self.redis.delete(f"{PREFIX}signup:email:{email_hash}")
            err = BillingError("signup_rate_limited", "Too many new keys today.",
                               "Try again tomorrow, or buy credits with an existing key via POST /v1/credits/checkout.")
            err.status_code = 429
            raise err

    async def _new_signup_key(self, email: str, email_hash: str, via: str) -> dict[str, Any]:
        created = await self.create_api_key(f"signup:{email_hash}", "prepaid", self.settings.free_trial_pages)
        await self.redis.hset(f"{PREFIX}key:{created['key_id']}", mapping={"email": email, "signup_via": via})
        # The email now points at its key, so a verified sign-in (Google) can replace a lost key later.
        await self.redis.set(f"{PREFIX}signup:email:{email_hash}", created["key_id"])
        return created

    async def signup(self, email: str, client_ip: str) -> dict[str, Any]:
        """Self-serve key with the configured free trial pages; one per email, rate limited per IP."""
        email = email.strip().lower()
        if not EMAIL_RE.fullmatch(email) or len(email) > 254:
            raise BillingError("invalid_email", "That email address does not look valid.",
                               "Send JSON {\"email\": \"you@example.com\"}.")
        email_hash = email_hash_for(email)
        limits = await self._check_signup_limits(client_ip)
        if not await self.redis.set(f"{PREFIX}signup:email:{email_hash}", "pending", nx=True):
            err = BillingError("email_already_registered", "A key was already issued for this email.",
                               "Use your existing key; buy more pages with POST /v1/credits/checkout. "
                               "Lost it? Sign in with Google with this email to get a new key with your pages.")
            err.status_code = 409
            raise err
        await self._count_signup(limits, email_hash)
        return await self._new_signup_key(email, email_hash, "email")

    async def buyer_key(self, client_ip: str) -> dict[str, Any]:
        """An empty key for someone who wants to pay without giving an email. No free pages: those stay one per email."""
        day = datetime.now(UTC).strftime("%Y%m%d")
        for key, limit in ((f"{PREFIX}buyer:ip:{day}:{client_ip}", self.settings.buyer_keys_per_ip_per_day),
                           (f"{PREFIX}buyer:all:{day}", self.settings.buyer_keys_global_per_day)):
            used = int(await self.redis.incr(key))
            if used == 1:
                await self.redis.expire(key, 60 * 60 * 26)
            if used > limit:
                err = BillingError("signup_rate_limited", "Too many new keys today.",
                                   "Pay with the key you already have, or try again tomorrow.")
                err.status_code = 429
                raise err
        return await self.create_api_key("buyer", "prepaid", 0)

    async def google_signin(self, email: str, client_ip: str) -> dict[str, Any]:
        """Key for a Google-verified email: a new key with the free pages the first time; after that a
        replacement key that keeps the pages and purchases (the old key stops working)."""
        email = email.strip().lower()
        email_hash = email_hash_for(email)
        mapping = await self.redis.get(f"{PREFIX}signup:email:{email_hash}")
        current = mapping.decode() if isinstance(mapping, bytes) else mapping
        if current is None:
            limits = await self._check_signup_limits(client_ip)
            if await self.redis.set(f"{PREFIX}signup:email:{email_hash}", "pending", nx=True):
                await self._count_signup(limits, email_hash)
                created = await self._new_signup_key(email, email_hash, "google")
                return {**created, "recovered": False}
            mapping = await self.redis.get(f"{PREFIX}signup:email:{email_hash}")
            current = mapping.decode() if isinstance(mapping, bytes) else mapping
        old_kid = await current_key_id(self.redis, current) if current and current not in ("1", "pending") else None
        if not old_kid or not await self.redis.exists(f"{PREFIX}key:{old_kid}"):
            err = BillingError("key_not_recoverable", "A key was issued for this email before recovery was possible.",
                               "Use the key you saved at sign-up (check for the downloaded key file), "
                               "or contact support from this email.")
            err.status_code = 409
            raise err
        rotated = await self.rotate_key(old_kid, reason="google_recovery")
        await self.redis.set(f"{PREFIX}signup:email:{email_hash}", rotated["key_id"])  # even if the key had no email
        return {**rotated, "recovered": True}

    async def rotate_key(self, old_kid: str, reason: str = "rotated") -> dict[str, Any]:
        """Issues a new key that carries over the pages, receipts and settings; the old key stops working."""
        raw = await self.redis.hgetall(f"{PREFIX}key:{old_kid}")
        rec = {(k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
               for k, v in raw.items()}
        if not rec:
            raise AuthError("invalid_api_key", "The API key is not recognised.", "")
        if rec.get("status") != "active":
            raise Forbidden("account_suspended", f"This API key is {rec.get('status')}.",
                            "Only an active key can be replaced.")
        api_key = API_KEY_PREFIX + secrets.token_urlsafe(32)
        kid = key_id_for(api_key)
        new_rec = {k: v for k, v in rec.items() if k not in {"replaced_by", "replaced_at", "status"}}
        new_rec.update({"status": "active", "created_at": datetime.now(UTC).isoformat(), "replaces": old_kid})
        # One atomic step: the old key is pointed at the new one (so a payment landing later follows it) and
        # its pages and receipts move, but only if it is still active, so a second replacement at once fails.
        fields = [x for pair in new_rec.items() for x in pair]
        moved, balance = (int(x) for x in await self._rotate(
            keys=[f"{PREFIX}key:{old_kid}", f"{PREFIX}key:{kid}", f"{PREFIX}credits:{old_kid}",
                  f"{PREFIX}credits:{kid}", f"{PREFIX}purchases:{old_kid}", f"{PREFIX}purchases:{kid}"],
            args=[kid, datetime.now(UTC).isoformat(), reason, *fields]))
        if moved < 0:
            raise Forbidden("account_suspended", "This API key is revoked.", "Only an active key can be replaced.")
        if rec.get("stripe_customer_id"):
            await self.redis.hset(f"{PREFIX}stripe_customers", rec["stripe_customer_id"], kid)
        if rec.get("email"):
            await self.redis.set(f"{PREFIX}signup:email:{email_hash_for(rec['email'])}", kid)
        logger.info("KEY_ROTATED old=%s new=%s reason=%s pages=%s", old_kid[:8], kid[:8], reason, moved)
        return {"api_key": api_key, "key_id": kid, "plan": rec.get("plan", "prepaid"), "credits_pages": balance,
                "replaced_key_id": old_kid}

    async def account_for_key(self, api_key: str) -> Account | None:
        kid = key_id_for(api_key)
        raw = await self.redis.hgetall(f"{PREFIX}key:{kid}")
        if not raw:
            return None
        rec = {(k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v) for k, v in raw.items()}
        return Account(key_id=kid, plan=rec.get("plan", "prepaid"), status=rec.get("status", "active"),
                       customer=rec.get("customer"), stripe_customer_id=rec.get("stripe_customer_id"))

    async def set_status(self, key_id: str, status: str) -> None:
        await self.redis.hset(f"{PREFIX}key:{key_id}", "status", status)

    async def add_credits(self, key_id: str, pages: int) -> int:
        return int(await self.redis.incrby(f"{PREFIX}credits:{key_id}", pages))

    async def balance(self, account: Account) -> int:
        raw = await self.redis.get(account.credit_key)
        return int(raw) if raw else 0

    # -- authentication --------------------------------------------------------------
    async def resolve_account(self, api_key: str | None, payment_proof: str | None) -> Account:
        account: Account | None = None
        if api_key:
            account = await self.account_for_key(api_key)
            if account is None:
                raise AuthError("invalid_api_key", "The API key is not recognised.",
                                "Send 'Authorization: Bearer sk_struct_...' or 'X-API-Key'; or pay per request "
                                "with an 'X-Payment-Proof' header.")
            if account.status == "revoked":
                raise Forbidden("key_replaced", "This API key was replaced by a newer key and no longer works.",
                                "Use the new key; your pages moved to it. Lost it? Sign in with Google again.")
            if account.status != "active":
                raise Forbidden("account_suspended", f"This API key is {account.status}.",
                                "Settle the outstanding Stripe invoice or contact support; the key reactivates "
                                "automatically when payment succeeds.")
        if payment_proof:
            await self._apply_proof(payment_proof, account)
            if account is None:
                proof_id = payment_proof.strip()
                account = Account(key_id=f"proof_{proof_id}", plan="proof", status="active", proof_id=proof_id)
        if account is None:
            raise PaymentRequired(
                "payment_required", "No API key or payment proof supplied.",
                "Retry with 'Authorization: Bearer <api key>' or 'X-Payment-Proof: <Stripe PaymentIntent id>'. "
                "No key yet? POST /v1/keys with {\"email\": \"...\"} for a free one with trial pages.",
                **self.payment_options(pages=None),
            )
        return account

    async def _apply_proof(self, proof: str, account: Account | None) -> None:
        proof_id = proof.strip()
        if not proof_id.startswith("pi_"):
            raise BillingError("invalid_payment_proof", "X-Payment-Proof must be a Stripe PaymentIntent id (pi_...).",
                               "Create and confirm a PaymentIntent in USD, then send its id.")
        claimed = await self.redis.exists(f"{PREFIX}proof:{proof_id}")
        if claimed:
            owner = await self.redis.get(f"{PREFIX}proof:{proof_id}")
            owner_s = owner.decode() if isinstance(owner, bytes) else owner
            if account is not None and owner_s not in (account.key_id, "anonymous"):
                raise Forbidden("payment_proof_reused", "This payment proof was already redeemed by another account.",
                                "Each PaymentIntent can be redeemed once.")
            return
        info = await self.proof_verifier(proof_id)
        if info.get("status") != "succeeded" or str(info.get("currency", "")).lower() != "usd":
            raise PaymentRequired("payment_not_settled",
                                  f"PaymentIntent {proof_id} is '{info.get('status')}' in '{info.get('currency')}'.",
                                  "Only succeeded USD PaymentIntents are accepted.", **self.payment_options(None))
        cents = int(info.get("amount_received") or 0)
        pages = math.floor(cents / (self.settings.price_per_page_usd * 100) + 1e-9)
        owner = account.key_id if account else "anonymous"
        target = f"{PREFIX}credits:{account.key_id}" if account else f"{PREFIX}credits:proof:{proof_id}"
        await self._claim(keys=[f"{PREFIX}proof:{proof_id}", target], args=[owner, pages])

    # -- charging --------------------------------------------------------------------
    def payment_options(self, pages: int | None, balance: int | None = None) -> dict[str, Any]:
        price = self.settings.price_per_page_usd
        base = self.settings.public_base_url.rstrip("/")
        out: dict[str, Any] = {
            "price_per_page_usd": price,
            "payment_options": [
                {"type": "credits_topup", "method": "POST", "url": f"{base}/v1/credits/checkout",
                 "body": {"pages": max(pages or 0, 100)}, "description": "Stripe Checkout link that adds page credits to your API key."},
                {"type": "x_payment_proof", "header": "X-Payment-Proof",
                 "description": "Send a succeeded USD Stripe PaymentIntent id (pi_...) worth at least amount_due_usd; "
                                "unused value stays attached to that proof."},
            ],
        }
        from src.billing.paypal import paypal_config  # local import: paypal imports this module

        if paypal_config(self.settings) is not None:
            paypal_option = {
                "type": "paypal_topup", "method": "POST", "url": f"{base}/v1/credits/paypal/order",
                "body": {"pages": max(pages or 0, 100)},
                "then": f"Open approve_url and pay with PayPal or a debit/credit card, then POST "
                        f"{base}/v1/credits/paypal/capture with {{\"order_id\": \"...\"}}.",
                "description": "PayPal checkout (PayPal balance or card) that adds page credits to your API key.",
            }
            # Put PayPal first when Stripe can't take the payment on this server.
            if self.gateway.enabled:
                out["payment_options"].append(paypal_option)
            else:
                out["payment_options"].insert(0, paypal_option)
        if pages is not None:
            out["pages_required"] = pages
            out["amount_due_usd"] = round(pages * price, 2)
        if balance is not None:
            out["credit_balance_pages"] = balance
        return out

    def _dedupe_key(self, account: Account, sha: str, schema: str) -> str:
        return f"{PREFIX}charged:{account.key_id}:{sha}:{schema}"

    async def charge(self, account: Account, pages: int, sha: str, schema: str) -> Charge:
        """Deduct pages atomically. Call BEFORE extraction; call ``refund`` if extraction fails."""
        dedupe = self._dedupe_key(account, sha, schema)
        # Claim the repeat window first: a retry sent while the first call is still running is then a free
        # repeat too, instead of passing the check before the first call has recorded its charge.
        if not await self.redis.set(dedupe, "1", nx=True, ex=86400):
            return Charge(account, pages, 0.0, True, None, None)
        amount = round(pages * self.settings.price_per_page_usd, 6)
        balance_after = None
        if account.plan in {"prepaid", "proof"}:
            ok, left = await self._deduct(keys=[account.credit_key], args=[pages])
            if not int(ok):
                await self.redis.delete(dedupe)
                raise PaymentRequired(
                    "insufficient_credits",
                    f"This document has {pages} page(s) (${amount:.2f}); your balance is {int(left)} page(s).",
                    "Top up via payment_options, or retry with an 'X-Payment-Proof' header.",
                    **self.payment_options(pages, int(left)),
                )
            balance_after = int(left)
        return Charge(account, pages, amount, False, balance_after, dedupe)

    async def refund(self, charge: Charge) -> None:
        if charge.free:
            return
        if charge.account.plan == "prepaid":
            # the key may have been replaced while the document was read: give the pages to the new key
            await credit_live_key(self._credit_live, self.redis, charge.account.key_id, charge.pages)
        elif charge.account.plan == "proof":
            await self.redis.incrby(charge.account.credit_key, charge.pages)
        if charge.dedupe_key:
            await self.redis.delete(charge.dedupe_key)

    async def record_usage(self, charge: Charge, llm_cost_usd: float, llm_pages: int, cache_hit: bool) -> None:
        acct = charge.account
        key = f"{PREFIX}usage:{acct.key_id}:{month_key()}"
        pipe = self.redis.pipeline()
        pipe.hincrby(key, "requests", 1)
        pipe.hincrby(key, "pages", 0 if charge.free else charge.pages)
        pipe.hincrby(key, "free_repeats", 1 if charge.free else 0)
        pipe.hincrby(key, "cache_hits", 1 if cache_hit else 0)
        pipe.hincrby(key, "llm_pages", llm_pages)
        pipe.hincrby(key, "llm_cost_micro_usd", int(round(llm_cost_usd * MICRO)))
        pipe.hincrby(key, "revenue_micro_usd", 0 if charge.free else int(round(charge.amount_usd * MICRO)))
        pipe.expire(key, USAGE_TTL_S)
        if not charge.free:
            event = {"key_id": acct.key_id, "stripe_customer_id": acct.stripe_customer_id, "plan": acct.plan,
                     "pages": charge.pages, "amount_usd": charge.amount_usd, "ts": int(time.time()),
                     "identifier": secrets.token_hex(12)}
            pipe.rpush(f"{PREFIX}usage_events", json.dumps(event))
            pipe.ltrim(f"{PREFIX}usage_events", -USAGE_EVENTS_KEPT, -1)  # newest only; it grew without bound
            if acct.plan == "metered" and acct.stripe_customer_id:
                pipe.rpush(f"{PREFIX}stripe:pending", json.dumps(event))
        await pipe.execute()
        if not charge.free:
            await self.guardrails.record_revenue(charge.amount_usd)

    async def usage(self, account: Account, month: str | None = None) -> dict[str, Any]:
        raw = await self.redis.hgetall(f"{PREFIX}usage:{account.key_id}:{month or month_key()}")
        data = {(k.decode() if isinstance(k, bytes) else k): int(v) for k, v in raw.items()}
        return {
            "month": month or month_key(),
            "plan": account.plan,
            "requests": data.get("requests", 0),
            "pages_billed": data.get("pages", 0),
            "amount_usd": round(data.get("revenue_micro_usd", 0) / MICRO, 2),
            "free_repeats": data.get("free_repeats", 0),
            "cache_hits": data.get("cache_hits", 0),
            "llm_pages": data.get("llm_pages", 0),
            "credit_balance_pages": await self.balance(account) if account.plan != "metered" else None,
            "price_per_page_usd": self.settings.price_per_page_usd,
        }

    async def usage_history(self, account: Account, months: int = 6) -> dict[str, Any]:
        """Pages billed, free repeats and spend for the last ``months`` calendar months, newest first."""
        now = datetime.now(UTC)
        year, month = now.year, now.month
        keys = []
        for _ in range(months):
            keys.append(f"{year:04d}-{month:02d}")
            year, month = (year, month - 1) if month > 1 else (year - 1, 12)
        pipe = self.redis.pipeline()
        for k in keys:
            pipe.hgetall(f"{PREFIX}usage:{account.key_id}:{k}")
        rows = []
        for k, raw in zip(keys, await pipe.execute(), strict=True):
            data = {(a.decode() if isinstance(a, bytes) else a): int(v) for a, v in (raw or {}).items()}
            rows.append({"month": k, "requests": data.get("requests", 0), "pages_billed": data.get("pages", 0),
                         "free_repeats": data.get("free_repeats", 0),
                         "amount_usd": round(data.get("revenue_micro_usd", 0) / MICRO, 2)})
        return {"months": rows,
                "credit_balance_pages": await self.balance(account) if account.plan != "metered" else None,
                "price_per_page_usd": self.settings.price_per_page_usd}

    # -- Receipts --------------------------------------------------------------------------
    async def record_purchase(self, key_id: str, provider: str, order_id: str, pages: int, amount: str,
                              currency: str) -> None:
        await record_purchase(self.redis, key_id, provider, order_id, pages, amount, currency)

    async def purchases(self, account: Account) -> dict[str, Any]:
        raw = await self.redis.lrange(f"{PREFIX}purchases:{account.key_id}", 0, PURCHASES_KEPT - 1)
        rows = [json.loads(r.decode() if isinstance(r, bytes) else r) for r in raw]
        return {"purchases": rows,
                "credit_balance_pages": await self.balance(account) if account.plan != "metered" else None}

    # -- Stripe webhooks ---------------------------------------------------------------
    async def handle_stripe_event(self, event: dict[str, Any]) -> str:
        etype = event.get("type", "")
        obj = (event.get("data") or {}).get("object") or {}
        event_id = event.get("id", "")
        if event_id and not await self.redis.set(f"{PREFIX}stripe_event:{event_id}", "1", nx=True, ex=7 * 86400):
            return "duplicate"
        if etype == "checkout.session.completed":
            meta = obj.get("metadata") or {}
            kid, pages = meta.get("structura_key_id"), int(meta.get("structura_pages") or 0)
            if kid and pages and obj.get("payment_status") == "paid":
                # The event id check above only lasts 7 days; Stripe can resend an event later (dashboard
                # "Resend", retries), so the session itself is credited at most once.
                session = str(obj.get("id") or event_id)
                kid, balance = await credit_live_key(self._credit_live, self.redis, kid, pages,
                                                     f"{PREFIX}stripe_session:{session}", event_id or "1",
                                                     STRIPE_SESSION_CREDITED_TTL_S)
                if balance < 0:
                    return "duplicate"
                total = obj.get("amount_total")
                await self.record_purchase(kid, "stripe", str(obj.get("id") or event_id), pages,
                                           f"{total / 100:.2f}" if isinstance(total, int) else "",
                                           str(obj.get("currency") or "usd").upper())
                return f"credited {pages} pages"
            return "ignored"
        customer = obj.get("customer")
        kid_raw = await self.redis.hget(f"{PREFIX}stripe_customers", customer) if customer else None
        kid = kid_raw.decode() if isinstance(kid_raw, bytes) else kid_raw
        if not kid:
            return "unknown customer"
        if etype in {"invoice.payment_failed", "customer.subscription.deleted"}:
            await self.set_status(kid, "suspended")
            return "suspended"
        if etype in {"invoice.paid", "customer.subscription.created", "customer.subscription.resumed"}:
            await self.set_status(kid, "active")
            return "activated"
        if etype == "customer.subscription.updated":
            status = obj.get("status")
            await self.set_status(kid, "active" if status in {"active", "trialing"} else "suspended")
            return f"subscription {status}"
        return "ignored"


class StripeReporter:
    """Flushes queued metered-usage events to Stripe Billing Meters (at-least-once, idempotent identifiers)."""

    def __init__(self, redis: Redis, gateway: StripeGateway, settings: Settings) -> None:
        self.redis = redis
        self.gateway = gateway
        self.settings = settings

    async def flush(self, batch: int = 500) -> int:
        sent = 0
        for _ in range(batch):
            raw = await self.redis.lpop(f"{PREFIX}stripe:pending")
            if raw is None:
                break
            event = json.loads(raw)
            try:
                await self.gateway.send_meter_event(event["stripe_customer_id"], int(event["pages"]),
                                                    event["identifier"], int(event["ts"]))
                sent += 1
            except Exception as exc:
                logger.warning("Stripe meter event failed, re-queued: %s", exc)
                await self.redis.lpush(f"{PREFIX}stripe:pending", raw)
                break
        return sent

    async def run_forever(self) -> None:
        while True:
            try:
                n = await self.flush()
                if n:
                    logger.info("reported %s meter events to Stripe", n)
            except Exception:  # keep the loop alive; Redis hiccups must not kill the app
                logger.exception("stripe reporter loop error")
            await asyncio.sleep(self.settings.stripe_flush_interval_s)
