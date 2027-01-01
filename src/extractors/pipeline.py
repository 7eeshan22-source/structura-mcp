"""Hybrid router + confidence scorer + Redis cache.

Flow for ``ExtractionPipeline.parse``::

    sha256(pdf) + schema fingerprint --(hit)--> cached result (no extraction, no LLM)
          | miss
    single-flight Redis lock (concurrent identical requests wait for the first)
          |
    deterministic extract -> validate -> score
          | score >= threshold -> done
          | else
    guardrails (breaker, per-doc budget, per-key cap) -> LLM on weak pages only
          | (LLM responses are cached separately: never paid twice per document+schema)
    merge -> re-score -> keep the better result -> cache -> failure log if still weak
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from redis.asyncio import Redis

from src.billing.guardrails import Guardrails
from src.config import Settings
from src.extractors import deterministic as det
from src.extractors.llm_fallback import (
    LLMError,
    LLMResult,
    LLMUsage,
    StructuredLLM,
    build_page_payloads,
    estimate_cost,
    llm_extract,
    plan_pages,
)
from src.extractors.locate import locate
from src.regions import describe_region
from src.schemas import SchemaSpec, resolve_schema, strip_computed

logger = logging.getLogger(__name__)

PIPELINE_VERSION = "2026.12.5"
PREFIX = "structura:"
LOCK_TTL_S = 300
LOCK_WAIT_S = 90.0


class ParseOutcome(BaseModel):
    schema_name: str = Field(alias="schema")
    schema_version: str
    sha256: str
    pages: int
    method: str
    confidence: float
    confidence_breakdown: dict[str, float]
    needs_review: bool
    document: dict[str, Any]
    warnings: list[str] = Field(default_factory=list)
    llm_pages: list[int] = Field(default_factory=list)
    llm_model: str | None = None
    llm_cost_usd: float = 0.0
    cache_hit: bool = False
    pipeline_version: str = PIPELINE_VERSION
    stats: dict[str, Any] = Field(default_factory=dict)
    region: dict[str, Any] = Field(default_factory=dict)
    # Per line item: page, row box, per-field boxes and review flags (see src/extractors/locate.py).
    locations: list[dict[str, Any]] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# Confidence scoring
# ---------------------------------------------------------------------------
IDENTITY_FIELDS = {
    "invoice": ("invoice_number", "invoice_date", "seller.name"),
    "quote": ("quote_number", "supplier.name"),
}


def _field_present(model: BaseModel, dotted: str) -> bool:
    value: Any = model
    for part in dotted.split("."):
        value = getattr(value, part, None)
    return value not in (None, "")


WEIGHTS = {"header_coverage": 0.25, "row_quality": 0.15, "arithmetic": 0.25, "totals": 0.20, "completeness": 0.15}


LUMP_SUM_UNITS = {"LS", "SUM", "ITEM", "PS", "PC SUM", "LOT"}


def is_unpriced_bill(model: BaseModel, stats: det.ExtractionStats | None) -> bool:
    """True for a BoQ whose rate/amount columns exist in the header but are empty on every line."""
    items = getattr(model, "items", None) or []
    if not items or stats is None or not ({"rate", "amount"} & stats.mapped_fields):
        return False
    return all(i.rate is None and i.amount is None for i in items)


def score_document(spec: SchemaSpec, model: BaseModel, stats: det.ExtractionStats | None) -> tuple[float, dict[str, float], list[int]]:
    """Return (score 0..1, component breakdown, pages that look weak)."""
    items = getattr(model, spec.line_items_field)
    breakdown: dict[str, float] = {}
    weak_pages: set[int] = set()
    if not items:
        pages = list(range(1, (stats.page_count if stats else 0) + 1))
        return 0.0, {k: 0.0 for k in WEIGHTS}, pages

    if spec.name == "spec_sheet":
        coverage = stats.header_coverage if stats else 1.0
        filled = sum(1 for a in items if a.value) / len(items)
        score = round(0.5 * coverage + 0.5 * filled, 4)
        weak = stats.numeric_pages_without_items + stats.scanned_pages if stats else []
        if weak and stats:
            score *= 1 - len(set(weak)) / max(stats.page_count, 1)
        return round(score, 4), {"header_coverage": coverage, "completeness": filled}, sorted(set(weak))

    breakdown["header_coverage"] = stats.header_coverage if stats else 1.0
    if stats and stats.rows_parsed + stats.rows_rejected:
        breakdown["row_quality"] = stats.rows_parsed / (stats.rows_parsed + stats.rows_rejected)
    else:
        breakdown["row_quality"] = 1.0

    if spec.name == "boq" and is_unpriced_bill(model, stats):
        # A tender bill issued for pricing: rate and amount columns exist but are blank on purpose.
        # Arithmetic and totals can't be checked, so score what is there: codes, units, quantities.
        breakdown["arithmetic"] = 1.0
        breakdown["totals"] = 1.0
        breakdown["completeness"] = sum(
            1 for i in items if i.qty is not None or (i.unit or "").upper() in LUMP_SUM_UNITS
        ) / len(items)
        score = sum(WEIGHTS[k] * v for k, v in breakdown.items())
        if stats:
            missing = set(stats.scanned_pages) | set(stats.numeric_pages_without_items)
            weak_pages |= missing
            if missing:
                score *= 1 - len(missing) / max(stats.page_count, 1)
        return round(score, 4), {k: round(v, 4) for k, v in breakdown.items()}, sorted(weak_pages)

    checks = [(i.arithmetic_ok, i.page) for i in items]
    checkable = [(ok, p) for ok, p in checks if ok is not None]
    if checkable:
        breakdown["arithmetic"] = sum(1 for ok, _ in checkable if ok) / len(checkable)
        weak_pages.update(p for ok, p in checkable if not ok and p)
    else:
        breakdown["arithmetic"] = 0.6  # unpriced bill: cannot cross-check

    reconcile = getattr(model, "totals_reconcile", None)
    breakdown["totals"] = {True: 1.0, None: 0.6, False: 0.15}[reconcile]

    numeric_fields = [f for f in ("qty", "rate", "amount", "unit_price", "net_amount") if f in spec.line_item_model.model_fields]
    complete = sum(1 for i in items if all(getattr(i, f) is not None for f in numeric_fields))
    breakdown["completeness"] = complete / len(items)

    score = sum(WEIGHTS[k] * v for k, v in breakdown.items())
    identity_fields = IDENTITY_FIELDS.get(spec.name, ())
    if identity_fields:
        present = sum(1 for f in identity_fields if _field_present(model, f))
        breakdown["identity"] = present / len(identity_fields)
        score *= 0.8 + 0.2 * breakdown["identity"]
    if stats:
        missing = set(stats.scanned_pages) | set(stats.numeric_pages_without_items)
        weak_pages |= missing
        if missing:
            score *= 1 - len(missing) / max(stats.page_count, 1)
    return round(score, 4), {k: round(v, 4) for k, v in breakdown.items()}, sorted(weak_pages)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------
def validate_lenient(spec: SchemaSpec, document: dict[str, Any]) -> tuple[BaseModel, list[str]]:
    """Validate; drop individual invalid line items rather than failing the whole document."""
    warnings: list[str] = []
    try:
        return spec.root_model.model_validate(document), warnings
    except ValidationError:
        pass
    items = document.get(spec.line_items_field, [])
    good = []
    for idx, item in enumerate(items):
        try:
            spec.line_item_model.model_validate(item)
            good.append(item)
        except ValidationError as exc:
            warnings.append(f"dropped line item {idx + 1}: {exc.errors()[0]['msg']}")
    cleaned = {**document, spec.line_items_field: good}
    try:
        return spec.root_model.model_validate(cleaned), warnings
    except ValidationError as exc:
        header_only = {spec.line_items_field: good}
        for err in exc.errors():
            warnings.append(f"dropped header field {'.'.join(map(str, err['loc']))}: {err['msg']}")
        bad_roots = {str(err["loc"][0]) for err in exc.errors()}
        for k, v in cleaned.items():
            if k not in bad_roots:
                header_only[k] = v
        return spec.root_model.model_validate(header_only), warnings


def merge_llm(spec: SchemaSpec, base: dict[str, Any], llm: dict[str, Any], llm_pages: list[int], all_pages: bool) -> dict[str, Any]:
    field = spec.line_items_field
    if all_pages:
        merged = dict(llm)
        for k, v in base.items():
            if k != field and merged.get(k) in (None, "", [], {}) and v not in (None, "", [], {}):
                merged[k] = v
        return merged
    pages = set(llm_pages)
    kept = [i for i in base.get(field, []) if i.get("page") not in pages]
    added = [i for i in llm.get(field, []) if i.get("page") in pages or i.get("page") is None]
    merged = dict(base)
    for k, v in llm.items():
        if k != field and merged.get(k) in (None, "", [], {}):
            merged[k] = v
    merged[field] = sorted(kept + added, key=lambda i: (i.get("page") or 0))
    return merged


def to_csv(spec: SchemaSpec, document: dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=spec.csv_columns, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for item in document.get(spec.line_items_field, []):
        writer.writerow({k: ("" if item.get(k) is None else item.get(k)) for k in spec.csv_columns})
    return buf.getvalue()


def _json_default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return float(o)
    if hasattr(o, "isoformat"):
        return o.isoformat()
    raise TypeError(type(o))


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------
class ExtractionPipeline:
    def __init__(self, redis: Redis, settings: Settings, guardrails: Guardrails, llm: StructuredLLM | None) -> None:
        self.redis = redis
        self.settings = settings
        self.guardrails = guardrails
        self.llm = llm

    # -- cache keys --------------------------------------------------------------
    def result_key(self, sha: str, spec: SchemaSpec) -> str:
        return f"{PREFIX}result:{sha}:{spec.name}:{spec.fingerprint}:{PIPELINE_VERSION}"

    def llm_key(self, sha: str, spec: SchemaSpec, model: str, pages: list[int]) -> str:
        pages_hash = hashlib.sha256(",".join(map(str, pages)).encode()).hexdigest()[:12]
        return f"{PREFIX}llm:{sha}:{spec.name}:{spec.fingerprint}:{model}:{pages_hash}"

    async def cached(self, sha: str, spec: SchemaSpec) -> ParseOutcome | None:
        raw = await self.redis.get(self.result_key(sha, spec))
        if not raw:
            return None
        outcome = ParseOutcome.model_validate_json(raw)
        outcome.cache_hit = True
        outcome.llm_cost_usd = 0.0
        return outcome

    # -- main entry ----------------------------------------------------------------
    async def parse(
        self,
        pdf: bytes,
        schema_name: str,
        *,
        key_id: str | None = None,
        allow_llm: bool = True,
        force_llm: bool = False,
    ) -> ParseOutcome:
        spec = resolve_schema(schema_name)
        if spec is None:
            raise det.ExtractionError("unsupported_schema", f"Unknown schema '{schema_name}'.",
                                      "Call list_schemas and pass one of the returned names.")
        sha = det.sha256_bytes(pdf)
        hit = await self.cached(sha, spec)
        if hit and not self._should_upgrade(hit, allow_llm, force_llm):
            return hit

        lock_key = f"{PREFIX}lock:{sha}:{spec.name}"
        got_lock = await self.redis.set(lock_key, "1", nx=True, ex=LOCK_TTL_S)
        if not got_lock:
            waited = 0.0
            while waited < LOCK_WAIT_S:
                await asyncio.sleep(0.25)
                waited += 0.25
                hit = await self.cached(sha, spec)
                if hit and not self._should_upgrade(hit, allow_llm, force_llm):
                    return hit
                if not await self.redis.exists(lock_key):
                    break
        try:
            outcome = await asyncio.to_thread(self._deterministic, pdf, spec, sha)
            outcome = await self._maybe_llm(pdf, spec, sha, outcome, key_id, allow_llm, force_llm)
            outcome.locations = await asyncio.to_thread(self._locate, pdf, spec.name, outcome.document)
            await self.redis.set(self.result_key(sha, spec), outcome.model_dump_json(by_alias=True),
                                 ex=self.settings.cache_ttl_s)
            if outcome.needs_review:
                await self._log_failure(outcome)
            return outcome
        finally:
            if got_lock:
                await self.redis.delete(lock_key)

    @staticmethod
    def _locate(pdf: bytes, schema: str, document: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            return locate(pdf, schema, document)
        except Exception:  # positions are a help for review; never fail a read over them
            logger.exception("locate failed")
            return []

    def _should_upgrade(self, hit: ParseOutcome, allow_llm: bool, force_llm: bool) -> bool:
        """Re-run when a weak deterministic-only cached result could now get the LLM pass."""
        if self.llm is None or not allow_llm or hit.method != "deterministic":
            return False
        return force_llm or hit.confidence < self.settings.confidence_threshold

    def _deterministic(self, pdf: bytes, spec: SchemaSpec, sha: str) -> ParseOutcome:
        started = time.perf_counter()
        result = det.extract(pdf, spec.name, max_pages=self.settings.max_pages)
        model, warnings = validate_lenient(spec, result.document)
        score, breakdown, weak = score_document(spec, model, result.stats)
        stats = result.stats.as_dict()
        stats["weak_pages"] = weak
        stats["deterministic_ms"] = round((time.perf_counter() - started) * 1000, 1)
        if result.stats.scanned_pages:
            warnings.append(f"pages without a text layer (scanned): {result.stats.scanned_pages}")
        if spec.name == "boq" and is_unpriced_bill(model, result.stats):
            warnings.append("unpriced bill: rate and amount columns are blank (tender BoQ issued for pricing)")
        document = json.loads(model.model_dump_json())
        region, region_warnings = describe_region("\n".join(p.text for p in result.page_texts), spec.name, document)
        warnings.extend(region_warnings)
        return ParseOutcome(
            schema=spec.name, schema_version=spec.version, sha256=sha, pages=result.stats.page_count,
            method="deterministic", confidence=score, confidence_breakdown=breakdown,
            needs_review=score < self.settings.confidence_threshold,
            document=document, warnings=warnings, stats=stats, region=region,
        )

    async def _maybe_llm(
        self, pdf: bytes, spec: SchemaSpec, sha: str, outcome: ParseOutcome, key_id: str | None,
        allow_llm: bool, force_llm: bool,
    ) -> ParseOutcome:
        threshold = self.settings.confidence_threshold
        if not force_llm and outcome.confidence >= threshold:
            return outcome
        if not allow_llm:
            outcome.warnings.append("low confidence; LLM fallback disabled by request (allow_llm=false)")
            return outcome
        if self.llm is None:
            outcome.warnings.append("low confidence; no LLM fallback configured (STRUCTURA_LLM_PROVIDER=none)")
            return outcome

        weak = outcome.stats.get("weak_pages") or []
        all_pages = list(range(1, outcome.pages + 1))
        target = all_pages if (force_llm or outcome.confidence < 0.35 or not weak) else weak
        scanned = set(outcome.stats.get("scanned_pages") or [])
        payloads = await asyncio.to_thread(build_page_payloads, pdf, target, scanned)
        budget = self.guardrails.document_budget(outcome.pages)
        planned = plan_pages(payloads, budget, self.settings)
        if not planned:
            outcome.warnings.append("LLM fallback skipped: llm_document_budget_exceeded")
            return outcome
        if len(planned) < len(payloads):
            outcome.warnings.append(f"LLM fallback limited to pages {[p.number for p in planned]} by cost budget")
        planned_pages = [p.number for p in planned]
        est = estimate_cost(planned, self.settings)

        cache_key = self.llm_key(sha, spec, self.llm.model, planned_pages)
        cached = await self.redis.get(cache_key)
        llm_result: LLMResult | None = None
        if cached:
            payload = json.loads(cached)
            llm_result = LLMResult(document=payload["document"], pages=payload["pages"], model=payload["model"],
                                   usage=LLMUsage())
        else:
            ok, reason = await self.guardrails.llm_allowed(key_id, est, outcome.pages)
            if not ok:
                outcome.warnings.append(f"LLM fallback skipped: {reason}")
                return outcome
            try:
                llm_result = await llm_extract(self.llm, spec, planned, self.settings, hint=outcome.document)
            except LLMError as exc:
                cost = exc.usage.cost_usd if exc.usage else 0.0
                await self.guardrails.record_llm_cost(key_id, cost)
                outcome.llm_cost_usd += cost
                outcome.warnings.append(f"LLM fallback failed: {exc}")
                return outcome
            await self.guardrails.record_llm_cost(key_id, llm_result.usage.cost_usd)
            await self.redis.set(
                cache_key,
                json.dumps({"document": llm_result.document, "pages": llm_result.pages, "model": llm_result.model},
                           default=_json_default),
                ex=self.settings.cache_ttl_s,
            )

        llm_doc = json.loads(json.dumps(llm_result.document, default=_json_default))
        covers_all = set(planned_pages) >= set(all_pages)
        merged = merge_llm(spec, outcome.document, llm_doc, planned_pages, covers_all)
        model, warnings = validate_lenient(spec, strip_computed(merged))
        score, breakdown, _ = score_document(spec, model, None)
        cost = llm_result.usage.cost_usd
        if score + 1e-9 < outcome.confidence and not force_llm:
            outcome.warnings.append(f"LLM result scored lower ({score:.2f}) than deterministic; kept deterministic")
            outcome.llm_cost_usd += cost
            return outcome
        return outcome.model_copy(update={
            "method": "llm" if covers_all else "hybrid",
            "confidence": score,
            "confidence_breakdown": breakdown,
            "needs_review": score < threshold,
            "document": json.loads(model.model_dump_json()),
            "warnings": outcome.warnings + warnings,
            "llm_pages": planned_pages,
            "llm_model": llm_result.model,
            "llm_cost_usd": round(outcome.llm_cost_usd + cost, 6),
        })

    async def _log_failure(self, outcome: ParseOutcome) -> None:
        record = {
            "ts": datetime.now(UTC).isoformat(),
            "sha256": outcome.sha256,
            "schema": outcome.schema_name,
            "pipeline_version": PIPELINE_VERSION,
            "method": outcome.method,
            "confidence": outcome.confidence,
            "breakdown": outcome.confidence_breakdown,
            "warnings": outcome.warnings,
            "stats": outcome.stats,
        }
        line = json.dumps(record, default=_json_default)
        try:
            path = self.settings.failure_log_path
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            await asyncio.to_thread(_append_line, path, line)
        except OSError as exc:
            logger.warning("could not write failure log: %s", exc)
        pipe = self.redis.pipeline()
        pipe.lpush(f"{PREFIX}failures", line)
        pipe.ltrim(f"{PREFIX}failures", 0, 999)
        await pipe.execute()


def _append_line(path: str, line: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
