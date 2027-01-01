"""Schema-enforced LLM extraction fallback.

Only called by ``pipeline.py`` when deterministic confidence is below threshold. The
target Pydantic schema is converted to a JSON Schema and sent as the provider's
native structured-output format (OpenAI ``response_format=json_schema`` /
Anthropic ``output_config.format``). The response is then validated with the same
Pydantic model; on a validation error the model gets exactly one repair attempt
with the error list.

Cost control:
  * only low-confidence pages are sent (text layer, or a 100-dpi image for scanned pages);
  * the call is skipped when its *estimated* cost exceeds the per-document budget
    (pages x COGS target) - see ``plan_pages``;
  * the actual cost is computed from the usage block and returned for metering.
"""

from __future__ import annotations

import base64
import copy
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import pymupdf
from pydantic import ValidationError

from src.config import Settings
from src.schemas import SchemaSpec

logger = logging.getLogger(__name__)

CHARS_PER_TOKEN = 3.6
IMAGE_TOKENS = 1600  # conservative per page image at ~100 dpi
SCHEMA_OVERHEAD_TOKENS = 1800
MAX_PAGE_CHARS = 12000

SYSTEM_PROMPT = (
    "You are a meticulous document data-extraction engine for construction and procurement "
    "documents (Bills of Quantities, supplier quotes, commercial invoices, technical data sheets). "
    "Return ONLY data present in the document. Never invent values: use null when a field is "
    "absent or unreadable. Copy item codes and descriptions verbatim. Numbers must be plain JSON "
    "numbers without currency symbols or thousands separators (convert '1.234,50' to 1234.5). "
    "Do not output sub-total, carried-forward, brought-forward or grand-total rows as line items; "
    "put stated totals in the dedicated total fields. Set each line item's 'page' to its 1-based "
    "page number as given in the page markers."
)


@dataclass
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    calls: int = 0


class LLMError(Exception):
    def __init__(self, message: str, usage: LLMUsage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


@dataclass
class LLMResult:
    document: dict[str, Any]
    pages: list[int]
    model: str
    usage: LLMUsage = field(default_factory=LLMUsage)


@dataclass
class PagePayload:
    number: int
    text: str
    image_png: bytes | None = None

    def estimated_tokens(self) -> int:
        return int(len(self.text) / CHARS_PER_TOKEN) + (IMAGE_TOKENS if self.image_png else 0)


class StructuredLLM(Protocol):
    """Minimal provider interface: return raw JSON text constrained by ``json_schema``."""

    model: str

    async def complete_json(
        self, system: str, user_text: str, images: list[tuple[int, bytes]], json_schema: dict[str, Any], name: str
    ) -> tuple[str, int, int]: ...


# ---------------------------------------------------------------------------
# JSON Schema hardening for provider structured outputs
# ---------------------------------------------------------------------------
_UNSUPPORTED_KEYS = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
                     "pattern", "format", "default", "title", "examples", "readOnly"}


