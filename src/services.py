"""Service container shared by the REST API and the MCP tools."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from redis.asyncio import Redis

from src.billing.google_auth import GoogleAuth
from src.billing.guardrails import PREFIX, Guardrails
from src.billing.metering import Account, BillingService, StripeGateway, StripeReporter
from src.billing.paypal import PayPalService
from src.config import Settings, get_settings
from src.errors import AgentError, schema_suggestion
from src.extractors.deterministic import ExtractionError, open_pdf, sha256_bytes
from src.extractors.llm_fallback import StructuredLLM, build_llm
from src.extractors.pipeline import ExtractionPipeline, to_csv
from src.schemas import resolve_schema

logger = logging.getLogger(__name__)

OutputFormat = Literal["json", "csv", "both"]


@dataclass
class Services:
    settings: Settings
    redis: Redis
    guardrails: Guardrails
    billing: BillingService
    pipeline: ExtractionPipeline
    reporter: StripeReporter
    paypal: PayPalService
    google: GoogleAuth
    jobs: Any = field(default=None)


_services: Services | None = None


def build_services(settings: Settings | None = None, redis: Redis | None = None,
                   llm: StructuredLLM | None | Literal["auto"] = "auto",
                   gateway: StripeGateway | None = None, proof_verifier: Any = None,
                   paypal_transport: Any = None, google_transport: Any = None,
                   webhook_transport: Any = None) -> Services:
    settings = settings or get_settings()
    redis = redis or Redis.from_url(settings.redis_url)
    guardrails = Guardrails(redis, settings)
    gateway = gateway or StripeGateway(settings)
    billing = BillingService(redis, settings, guardrails, gateway, proof_verifier)
    pipeline = ExtractionPipeline(redis, settings, guardrails, build_llm(settings) if llm == "auto" else llm)
    from src.jobs import JobService

    return Services(settings, redis, guardrails, billing, pipeline, StripeReporter(redis, gateway, settings),
                    PayPalService(redis, settings, paypal_transport), GoogleAuth(settings, google_transport),
                    JobService(redis, settings, webhook_transport))


def set_services(services: Services | None) -> None:
    global _services
    _services = services


def get_services() -> Services:
    global _services
    if _services is None:
        _services = build_services()
    return _services


def count_pages(pdf: bytes, settings: Settings) -> int:
    with open_pdf(pdf, settings.max_pages) as doc:
        return doc.page_count


def result_payload(outcome: Any, schema: str, output_format: OutputFormat = "json") -> dict[str, Any]:
    """The parse result shape shared by /v1/parse, jobs and the free samples (billing added by the caller)."""
    spec = resolve_schema(schema)
    assert spec is not None
    result: dict[str, Any] = {
        "schema": outcome.schema_name,
        "schema_version": outcome.schema_version,
        "sha256": outcome.sha256,
        "pages": outcome.pages,
        "method": outcome.method,
        "confidence": outcome.confidence,
        "confidence_breakdown": outcome.confidence_breakdown,
        "needs_review": outcome.needs_review,
        "cache_hit": outcome.cache_hit,
        "warnings": outcome.warnings,
        "region": outcome.region,
        "billing": {},
    }
    if output_format in ("json", "both"):
        result["document"] = outcome.document
        result["locations"] = outcome.locations
        result["cells_to_check"] = sum(len(loc.get("flags") or []) for loc in outcome.locations)
    if output_format in ("csv", "both"):
        result["csv"] = to_csv(spec, outcome.document)
    return result


async def run_parse(services: Services, pdf: bytes, schema: str, account: Account,
                    output_format: OutputFormat = "json", allow_llm: bool = True) -> dict[str, Any]:
    """Validate -> count pages -> charge -> extract (refund on failure) -> meter -> respond."""
    spec = resolve_schema(schema)
    if spec is None:
        raise AgentError("unsupported_schema", f"Unknown schema '{schema}'.",
                         "Call list_schemas (GET /v1/schemas) and pass one of valid_schemas.", **schema_suggestion(schema))
    if output_format not in ("json", "csv", "both"):
        raise AgentError("invalid_request", f"Unknown output_format '{output_format}'.", "Use 'json', 'csv' or 'both'.")
    try:
        pages = count_pages(pdf, services.settings)
    except ExtractionError as exc:
        raise AgentError(exc.code, exc.message, exc.hint) from exc
    sha = sha256_bytes(pdf)
    charge = await services.billing.charge(account, pages, sha, spec.name)
    try:
        outcome = await services.pipeline.parse(pdf, spec.name, key_id=account.key_id, allow_llm=allow_llm)
    except ExtractionError as exc:
        await services.billing.refund(charge)
        raise AgentError(exc.code, exc.message, exc.hint) from exc
    except Exception:
        await services.billing.refund(charge)
        raise
    await services.billing.record_usage(charge, outcome.llm_cost_usd, len(outcome.llm_pages), outcome.cache_hit)

    result = result_payload(outcome, spec.name, output_format)
    result["billing"] = {
        "pages_charged": 0 if charge.free else charge.pages,
        "amount_usd": 0.0 if charge.free else charge.amount_usd,
        "repeat_within_24h_free": charge.free,
        "credit_balance_pages": charge.balance_after,
    }
    return result


async def run_try(services: Services, pdf: bytes, schema: str, client_ip: str) -> dict[str, Any]:
    """Read one small file without a key. Counted per visitor and per day; deterministic reader only."""
    settings = services.settings
    spec = resolve_schema(schema)
    if spec is None:
        raise AgentError("unsupported_schema", f"Unknown schema '{schema}'.",
                         "Use one of valid_schemas.", **schema_suggestion(schema))
    if len(pdf) > settings.try_max_mb * 1024 * 1024:
        raise AgentError("file_too_large", f"Without a key, files can be up to {settings.try_max_mb} MB.",
                         "Get a free key for bigger files.", status=413, needs_key=True)
    try:
        pages = count_pages(pdf, settings)
    except ExtractionError as exc:
        raise AgentError(exc.code, exc.message, exc.hint) from exc
    if pages > settings.try_max_pages:
        raise AgentError("needs_key", f"This file has {pages} pages. Without a key, up to {settings.try_max_pages} pages can be read.",
                         "Get a free key to read it.", status=402, needs_key=True, pages=pages)
    day = datetime.now(UTC).strftime("%Y%m%d")
    for key, limit in ((f"{PREFIX}try:ip:{day}:{client_ip}", settings.try_per_ip_per_day),
                       (f"{PREFIX}try:all:{day}", settings.try_global_per_day)):
        used = await services.redis.incr(key)
        if used == 1:
            await services.redis.expire(key, 60 * 60 * 26)
        if used > limit:
            raise AgentError("try_limit_reached", "You've used today's free reads without a key.",
                             "Get a free key to keep reading.", status=429, needs_key=True)
    try:
        outcome = await services.pipeline.parse(pdf, spec.name, key_id=None, allow_llm=False)
    except ExtractionError as exc:
        raise AgentError(exc.code, exc.message, exc.hint) from exc
    result = result_payload(outcome, spec.name, "json")
    result["billing"] = {"pages_charged": 0, "amount_usd": 0.0, "free_try": True}
    return result


DrawingJob = Literal["takeoff", "overlay", "markups"]


def _takeoff_sync(pdf: bytes, max_pages: int, scale: str | None, pages: list[int] | None,
                  job: DrawingJob = "takeoff") -> dict[str, Any]:
    from src.takeoff.markups import overlay_for, read_markups
    from src.takeoff.vector import takeoff

    if job == "overlay":
        annotated, result = overlay_for(pdf, scale, pages, max_pages)
        result["pdf"] = annotated
        return result
    with open_pdf(pdf, max_pages) as doc:
        if job == "markups":
            return read_markups(doc, scale=scale, pages=pages)
        return takeoff(doc, scale=scale, pages=pages)


async def run_takeoff(services: Services, pdf: bytes, account: Account, scale: str | None = None,
                      pages: list[int] | None = None, job: DrawingJob = "takeoff") -> dict[str, Any]:
    """Measure a vector drawing: validate -> count pages -> charge -> measure (refund on failure) -> meter.

    ``job`` "overlay" returns the same takeoff plus the PDF with it drawn on (under "pdf"), billed under
    the same key so an overlay after a takeoff of the same pages is free; "markups" lists the markups
    already saved in the PDF, billed per page on its own.
    """
    import asyncio

    from src.takeoff.vector import parse_scale

    if scale and parse_scale(scale) is None:
        raise AgentError("invalid_scale", f"Couldn't read the scale '{scale}'.",
                         "Use a form like 1:100, 1:50 or 1/4\" = 1'-0\", or leave it out to read it from the drawing.")
    try:
        total_pages = count_pages(pdf, services.settings)
    except ExtractionError as exc:
        raise AgentError(exc.code, exc.message, exc.hint) from exc
    chosen = [p for p in (pages or []) if 1 <= p <= total_pages]
    if pages and not chosen:
        raise AgentError("invalid_pages", f"The drawing has {total_pages} page(s); none of {pages} exist.",
                         "Leave 'pages' out to measure every page.")
    charged_pages = len(chosen) or total_pages
    sha = sha256_bytes(pdf)
    charge = await services.billing.charge(account, charged_pages, f"{sha}:{','.join(map(str, chosen))}",
                                           "drawing_markups" if job == "markups" else "drawing_takeoff")
    try:
        result = await asyncio.to_thread(_takeoff_sync, pdf, services.settings.max_pages, scale, chosen or None, job)
    except ExtractionError as exc:
        await services.billing.refund(charge)
        raise AgentError(exc.code, exc.message, exc.hint) from exc
    except Exception:
        await services.billing.refund(charge)
        raise
    await services.billing.record_usage(charge, 0.0, 0, False)
    result["sha256"] = sha
    result["billing"] = {
        "pages_charged": 0 if charge.free else charge.pages,
        "amount_usd": 0.0 if charge.free else charge.amount_usd,
        "repeat_within_24h_free": charge.free,
        "credit_balance_pages": charge.balance_after,
    }
    return result
