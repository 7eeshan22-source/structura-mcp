"""Unified FastAPI + FastMCP Streamable HTTP application.

* REST API under ``/v1`` (OpenAPI at ``/openapi.json``, docs at ``/docs``)
* MCP Streamable HTTP endpoint at ``/mcp``
* Machine discovery: ``/llms.txt``, ``/openapi.json``, ``/.well-known/mcp.json``

Run::

    uv run structura-mcp                       # unified REST + MCP over HTTP (uvicorn)
    uv run structura-mcp --transport stdio      # MCP over stdio (Claude Desktop etc.)
    uv run structura-mcp --transport streamable-http   # MCP only, mcp.run(transport="streamable-http")
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import io
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

import pymupdf
from fastapi import Depends, FastAPI, File, Form, Header, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastmcp.utilities.lifespan import combine_lifespans
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from src.billing.metering import Account, BillingError
from src.config import get_settings
from src.documents import as_pdf, check_size, decode_base64_pdf, fetch_pdf
from src.errors import AgentError, from_exception, payload
from src.extractors.deterministic import ExtractionError, open_pdf
from src.extractors.pipeline import PIPELINE_VERSION
from src.guides import ASSETS, FILES, XLSX, assemble, guide_html, guides
from src.idle import IdleMiddleware, IdleTracker, make_idle_hook
from src.mcp_tools import TOOL_NAMES, mcp
from src.schemas import resolve_schema, schema_catalog
from src.services import Services, get_services, run_parse, run_takeoff, run_try

logger = logging.getLogger("structura")
ROOT = Path(__file__).resolve().parent.parent
PAID_PATHS = ("/v1/parse", "/v1/takeoff", "/v1/preview", "/v1/jobs")  # /v1/preview and reading a job need a key but are free


# ---------------------------------------------------------------------------
# Payment gate middleware
# ---------------------------------------------------------------------------
class PaymentGateMiddleware:
    """Rejects paid calls without credentials before any upload is read.

    Resolves the API key / ``X-Payment-Proof`` into an ``Account`` (401/402/403 with
    actionable JSON otherwise) and stores it on ``request.state.account``. The exact
    page deduction happens atomically in Redis once the page count is known.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(PAID_PATHS) or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        auth = headers.get("authorization", "")
        api_key = auth[7:].strip() if auth.lower().startswith("bearer ") else headers.get("x-api-key")
        services = get_services()
        try:
            account = await services.billing.resolve_account(api_key, headers.get("x-payment-proof"))
        except (BillingError, AgentError) as exc:
            err = from_exception(exc)
            extra_headers = {}
            if err.status == 402:
                extra_headers = {
                    "X-Price-Per-Page-USD": str(services.settings.price_per_page_usd),
                    "WWW-Authenticate": f'Payment realm="structura", currency="usd", '
                                        f'price_per_page="{services.settings.price_per_page_usd}"',
                }
            response = JSONResponse(payload(err, services.settings.public_base_url), status_code=err.status,
                                    headers=extra_headers)
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})["account"] = account
        await self.app(scope, receive, send)


def current_account(request: Request) -> Account:
    account = getattr(request.state, "account", None)
    if account is None:  # defensive: middleware always sets it on paid paths
        raise AgentError("payment_required", "No account resolved.", "Send an API key.", status=402)
    return account


def services_dep() -> Services:
    return get_services()


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------
class ParseByReference(BaseModel):
    schema_name: str = Field(..., alias="schema", description="boq | invoice | quote | spec_sheet")
    pdf_url: str | None = Field(None, description="Public http(s) URL of the file (PDF, picture, Excel, Word or CSV)")
    pdf_base64: str | None = Field(None, description="Base64-encoded file bytes (PDF, picture, Excel, Word or CSV)")
    file_name: str | None = Field(None, max_length=200, description="Optional file name, e.g. prices.csv, to help tell CSV from text")
    output_format: Literal["json", "csv", "both"] = "json"
    allow_llm: bool = True

    model_config = {"populate_by_name": True}


class ExportRequest(BaseModel):
    schema_name: str = Field(..., alias="schema", description="boq | invoice | quote | spec_sheet")
    document: dict[str, Any] = Field(..., description="The 'document' object returned by /v1/parse")

    model_config = {"populate_by_name": True}


class BatchFile(BaseModel):
    name: str = Field(..., max_length=200, description="File name to show in the workbook")
    schema_name: str = Field(..., alias="schema", description="boq | invoice | quote | spec_sheet")
    document: dict[str, Any] = Field(..., description="The 'document' object returned by /v1/parse")

    model_config = {"populate_by_name": True}


class BatchExportRequest(BaseModel):
    files: list[BatchFile] = Field(..., min_length=1, max_length=500)


class BoqDiffRequest(BaseModel):
    old: dict[str, Any] = Field(..., description="Earlier 'boq' document from /v1/parse")
    new: dict[str, Any] = Field(..., description="Later 'boq' document from /v1/parse")


class QuoteCheckRequest(BaseModel):
    boq: dict[str, Any] = Field(..., description="The 'boq' document from /v1/parse")
    quote: dict[str, Any] = Field(..., description="The supplier's 'quote' document from /v1/parse")


class ThreeWayRequest(BaseModel):
    purchase_order: dict[str, Any] = Field(..., description="The order, read with schema=quote (items with qty and price)")
    invoice: dict[str, Any] = Field(..., description="The supplier's invoice, read with schema=invoice")
    delivery: dict[str, Any] | None = Field(None, description="Optional delivery note or goods received note, read with "
                                                         "schema=quote. Leave it out for a two-way check.")


class CustomColumn(BaseModel):
    field: str = Field(..., max_length=80, description="A field from GET /v1/schemas/{name}/columns")
    label: str | None = Field(None, max_length=80, description="Column heading to use instead of the default")


class CustomDocument(BaseModel):
    name: str = Field("document", max_length=200)
    document: dict[str, Any]


class CustomExportRequest(BaseModel):
    schema_name: str = Field(..., alias="schema", description="boq | invoice | quote | spec_sheet")
    documents: list[CustomDocument] = Field(..., min_length=1, max_length=500)
    columns: list[CustomColumn] = Field(..., min_length=1, max_length=40)
    format: Literal["csv", "xlsx", "json"] = "xlsx"

    model_config = {"populate_by_name": True}


class JobDocument(BaseModel):
    pdf_url: str | None = Field(None, description="Public http(s) URL of the file")
    pdf_base64: str | None = Field(None, description="Base64-encoded file bytes")
    file_name: str | None = Field(None, max_length=200, description="Name to show in the results, e.g. invoice-17.pdf")


class JobByReference(BaseModel):
    schema_name: str = Field(..., alias="schema", description="boq | invoice | quote | spec_sheet")
    documents: list[JobDocument] = Field(..., min_length=1, max_length=20, description="1 to 20 files")
    output_format: Literal["json", "csv", "both"] = "json"
    allow_llm: bool = True
    webhook_url: str | None = Field(None, max_length=2000,
                                    description="https address to POST a signed job.completed event to")
    metadata: dict[str, str] | None = Field(None, description="Up to 10 short labels echoed back, e.g. your batch id")

    model_config = {"populate_by_name": True}


