"""Background jobs: send up to 20 files in one call, get a job id at once, and a signed webhook when done.

Why: a long bill or a batch of invoices can take longer than an HTTP client or an agent wants to
wait. ``POST /v1/jobs`` answers ``202`` straight away with a ``job_id``; the files are read in the
background with the same billing as ``/v1/parse`` (each file is charged when it is read, failed
reads are refunded, the same file again within 24 hours is free). ``GET /v1/jobs/{id}`` shows the
status and, once finished, every file's result. With a ``webhook_url`` the server also POSTs a
signed ``job.completed`` event, so nobody has to poll.

Webhook signing: ``Structura-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256>`` over
``"<t>.<raw body>"`` with the key's webhook secret (``POST /v1/webhooks/secret``). Receivers should
check the signature and that ``t`` is recent, and de-duplicate on ``Structura-Event-Id``.

Jobs run in the web process. A job whose process stopped (a redeploy or a sleep) is reported as
``interrupted`` after a while; send the files again (a file read and charged in the last 24 hours
is free the second time).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from redis.asyncio import Redis

from src.config import Settings
from src.errors import AgentError, from_exception, payload

logger = logging.getLogger(__name__)

PREFIX = "structura:"
JOB_TTL_S = 24 * 3600
MAX_FILES_PER_JOB = 20
MAX_ACTIVE_JOBS_PER_KEY = 5
MAX_ACTIVE_JOBS = 40
STALE_AFTER_S = 30 * 60
WEBHOOK_TIMEOUT_S = 10.0
WEBHOOK_DELAYS_S = (0.0, 5.0, 30.0)
INLINE_RESULT_LIMIT = 256 * 1024
SIGNATURE_HEADER = "Structura-Signature"

# A file to read: (name, loader). The loader returns PDF bytes when the job runs, so a URL is
# fetched in the background and the request returns at once.
FileSpec = tuple[str, Callable[[], Awaitable[bytes]]]
ParseFn = Callable[[bytes], Awaitable[dict[str, Any]]]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def verify_signature(secret: str, header: str, body: bytes, tolerance_s: int = 300, now: float | None = None) -> bool:
    """Reference check for receivers (and the tests): signature matches and the timestamp is recent."""
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    try:
        ts = int(parts["t"])
    except (KeyError, ValueError):
        return False
    if abs((now or time.time()) - ts) > tolerance_s:
        return False
    expected = sign(secret, ts, body).split("v1=", 1)[1]
    return hmac.compare_digest(expected, parts.get("v1", ""))


class JobService:
    def __init__(self, redis: Redis, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.redis = redis
        self.settings = settings
        self.transport = transport
        self.webhook_delays: tuple[float, ...] = WEBHOOK_DELAYS_S
        self._tasks: set[asyncio.Task[None]] = set()
        self._active: dict[str, int] = {}
        # Called around a running job so the sleep-friendly mode doesn't close Redis mid-job.
        self.on_start: Callable[[], None] = lambda: None
        self.on_end: Callable[[], None] = lambda: None

    # -- keys ---------------------------------------------------------------------------
    @staticmethod
    def _job_key(job_id: str) -> str:
        return f"{PREFIX}job:{job_id}"

    @staticmethod
    def _list_key(key_id: str) -> str:
        return f"{PREFIX}jobs:{key_id}"

    @staticmethod
    def _secret_key(key_id: str) -> str:
        return f"{PREFIX}webhook_secret:{key_id}"

    # -- webhook secret -----------------------------------------------------------------
    async def webhook_secret(self, key_id: str, rotate: bool = False) -> str:
        if not rotate:
            existing = await self.redis.get(self._secret_key(key_id))
            if existing:
                return existing.decode() if isinstance(existing, bytes) else existing
        secret = "whsec_" + secrets.token_urlsafe(24)
        await self.redis.set(self._secret_key(key_id), secret)
        return secret

    # -- validation ---------------------------------------------------------------------
    async def check_webhook_url(self, url: str | None) -> str | None:
        if not url:
            return None
        from src.documents import _assert_public_host

        parsed = urlparse(url.strip())
        if parsed.scheme != "https" and not self.settings.allow_private_urls:
            raise AgentError("invalid_webhook_url", "webhook_url must be an https:// address.",
                             "Use a public https endpoint that answers 2xx within 10 seconds.")
        if parsed.scheme not in ("http", "https") or not parsed.hostname or len(url) > 2000:
            raise AgentError("invalid_webhook_url", "webhook_url is not an absolute URL.",
                             "Use a public https endpoint, e.g. https://example.com/hooks/structura.")
        try:
            await _assert_public_host(parsed.hostname, self.settings)
        except AgentError as exc:
            raise AgentError("invalid_webhook_url", f"webhook_url can't be used: {exc.message}",
                             "Use a public https endpoint.") from exc
        return url.strip()

    def _admit(self, key_id: str, count: int) -> None:
        if count < 1 or count > MAX_FILES_PER_JOB:
            raise AgentError("invalid_request", f"A job takes 1 to {MAX_FILES_PER_JOB} files; got {count}.",
                             f"Split the files into jobs of up to {MAX_FILES_PER_JOB}.")
        if self._active.get(key_id, 0) >= MAX_ACTIVE_JOBS_PER_KEY or sum(self._active.values()) >= MAX_ACTIVE_JOBS:
            raise AgentError("busy", "Too many jobs are running for this key right now.",
                             "Wait for a running job to finish (GET /v1/jobs), then send this one again.",
                             status=429)

    # -- lifecycle ----------------------------------------------------------------------
    async def submit(self, key_id: str, schema: str, files: list[FileSpec], parse: ParseFn,
                     webhook_url: str | None = None, metadata: dict[str, str] | None = None) -> dict[str, Any]:
        self._admit(key_id, len(files))
        webhook_url = await self.check_webhook_url(webhook_url)
        job_id = "job_" + secrets.token_urlsafe(12)
        record = {
            "job_id": job_id, "key_id": key_id, "status": "queued", "schema": schema,
            "created_at": _now(), "started_at": "", "finished_at": "", "heartbeat": str(int(time.time())),
            "files": json.dumps([{"name": name, "status": "queued"} for name, _ in files]),
            "webhook_url": webhook_url or "", "webhook": json.dumps({"status": "none" if not webhook_url else "pending"}),
            "metadata": json.dumps(metadata or {}),
        }
        await self.redis.hset(self._job_key(job_id), mapping=record)
        await self.redis.expire(self._job_key(job_id), JOB_TTL_S)
        await self.redis.lpush(self._list_key(key_id), job_id)
        await self.redis.ltrim(self._list_key(key_id), 0, 99)
        await self.redis.expire(self._list_key(key_id), JOB_TTL_S)
        self._active[key_id] = self._active.get(key_id, 0) + 1
        task = asyncio.create_task(self._run(job_id, key_id, schema, files, parse, webhook_url))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return self._public(await self._load(job_id))

    async def _run(self, job_id: str, key_id: str, schema: str, files: list[FileSpec], parse: ParseFn,
                   webhook_url: str | None) -> None:
        self.on_start()
        try:
            key = self._job_key(job_id)
            await self.redis.hset(key, mapping={"status": "running", "started_at": _now()})
            states: list[dict[str, Any]] = []
            for index, (name, load) in enumerate(files):
                state: dict[str, Any] = {"name": name}
                try:
                    result = await parse(await load())
                    state.update(status="succeeded", result=result)
                except Exception as exc:  # one bad file must not stop the rest
                    err = from_exception(exc)
                    if err.code == "internal_error":
                        logger.exception("job %s file %s failed", job_id, index)
                    state.update(status="failed", error=payload(err, self.settings.public_base_url)["error"])
                states.append(state)
                pending = [{"name": n, "status": "queued"} for n, _ in files[index + 1:]]
                await self.redis.hset(key, mapping={"files": json.dumps(states + pending, default=str),
                                                    "heartbeat": str(int(time.time()))})
            ok = sum(s["status"] == "succeeded" for s in states)
            status = "succeeded" if ok == len(states) else "failed" if ok == 0 else "partial"
            await self.redis.hset(key, mapping={"status": status, "finished_at": _now()})
            if webhook_url:
                await self._deliver(job_id, key_id, webhook_url)
        except Exception:
            logger.exception("job %s crashed", job_id)
            with_status = {"status": "failed", "finished_at": _now()}
            try:
                await self.redis.hset(self._job_key(job_id), mapping=with_status)
            except Exception:
                logger.exception("could not mark job %s failed", job_id)
        finally:
            self._active[key_id] = max(0, self._active.get(key_id, 1) - 1)
            if not self._active[key_id]:
                self._active.pop(key_id, None)
            self.on_end()

    # -- reading ------------------------------------------------------------------------
    async def _load(self, job_id: str) -> dict[str, Any] | None:
        raw = await self.redis.hgetall(self._job_key(job_id))
        if not raw:
            return None
        rec = {(k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
               for k, v in raw.items()}
        for fld in ("files", "webhook", "metadata"):
            rec[fld] = json.loads(rec.get(fld) or "null")
        if rec["status"] in ("queued", "running") and time.time() - int(rec.get("heartbeat") or 0) > STALE_AFTER_S:
            rec["status"] = "interrupted"
        return rec

    def _public(self, rec: dict[str, Any], with_results: bool = True) -> dict[str, Any]:
        base = self.settings.public_base_url.rstrip("/")
        files = rec["files"] or []
        out = {
            "job_id": rec["job_id"], "status": rec["status"], "schema": rec["schema"],
            "created_at": rec["created_at"], "started_at": rec["started_at"] or None,
            "finished_at": rec["finished_at"] or None,
            "counts": {s: sum(f.get("status") == s for f in files) for s in ("queued", "succeeded", "failed")},
            "pages_charged": sum(((f.get("result") or {}).get("billing") or {}).get("pages_charged", 0) for f in files),
            "status_url": f"{base}/v1/jobs/{rec['job_id']}",
            "webhook": rec["webhook"], "metadata": rec["metadata"] or {},
        }
        if rec["status"] == "interrupted":
            out["hint"] = ("The server restarted while this job ran. Send the files again; a file read and charged in "
                           "the last 24 hours is free the second time.")
        out["files"] = files if with_results else [{k: v for k, v in f.items() if k != "result"} for f in files]
        return out

    async def get(self, job_id: str, key_id: str) -> dict[str, Any]:
        rec = await self._load(job_id) if job_id.startswith("job_") and len(job_id) < 40 else None
        if rec is None or not hmac.compare_digest(rec.get("key_id", ""), key_id):
            raise AgentError("not_found", "No job with that id for this API key.",
                             "Jobs are kept for 24 hours. List yours with GET /v1/jobs.", status=404)
        return self._public(rec)

    async def list(self, key_id: str, limit: int = 20) -> dict[str, Any]:
        ids = await self.redis.lrange(self._list_key(key_id), 0, max(0, min(limit, 100) - 1))
        jobs = []
        for raw in ids:
            rec = await self._load(raw.decode() if isinstance(raw, bytes) else raw)
            if rec and rec.get("key_id") == key_id:
                jobs.append(self._public(rec, with_results=False))
        return {"jobs": jobs}

    # -- webhooks -----------------------------------------------------------------------
    async def _deliver(self, job_id: str, key_id: str, url: str) -> None:
        rec = await self._load(job_id)
        if rec is None:
            return
        job = self._public(rec)
        body_obj: dict[str, Any] = {"id": "evt_" + secrets.token_urlsafe(12), "type": "job.completed",
                                    "created_at": _now(), "job": job}
        body = json.dumps(body_obj, default=str).encode()
        if len(body) > INLINE_RESULT_LIMIT:
            body_obj["job"] = {**self._public(rec, with_results=False), "results_omitted": True}
            body = json.dumps(body_obj, default=str).encode()
        secret = await self.webhook_secret(key_id)
        attempts: list[dict[str, Any]] = []
        delivered = False
        for delay in self.webhook_delays:
            if delay:
                await asyncio.sleep(delay)
            try:  # the address is checked again at send time, in case its DNS changed since the job was sent
                await self.check_webhook_url(url)
            except AgentError as exc:
                attempts.append({"at": _now(), "error": exc.code})
                break
            ts = int(time.time())
            headers = {"Content-Type": "application/json", "User-Agent": "StructuraMCP-Webhooks/1.0",
                       SIGNATURE_HEADER: sign(secret, ts, body), "Structura-Event-Id": body_obj["id"],
                       "Structura-Event-Type": "job.completed"}
            try:
                async with httpx.AsyncClient(transport=self.transport, timeout=WEBHOOK_TIMEOUT_S,
                                             follow_redirects=False) as client:
                    resp = await client.post(url, content=body, headers=headers)
                attempts.append({"at": _now(), "status": resp.status_code})
                if 200 <= resp.status_code < 300:
                    delivered = True
                    break
            except httpx.HTTPError as exc:
                attempts.append({"at": _now(), "error": exc.__class__.__name__})
        await self.redis.hset(self._job_key(job_id), mapping={"webhook": json.dumps(
            {"status": "delivered" if delivered else "failed", "event_id": body_obj["id"], "attempts": attempts})})

    async def wait_idle(self) -> None:
        """Tests and shutdown: wait for running jobs."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
