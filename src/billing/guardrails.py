"""Margin circuit-breaker and per-key spend caps.

Two independent protections keep LLM spend from eating the $0.03/page margin:

* ``MarginCircuitBreaker`` keeps rolling per-minute buckets of revenue and upstream
  LLM cost in Redis. When LLM cost exceeds ``STRUCTURA_MAX_LLM_COST_RATIO`` (25%) of
  revenue over ``STRUCTURA_BREAKER_WINDOW_S``, it trips for
  ``STRUCTURA_BREAKER_COOLDOWN_S``. While tripped, the LLM fallback is disabled
  service-wide and results come back deterministic-only with a warning.
* ``Guardrails.llm_allowed`` also enforces a per-document budget
  (pages x ``STRUCTURA_COGS_TARGET_PER_PAGE_USD``) and a monthly LLM spend cap per API key.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis

from src.config import Settings

logger = logging.getLogger(__name__)

PREFIX = "structura:"
MICRO = 1_000_000


def month_key(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m")


@dataclass
class BreakerState:
    tripped: bool
    revenue_usd: float
    llm_cost_usd: float
    ratio: float | None
    retry_after_s: int


class MarginCircuitBreaker:
    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings

    def _bucket(self, ts: float | None = None) -> int:
        return int((ts or time.time()) // 60)

    async def _add(self, kind: str, usd: float) -> None:
        if usd <= 0:
            return
        key = f"{PREFIX}breaker:{kind}:{self._bucket()}"
        pipe = self.redis.pipeline()
        pipe.incrby(key, int(round(usd * MICRO)))
        pipe.expire(key, self.settings.breaker_window_s + 120)
        await pipe.execute()

    async def record_revenue(self, usd: float) -> None:
        await self._add("revenue", usd)

    async def record_llm_cost(self, usd: float) -> None:
        await self._add("cost", usd)
        await self.evaluate()

    async def _window_sum(self, kind: str) -> float:
        now = self._bucket()
        n = max(1, self.settings.breaker_window_s // 60)
        keys = [f"{PREFIX}breaker:{kind}:{b}" for b in range(now - n + 1, now + 1)]
        values = await self.redis.mget(keys)
        return sum(int(v) for v in values if v is not None) / MICRO

    async def state(self) -> BreakerState:
        ttl = await self.redis.ttl(f"{PREFIX}breaker:tripped")
        revenue = await self._window_sum("revenue")
        cost = await self._window_sum("cost")
        ratio = cost / revenue if revenue > 0 else None
        return BreakerState(tripped=ttl is not None and ttl > 0, revenue_usd=revenue, llm_cost_usd=cost,
                            ratio=ratio, retry_after_s=max(ttl or 0, 0))

    async def evaluate(self) -> BreakerState:
        st = await self.state()
        if st.tripped:
            return st
        limit = self.settings.max_llm_cost_ratio
        revenue_basis = max(st.revenue_usd, self.settings.breaker_min_revenue_usd)
        if st.llm_cost_usd > limit * revenue_basis:
            await self.redis.set(f"{PREFIX}breaker:tripped", f"{st.llm_cost_usd:.4f}/{st.revenue_usd:.4f}",
                                 ex=self.settings.breaker_cooldown_s)
            logger.error("Margin circuit-breaker TRIPPED: LLM cost $%.4f vs revenue $%.4f (limit %.0f%%)",
                         st.llm_cost_usd, st.revenue_usd, limit * 100)
            return BreakerState(True, st.revenue_usd, st.llm_cost_usd, st.ratio, self.settings.breaker_cooldown_s)
        return st

    async def reset(self) -> None:
        await self.redis.delete(f"{PREFIX}breaker:tripped")


class SpendCaps:
    """Monthly upstream LLM spend cap per API key (stored in micro-dollars)."""

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings

    def _key(self, key_id: str) -> str:
        return f"{PREFIX}llmspend:{key_id}:{month_key()}"

    async def spent(self, key_id: str) -> float:
        raw = await self.redis.get(self._key(key_id))
        return int(raw) / MICRO if raw else 0.0

    async def cap(self, key_id: str) -> float:
        raw = await self.redis.hget(f"{PREFIX}key:{key_id}", "monthly_llm_cap_usd")
        return float(raw) if raw not in (None, b"", "") else self.settings.default_monthly_llm_cap_usd

    async def add(self, key_id: str, usd: float) -> None:
        if usd <= 0:
            return
        key = self._key(key_id)
        pipe = self.redis.pipeline()
        pipe.incrby(key, int(round(usd * MICRO)))
        pipe.expire(key, 60 * 60 * 24 * 40)
        await pipe.execute()


class Guardrails:
    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.settings = settings
        self.breaker = MarginCircuitBreaker(redis, settings)
        self.caps = SpendCaps(redis, settings)

    def document_budget(self, pages: int) -> float:
        return pages * self.settings.cogs_target_per_page_usd

    async def llm_allowed(self, key_id: str | None, estimated_cost_usd: float, pages: int) -> tuple[bool, str]:
        state = await self.breaker.state()
        if state.tripped:
            return False, f"margin_circuit_breaker_open (retry in {state.retry_after_s}s)"
        if estimated_cost_usd > self.document_budget(pages):
            return False, "llm_document_budget_exceeded"
        if key_id:
            spent, cap = await self.caps.spent(key_id), await self.caps.cap(key_id)
            if spent + estimated_cost_usd > cap:
                return False, f"monthly_llm_spend_cap_reached (${spent:.2f} of ${cap:.2f})"
        return True, "ok"

    async def record_llm_cost(self, key_id: str | None, usd: float) -> None:
        if key_id:
            await self.caps.add(key_id, usd)
        await self.breaker.record_llm_cost(usd)

    async def record_revenue(self, usd: float) -> None:
        await self.breaker.record_revenue(usd)