def to_llm_schema(spec: SchemaSpec) -> dict[str, Any]:
    """Validation-mode JSON schema, inlined and made strict (all keys required, no extras).

    Computed fields are excluded because validation mode does not include them.
    Numeric Decimal fields (``anyOf[number,string]``) are collapsed to ``number``.
    """
    schema = copy.deepcopy(spec.input_json_schema())
    defs = schema.pop("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(copy.deepcopy(defs[node["$ref"].split("/")[-1]]))
            node = {k: resolve(v) for k, v in node.items() if k not in _UNSUPPORTED_KEYS}
            if "anyOf" in node:
                variants = node["anyOf"]
                types = {v.get("type") for v in variants if isinstance(v, dict)}
                if {"number", "string"} <= types:  # Decimal
                    nullable = "null" in types
                    node.pop("anyOf")
                    node["type"] = ["number", "null"] if nullable else "number"
            if node.get("type") == "object" and "properties" in node:
                node["required"] = list(node["properties"].keys())
                node["additionalProperties"] = False
            return node
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(schema)


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------
class OpenAICompatibleLLM:
    """Any OpenAI-compatible Chat Completions endpoint (OpenAI, Azure, vLLM, OpenRouter, ...)."""

    def __init__(self, settings: Settings) -> None:
        from openai import AsyncOpenAI

        kwargs: dict[str, Any] = {"api_key": settings.openai_api_key, "timeout": settings.llm_timeout_s}
        if settings.openai_base_url:
            kwargs["base_url"] = settings.openai_base_url
        self.client = AsyncOpenAI(**kwargs)
        self.model = settings.default_llm_model()
        self.max_tokens = settings.llm_max_output_tokens

    async def complete_json(self, system, user_text, images, json_schema, name):
        content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        for page_no, png in images:
            content.append({"type": "text", "text": f"--- page {page_no} (scanned image) ---"})
            content.append({"type": "image_url", "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(png).decode(), "detail": "high"}})
        resp = await self.client.chat.completions.create(
            model=self.model,
            max_completion_tokens=self.max_tokens,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": content}],
            response_format={"type": "json_schema", "json_schema": {"name": name, "schema": json_schema, "strict": True}},
        )
        choice = resp.choices[0]
        if getattr(choice.message, "refusal", None):
            raise LLMError(f"model refused: {choice.message.refusal}")
        if choice.finish_reason == "length":
            raise LLMError("model output truncated (max tokens)")
        usage = resp.usage
        return choice.message.content or "", usage.prompt_tokens if usage else 0, usage.completion_tokens if usage else 0


class AnthropicLLM:
    """Anthropic Messages API with ``output_config.format`` JSON-schema structured outputs."""

    def __init__(self, settings: Settings) -> None:
        from anthropic import AsyncAnthropic

        kwargs: dict[str, Any] = {"timeout": settings.llm_timeout_s}
        if settings.anthropic_api_key:
            kwargs["api_key"] = settings.anthropic_api_key
        if settings.anthropic_base_url:
            kwargs["base_url"] = settings.anthropic_base_url
        self.client = AsyncAnthropic(**kwargs)
        self.model = settings.default_llm_model()
        self.max_tokens = settings.llm_max_output_tokens

    async def complete_json(self, system, user_text, images, json_schema, name):
        content: list[dict[str, Any]] = []
        for page_no, png in images:
            content.append({"type": "text", "text": f"--- page {page_no} (scanned image) ---"})
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": base64.b64encode(png).decode()}})
        content.append({"type": "text", "text": user_text})
        resp = await self.client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": json_schema}},
        )
        if resp.stop_reason == "refusal":
            raise LLMError("model refused the request")
        if resp.stop_reason == "max_tokens":
            raise LLMError("model output truncated (max tokens)")
        text = "".join(block.text for block in resp.content if getattr(block, "type", "") == "text")
        return text, resp.usage.input_tokens, resp.usage.output_tokens


def build_llm(settings: Settings) -> StructuredLLM | None:
    if settings.llm_provider == "openai" and settings.openai_api_key:
        return OpenAICompatibleLLM(settings)
    if settings.llm_provider == "anthropic":
        return AnthropicLLM(settings)
    return None


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------
def build_page_payloads(pdf: bytes, page_numbers: list[int], scanned: set[int]) -> list[PagePayload]:
    payloads = []
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        for n in page_numbers:
            page = doc[n - 1]
            text = page.get_text("text", sort=True)[:MAX_PAGE_CHARS]
            image = page.get_pixmap(dpi=100).tobytes("png") if n in scanned else None
            payloads.append(PagePayload(number=n, text=text, image_png=image))
    return payloads


def estimate_cost(payloads: list[PagePayload], settings: Settings) -> float:
    input_tokens = SCHEMA_OVERHEAD_TOKENS + sum(p.estimated_tokens() for p in payloads)
    output_tokens = min(settings.llm_max_output_tokens, int(input_tokens * 0.6) + 300)
    return (input_tokens * settings.llm_input_usd_per_mtok + output_tokens * settings.llm_output_usd_per_mtok) / 1e6


def plan_pages(payloads: list[PagePayload], budget_usd: float, settings: Settings) -> list[PagePayload]:
    """Keep pages (in priority order) while the estimated call stays within budget."""
    chosen: list[PagePayload] = []
    for p in payloads:
        if estimate_cost([*chosen, p], settings) <= budget_usd:
            chosen.append(p)
    return chosen


def _user_prompt(spec: SchemaSpec, payloads: list[PagePayload], hint: dict[str, Any] | None) -> str:
    parts = [f"Extract a '{spec.name}' document: {spec.description}"]
    if hint:
        parts.append(
            "A rule-based parser produced this partial result; use it only as a hint and correct it:\n"
            + json.dumps(hint, default=str)[:4000]
        )
    for p in payloads:
        if p.text.strip():
            parts.append(f"--- page {p.number} ---\n{p.text}")
    return "\n\n".join(parts)


async def llm_extract(
    llm: StructuredLLM,
    spec: SchemaSpec,
    payloads: list[PagePayload],
    settings: Settings,
    hint: dict[str, Any] | None = None,
) -> LLMResult:
    json_schema = to_llm_schema(spec)
    user_text = _user_prompt(spec, payloads, hint)
    images = [(p.number, p.image_png) for p in payloads if p.image_png]
    usage = LLMUsage()
    last_error = ""
    for attempt in range(2):
        prompt = user_text if attempt == 0 else (
            user_text + "\n\nYour previous answer failed validation with these errors; fix them:\n" + last_error
        )
        try:
            raw, in_tok, out_tok = await llm.complete_json(SYSTEM_PROMPT, prompt, images, json_schema, spec.name)
        except LLMError as exc:
            exc.usage = usage
            raise
        except Exception as exc:  # provider/network errors: surface as LLMError with usage so far
            raise LLMError(f"LLM provider error: {exc}", usage) from exc
        usage.calls += 1
        usage.input_tokens += in_tok
        usage.output_tokens += out_tok
        usage.cost_usd += (in_tok * settings.llm_input_usd_per_mtok + out_tok * settings.llm_output_usd_per_mtok) / 1e6
        try:
            data = json.loads(raw)
            model = spec.root_model.model_validate(data)
            return LLMResult(document=model.model_dump(mode="python"), pages=[p.number for p in payloads],
                             model=llm.model, usage=usage)
        except (json.JSONDecodeError, ValidationError) as exc:
            last_error = str(exc)[:3000]
            logger.warning("LLM output failed validation (attempt %s): %s", attempt + 1, last_error[:300])
    raise LLMError(f"LLM output failed schema validation twice: {last_error[:500]}", usage)
