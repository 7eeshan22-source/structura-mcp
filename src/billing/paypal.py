"""PayPal checkout for prepaid page credits (PayPal balance, or a debit/credit card without a PayPal account).

Flow:

1. ``POST /v1/credits/paypal/order {"pages": N}`` creates a PayPal order (intent CAPTURE) for exactly
   ``N x STRUCTURA_PRICE_PER_PAGE_USD`` in USD and stores it in Redis against the API key.
2. The buyer approves it on PayPal (``approve_url``, or the PayPal buttons on ``/app``).
3. ``POST /v1/credits/paypal/capture {"order_id": ...}`` captures it; pages are added once PayPal says the
   capture is COMPLETED and its amount and currency match what was stored.
4. PayPal's webhook (``PAYMENT.CAPTURE.COMPLETED`` / ``CHECKOUT.ORDER.APPROVED``) does the same for
   buyers who close the tab, so nobody pays without getting pages. Credits are added exactly once,
   whichever arrives first (Redis ``SET NX`` + ``INCRBY`` in one Lua script, keyed on the order id).

Settings (same names as RishtAunty): PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET, PAYPAL_WEBHOOK_ID,
PAYPAL_ENV (live | sandbox, default live) and optional PAYPAL_API_BASE.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import quote

import httpx
from redis.asyncio import Redis

from src.billing.guardrails import PREFIX
from src.billing.metering import (
    CREDIT_LIVE_KEY_LUA,
    BillingError,
    credit_live_key,
    current_key_id,
    record_purchase,
)
from src.config import Settings

logger = logging.getLogger(__name__)

CURRENCY = "USD"
MIN_PAGES = 100  # smallest order; smaller requests are rounded up so card fees never exceed the sale
MAX_PAGES = 100_000  # keeps one order under PayPal's usual per-payment limit at the default price
ORDER_TTL_S = 60 * 60 * 24
PENDING_TTL_S = 60 * 60 * 24 * 30
CREDITED_TTL_S = 60 * 60 * 24 * 400


@dataclass(frozen=True)
class PayPalConfig:
    client_id: str
    client_secret: str
    webhook_id: str
    api_base: str
    sandbox: bool


def paypal_config(settings: Settings) -> PayPalConfig | None:
    client_id, secret = settings.paypal_client_id.strip(), settings.paypal_client_secret.strip()
    if not client_id or not secret:
        return None
    sandbox = settings.paypal_env.strip().lower() == "sandbox"
    default = "https://api-m.sandbox.paypal.com" if sandbox else "https://api-m.paypal.com"
    return PayPalConfig(client_id, secret, settings.paypal_webhook_id.strip(),
                        (settings.paypal_api_base.strip() or default).rstrip("/"), sandbox)


def amount_value(pages: int, price_per_page_usd: float) -> str:
    """PayPal wants a decimal string with exactly two places, e.g. '40.00'."""
    total = (Decimal(str(price_per_page_usd)) * pages).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{total:.2f}"


def _error(code: str, message: str, hint: str, status: int, **extra: Any) -> BillingError:
    err = BillingError(code, message, hint, **extra)
    err.status_code = status
    return err


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class PayPalService:
    def __init__(self, redis: Redis, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.redis = redis
        self.settings = settings
        self.transport = transport
        self._token: tuple[str, float, str] | None = None  # (value, expires_at, cache key)
        self._credit_once = redis.register_script(CREDIT_LIVE_KEY_LUA)
        self._ready: tuple[bool, float] | None = None  # (sign-in works, checked at)

    # -- configuration -------------------------------------------------------------
    @property
    def config(self) -> PayPalConfig | None:
        return paypal_config(self.settings)

    @property
    def enabled(self) -> bool:
        return self.config is not None

    def _require(self) -> PayPalConfig:
        cfg = self.config
        if cfg is None:
            raise _error("paypal_disabled", "PayPal payments are not set up on this server.",
                         "The operator must set PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET.", 503)
        return cfg

    def public_config(self) -> dict[str, Any]:
        cfg = self.config
        # The client id is public by design: PayPal's checkout script needs it in the page.
        return {
            "enabled": cfg is not None,
            "client_id": cfg.client_id if cfg else None,
            "sandbox": cfg.sandbox if cfg else None,
            "currency": CURRENCY,
            "price_per_page_usd": self.settings.price_per_page_usd,
            "min_pages": MIN_PAGES,
            "max_pages": MAX_PAGES,
        }

    async def ready(self) -> bool:
        """Whether PayPal accepts this server's credentials. No payment is made; the answer is kept for ten
        minutes (one minute after a refusal), so a public page can ask without calling PayPal every time."""
        cfg = self.config
        if cfg is None:
            return False
        if self._ready and time.time() - self._ready[1] < (600 if self._ready[0] else 60):
            return self._ready[0]
        try:
            await self._access_token(cfg)
            ok = True
        except BillingError:
            ok = False
        self._ready = (ok, time.time())
        return ok

    # -- HTTP --------------------------------------------------------------------------
    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport, timeout=20.0)

    async def _access_token(self, cfg: PayPalConfig) -> str:
        cache_key = f"{cfg.api_base}|{cfg.client_id}"
        if self._token and self._token[2] == cache_key and self._token[1] > time.time() + 60:
            return self._token[0]
        try:
            async with self._client() as client:
                resp = await client.post(f"{cfg.api_base}/v1/oauth2/token", auth=(cfg.client_id, cfg.client_secret),
                                         data={"grant_type": "client_credentials"})
        except httpx.HTTPError as exc:
            raise self._unreachable() from exc
        data = _json(resp)
        if resp.status_code != 200 or not data.get("access_token"):
            logger.warning("paypal oauth failed: HTTP %s", resp.status_code)
            raise _error("payment_provider_error", "PayPal sign-in failed.",
                         "Retry later. The operator should check PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET and PAYPAL_ENV.",
                         502)
        self._token = (data["access_token"], time.time() + float(data.get("expires_in") or 300), cache_key)
        return self._token[0]

    async def _call(self, cfg: PayPalConfig, method: str, path: str, body: Any = None,
                    request_id: str | None = None, raw: bytes | None = None) -> tuple[int, dict[str, Any]]:
        headers = {"Authorization": f"Bearer {await self._access_token(cfg)}", "Content-Type": "application/json"}
        if request_id:
            headers["PayPal-Request-Id"] = request_id
        content = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        try:
            async with self._client() as client:
                resp = await client.request(method, f"{cfg.api_base}{path}", headers=headers, content=content)
        except httpx.HTTPError as exc:
            raise self._unreachable() from exc
        return resp.status_code, _json(resp)

    @staticmethod
    def _unreachable() -> BillingError:
        return _error("payment_provider_error", "PayPal could not be reached.", "Retry in a minute.", 502)

    @staticmethod
    def _checkout_unavailable() -> BillingError:
        """PayPal refused or didn't answer before any payment started: say so plainly, no money moved."""
        return _error("paypal_unavailable", "PayPal checkout isn't available right now. No money was taken.",
                      "Try again later, or pay by card through Stripe where this server offers it "
                      "(GET /v1/credits/options lists the ways to pay).", 503, provider="paypal")

    async def _order_call(self, cfg: PayPalConfig, reference: str, method: str, pages: int, value: str,
                          key_id: str, base: str) -> tuple[int, dict[str, Any]]:
        return await self._call(cfg, "POST", "/v2/checkout/orders", {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": reference,
                "custom_id": key_id[:127],
                "description": f"StructuraMCP: {pages} page credits"[:127],
                "amount": {"currency_code": CURRENCY, "value": value},
            }],
            "application_context": {
                "brand_name": "StructuraMCP",
                "shipping_preference": "NO_SHIPPING",
                "user_action": "PAY_NOW",
                # BILLING opens the guest debit/credit card form; LOGIN opens the PayPal sign-in.
                "landing_page": "BILLING" if method == "card" else "LOGIN",
                "return_url": f"{base}/app?paypal=return",
                "cancel_url": f"{base}/app?paypal=cancel",
            },
        }, request_id=reference)

    # -- orders ------------------------------------------------------------------------
    async def create_order(self, key_id: str, pages: int, method: str = "paypal") -> dict[str, Any]:
        """Start a checkout. ``method="card"`` opens PayPal's page on its debit/credit card form, so the
        buyer pays by card without a PayPal account; ``"paypal"`` opens the PayPal sign-in. Either way the
        money only comes in: this is an order to capture, never a payout or refund."""
        cfg = self._require()
        if method not in ("paypal", "card"):
            raise _error("invalid_request", "method must be 'paypal' or 'card'.",
                         "Send JSON {\"pages\": 500, \"method\": \"card\"}.", 422)
        if not 1 <= pages <= MAX_PAGES:
            raise _error("invalid_request", f"pages must be between 1 and {MAX_PAGES}.",
                         "Send JSON {\"pages\": 500}.", 422)
        requested = pages
        pages = max(pages, MIN_PAGES)
        value = amount_value(pages, self.settings.price_per_page_usd)
        reference = f"st_{int(time.time() * 1000):x}_{key_id[:8]}"
        base = self.settings.public_base_url.rstrip("/")
        try:
            status, data = await self._order_call(cfg, reference, method, pages, value, key_id, base)
        except BillingError as exc:
            if exc.code != "payment_provider_error":
                raise
            raise self._checkout_unavailable() from exc
        order_id = data.get("id")
        approve_url = next((link.get("href") for link in data.get("links") or []
                            if link.get("rel") in ("approve", "payer-action")), None)
        if status not in (200, 201) or not order_id or not approve_url:
            issue = ((data.get("details") or [{}])[0] or {}).get("issue") or data.get("name") or status
            logger.warning("paypal order failed: %s", issue)
            raise self._checkout_unavailable()
        record_key = f"{PREFIX}paypal:order:{order_id}"
        await self.redis.hset(record_key, mapping={
            "key_id": key_id, "pages": str(pages), "amount": value, "currency": CURRENCY, "method": method,
            "created_at": datetime.now(UTC).isoformat(), "status": "created",
        })
        await self.redis.expire(record_key, ORDER_TTL_S)
        out = {"order_id": order_id, "approve_url": approve_url, "amount_usd": value, "pages": pages,
               "currency": CURRENCY, "method": method}
        if requested < pages:
            out["notice"] = f"The smallest order is {MIN_PAGES} pages, so {requested} was rounded up to {MIN_PAGES}."
        return out

    async def _order_record(self, order_id: str) -> dict[str, str] | None:
        if not order_id or len(order_id) > 64:
            return None
        raw = await self.redis.hgetall(f"{PREFIX}paypal:order:{order_id}")
        return {_text(k): _text(v) for k, v in raw.items()} if raw else None

    def _credited_key(self, order_id: str) -> str:
        return f"{PREFIX}paypal:credited:{order_id}"

    async def _balance(self, key_id: str) -> int:
        return int(await self.redis.get(f"{PREFIX}credits:{key_id}") or 0)

    async def _credit(self, order_id: str, record: dict[str, str], capture: dict[str, Any], via: str) -> dict[str, Any]:
        """Adds the order's pages once, after checking the captured amount against the stored one."""
        amount = capture.get("amount") or {}
        pages = int(record["pages"])
        if amount.get("currency_code") != record["currency"] or amount.get("value") != record["amount"]:
            logger.error("PAYPAL_AMOUNT_MISMATCH order=%s capture=%s got %s %s expected %s %s", order_id,
                         capture.get("id"), amount.get("currency_code"), amount.get("value"),
                         record["currency"], record["amount"])
            await self.redis.hset(f"{PREFIX}paypal:order:{order_id}", "status", "amount_mismatch")
            raise _error("payment_amount_mismatch", "The amount paid does not match the order; no pages were added.",
                         "Contact support with the order id; the payment will be checked by hand.", 409,
                         order_id=order_id)
        # If the buyer replaced their key after ordering (even while this runs), the pages go to the key that
        # holds them now. Added once per order, whichever of capture and webhook comes first.
        key_id, new_balance = await credit_live_key(self._credit_once, self.redis, record["key_id"], pages,
                                                    self._credited_key(order_id), str(capture.get("id") or "captured"),
                                                    CREDITED_TTL_S)
        if new_balance < 0:
            return {"status": "already_credited", "order_id": order_id, "pages_added": 0,
                    "credit_balance_pages": await self._balance(key_id)}
        record_key = f"{PREFIX}paypal:order:{order_id}"
        await self.redis.hset(record_key, mapping={"status": "credited", "capture_id": str(capture.get("id") or "")})
        await self.redis.expire(record_key, CREDITED_TTL_S)
        await record_purchase(self.redis, key_id, "paypal", order_id, pages, record["amount"], record["currency"])
        logger.info("PAYPAL_CAPTURED order=%s capture=%s %s %s pages=%s via %s", order_id, capture.get("id"),
                    record["currency"], record["amount"], pages, via)
        return {"status": "credited", "order_id": order_id, "pages_added": pages, "credit_balance_pages": new_balance}

    async def capture(self, order_id: str, key_id: str | None, via: str = "return") -> dict[str, Any]:
        """Captures an approved order (or reads the capture if it was already taken) and credits it.

        ``key_id`` is the caller's key; only the key that created the order may capture it (404 otherwise).
        ``None`` is used by the webhook, which is already authenticated by PayPal's signature.
        """
        cfg = self._require()
        record = await self._order_record(order_id)
        owner = await current_key_id(self.redis, record["key_id"]) if record and record.get("key_id") else None
        if record is None or (key_id is not None and key_id not in (record.get("key_id"), owner)):
            raise _error("not_found", "PayPal order not found for this API key.",
                         "Create one with POST /v1/credits/paypal/order using the same key.", 404)
        if await self.redis.exists(self._credited_key(order_id)):
            return {"status": "already_credited", "order_id": order_id, "pages_added": 0,
                    "credit_balance_pages": await self._balance(owner or record["key_id"])}
        path = f"/v2/checkout/orders/{quote(order_id, safe='')}"
        status, data = await self._call(cfg, "POST", f"{path}/capture", {}, request_id=f"cap-{order_id}")
        if status >= 400 and any(d.get("issue") == "ORDER_ALREADY_CAPTURED" for d in data.get("details") or []):
            status, data = await self._call(cfg, "GET", path)
        if status >= 400:
            issue = ((data.get("details") or [{}])[0] or {}).get("issue") or data.get("name") or str(status)
            if issue == "INSTRUMENT_DECLINED":
                raise _error("payment_declined", "The card or PayPal payment was declined.",
                             "Approve the order again with another card or funding source, then retry the capture.", 402)
            if issue == "ORDER_NOT_APPROVED":
                raise _error("payment_not_approved", "The PayPal order has not been approved yet.",
                             "Open approve_url, pay, then call capture again.", 409)
            logger.warning("paypal capture failed order=%s via %s: %s", order_id, via, issue)
            raise _error("payment_provider_error", "PayPal could not complete the payment. No pages were added.",
                         "Retry in a minute; if money was taken the pages are added automatically.", 502)
        captures = (((data.get("purchase_units") or [{}])[0] or {}).get("payments") or {}).get("captures") or []
        capture = captures[0] if captures else None
        if capture is None or capture.get("status") == "PENDING":
            # Some payments (e.g. eChecks) clear days later via PAYMENT.CAPTURE.COMPLETED; keep the order until then.
            await self.redis.hset(f"{PREFIX}paypal:order:{order_id}", "status", "pending")
            await self.redis.expire(f"{PREFIX}paypal:order:{order_id}", PENDING_TTL_S)
            return {"status": "pending", "order_id": order_id, "pages_added": 0,
                    "credit_balance_pages": await self._balance(owner or record["key_id"]),
                    "notice": "PayPal is still checking this payment; pages are added automatically when it clears."}
        if capture.get("status") != "COMPLETED":
            await self.redis.hset(f"{PREFIX}paypal:order:{order_id}", "status", "failed")
            raise _error("payment_not_completed", f"The PayPal payment is '{capture.get('status')}'. No pages were added.",
                         "Create a new order and pay again.", 402)
        return await self._credit(order_id, record, capture, via)

    # -- webhook ------------------------------------------------------------------------
    async def handle_webhook(self, headers: dict[str, str], raw_body: bytes) -> dict[str, Any]:
        cfg = self.config
        if cfg is None or not cfg.webhook_id:
            raise _error("webhook_disabled", "PayPal webhooks are not configured.",
                         "Set PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET and PAYPAL_WEBHOOK_ID.", 503)
        try:
            event = json.loads(raw_body)
            if not isinstance(event, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            raise _error("invalid_request", "The webhook body is not JSON.", "", 400) from exc
        h = {k.lower(): v for k, v in headers.items()}
        # The event is spliced in as raw bytes so PayPal checks exactly what it signed.
        prefix = json.dumps({
            "auth_algo": h.get("paypal-auth-algo", ""), "cert_url": h.get("paypal-cert-url", ""),
            "transmission_id": h.get("paypal-transmission-id", ""),
            "transmission_sig": h.get("paypal-transmission-sig", ""),
            "transmission_time": h.get("paypal-transmission-time", ""), "webhook_id": cfg.webhook_id,
        })[:-1]
        body = prefix.encode() + b', "webhook_event": ' + raw_body.strip() + b"}"
        status, verdict = await self._call(cfg, "POST", "/v1/notifications/verify-webhook-signature", raw=body)
        if status != 200 or verdict.get("verification_status") != "SUCCESS":
            logger.warning("paypal webhook signature rejected (%s)", event.get("event_type"))
            raise _error("invalid_signature", "PayPal webhook signature verification failed.", "", 400)

        etype = str(event.get("event_type") or "")
        resource = event.get("resource") or {}
        if etype.startswith("CHECKOUT.ORDER"):
            order_id = str(resource.get("id") or "")
        else:
            order_id = str(((resource.get("supplementary_data") or {}).get("related_ids") or {}).get("order_id") or "")
        record = await self._order_record(order_id)
        if record is None:
            return {"result": "ignored"}
        if etype == "PAYMENT.CAPTURE.COMPLETED":
            if resource.get("status", "COMPLETED") != "COMPLETED":
                return {"result": "ignored"}
            try:
                outcome = await self._credit(order_id, record, resource, "webhook")
            except BillingError as exc:
                return {"result": exc.code}
            return {"result": outcome["status"]}
        if etype == "CHECKOUT.ORDER.APPROVED":
            try:
                outcome = await self.capture(order_id, None, "webhook")
            except BillingError as exc:
                logger.warning("paypal webhook capture failed order=%s: %s", order_id, exc.code)
                return {"result": exc.code}
            return {"result": outcome["status"]}
        if etype in {"PAYMENT.CAPTURE.DENIED", "PAYMENT.CAPTURE.DECLINED"}:
            await self.redis.hset(f"{PREFIX}paypal:order:{order_id}", "status", "failed")
            return {"result": "failed"}
        if etype in {"PAYMENT.CAPTURE.REFUNDED", "PAYMENT.CAPTURE.REVERSED"}:
            logger.warning("PAYPAL_%s order=%s key=%s: pages were not removed automatically", etype.rsplit(".", 1)[-1],
                           order_id, record.get("key_id"))
            return {"result": "noted"}
        return {"result": "ignored"}


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