class CheckoutRequest(BaseModel):
    pages: int = Field(..., ge=1, le=1_000_000,
                       description="Number of page credits to buy; fewer than 100 is rounded up to 100")


class PayPalOrderRequest(BaseModel):
    pages: int = Field(..., ge=1, le=100_000,
                       description="Number of page credits to buy; fewer than 100 is rounded up to 100")
    method: Literal["paypal", "card"] = Field(
        "paypal", description="'card' opens a debit/credit card form (no PayPal account needed); 'paypal' opens PayPal")


class PayPalCaptureRequest(BaseModel):
    order_id: str = Field(..., min_length=1, max_length=64, description="The order_id returned by /v1/credits/paypal/order")


class SignupRequest(BaseModel):
    email: str = Field(..., description="Contact email; one free key per address")


class GoogleSignInRequest(BaseModel):
    credential: str = Field(..., min_length=10, max_length=4096,
                            description="The ID token that Google Identity Services gives the page")


class CreateKeyRequest(BaseModel):
    customer: str
    plan: Literal["prepaid", "metered"] = "prepaid"
    credits: int = Field(0, ge=0)
    monthly_llm_cap_usd: float | None = Field(None, ge=0)
    stripe_customer_id: str | None = None


def _page_list(text: str | None) -> list[int] | None:
    """'1,3-5' -> [1, 3, 4, 5]."""
    if not text or not text.strip():
        return None
    out: list[int] = []
    for part in text.replace(" ", "").split(","):
        lo, _, hi = part.partition("-")
        if not lo.isdigit() or (hi and not hi.isdigit()):
            raise AgentError("invalid_pages", f"Couldn't read the pages '{text}'.", "Use a form like 1,3-5.")
        out.extend(range(int(lo), int(hi or lo) + 1)[:500])
    return sorted(set(out))


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------
def _render_page(data: bytes, page: int, width: int) -> bytes:
    with open_pdf(data) as doc:
        if page > doc.page_count:
            raise ExtractionError("page_out_of_range", f"The PDF has {doc.page_count} pages.",
                                  f"Ask for a page from 1 to {doc.page_count}.")
        target = doc[page - 1]
        zoom = width / max(target.rect.width, 1.0)
        return target.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")


