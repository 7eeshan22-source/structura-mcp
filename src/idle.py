"""Sleep-friendly mode for serverless hosts.

Platforms such as Railway's Free plan put a container to sleep once it stops sending
outbound traffic. Two things keep StructuraMCP awake by default: the background loop that
flushes metered usage to Stripe, and pooled Redis connections. With ``STRUCTURA_IDLE_SLEEP``
on, the loop is not started, and this middleware waits until no HTTP request has been in
flight for ``STRUCTURA_IDLE_DISCONNECT_S`` seconds, flushes any queued Stripe usage, then
closes the Redis pool. The next request reconnects on demand.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)


class IdleTracker:
    """Counts in-flight requests and runs ``on_idle`` once the app has been quiet long enough."""

    def __init__(self, delay_s: float, on_idle: Callable[[], Awaitable[None]]) -> None:
        self.delay_s = delay_s
        self.on_idle = on_idle
        self.in_flight = 0
        self.generation = 0
        self._task: asyncio.Task[None] | None = None

    def enter(self) -> None:
        self.in_flight += 1
        self.generation += 1
        if self._task and not self._task.done():
            self._task.cancel()

    def exit(self) -> None:
        self.in_flight -= 1
        if self.in_flight == 0:
            self._task = asyncio.create_task(self._wait(self.generation))

    async def _wait(self, generation: int) -> None:
        await asyncio.sleep(self.delay_s)
        if self.in_flight or generation != self.generation:
            return
        try:
            await self.on_idle()
        except Exception:  # idling must never take the app down
            logger.exception("idle hook failed")

    async def close(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


class IdleMiddleware:
    def __init__(self, app: ASGIApp, tracker: IdleTracker) -> None:
        self.app = app
        self.tracker = tracker

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        self.tracker.enter()
        try:
            await self.app(scope, receive, send)
        finally:
            self.tracker.exit()


def make_idle_hook(get_services: Callable[[], object]) -> Callable[[], Awaitable[None]]:
    async def on_idle() -> None:
        svc = get_services()
        if svc.billing.gateway.enabled:  # type: ignore[attr-defined]
            sent = await svc.reporter.flush()  # type: ignore[attr-defined]
            if sent:
                logger.info("reported %s meter events to Stripe before idling", sent)
        await svc.redis.connection_pool.disconnect()  # type: ignore[attr-defined]
        logger.info("idle: closed Redis connections so the container can sleep")

    return on_idle
