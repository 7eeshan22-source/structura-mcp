"""MCP tools: parse_document, validate_boq_schema, list_schemas (+ compare_quotes).

Served over Streamable HTTP at ``/mcp`` (mounted in ``src/main.py``) and over stdio
(``python -m src.main --transport stdio``). Authentication over HTTP uses the same
headers as the REST API (``Authorization: Bearer``, ``X-API-Key``, ``X-Payment-Proof``);
over stdio the ``STRUCTURA_API_KEY`` env var is used.

Tool failures raise ``ToolError`` whose text is the same structured JSON error the REST
API returns, so an agent can read ``code``/``hint`` and self-correct.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from pydantic import Field, ValidationError

from src.errors import AgentError, from_exception, payload
from src.schemas import SCHEMAS, resolve_schema, schema_catalog, strip_computed
from src.schemas.boq import BillOfQuantities
from src.schemas.quote import SupplierQuote, compare_quotes
from src.services import get_services, run_parse, run_takeoff

INSTRUCTIONS = """\
StructuraMCP converts messy multi-page PDFs (construction Bills of Quantities, supplier
quotes, commercial invoices, technical spec sheets) into schema-strict JSON and CSV.

Workflow: call list_schemas once, then parse_document with schema=<name> and either
pdf_url (public https link to the file) or pdf_base64. Besides PDFs it reads pictures (JPEG, PNG,
TIFF), Excel .xlsx, Word .docx and CSV. Purchase orders and delivery notes read with schema=quote;
match_po_delivery_invoice then checks an invoice against its order and delivery. Check `confidence` and
`needs_review`; values below ~0.8 deserve a human glance. Use validate_boq_schema to
check arithmetic (qty x rate = amount) and totals of a BoQ you produced or edited.
Billing: $0.03 per parsed page; re-parsing the same document+schema within 24h is free.
No API key yet? read_sample_document shows a full result on a built-in sample for free, and
POST /v1/keys with {"email": "..."} on this server returns a key with free trial pages.
Long or many files: POST /v1/jobs (REST) reads up to 20 in the background and calls a signed webhook.
For drawings, takeoff_drawing measures rooms, areas, lengths and symbol counts at the sheet's scale.
read_drawing_markups lists the Bluebeam/Acrobat markups already on a drawing (counts, lengths, areas).
Errors are JSON with `code` and `hint` - follow the hint and retry.
"""

mcp = FastMCP("StructuraMCP", instructions=INSTRUCTIONS, version="1.0.0")


def _tool_error(exc: Exception) -> ToolError:
    services = get_services()
    return ToolError(json.dumps(payload(from_exception(exc), services.settings.public_base_url)))


def _credentials() -> tuple[str | None, str | None]:
    headers = get_http_headers(include={"authorization"})
    services = get_services()
    if not headers:  # stdio transport
        return services.settings.stdio_api_key or None, None
    auth = headers.get("authorization", "")
    api_key = auth[7:].strip() if auth.lower().startswith("bearer ") else None
    api_key = api_key or headers.get("x-api-key")
    return api_key, headers.get("x-payment-proof")


@mcp.tool(
    annotations={"title": "Parse a document to structured JSON/CSV", "readOnlyHint": True, "openWorldHint": True},
    tags={"extraction", "billing:per-page"},
)
async def parse_document(
    schema: Annotated[str, Field(description="Target schema: boq, invoice, quote or spec_sheet (see list_schemas)")],
    pdf_url: Annotated[str | None, Field(description="Public http(s) URL of the file: PDF, picture, .xlsx, .docx or CSV")] = None,
    pdf_base64: Annotated[str | None, Field(description="The file, base64-encoded (data: URI prefix allowed)")] = None,
    output_format: Annotated[Literal["json", "csv", "both"], Field(description="json, csv or both")] = "json",
    allow_llm: Annotated[bool, Field(description="Allow the LLM fallback for low-confidence pages")] = True,
    file_name: Annotated[str | None, Field(description="Optional file name such as prices.csv")] = None,
) -> dict[str, Any]:
    """Extract line items and header fields from a document into the chosen schema.

    Accepts PDFs, pictures (JPEG, PNG, TIFF, WebP), Excel .xlsx, Word .docx and CSV/TSV.
    Pictures and scans need the AI reader to be switched on by the server owner.

    Returns document (schema-strict JSON), csv (optional), confidence 0-1 with a
    breakdown, method (deterministic | hybrid | llm), warnings and billing info.
    """
    from src.documents import as_pdf, decode_base64_pdf, fetch_pdf

    services = get_services()
    try:
        if bool(pdf_url) == bool(pdf_base64):
            raise AgentError(
                "missing_document" if not pdf_url else "ambiguous_document",
                "Provide exactly one of pdf_url or pdf_base64.",
                "Pass pdf_url for a public link, otherwise pdf_base64 with the file contents.",
            )
        if resolve_schema(schema) is None:
            from src.errors import schema_suggestion

            raise AgentError("unsupported_schema", f"Unknown schema '{schema}'.",
                             "Call list_schemas and use one of valid_schemas.", **schema_suggestion(schema))
        api_key, proof = _credentials()
        account = await services.billing.resolve_account(api_key, proof)
        if pdf_url:
            pdf = await fetch_pdf(pdf_url, services.settings, convert=True)
        else:
            pdf = await as_pdf(decode_base64_pdf(pdf_base64 or "", services.settings), file_name)
        return await run_parse(services, pdf, schema, account, output_format, allow_llm)
    except Exception as exc:
        raise _tool_error(exc) from exc


@mcp.tool(
    annotations={"title": "Measure a drawing (quantity takeoff)", "readOnlyHint": True, "openWorldHint": True},
    tags={"takeoff", "billing:per-page"},
)
async def takeoff_drawing(
    pdf_url: Annotated[str | None, Field(description="Public http(s) URL of a CAD-exported drawing PDF")] = None,
    pdf_base64: Annotated[str | None, Field(description="The drawing PDF, base64-encoded")] = None,
    scale: Annotated[str | None, Field(description="e.g. 1:100 or 1/4\" = 1'-0\"; omit to read it from the sheet")] = None,
    pages: Annotated[list[int] | None, Field(description="1-based pages to measure; omit for all")] = None,
) -> dict[str, Any]:
    """Measure a vector drawing: rooms (area, perimeter, check against written area), areas by
    layer/colour, lengths by layer/colour/line weight, repeated symbol counts and tag counts
    (D1, W02). Reads the scale from the title block, including '1:100 @ A1' printed on A3.
    Billed per measured page like parse_document. Scanned drawings are read on the server with
    OpenCV and Tesseract (no paid AI): rooms, written areas, wall length estimate, tags and scale,
    each room with a confidence.
    """
    from src.documents import decode_base64_pdf, fetch_pdf

    services = get_services()
    try:
        if bool(pdf_url) == bool(pdf_base64):
            raise AgentError("missing_document" if not pdf_url else "ambiguous_document",
                             "Provide exactly one of pdf_url or pdf_base64.",
                             "Pass pdf_url for a public link, otherwise pdf_base64 with the file contents.")
        api_key, proof = _credentials()
        account = await services.billing.resolve_account(api_key, proof)
        pdf = await fetch_pdf(pdf_url, services.settings) if pdf_url else decode_base64_pdf(pdf_base64 or "", services.settings)
        return await run_takeoff(services, pdf, account, scale, pages)
    except Exception as exc:
        raise _tool_error(exc) from exc


@mcp.tool(
    annotations={"title": "Read the markups on a drawing", "readOnlyHint": True, "openWorldHint": True},
    tags={"takeoff", "billing:per-page"},
)
async def read_drawing_markups(
    pdf_url: Annotated[str | None, Field(description="Public http(s) URL of a marked-up drawing PDF")] = None,
    pdf_base64: Annotated[str | None, Field(description="The marked-up drawing PDF, base64-encoded")] = None,
    scale: Annotated[str | None, Field(description="e.g. 1:100; used only where a markup has no saved calibration")] = None,
    pages: Annotated[list[int] | None, Field(description="1-based pages to read; omit for all")] = None,
) -> dict[str, Any]:
    """List the markups a person already drew on a drawing in Bluebeam, Acrobat or similar:
    counts, polylines (length), polygons and rectangles (area), with subject, colour, comment and
    author, plus totals by subject and colour. Uses each markup's own calibration when saved,
    otherwise the sheet scale. Billed per page like parse_document.
    """
    from src.documents import decode_base64_pdf, fetch_pdf

    services = get_services()
    try:
        if bool(pdf_url) == bool(pdf_base64):
            raise AgentError("missing_document" if not pdf_url else "ambiguous_document",
                             "Provide exactly one of pdf_url or pdf_base64.",
                             "Pass pdf_url for a public link, otherwise pdf_base64 with the file contents.")
        api_key, proof = _credentials()
        account = await services.billing.resolve_account(api_key, proof)
        pdf = await fetch_pdf(pdf_url, services.settings) if pdf_url else decode_base64_pdf(pdf_base64 or "", services.settings)
        return await run_takeoff(services, pdf, account, scale, pages, job="markups")
    except Exception as exc:
        raise _tool_error(exc) from exc


@mcp.tool(annotations={"title": "Validate a Bill of Quantities", "readOnlyHint": True, "idempotentHint": True})
async def validate_boq_schema(
    document: Annotated[dict[str, Any], Field(description="A BoQ JSON object (e.g. parse_document output 'document')")],
) -> dict[str, Any]:
    """Validate a BoQ against the strict schema and check qty x rate = amount and totals. Free."""
    try:
        model = BillOfQuantities.model_validate(strip_computed(document))
    except ValidationError as exc:
        return {
            "valid": False,
            "errors": [{"loc": ".".join(map(str, e["loc"])), "msg": e["msg"], "type": e["type"]} for e in exc.errors()],
            "hint": "Fix the listed fields; numbers must be JSON numbers, every item needs a description, "
                    "and unknown keys are rejected.",
        }
    issues = [
        {"index": i, "item_code": it.item_code, "qty": float(it.qty), "rate": float(it.rate), "amount": float(it.amount),
         "expected_amount": round(float(it.qty * it.rate), 2)}
        for i, it in enumerate(model.items)
        if it.arithmetic_ok is False and it.qty is not None and it.rate is not None and it.amount is not None
    ]
    data = json.loads(model.model_dump_json())
    return {
        "valid": True,
        "items": len(model.items),
        "arithmetic_issues": issues,
        "computed_total": data["computed_total"],
        "stated_total": data["stated_total"],
        "stated_subtotal": data["stated_subtotal"],
        "totals_reconcile": model.totals_reconcile,
        "normalized": data,
    }


@mcp.tool(annotations={"title": "List extraction schemas", "readOnlyHint": True, "idempotentHint": True})
async def list_schemas(
    include_json_schema: Annotated[bool, Field(description="Include the full JSON Schema of each output")] = False,
) -> dict[str, Any]:
    """List the supported document schemas, their versions, CSV columns and (optionally) JSON Schemas."""
    services = get_services()
    catalog = schema_catalog()
    if not include_json_schema:
        for entry in catalog:
            entry.pop("json_schema", None)
    return {
        "schemas": catalog,
        "pricing": {"usd_per_page": services.settings.price_per_page_usd, "repeat_within_24h": "free"},
        "aliases_accepted": True,
    }


@mcp.tool(annotations={"title": "Compare supplier quotes", "readOnlyHint": True, "idempotentHint": True})
async def compare_supplier_quotes(
    quotes: Annotated[list[dict[str, Any]], Field(description="Two or more 'quote' documents from parse_document")],
) -> dict[str, Any]:
    """Line up several parsed supplier quotes item-by-item and pick the cheapest offer per line. Free."""
    try:
        if len(quotes) < 2:
            raise AgentError("invalid_request", "Provide at least two quotes.", "Parse each supplier PDF with schema=quote first.")
        models = [SupplierQuote.model_validate(strip_computed(q)) for q in quotes]
    except ValidationError as exc:
        raise _tool_error(AgentError("invalid_request", f"A quote failed validation: {exc.errors()[0]['msg']}",
                                     "Pass the 'document' objects returned by parse_document(schema='quote').")) from exc
    except AgentError as exc:
        raise _tool_error(exc) from exc
    return json.loads(compare_quotes(models).model_dump_json())


def _boq(doc: dict[str, Any], which: str) -> BillOfQuantities:
    try:
        return BillOfQuantities.model_validate(strip_computed(doc))
    except ValidationError as exc:
        raise _tool_error(AgentError("invalid_request", f"The {which} failed validation: {exc.errors()[0]['msg']}",
                                     "Pass the 'document' object returned by parse_document(schema='boq').")) from exc


@mcp.tool(annotations={"title": "Compare two revisions of a bill", "readOnlyHint": True, "idempotentHint": True})
async def compare_boq_revisions(
    old: Annotated[dict[str, Any], Field(description="The earlier 'boq' document from parse_document")],
    new: Annotated[dict[str, Any], Field(description="The later 'boq' document from parse_document")],
) -> dict[str, Any]:
    """Show what changed between two versions of a Bill of Quantities: lines added, removed or changed
    (quantity, rate, amount, unit, wording) and the change in total. Free."""
    from src.compare import diff_boq

    return diff_boq(_boq(old, "earlier bill"), _boq(new, "later bill"))


@mcp.tool(annotations={"title": "Check a quote against the bill", "readOnlyHint": True, "idempotentHint": True})
async def check_quote_against_boq(
    boq: Annotated[dict[str, Any], Field(description="The 'boq' document from parse_document")],
    quote: Annotated[dict[str, Any], Field(description="The supplier's 'quote' document from parse_document")],
) -> dict[str, Any]:
    """Check a supplier quote against the bill it prices: bill lines the quote leaves out, extra lines,
    different quantities or units, coverage and the quote priced at bill quantities. Free."""
    from src.compare import quote_against_boq

    try:
        q = SupplierQuote.model_validate(strip_computed(quote))
    except ValidationError as exc:
        raise _tool_error(AgentError("invalid_request", f"The quote failed validation: {exc.errors()[0]['msg']}",
                                     "Pass the 'document' object returned by parse_document(schema='quote').")) from exc
    return quote_against_boq(_boq(boq, "bill"), q)


@mcp.tool(annotations={"title": "Match purchase order, delivery note and invoice", "readOnlyHint": True,
                       "idempotentHint": True})
async def match_po_delivery_invoice(
    purchase_order: Annotated[dict[str, Any], Field(description="The order, from parse_document(schema='quote')")],
    invoice: Annotated[dict[str, Any], Field(description="The supplier's invoice, from parse_document(schema='invoice')")],
    delivery: Annotated[dict[str, Any] | None, Field(description="Optional delivery note or goods received note, from "
                                                               "parse_document(schema='quote'). Leave out for a two-way check.")] = None,
) -> dict[str, Any]:
    """Check a supplier invoice against the purchase order and, if given, the delivery note before paying it.
    Flags invoice lines not on the order, not delivered, billed above the ordered or delivered quantity, priced
    above the order, or in a different unit; lists order lines not billed yet; and gives the payable amount
    (lower price, no more than ordered and delivered) with a verdict of 'ready to pay' or 'hold'. Free."""
    from src.compare import three_way_match

    for name, doc in (("purchase_order", purchase_order), ("invoice", invoice), ("delivery", delivery)):
        if doc is not None and not isinstance(doc, dict):
            raise _tool_error(AgentError("invalid_request", f"'{name}' must be a document object.",
                                         "Pass the 'document' object returned by parse_document."))
    return three_way_match(purchase_order, invoice, delivery)


@mcp.tool(annotations={"title": "Read a built-in sample document (free, no key)", "readOnlyHint": True,
                       "idempotentHint": True})
async def read_sample_document(
    name: Annotated[Literal["boq", "invoice", "quote"], Field(description="boq (a bill with one wrong line), "
                                                                         "invoice (VAT invoice) or quote (supplier quote)")] = "boq",
) -> dict[str, Any]:
    """Try the parser before you have a key: reads one of the server's built-in sample PDFs with the real
    deterministic parser and returns the same result shape as parse_document (document, csv, confidence,
    warnings, locations). Free and needs no key. The sample PDF itself is at /v1/samples/{name}.pdf."""
    from src.samples import SAMPLES, parse_sample

    if name not in SAMPLES:
        raise _tool_error(AgentError("not_found", f"No sample called '{name}'.", "Use boq, invoice or quote."))
    try:
        return await parse_sample(get_services(), name)
    except Exception as exc:
        raise _tool_error(exc) from exc


TOOL_NAMES = ["parse_document", "takeoff_drawing", "read_drawing_markups", "validate_boq_schema", "list_schemas",
              "compare_supplier_quotes", "compare_boq_revisions", "check_quote_against_boq",
              "match_po_delivery_invoice", "read_sample_document"]
assert set(SCHEMAS) >= {"boq", "invoice", "quote"}