def create_app(services: Services | None = None) -> FastAPI:
    if services is not None:
        from src.services import set_services

        set_services(services)
    settings = get_services().settings if services else get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    mcp_app = mcp.http_app(path="/mcp")

    idle_tracker = IdleTracker(settings.idle_disconnect_s, make_idle_hook(get_services))

    @contextlib.asynccontextmanager
    async def app_lifespan(app: FastAPI) -> AsyncIterator[None]:
        svc = get_services()
        if svc.settings.idle_sleep and svc.jobs is not None:
            svc.jobs.on_start, svc.jobs.on_end = idle_tracker.enter, idle_tracker.exit
        task = None
        if svc.billing.gateway.enabled and not svc.settings.idle_sleep:
            task = asyncio.create_task(svc.reporter.run_forever())
        try:
            yield
        finally:
            if svc.jobs is not None:  # let running jobs finish (bounded) before the process stops
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(svc.jobs.wait_idle(), timeout=25)
            await idle_tracker.close()
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                with contextlib.suppress(Exception):
                    await svc.reporter.flush()

    app = FastAPI(
        title="StructuraMCP",
        version="1.0.0",
        summary="PDF Bills of Quantities, quotes, invoices and spec sheets to schema-strict JSON/CSV.",
        description="Pay-per-page ($0.03) extraction API with a Model Context Protocol endpoint at /mcp. "
                    "Agents: read /llms.txt first.",
        lifespan=combine_lifespans(app_lifespan, mcp_app.lifespan),
    )
    app.add_middleware(PaymentGateMiddleware)
    if settings.idle_sleep:
        app.add_middleware(IdleMiddleware, tracker=idle_tracker)

    # -- error handlers -----------------------------------------------------------
    @app.exception_handler(AgentError)
    @app.exception_handler(BillingError)
    @app.exception_handler(ExtractionError)
    async def agent_error_handler(request: Request, exc: Exception) -> JSONResponse:
        err = from_exception(exc)
        return JSONResponse(payload(err, get_services().settings.public_base_url), status_code=err.status)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [{"loc": ".".join(map(str, e["loc"])), "msg": e["msg"]} for e in exc.errors()]
        err = AgentError("invalid_request", "The request body or parameters are malformed.",
                         "Fix the listed fields; see /openapi.json for the exact request schema.", fields=fields)
        return JSONResponse(payload(err, get_services().settings.public_base_url), status_code=422)

    # -- discovery ------------------------------------------------------------------
    def _render_public(name: str) -> str:
        return _fill((ROOT / "public" / name).read_text(encoding="utf-8"))

    def _fill(text: str) -> str:
        svc = get_services().settings
        from src.billing.paypal import MIN_PAGES

        return assemble(text).replace("{BASE_URL}", svc.public_base_url.rstrip("/")).replace(
            "{PRICE_PER_PAGE}", f"{svc.price_per_page_usd:.2f}").replace(
            "{FREE_TRIAL_PAGES}", str(svc.free_trial_pages)).replace(
            "{MIN_PAGES}", str(MIN_PAGES)).replace(
            "{MIN_ORDER_USD}", f"{MIN_PAGES * svc.price_per_page_usd:.2f}")

    @app.get("/", tags=["discovery"], response_model=None)
    async def root(request: Request) -> dict[str, Any] | HTMLResponse:
        # Browsers get the landing page; agents and scripts keep getting the JSON index.
        if "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(_render_public("index.html"))
        base = get_services().settings.public_base_url.rstrip("/")
        return {
            "name": "StructuraMCP",
            "version": "1.0.0",
            "description": "Construction & procurement PDF -> schema-strict JSON/CSV (BoQ, quote, invoice, spec sheet).",
            "mcp": {"endpoint": f"{base}/mcp", "transport": "streamable-http", "tools": TOOL_NAMES},
            "rest": {"openapi": f"{base}/openapi.json", "docs": f"{base}/docs"},
            "llms_txt": f"{base}/llms.txt",
            "pricing": {"usd_per_page": get_services().settings.price_per_page_usd},
        }

    @app.get("/app", response_class=HTMLResponse, include_in_schema=False)
    async def upload_app() -> HTMLResponse:
        # Browser upload page for contractors and QS teams: PDF in, table and Excel CSV out.
        return HTMLResponse(_render_public("app.html"))

    @app.get("/trust", response_class=HTMLResponse, include_in_schema=False)
    async def trust_page() -> HTMLResponse:
        # What happens to an uploaded file: what is kept, for how long, and who sees it.
        return HTMLResponse(_render_public("trust.html"))

    # Pages for people searching for a template, a check or a conversion (src/guides.py, public/guides.json).
    async def guide_page(request: Request) -> HTMLResponse:
        return HTMLResponse(_fill(guide_html(request.url.path.rstrip("/"))))

    for guide_path in guides():
        app.add_api_route(guide_path, guide_page, response_class=HTMLResponse, include_in_schema=False)

    @app.get("/files/{name}", include_in_schema=False)
    async def template_file(name: str) -> Response:
        if name not in FILES:
            raise AgentError("not_found", "There is no such file.", "See /boq-template-excel.", status=404)
        return Response((ROOT / "public" / "files" / name).read_bytes(), media_type=XLSX,
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "public, max-age=3600"})

    # One style sheet and two small scripts for every page. The ?v= in the address follows the file's content.
    async def asset(request: Request) -> Response:
        name = request.url.path.lstrip("/")
        return Response((ROOT / "public" / name).read_bytes(), media_type=ASSETS[name],
                        headers={"Cache-Control": "public, max-age=31536000, immutable" if request.query_params.get("v") else "public, max-age=300"})

    for asset_name in ASSETS:
        app.add_api_route(f"/{asset_name}", asset, response_class=Response, include_in_schema=False)

    @app.get("/share.png", include_in_schema=False)
    async def share_picture() -> Response:
        # The picture shown when someone passes on a link in WhatsApp, LinkedIn or Slack.
        return Response((ROOT / "public" / "share.png").read_bytes(), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
    async def robots() -> str:
        base = get_services().settings.public_base_url.rstrip("/")
        return f"User-agent: *\nAllow: /\nDisallow: /v1/\nDisallow: /admin/\nDisallow: /mcp\n\nSitemap: {base}/sitemap.xml\n"

    @app.get("/sitemap.xml", include_in_schema=False)
    async def sitemap() -> Response:
        base = get_services().settings.public_base_url.rstrip("/")
        updated = {path: f"<lastmod>{g['updated']}</lastmod>" for path, g in guides().items()}
        urls = "".join(f"<url><loc>{base}{path}</loc>{updated.get(path, '')}</url>"
                       for path in ("/", "/app", *guides(), "/trust"))
        return Response('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                        f"{urls}</urlset>\n", media_type="application/xml")

    @app.get("/llms.txt", response_class=PlainTextResponse, tags=["discovery"])
    async def llms_txt() -> str:
        return _render_public("llms.txt")

    @app.get("/.well-known/mcp.json", tags=["discovery"])
    async def mcp_manifest() -> dict[str, Any]:
        base = get_services().settings.public_base_url.rstrip("/")
        tools = await mcp.list_tools()
        return {
            "name": "structura-mcp",
            "title": "StructuraMCP",
            "version": "1.0.0",
            "description": "Convert construction & procurement PDFs into schema-strict JSON/CSV.",
            "endpoint": f"{base}/mcp",
            "transport": "streamable-http",
            "authentication": {"type": "bearer", "header": "Authorization", "alternatives": ["X-API-Key", "X-Payment-Proof"]},
            "tools": [{"name": t.name, "description": (t.description or "").split("\n")[0]} for t in tools],
            "pricing": {"model": "per_page", "usd": get_services().settings.price_per_page_usd},
        }

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "pipeline_version": PIPELINE_VERSION}

    @app.get("/readyz", tags=["ops"])
    async def readyz(svc: Services = Depends(services_dep)) -> JSONResponse:
        try:
            await svc.redis.ping()
        except Exception as exc:
            return JSONResponse({"status": "unavailable", "redis": str(exc)}, status_code=503)
        breaker = await svc.guardrails.breaker.state()
        return JSONResponse({"status": "ready", "llm_fallback": svc.pipeline.llm is not None,
                             "margin_breaker_tripped": breaker.tripped})

    # -- schemas ------------------------------------------------------------------------
    @app.get("/v1/schemas", tags=["schemas"])
    async def list_schemas_route(include_json_schema: bool = False) -> dict[str, Any]:
        catalog = schema_catalog()
        if not include_json_schema:
            for entry in catalog:
                entry.pop("json_schema")
        return {"schemas": catalog}

    @app.get("/v1/schemas/{name}", tags=["schemas"])
    async def get_schema(name: str) -> dict[str, Any]:
        spec = resolve_schema(name)
        if spec is None:
            from src.errors import schema_suggestion

            raise AgentError("unsupported_schema", f"Unknown schema '{name}'.", "Use one of valid_schemas.",
                             status=404, **schema_suggestion(name))
        return next(s for s in schema_catalog() if s["name"] == spec.name)

    # -- parsing -------------------------------------------------------------------------
    def _respond(result: dict[str, Any], output_format: str) -> Response:
        if output_format == "csv":
            return PlainTextResponse(result.pop("csv"), media_type="text/csv", headers={
                "X-Structura-Confidence": str(result["confidence"]),
                "X-Structura-Method": result["method"],
                "X-Structura-Pages-Charged": str(result["billing"]["pages_charged"]),
                "X-Structura-Needs-Review": str(result["needs_review"]).lower(),
            })
        return JSONResponse(result)

    @app.post("/v1/parse", tags=["parse"], summary="Parse an uploaded PDF, picture, Excel, Word or CSV file (multipart)")
    async def parse_upload(
        file: UploadFile = File(..., description="The file: PDF, JPEG/PNG/TIFF picture, Excel .xlsx, Word .docx or CSV"),
        schema_name: str = Form(..., alias="schema", description="boq | invoice | quote | spec_sheet"),
        output_format: Literal["json", "csv", "both"] = Form("json"),
        allow_llm: bool = Form(True),
        account: Account = Depends(current_account),
        svc: Services = Depends(services_dep),
    ) -> Response:
        data = await file.read()
        check_size(data, svc.settings)
        data = await as_pdf(data, file.filename, file.content_type)
        result = await run_parse(svc, data, schema_name, account, output_format, allow_llm)
        return _respond(result, output_format)

    @app.post("/v1/try", tags=["parse"], summary="Read one small file of your own without a key (up to 3 pages, three times a day)")
    async def try_file(request: Request, file: UploadFile = File(...), schema_name: str = Form("boq", alias="schema"),
                       svc: Services = Depends(services_dep)) -> dict[str, Any]:
        data = await file.read(svc.settings.try_max_mb * 1024 * 1024 + 1)
        check_size(data, svc.settings)
        data = await as_pdf(data, file.filename, file.content_type)
        return await run_try(svc, data, schema_name, request.client.host if request.client else "unknown")

    @app.post("/v1/takeoff", tags=["takeoff"],
              summary="Measure a vector drawing PDF: rooms, areas, lengths, symbol counts and tags")
    async def takeoff_upload(
        file: UploadFile = File(..., description="A drawing PDF exported from CAD (not a scan)"),
        scale: str | None = Form(None, description="e.g. 1:100 or 1/4\" = 1'-0\". Leave out to read it from the sheet."),
        pages: str | None = Form(None, description="Pages to measure, e.g. '1,3-4'. Leave out for all."),
        account: Account = Depends(current_account),
        svc: Services = Depends(services_dep),
    ) -> dict[str, Any]:
        data = await file.read()
        check_size(data, svc.settings)
        return await run_takeoff(svc, data, account, scale or None, _page_list(pages))

    @app.post("/v1/takeoff/overlay", tags=["takeoff"],
              summary="The drawing PDF with its takeoff drawn on as editable markups (rooms, counts, legend)",
              response_class=Response)
    async def takeoff_overlay(
        file: UploadFile = File(..., description="A drawing PDF exported from CAD (not a scan)"),
        scale: str | None = Form(None, description="e.g. 1:100. Leave out to read it from the sheet."),
        pages: str | None = Form(None, description="Pages to mark up, e.g. '1,3-4'. Leave out for all."),
        account: Account = Depends(current_account),
        svc: Services = Depends(services_dep),
    ) -> Response:
        data = await file.read()
        check_size(data, svc.settings)
        result = await run_takeoff(svc, data, account, scale or None, _page_list(pages), job="overlay")
        annotated = result.pop("pdf")
        billing = result.get("billing") or {}
        name = (file.filename or "drawing.pdf").rsplit(".", 1)[0]
        safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_ ")[:80] or "drawing"
        return Response(annotated, media_type="application/pdf", headers={
            "Content-Disposition": f'attachment; filename="{safe}-takeoff.pdf"',
            "X-Pages-Charged": str(billing.get("pages_charged", 0)),
            "X-Credit-Balance-Pages": str(billing.get("credit_balance_pages", "")),
            "X-Repeat-Free": str(bool(billing.get("repeat_within_24h_free"))).lower(),
        })

    @app.post("/v1/takeoff/markups", tags=["takeoff"],
              summary="List the markups saved in a PDF (Bluebeam, Acrobat...) with their measured lengths and areas")
    async def takeoff_markups(
        file: UploadFile = File(..., description="A PDF with markups"),
        scale: str | None = Form(None, description="Used for markups that carry no calibration of their own."),
        pages: str | None = Form(None, description="Pages to read, e.g. '1,3-4'. Leave out for all."),
        account: Account = Depends(current_account),
        svc: Services = Depends(services_dep),
    ) -> dict[str, Any]:
        data = await file.read()
        check_size(data, svc.settings)
        return await run_takeoff(svc, data, account, scale or None, _page_list(pages), job="markups")

    @app.post("/v1/preview/page", tags=["parse"], response_class=Response,
              summary="A picture of one PDF page, for showing where read values came from (free, needs a key)")
    async def preview_page(
        file: UploadFile = File(..., description="The same file that was read"),
        page: int = Form(1, ge=1, description="Page number, from 1"),
        width: int = Form(900, ge=200, le=1600, description="Picture width in pixels"),
        account: Account = Depends(current_account),
        svc: Services = Depends(services_dep),
    ) -> Response:
        data = await file.read()
        check_size(data, svc.settings)
        data = await as_pdf(data, file.filename, file.content_type)
        png = await asyncio.to_thread(_render_page, data, page, width)
        return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=600"})

    @app.post("/v1/parse/url", tags=["parse"], summary="Parse a file given by URL or base64 (JSON body)")
    async def parse_reference(
        body: ParseByReference,
        account: Account = Depends(current_account),
        svc: Services = Depends(services_dep),
    ) -> Response:
        if bool(body.pdf_url) == bool(body.pdf_base64):
            raise AgentError("missing_document" if not body.pdf_url else "ambiguous_document",
                             "Provide exactly one of pdf_url or pdf_base64.",
                             "Use pdf_url for a public link; otherwise pdf_base64.")
        if resolve_schema(body.schema_name) is None:
            from src.errors import schema_suggestion

            raise AgentError("unsupported_schema", f"Unknown schema '{body.schema_name}'.",
                             "GET /v1/schemas and use one of valid_schemas.", **schema_suggestion(body.schema_name))
        if body.pdf_url:
            data = await fetch_pdf(body.pdf_url, svc.settings, convert=True)
        else:
            data = await as_pdf(decode_base64_pdf(body.pdf_base64 or "", svc.settings), body.file_name)
        result = await run_parse(svc, data, body.schema_name, account, body.output_format, body.allow_llm)
        return _respond(result, body.output_format)

    # -- background jobs -------------------------------------------------------------------
    def _job_metadata(raw: dict[str, str] | None) -> dict[str, str]:
        meta = dict(list((raw or {}).items())[:10])
        if any(len(str(k)) > 40 or len(str(v)) > 200 for k, v in meta.items()):
            raise AgentError("invalid_request", "metadata keys must be up to 40 characters and values up to 200.",
                             "Send a few short labels, e.g. {\"batch\": \"december-invoices\"}.")
        return {str(k): str(v) for k, v in meta.items()}

    def _job_parser(svc: Services, schema_name: str, account: Account, output_format: str, allow_llm: bool):
        async def parse(pdf: bytes) -> dict[str, Any]:
            result = await run_parse(svc, pdf, schema_name, account, output_format, allow_llm)  # type: ignore[arg-type]
            return result
        return parse

    def _check_job_schema(name: str) -> None:
        if resolve_schema(name) is None:
            from src.errors import schema_suggestion

            raise AgentError("unsupported_schema", f"Unknown schema '{name}'.",
                             "GET /v1/schemas and use one of valid_schemas.", **schema_suggestion(name))

    @app.post("/v1/jobs", tags=["jobs"], status_code=202,
              summary="Read up to 20 files in the background; get a job id now and a signed webhook when done")
    async def create_job(
        files: list[UploadFile] = File(..., description="1 to 20 files: PDF, pictures, Excel, Word or CSV"),
        schema_name: str = Form(..., alias="schema", description="boq | invoice | quote | spec_sheet"),
        output_format: Literal["json", "csv", "both"] = Form("json"),
        allow_llm: bool = Form(True),
        webhook_url: str | None = Form(None, description="https address for the signed job.completed event"),
        metadata: str | None = Form(None, description='JSON object of short labels, e.g. {"batch": "dec"}'),
        account: Account = Depends(current_account),
        svc: Services = Depends(services_dep),
    ) -> dict[str, Any]:
        _check_job_schema(schema_name)
        meta: dict[str, str] = {}
        if metadata:
            try:
                meta = _job_metadata(json.loads(metadata))
            except (ValueError, AttributeError) as exc:
                raise AgentError("invalid_request", "metadata must be a JSON object of short labels.", "") from exc
        if not 1 <= len(files) <= 20:
            raise AgentError("invalid_request", f"A job takes 1 to 20 files; got {len(files)}.", "Split them into jobs of 20.")
        specs = []
        total = 0
        for upload in files:
            raw = await upload.read()
            check_size(raw, svc.settings)
            total += len(raw)
            if total > 3 * svc.settings.max_upload_mb * 1024 * 1024:
                raise AgentError("file_too_large", "The files in one job are too large together.",
                                 f"Keep a job under {3 * svc.settings.max_upload_mb} MB, or split it.")

            async def load(raw: bytes = raw, name: str | None = upload.filename, ctype: str | None = upload.content_type) -> bytes:
                return await as_pdf(raw, name, ctype)

            specs.append(((upload.filename or f"file-{len(specs) + 1}")[:200], load))
        return await svc.jobs.submit(account.key_id, schema_name, specs,
                                     _job_parser(svc, schema_name, account, output_format, allow_llm),
                                     webhook_url or None, meta)

    @app.post("/v1/jobs/url", tags=["jobs"], status_code=202,
              summary="Background job from URLs or base64 (JSON body); same results and webhook as /v1/jobs")
    async def create_job_by_reference(
        body: JobByReference,
        account: Account = Depends(current_account),
        svc: Services = Depends(services_dep),
    ) -> dict[str, Any]:
        _check_job_schema(body.schema_name)
        specs = []
        for i, doc in enumerate(body.documents, 1):
            if bool(doc.pdf_url) == bool(doc.pdf_base64):
                raise AgentError("missing_document" if not doc.pdf_url else "ambiguous_document",
                                 f"Document {i}: give exactly one of pdf_url or pdf_base64.", "")
            if doc.pdf_url:
                async def load(url: str = doc.pdf_url) -> bytes:
                    return await fetch_pdf(url, svc.settings, convert=True)
                name = doc.file_name or doc.pdf_url.rsplit("/", 1)[-1][:200] or f"file-{i}"
            else:
                raw = decode_base64_pdf(doc.pdf_base64 or "", svc.settings)

                async def load(raw: bytes = raw, fname: str | None = doc.file_name) -> bytes:
                    return await as_pdf(raw, fname)
                name = doc.file_name or f"file-{i}"
            specs.append((name, load))
        return await svc.jobs.submit(account.key_id, body.schema_name, specs,
                                     _job_parser(svc, body.schema_name, account, body.output_format, body.allow_llm),
                                     body.webhook_url, _job_metadata(body.metadata))

    @app.get("/v1/jobs", tags=["jobs"], summary="Your jobs from the last 24 hours, newest first")
    async def list_jobs(limit: int = Query(20, ge=1, le=100), account: Account = Depends(current_account),
                        svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await svc.jobs.list(account.key_id, limit)

    @app.get("/v1/jobs/{job_id}", tags=["jobs"], summary="A job's status and, once finished, each file's result")
    async def get_job(job_id: str, account: Account = Depends(current_account),
                      svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await svc.jobs.get(job_id, account.key_id)

    # -- free samples (no key): the home page playground ----------------------------------
    def _sample(name: str):
        from src.samples import SAMPLES

        if name not in SAMPLES:
            raise AgentError("not_found", f"No sample called '{name}'.", f"Use one of: {', '.join(SAMPLES)}.",
                             status=404, valid_samples=sorted(SAMPLES))
        return SAMPLES[name]

    @app.get("/v1/samples", tags=["samples"], summary="Built-in sample documents anyone can read for free")
    async def list_samples(svc: Services = Depends(services_dep)) -> dict[str, Any]:
        from src.samples import catalog

        return {"samples": catalog(svc.settings.public_base_url),
                "note": "Read a sample with POST /v1/samples/{name}/parse. No key needed; your own files need a key."}

    @app.get("/v1/samples/{name}.pdf", tags=["samples"], response_class=Response,
             summary="Download a sample PDF")
    async def sample_file(name: str) -> Response:
        from src.samples import sample_pdf

        sample = _sample(name)
        return Response(sample_pdf(name), media_type="application/pdf", headers={
            "Content-Disposition": f'inline; filename="{sample.file_name}"', "Cache-Control": "public, max-age=86400"})

    @app.get("/v1/samples/{name}/preview.png", tags=["samples"], response_class=Response,
             summary="A picture of the sample's first page")
    async def sample_preview(name: str) -> Response:
        from src.samples import sample_pdf

        _sample(name)
        png = await asyncio.to_thread(_render_page, sample_pdf(name), 1, 900)
        return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    @app.post("/v1/samples/{name}/parse", tags=["samples"],
              summary="Read a built-in sample with the real parser (free, no key)")
    async def sample_parse(name: str, svc: Services = Depends(services_dep)) -> dict[str, Any]:
        from src.samples import parse_sample

        _sample(name)
        return await parse_sample(svc, name)

    @app.get("/v1/samples/{name}/parse", tags=["samples"], include_in_schema=False)
    async def sample_parse_get(name: str, svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await sample_parse(name, svc)

    @app.post("/v1/validate/boq", tags=["validate"], summary="Validate a BoQ JSON document (free)")
    async def validate_boq(document: dict[str, Any]) -> dict[str, Any]:
        from src.mcp_tools import validate_boq_schema

        return await validate_boq_schema.fn(document) if hasattr(validate_boq_schema, "fn") else await validate_boq_schema(document)

    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def _validated(model: type[BaseModel], document: dict[str, Any], hint: str) -> BaseModel:
        from pydantic import ValidationError

        from src.schemas import strip_computed

        try:
            return model.model_validate(strip_computed(document))
        except ValidationError as exc:
            raise AgentError("invalid_request", f"The document failed validation: {exc.errors()[0]['msg']}",
                             hint) from exc

    @app.post("/v1/export/xlsx", tags=["export"], summary="Turn a parsed document into an Excel workbook (free)",
              response_class=Response, responses={200: {"content": {xlsx_type: {}}}})
    async def export_xlsx(body: ExportRequest) -> Response:
        from src.exports.xlsx_export import document_to_xlsx

        spec = resolve_schema(body.schema_name)
        if spec is None:
            from src.errors import schema_suggestion

            raise AgentError("unsupported_schema", f"Unknown schema '{body.schema_name}'.",
                             "GET /v1/schemas and use one of valid_schemas.", **schema_suggestion(body.schema_name))
        model = _validated(spec.root_model, body.document, f"Send the 'document' object returned for schema={spec.name}.")
        return Response(document_to_xlsx(spec, model), media_type=xlsx_type,
                        headers={"Content-Disposition": f'attachment; filename="structura-{spec.name}.xlsx"'})

    @app.post("/v1/export/xlsx/batch", tags=["export"],
              summary="One Excel workbook for several parsed documents (free)",
              response_class=Response, responses={200: {"content": {xlsx_type: {}}}})
    async def export_batch_xlsx(body: BatchExportRequest) -> Response:
        from src.exports.xlsx_export import batch_to_xlsx

        files = []
        for f in body.files:
            spec = resolve_schema(f.schema_name)
            if spec is None or spec.name not in ("boq", "quote", "invoice", "spec_sheet"):
                raise AgentError("unsupported_schema", f"'{f.schema_name}' can't go in a combined workbook.",
                                 "Use boq, quote, invoice or spec_sheet documents.")
            model = _validated(spec.root_model, f.document,
                               f"Send the 'document' object returned for schema={spec.name} ({f.name}).")
            files.append((f.name, spec, model.model_dump(mode="json")))
        return Response(batch_to_xlsx(files), media_type=xlsx_type,
                        headers={"Content-Disposition": 'attachment; filename="structura-documents.xlsx"'})

    @app.post("/v1/export/xlsx/compare", tags=["export"], summary="Excel comparison of parsed supplier quotes (free)",
              response_class=Response, responses={200: {"content": {xlsx_type: {}}}})
    async def export_comparison_xlsx(quotes: list[dict[str, Any]]) -> Response:
        from src.exports.xlsx_export import comparison_to_xlsx
        from src.schemas.quote import SupplierQuote

        if len(quotes) < 2:
            raise AgentError("invalid_request", "Provide at least two quotes.", "POST a JSON array of quote documents.")
        models = [_validated(SupplierQuote, q, "Send the 'document' objects returned for schema=quote.") for q in quotes]
        return Response(comparison_to_xlsx(models), media_type=xlsx_type,  # type: ignore[arg-type]
                        headers={"Content-Disposition": 'attachment; filename="quote-comparison.xlsx"'})

    @app.post("/v1/export/xlsx/markups", tags=["export"], summary="Excel workbook of a markups list (free)",
              response_class=Response)
    async def export_markups_xlsx(result: dict[str, Any]) -> Response:
        from src.exports.xlsx_export import markups_to_xlsx

        if result.get("kind") != "drawing_markups":
            raise AgentError("invalid_request", "This isn't a markups result.", "Send the JSON returned by /v1/takeoff/markups.")
        return Response(markups_to_xlsx(result), media_type=xlsx_type,
                        headers={"Content-Disposition": 'attachment; filename="markups.xlsx"'})

    @app.post("/v1/export/xlsx/takeoff", tags=["export"], summary="Excel workbook of a drawing takeoff (free)",
              response_class=Response, responses={200: {"content": {xlsx_type: {}}}})
    async def export_takeoff_xlsx(result: dict[str, Any]) -> Response:
        from src.exports.xlsx_export import takeoff_to_xlsx

        if not isinstance(result.get("pages"), list):
            raise AgentError("invalid_request", "This isn't a takeoff result.", "Send the JSON returned by /v1/takeoff.")
        return Response(takeoff_to_xlsx(result), media_type=xlsx_type,
                        headers={"Content-Disposition": 'attachment; filename="drawing-takeoff.xlsx"'})

    def _boq_model(doc: dict[str, Any], which: str) -> Any:
        from src.schemas.boq import BillOfQuantities

        return _validated(BillOfQuantities, doc, f"Send the 'document' returned for schema=boq as '{which}'.")

    @app.post("/v1/compare/boq", tags=["validate"], summary="What changed between two versions of a bill (free)")
    async def compare_boq_route(body: BoqDiffRequest) -> dict[str, Any]:
        from src.compare import diff_boq

        return diff_boq(_boq_model(body.old, "old"), _boq_model(body.new, "new"))

    @app.post("/v1/export/xlsx/boq-diff", tags=["export"], summary="Excel of what changed between two bills (free)",
              response_class=Response, responses={200: {"content": {xlsx_type: {}}}})
    async def export_boq_diff(body: BoqDiffRequest) -> Response:
        from src.compare import diff_boq
        from src.exports.xlsx_export import boq_diff_to_xlsx

        result = diff_boq(_boq_model(body.old, "old"), _boq_model(body.new, "new"))
        return Response(boq_diff_to_xlsx(result), media_type=xlsx_type,
                        headers={"Content-Disposition": 'attachment; filename="bill-changes.xlsx"'})

    def _quote_check(body: QuoteCheckRequest) -> dict[str, Any]:
        from src.compare import quote_against_boq
        from src.schemas.quote import SupplierQuote

        quote = _validated(SupplierQuote, body.quote, "Send the 'document' returned for schema=quote as 'quote'.")
        return quote_against_boq(_boq_model(body.boq, "boq"), quote)

    @app.post("/v1/compare/quote-vs-boq", tags=["validate"], summary="Check a supplier quote against the bill (free)")
    async def quote_vs_boq_route(body: QuoteCheckRequest) -> dict[str, Any]:
        return _quote_check(body)

    @app.post("/v1/export/xlsx/quote-vs-boq", tags=["export"], summary="Excel of a quote checked against the bill (free)",
              response_class=Response, responses={200: {"content": {xlsx_type: {}}}})
    async def export_quote_vs_boq(body: QuoteCheckRequest) -> Response:
        from src.exports.xlsx_export import quote_check_to_xlsx

        return Response(quote_check_to_xlsx(_quote_check(body)), media_type=xlsx_type,
                        headers={"Content-Disposition": 'attachment; filename="quote-check.xlsx"'})

    def _three_way(body: ThreeWayRequest) -> dict[str, Any]:
        from src.compare import three_way_match

        return three_way_match(body.purchase_order, body.invoice, body.delivery)

    @app.post("/v1/compare/three-way", tags=["validate"],
              summary="Check an invoice against the purchase order and delivery note (free)")
    async def three_way_route(body: ThreeWayRequest) -> dict[str, Any]:
        return _three_way(body)

    @app.post("/v1/export/xlsx/three-way", tags=["export"], summary="Excel of an invoice checked against order and delivery (free)",
              response_class=Response, responses={200: {"content": {xlsx_type: {}}}})
    async def export_three_way(body: ThreeWayRequest) -> Response:
        from src.exports.xlsx_export import three_way_to_xlsx

        return Response(three_way_to_xlsx(_three_way(body)), media_type=xlsx_type,
                        headers={"Content-Disposition": 'attachment; filename="invoice-check.xlsx"'})

    def _spec_or_error(name: str) -> Any:
        spec = resolve_schema(name)
        if spec is None or spec.name not in ("boq", "quote", "invoice", "spec_sheet"):
            raise AgentError("unsupported_schema", f"'{name}' has no line table to pick columns from.",
                             "Use boq, quote, invoice or spec_sheet.", status=404)
        return spec

    @app.get("/v1/schemas/{name}/columns", tags=["schemas"], summary="Columns you can pick for a custom table")
    async def schema_columns(name: str) -> dict[str, Any]:
        from src.exports.custom import available_columns

        spec = _spec_or_error(name)
        return {"schema": spec.name, "columns": available_columns(spec)}

    @app.post("/v1/export/custom", tags=["export"], response_model=None,
              summary="Your own columns, in your order and names, for one or many documents (free)")
    async def export_custom(body: CustomExportRequest) -> Response | dict[str, Any]:
        from src.exports.custom import build_table
        from src.exports.xlsx_export import custom_to_xlsx

        spec = _spec_or_error(body.schema_name)
        docs = [(d.name, _validated(spec.root_model, d.document,
                                    f"Send the 'document' returned for schema={spec.name} ({d.name}).").model_dump(mode="json"))
                for d in body.documents]
        try:
            headers, rows = build_table(spec, docs, [c.model_dump() for c in body.columns])
        except ValueError as exc:
            raise AgentError("invalid_request", str(exc), f"GET /v1/schemas/{spec.name}/columns lists the fields.") from exc
        if body.format == "json":
            return {"columns": headers, "rows": rows}
        if body.format == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(headers)
            writer.writerows([["" if v is None else v for v in r] for r in rows])
            return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": 'attachment; filename="structura-table.csv"'})
        return Response(custom_to_xlsx("Your table", headers, rows), media_type=xlsx_type,
                        headers={"Content-Disposition": 'attachment; filename="structura-table.xlsx"'})

    @app.post("/v1/compare/quotes", tags=["validate"], summary="Compare parsed supplier quotes (free)")
    async def compare_quotes_route(quotes: list[dict[str, Any]]) -> dict[str, Any]:
        from pydantic import ValidationError

        from src.schemas import strip_computed
        from src.schemas.quote import SupplierQuote, compare_quotes

        if len(quotes) < 2:
            raise AgentError("invalid_request", "Provide at least two quotes.", "POST a JSON array of quote documents.")
        try:
            models = [SupplierQuote.model_validate(strip_computed(q)) for q in quotes]
        except ValidationError as exc:
            raise AgentError("invalid_request", f"A quote failed validation: {exc.errors()[0]['msg']}",
                             "Send the 'document' objects returned for schema=quote.") from exc
        return json.loads(compare_quotes(models).model_dump_json())

    # -- billing -------------------------------------------------------------------------
    async def keyed_account(
        authorization: str | None = Header(None), x_api_key: str | None = Header(None),
        svc: Services = Depends(services_dep),
    ) -> Account:
        api_key = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else x_api_key
        if not api_key:
            raise AgentError("invalid_api_key", "An API key is required for this endpoint.",
                             "Send 'Authorization: Bearer sk_struct_...'.", status=401)
        return await svc.billing.resolve_account(api_key, None)

    @app.post("/v1/keys", tags=["billing"], summary="Get a free API key with trial pages (one per email)")
    async def signup(body: SignupRequest, request: Request, svc: Services = Depends(services_dep)) -> dict[str, Any]:
        client_ip = request.client.host if request.client else "unknown"
        created = await svc.billing.signup(body.email, client_ip)
        return {**created, "next": "Send 'Authorization: Bearer <api_key>' to /v1/parse or /mcp. "
                                   "Buy more pages with POST /v1/credits/checkout or "
                                   "POST /v1/credits/paypal/order."}

    @app.post("/v1/keys/buyer", tags=["billing"], summary="An empty key to buy pages on, without an email (no free pages)")
    async def buyer_key(request: Request, svc: Services = Depends(services_dep)) -> dict[str, Any]:
        created = await svc.billing.buyer_key(request.client.host if request.client else "unknown")
        return {**created, "next": "Save this key now: it is shown once and will hold the pages you buy. "
                                   "Then POST /v1/credits/checkout with it."}

    @app.get("/v1/auth/config", tags=["billing"], summary="Which sign-in options this server offers (public)")
    async def auth_config(svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return svc.google.public_config()

    @app.post("/v1/keys/google", tags=["billing"],
              summary="Sign in with Google: a free key the first time, or a replacement key that keeps your pages")
    async def google_signin(body: GoogleSignInRequest, request: Request,
                            svc: Services = Depends(services_dep)) -> dict[str, Any]:
        email = await svc.google.verified_email(body.credential)
        client_ip = request.client.host if request.client else "unknown"
        created = await svc.billing.google_signin(email, client_ip)
        note = ("Your pages and receipts moved to this new key; the old key no longer works."
                if created.get("recovered") else "Your free trial pages are on this key.")
        return {**created, "email": email, "notice": note}

    @app.post("/v1/keys/rotate", tags=["billing"],
              summary="Replace this key with a new one; pages and receipts move over and the old key stops working")
    async def rotate_key(account: Account = Depends(keyed_account),
                         svc: Services = Depends(services_dep)) -> dict[str, Any]:
        if account.plan == "proof":
            raise AgentError("invalid_request", "Payment-proof requests have no key to replace.", "", status=400)
        rotated = await svc.billing.rotate_key(account.key_id)
        return {**rotated, "notice": "Save the new key now. The old key no longer works."}

    @app.get("/v1/usage", tags=["billing"])
    async def usage(month: str | None = None, account: Account = Depends(keyed_account),
                    svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await svc.billing.usage(account, month)

    @app.get("/v1/usage/history", tags=["billing"], summary="Pages and spend for recent months")
    async def usage_history(months: int = Query(6, ge=1, le=24), account: Account = Depends(keyed_account),
                            svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await svc.billing.usage_history(account, months)

    @app.get("/v1/credits/purchases", tags=["billing"], summary="Receipts: every page purchase on this key")
    async def credit_purchases(account: Account = Depends(keyed_account),
                               svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await svc.billing.purchases(account)

    @app.post("/v1/webhooks/secret", tags=["jobs"],
              summary="The secret that signs this key's job webhooks (rotate=true makes a new one)")
    async def webhook_secret(rotate: bool = Query(False), account: Account = Depends(keyed_account),
                             svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return {"webhook_secret": await svc.jobs.webhook_secret(account.key_id, rotate),
                "header": "Structura-Signature", "scheme": "t=<unix seconds>,v1=<hex HMAC-SHA256 of '<t>.<raw body>'>",
                "notice": "Keep it on your server. Check the signature and that t is within 5 minutes."}

    @app.get("/v1/credits/options", tags=["billing"], summary="Ways to pay on this server, price and smallest order (public)")
    async def credit_options(svc: Services = Depends(services_dep)) -> dict[str, Any]:
        from src.billing.paypal import MIN_PAGES

        price = svc.settings.price_per_page_usd
        return {"price_per_page_usd": price, "min_pages": MIN_PAGES, "min_order_usd": round(MIN_PAGES * price, 2),
                "free_trial_pages": svc.settings.free_trial_pages,
                "methods": {"paypal": svc.paypal.enabled, "paypal_card": svc.paypal.enabled,
                            "stripe_card": bool(svc.billing.gateway.enabled)},
                # False when the provider refuses this server's credentials (or the Stripe key is a test key),
                # so a page can offer the way that works, or say so before anyone tries to pay.
                "paypal_ready": await svc.paypal.ready(), "stripe_ready": await svc.billing.gateway.ready()}

    @app.post("/v1/credits/checkout", tags=["billing"], summary="Create a Stripe Checkout link to buy page credits")
    async def credits_checkout(body: CheckoutRequest, account: Account = Depends(keyed_account),
                               svc: Services = Depends(services_dep)) -> dict[str, Any]:
        from src.billing.paypal import MIN_PAGES

        pages = max(body.pages, MIN_PAGES)
        try:
            url = await svc.billing.gateway.create_credit_checkout(account.key_id, pages)
        except BillingError as exc:
            if exc.code != "payments_unavailable" or not svc.paypal.enabled:
                raise
            base = svc.settings.public_base_url.rstrip("/")
            raise AgentError(
                "use_paypal", "Card checkout through Stripe is not available on this server; pay with PayPal instead.",
                f"POST {base}/v1/credits/paypal/order {{\"pages\": {pages}}}, open approve_url and pay with "
                f"PayPal or a debit/credit card, then POST {base}/v1/credits/paypal/capture {{\"order_id\": \"...\"}}.",
                status=400,
                paypal={"config": f"{base}/v1/credits/paypal/config", "order": f"{base}/v1/credits/paypal/order",
                        "capture": f"{base}/v1/credits/paypal/capture"},
            ) from exc
        out: dict[str, Any] = {"checkout_url": url, "pages": pages,
                               "amount_usd": round(pages * svc.settings.price_per_page_usd, 2)}
        if body.pages < pages:
            out["notice"] = f"The smallest order is {MIN_PAGES} pages, so {body.pages} was rounded up to {MIN_PAGES}."
        return out

    @app.get("/v1/credits/paypal/config", tags=["billing"],
             summary="PayPal checkout settings (public client id, price, minimum pages)")
    async def paypal_config_route(account: Account = Depends(keyed_account),
                                  svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return svc.paypal.public_config()

    @app.post("/v1/credits/paypal/order", tags=["billing"],
              summary="Create a PayPal order to buy page credits (PayPal balance or debit/credit card)")
    async def paypal_order(body: PayPalOrderRequest, account: Account = Depends(keyed_account),
                           svc: Services = Depends(services_dep)) -> dict[str, Any]:
        try:
            return await svc.paypal.create_order(account.key_id, body.pages, body.method)
        except BillingError as exc:
            # PayPal refused before any payment began (today: rejected credentials). Point to the card
            # checkout through Stripe when this server has it, so the buyer can still pay.
            if exc.code == "paypal_unavailable" and svc.billing.gateway.enabled:
                from src.billing.paypal import MIN_PAGES

                exc.message += " You can pay by card through Stripe instead."
                exc.extra["alternatives"] = [{
                    "method": "stripe_card", "endpoint": f"{svc.settings.public_base_url.rstrip('/')}/v1/credits/checkout",
                    "body": {"pages": max(body.pages, MIN_PAGES)}}]
            raise

    @app.post("/v1/credits/paypal/capture", tags=["billing"],
              summary="Capture an approved PayPal order and add its page credits (safe to call twice)")
    async def paypal_capture(body: PayPalCaptureRequest, account: Account = Depends(keyed_account),
                             svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await svc.paypal.capture(body.order_id, account.key_id)

    @app.get("/v1/credits/success", tags=["billing"], include_in_schema=False)
    async def credits_success(request: Request) -> Any:
        status = "Payment received. Credits are added as soon as Stripe confirms the payment."
        if "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>StructuraMCP</title>"
                                f"<meta name='viewport' content='width=device-width, initial-scale=1'></head>"
                                f"<body style='font-family:system-ui;max-width:560px;margin:80px auto;padding:0 24px'>"
                                f"<h1>Thank you</h1><p>{status}</p><p>Your pages are on the key you paid with. This browser remembers it, so you can start now.</p>"
                                f"<p><a href='/app' style='display:inline-block;background:#ffd23f;color:#18202c;font-weight:700;padding:14px 24px;border-radius:4px;text-decoration:none'>Read your files</a></p>"
                                f"<p>A question? <a href='mailto:7eeshan.22@gmail.com?subject=StructuraMCP'>7eeshan.22@gmail.com</a></p></body></html>")
        return {"status": status}

    @app.post("/billing/stripe/webhook", tags=["billing"], include_in_schema=False)
    async def stripe_webhook(request: Request, svc: Services = Depends(services_dep)) -> dict[str, str]:
        body = await request.body()
        signature = request.headers.get("stripe-signature", "")
        if not svc.settings.stripe_webhook_secret:
            raise AgentError("webhook_disabled", "Stripe webhooks are not configured.", "Set STRIPE_WEBHOOK_SECRET.", status=503)
        try:
            event = svc.billing.gateway.construct_event(body, signature)
        except Exception as exc:
            raise AgentError("invalid_signature", "Stripe signature verification failed.", "", status=400) from exc
        event_dict = event.to_dict() if hasattr(event, "to_dict") else dict(event)
        return {"result": await svc.billing.handle_stripe_event(event_dict)}

    @app.post("/billing/paypal/webhook", tags=["billing"], include_in_schema=False)
    async def paypal_webhook(request: Request, svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await svc.paypal.handle_webhook(dict(request.headers), await request.body())

    # -- admin -----------------------------------------------------------------------------
    def require_admin(x_admin_token: str | None = Header(None), svc: Services = Depends(services_dep)) -> None:
        if not svc.settings.admin_token or x_admin_token != svc.settings.admin_token:
            raise AgentError("forbidden", "Admin token missing or invalid.", "Send X-Admin-Token.", status=403)

    @app.post("/admin/keys", tags=["admin"], dependencies=[Depends(require_admin)])
    async def create_key(body: CreateKeyRequest, svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return await svc.billing.create_api_key(body.customer, body.plan, body.credits, body.monthly_llm_cap_usd,
                                                body.stripe_customer_id)

    @app.post("/admin/keys/{key_id}/credits", tags=["admin"], dependencies=[Depends(require_admin)])
    async def add_credits(key_id: str, pages: int, svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return {"key_id": key_id, "credit_balance_pages": await svc.billing.add_credits(key_id, pages)}

    @app.get("/admin/breaker", tags=["admin"], dependencies=[Depends(require_admin)])
    async def breaker_state(svc: Services = Depends(services_dep)) -> dict[str, Any]:
        return (await svc.guardrails.breaker.state()).__dict__

    @app.post("/admin/breaker/reset", tags=["admin"], dependencies=[Depends(require_admin)])
    async def breaker_reset(svc: Services = Depends(services_dep)) -> dict[str, str]:
        await svc.guardrails.breaker.reset()
        return {"status": "reset"}

    app.mount("/", mcp_app)  # serves POST/GET /mcp (Streamable HTTP); mounted last so REST routes win
    return app


app = create_app()


def cli() -> None:
    parser = argparse.ArgumentParser(prog="structura-mcp", description=__doc__)
    parser.add_argument("--transport", choices=["api", "stdio", "streamable-http"], default="api",
                        help="api: unified REST + MCP (default); stdio: MCP over stdio; streamable-http: MCP only")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    settings = get_settings()
    host, port = args.host or settings.host, args.port or settings.port
    if args.transport == "stdio":
        mcp.run(transport="stdio", show_banner=False)
    elif args.transport == "streamable-http":
        mcp.run(transport="streamable-http", host=host, port=port, path="/mcp")
    else:
        import uvicorn

        uvicorn.run("src.main:app", host=host, port=port, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    cli()
