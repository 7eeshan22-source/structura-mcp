"""Extraction layer: parsers, deterministic engine, LLM fallback routing, cache, guardrails, self-heal."""

from __future__ import annotations

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import pymupdf
import pytest
from pydantic import ValidationError

from src.billing.guardrails import Guardrails
from src.extractors import deterministic as det
from src.extractors import pipeline as pipeline_mod
from src.extractors.llm_fallback import PagePayload, estimate_cost, plan_pages, to_llm_schema
from src.extractors.pipeline import ExtractionPipeline, merge_llm, to_csv
from src.schemas import SCHEMAS, resolve_schema, strip_computed
from src.schemas.boq import BillOfQuantities
from src.schemas.quote import SupplierQuote, compare_quotes
from tests.conftest import FakeLLM
from tests.fixtures import samples

ROOT = Path(__file__).resolve().parent.parent


def _load_self_heal():
    spec = importlib.util.spec_from_file_location("self_heal_agent", ROOT / "scripts" / "self_heal_agent.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Primitive parsers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "decimal_comma", "expected"),
    [
        ("1,234.56", False, Decimal("1234.56")),
        ("1.234,56", False, Decimal("1234.56")),
        ("(1 200.00)", False, Decimal("-1200.00")),
        ("USD 45", False, Decimal("45")),
        ("£1,000", False, Decimal("1000")),
        ("20%", False, Decimal("20")),
        ("1'250.5", False, Decimal("1250.5")),
        ("1,250", False, Decimal("1250")),
        ("1.250", True, Decimal("1250")),
        ("86,5", True, Decimal("86.5")),
        ("1.234.567", False, Decimal("1234567")),
        ("Incl.", False, None),
        ("-", False, None),
        ("Rate only", False, None),
        ("abc", False, None),
        (None, False, None),
    ],
)
def test_parse_number(raw, decimal_comma, expected):
    assert det.parse_number(raw, decimal_comma) == expected


def test_detect_decimal_comma():
    assert det.detect_decimal_comma("Rate 1.234,50 and 18,75 and 4,50")
    assert not det.detect_decimal_comma("Rate 1,234.50 and 18.75 and 4.50")


@pytest.mark.parametrize(
    ("schema", "header", "field"),
    [
        ("boq", "Description of Works", "description"),
        ("boq", "U.O.M", "unit"),
        ("boq", "Rate (USD)", "rate"),
        ("boq", "Amount (EUR)", "amount"),
        ("boq", "Quantlty", "qty"),  # OCR typo, fuzzy match
        ("invoice", "VAT %", "vat_rate"),
        ("invoice", "VAT Amount", "_ignore"),
        ("quote", "Lead Time (days)", "lead_time_days"),
        ("spec_sheet", "Parameter", "name"),
        ("boq", "Remarks", None),
    ],
)
def test_header_matcher(schema, header, field):
    assert det.HeaderMatcher(schema).match(header) == field


def test_units_and_dates():
    assert det.normalize_unit("m²") == "m2"
    assert det.normalize_unit("Nos.") == "nr"
    assert det.normalize_unit("L.S.") == "LS"
    assert str(det.parse_date("14/11/2026")) == "2026-11-14"
    assert str(det.parse_date("02 Nov 2026")) == "2026-11-02"
    assert det.parse_date("not a date") is None


# ---------------------------------------------------------------------------
# Deterministic extraction on messy samples
# ---------------------------------------------------------------------------
def test_boq_multipage_grid_stitching(sample_pdfs):
    data, schema, expected = sample_pdfs["boq_grid_multipage"]
    result = det.extract(data, schema)
    items = result.document["items"]
    assert len(items) == len(expected["items"]) == 14
    assert {i["page"] for i in items} == {1, 2}
    assert not any("forward" in i["description"].lower() for i in items)
    first, last = items[0], items[-1]
    assert first["item_code"] == "1.01" and first["unit"] == "m2" and first["qty"] == Decimal("1250")
    assert first["section"] == "BILL NO. 1 - SUBSTRUCTURE"
    assert last["section"] == "BILL NO. 2 - SUPERSTRUCTURE"
    assert result.document["stated_total"] == expected["stated_total"]
    assert result.document["project_name"] == "Riverside Clinic Extension"
    model = BillOfQuantities.model_validate(result.document)
    assert model.totals_reconcile is True
    assert all(i.arithmetic_ok for i in model.items)


def test_boq_borderless_eu_numbers_and_wrapped_descriptions(sample_pdfs):
    data, schema, expected = sample_pdfs["boq_borderless_messy"]
    result = det.extract(data, schema)
    items = {i["item_code"]: i for i in result.document["items"]}
    assert len(items) == 14
    assert items["1.01"]["qty"] == Decimal("1250")  # "1.250" in an EU-format document
    assert items["1.02"]["qty"] == Decimal("86.5")
    assert items["1.02"]["description"] == "Excavate trench for strip foundation not exceeding 1.5m deep"
    assert result.document["currency"] == "EUR"
    assert result.document["stated_total"] == expected["stated_total"]


def test_invoice_header_fields_and_vat(sample_pdfs):
    data, schema, expected = sample_pdfs["invoice_grid"]
    doc = det.extract(data, schema).document
    assert doc["invoice_number"] == "INV-2026-0417"
    assert str(doc["invoice_date"]) == "2026-11-14" and str(doc["due_date"]) == "2026-12-14"
    assert doc["seller"]["name"] == "Acme Structural Supplies Ltd"
    assert doc["seller"]["tax_id"] == "GB123456789"
    assert doc["buyer"]["name"] == "Northwind Construction plc"
    assert doc["currency"] == "GBP"
    assert doc["incoterms"].startswith("DAP")
    assert (doc["subtotal"], doc["vat_total"], doc["total"]) == (expected["subtotal"], expected["vat_total"], expected["total"])
    lines = doc["line_items"]
    assert [line["item_code"] for line in lines] == ["SKU-1001", "SKU-1002", "SKU-1003", "SKU-1004"]
    assert lines[0]["hs_code"] == "7216.50" and lines[0]["vat_rate"] == Decimal("20")


def test_quote_borderless_with_lead_times(sample_pdfs):
    data, schema, expected = sample_pdfs["quote_borderless"]
    doc = det.extract(data, schema).document
    assert doc["quote_number"] == "GPT/Q/2026/311"
    assert str(doc["valid_until"]) == "2026-12-02"
    assert doc["payment_terms"] == "30 days from delivery"
    assert [i["lead_time_days"] for i in doc["items"]] == [21, 28, 35, 14]
    assert doc["items"][1]["brand_model"] == "AVK"
    assert doc["subtotal"] == expected["subtotal"]


def test_spec_sheet(sample_pdfs):
    data, schema, _ = sample_pdfs["spec_sheet_grid"]
    doc = det.extract(data, schema).document
    attrs = {a["name"]: a for a in doc["attributes"]}
    assert attrs["Pressure rating"]["value"] == "16" and attrs["Pressure rating"]["unit"] == "bar"
    assert doc["manufacturer"] == "AVK International"
    assert {"EN 1074-2", "ISO 7259"} <= set(doc["standards"])


def test_unknown_headers_are_logged_for_self_heal(sample_pdfs):
    data, schema, _ = sample_pdfs["boq_alien_headers"]
    result = det.extract(data, schema)
    assert result.document["items"] == []
    entry = result.stats.unmapped_headers[0]
    assert {"Qzwording", "Qzmeas", "Qzextn"} <= set(entry["headers"])
    assert entry["sample_rows"] and len(entry["sample_rows"][0]) == 6


@pytest.mark.parametrize(
    ("payload", "code"),
    [(b"", "empty_document"), (b"<html>login</html>", "invalid_pdf"), (b"%PDF-1.7 garbage", "corrupt_pdf")],
)
def test_bad_documents_raise_actionable_errors(payload, code):
    with pytest.raises(det.ExtractionError) as exc:
        det.extract(payload, "boq")
    assert exc.value.code == code and exc.value.hint


def test_encrypted_pdf(tmp_path):
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 50), "secret")
    data = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="pw", owner_pw="owner")
    with pytest.raises(det.ExtractionError) as exc:
        det.extract(data, "boq")
    assert exc.value.code == "encrypted_pdf"


def test_page_limit(sample_pdfs):
    data, _, _ = sample_pdfs["boq_grid_multipage"]
    with pytest.raises(det.ExtractionError) as exc:
        det.extract(data, "boq", max_pages=1)
    assert exc.value.code == "too_many_pages"


# ---------------------------------------------------------------------------
# Schemas & LLM schema
# ---------------------------------------------------------------------------
def test_llm_schema_is_strict_and_inlined():
    for spec in SCHEMAS.values():
        schema = to_llm_schema(spec)
        text = json.dumps(schema)
        assert "$ref" not in text and "$defs" not in text

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "object" and "properties" in node:
                    assert node["additionalProperties"] is False
                    assert set(node["required"]) == set(node["properties"])
                if "anyOf" in node:  # Decimal's number|string union must be collapsed to number
                    assert not {"number", "string"} <= {v.get("type") for v in node["anyOf"]}
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(schema)
        assert "arithmetic_ok" not in text  # computed fields are not asked from the LLM


def test_strict_schema_rejects_unknown_keys_and_roundtrips():
    doc = {"items": [{"description": "Concrete", "qty": 2, "rate": 3, "amount": 6, "colour": "red"}]}
    with pytest.raises(ValidationError):
        BillOfQuantities.model_validate(doc)
    good = BillOfQuantities.model_validate({"items": [{"description": "Concrete", "qty": 2, "rate": 3, "amount": 6}]})
    again = BillOfQuantities.model_validate(strip_computed(json.loads(good.model_dump_json())))
    assert again.computed_total == Decimal("6")


def test_schema_aliases():
    assert resolve_schema("Bill-of-Quantities").name == "boq"
    assert resolve_schema("commercial invoice").name == "invoice"
    assert resolve_schema("nope") is None


def test_compare_quotes():
    a = SupplierQuote.model_validate({"supplier": {"name": "A"}, "currency": "AED", "total": 100,
                                      "items": [{"item_code": "X1", "description": "Valve", "unit_price": 10, "qty": 10, "amount": 100}]})
    b = SupplierQuote.model_validate({"supplier": {"name": "B"}, "currency": "AED", "total": 90,
                                      "items": [{"item_code": "x1", "description": "Valve", "unit_price": 9, "qty": 10, "amount": 90}]})
    result = compare_quotes([a, b])
    assert result.cheapest_supplier == "B"
    assert result.rows[0].best_supplier == "B" and len(result.rows[0].offers) == 2
    assert result.currency_mismatch is False


def _q(name, lines, **more):
    return SupplierQuote.model_validate({"supplier": {"name": name}, "currency": "OMR", **more, "items": [
        {"description": d, "qty": 1, "unit_price": p, "amount": p} for d, p in lines]})


def test_same_work_totals():
    """The lowest total can be the quote that left a line out."""
    a = _q("Northgate", [("Door supply", 40500), ("Frames", 17200), ("Hardware", 16400)])
    b = _q("Carter", [("Door supply", 43200), ("Frames", 18900), ("Hardware", 14100)])
    c = _q("Kelham", [("Door supply", 39800), ("Hardware", 15300)])
    r = compare_quotes([a, b, c])
    assert r.cheapest_supplier == "Kelham"
    assert r.not_quoted == {"Northgate": 0, "Carter": 0, "Kelham": 1}
    assert float(r.added_for_missing["Kelham"]) == 18900
    assert {k: float(v) for k, v in r.same_work_totals.items()} == {"Northgate": 74100, "Carter": 76200, "Kelham": 74000}
    assert r.cheapest_on_same_work == "Kelham"
    # an amount that isn't printed is worked out from quantity and rate
    d = SupplierQuote.model_validate({"supplier": {"name": "D"}, "currency": "OMR", "items": [
        {"description": "Door supply", "qty": 2, "unit_price": 100}]})
    assert float(compare_quotes([a, d]).same_work_totals["D"]) == 200 + 17200 + 16400


def test_same_work_needs_shared_lines_and_one_currency():
    a, b = _q("A", [("Door supply", 10)]), _q("B", [("Steel beam", 20)])
    r = compare_quotes([a, b])
    assert r.same_work_totals is None and r.cheapest_on_same_work is None and r.not_quoted == {}
    assert compare_quotes([a, _q("B", [("Door supply", 9)], currency="AED")]).same_work_totals is None


def test_lines_worded_a_little_differently_are_paired_but_sizes_must_agree():
    a = _q("A", [("Supply and fix steel bar 12 mm", 10), ("Supply and fix steel bar 16 mm", 14)])
    b = _q("B", [("Supply & fix steel bars 16 mm", 13), ("Supply & fix steel bars 12 mm", 9)])
    r = compare_quotes([a, b])
    assert len(r.rows) == 2 and r.not_quoted == {"A": 0, "B": 0}
    assert [o.unit_price for o in r.rows[0].offers] == [10, 9]


def test_similar_items_are_not_taken_for_the_same():
    floor, wall = "Supply and fix ceramic floor tiles 300x300 to bathroom", "Supply and fix ceramic wall tiles 300x300 to bathroom"
    r = compare_quotes([_q("A", [(floor, 10)]), _q("B", [(wall, 12)])])
    assert len(r.rows) == 2 and r.same_work_totals is None


def test_line_numbers_that_differ_between_quotes_do_not_mix_items():
    def numbered(name, lines):
        return SupplierQuote.model_validate({"supplier": {"name": name}, "items": [
            {"item_code": str(n), "description": d, "qty": 1, "unit_price": p, "amount": p} for n, d, p in lines]})
    r = compare_quotes([numbered("A", [(1, "Doors", 10), (2, "Frames", 5)]), numbered("B", [(1, "Frames", 6), (2, "Doors", 9)])])
    assert [{o.supplier: float(o.unit_price) for o in row.offers} for row in r.rows] == [{"A": 10, "B": 9}, {"A": 5, "B": 6}]
    # different words, same code: still the same line of the bill
    r = compare_quotes([numbered("A", [("2.01", "Door supply", 10)]), numbered("B", [("2.01", "Wooden doorsets", 9)])])
    assert len(r.rows) == 1


def test_two_quotes_from_one_supplier_stay_apart():
    r = compare_quotes([_q("Al Noor", [("Tiles", 10)]), _q("Al Noor", [("Tiles", 8)])])
    assert list(r.supplier_totals) == ["Al Noor", "Al Noor (2)"]
    assert r.cheapest_supplier == "Al Noor (2)" and r.rows[0].best_supplier == "Al Noor (2)"


def test_csv_export(sample_pdfs):
    spec = SCHEMAS["boq"]
    data, _, _ = sample_pdfs["boq_grid_multipage"]
    doc = json.loads(BillOfQuantities.model_validate(det.extract(data, "boq").document).model_dump_json())
    csv_text = to_csv(spec, doc)
    lines = csv_text.strip().splitlines()
    assert lines[0] == ",".join(spec.csv_columns)
    assert len(lines) == 15 and "1.01" in lines[1]


# ---------------------------------------------------------------------------
# Pipeline: routing, cache, guardrails
# ---------------------------------------------------------------------------
def _pipeline(redis, settings, llm=None) -> ExtractionPipeline:
    return ExtractionPipeline(redis, settings, Guardrails(redis, settings), llm)


async def test_high_confidence_never_calls_llm_and_caches(redis, settings, sample_pdfs):
    llm = FakeLLM()
    pipe = _pipeline(redis, settings, llm)
    data, schema, _ = sample_pdfs["boq_grid_multipage"]
    first = await pipe.parse(data, schema)
    assert first.method == "deterministic" and first.confidence >= 0.99 and not first.cache_hit
    second = await pipe.parse(data, schema)
    assert second.cache_hit and second.document == first.document
    assert llm.calls == []


async def test_low_confidence_routes_to_llm_once(redis, settings, sample_pdfs):
    data, schema, expected = sample_pdfs["boq_alien_headers"]
    llm_doc = {"project_name": "Riverside Clinic Extension", "contractor": None, "currency": "USD",
               "stated_subtotal": None, "stated_vat": None, "stated_total": expected["stated_total"],
               "items": [{**i, "section": None, "page": 1} for i in expected["items"]]}
    llm = FakeLLM(llm_doc)
    pipe = _pipeline(redis, settings, llm)
    out = await pipe.parse(data, schema, key_id="k1")
    assert out.method == "llm" and out.confidence >= 0.95 and not out.needs_review
    assert len(out.document["items"]) == 14 and out.llm_cost_usd > 0
    assert len(llm.calls) == 1
    assert "Qzwording" in llm.calls[0]["user_text"]  # page text was sent

    # Result cache wiped (e.g. pipeline upgrade): the LLM answer is still cached -> no second payment.
    await redis.delete(pipe.result_key(out.sha256, SCHEMAS["boq"]))
    again = await pipe.parse(data, schema, key_id="k1")
    assert len(llm.calls) == 1 and again.method == "llm" and again.llm_cost_usd == 0

    spent = await pipe.guardrails.caps.spent("k1")
    assert spent == pytest.approx(out.llm_cost_usd)


async def test_low_confidence_without_llm_logs_failure(redis, settings, sample_pdfs):
    pipe = _pipeline(redis, settings, None)
    data, schema, _ = sample_pdfs["boq_alien_headers"]
    out = await pipe.parse(data, schema)
    assert out.needs_review and any("no LLM fallback" in w for w in out.warnings)
    log = Path(settings.failure_log_path).read_text().strip().splitlines()
    record = json.loads(log[-1])
    assert record["schema"] == "boq" and record["stats"]["unmapped_headers"]
    assert await redis.llen("structura:failures") == 1


async def test_breaker_blocks_llm(redis, settings, sample_pdfs):
    llm = FakeLLM({"items": []})
    pipe = _pipeline(redis, settings, llm)
    await pipe.guardrails.record_revenue(1.00)
    await pipe.guardrails.record_llm_cost(None, 0.30)  # 30% > 25% -> trips
    state = await pipe.guardrails.breaker.state()
    assert state.tripped
    data, schema, _ = sample_pdfs["boq_alien_headers"]
    out = await pipe.parse(data, schema)
    assert llm.calls == [] and any("margin_circuit_breaker_open" in w for w in out.warnings)


async def test_breaker_stays_closed_under_ratio(redis, settings):
    g = Guardrails(redis, settings)
    await g.record_revenue(10.0)
    await g.record_llm_cost(None, 2.0)  # 20%
    assert not (await g.breaker.state()).tripped
    await g.record_llm_cost(None, 0.6)  # 26%
    assert (await g.breaker.state()).tripped


async def test_monthly_spend_cap(redis, settings):
    g = Guardrails(redis, settings)
    await redis.hset("structura:key:k9", mapping={"monthly_llm_cap_usd": "0.05"})
    assert (await g.llm_allowed("k9", 0.01, 10))[0]
    await g.caps.add("k9", 0.045)
    ok, reason = await g.llm_allowed("k9", 0.01, 10)
    assert not ok and reason.startswith("monthly_llm_spend_cap_reached")
    ok, reason = await g.llm_allowed(None, 0.5, 2)  # 2 pages -> $0.02 budget
    assert not ok and reason == "llm_document_budget_exceeded"


def test_cost_planner_respects_budget(settings):
    pages = [PagePayload(n, "x" * 8000) for n in range(1, 6)]
    budget = 0.002
    chosen = plan_pages(pages, budget, settings)
    assert chosen and estimate_cost(chosen, settings) <= budget < estimate_cost(pages, settings)


async def test_scanned_page_sent_as_image(redis, settings):
    data, schema, _ = samples.scanned_like()
    llm = FakeLLM({"project_name": None, "contractor": None, "currency": None, "stated_subtotal": None,
                   "stated_vat": None, "stated_total": 1000,
                   "items": [{"item_code": "1.01", "description": "Excavate", "unit": "m3", "qty": 100, "rate": 10,
                              "amount": 1000, "section": None, "page": 1}]})
    out = await _pipeline(redis, settings, llm).parse(data, schema)
    assert out.stats["scanned_pages"] == [1]
    assert llm.calls and llm.calls[0]["images"] and llm.calls[0]["images"][0][0] == 1
    assert out.method == "llm" and out.document["items"][0]["amount"] == 1000


def test_merge_llm_replaces_only_weak_pages():
    spec = SCHEMAS["boq"]
    base = {"project_name": "P", "items": [{"description": "a", "page": 1}, {"description": "b", "page": 2}]}
    llm = {"project_name": None, "currency": "USD", "items": [{"description": "B!", "page": 2}]}
    merged = merge_llm(spec, base, llm, [2], all_pages=False)
    assert [i["description"] for i in merged["items"]] == ["a", "B!"]
    assert merged["project_name"] == "P" and merged["currency"] == "USD"


# ---------------------------------------------------------------------------
# Self-heal agent
# ---------------------------------------------------------------------------
def test_self_heal_infers_unknown_columns_and_drafts_patch(sample_pdfs):
    agent = _load_self_heal()
    data, schema, _ = sample_pdfs["boq_alien_headers"]
    entry = det.extract(data, schema).stats.unmapped_headers[0]
    inferred = agent.infer_columns(schema, entry["all_headers"], entry["sample_rows"])
    assert inferred["Qzwording"][0] == "description"
    assert inferred["Qzmeas"][0] == "unit"
    assert inferred["Qzextn"][0] == "amount" and "qty x rate" in inferred["Qzextn"][1]
    new_source, diff, accepted = agent.draft_patch(agent.collect_proposals([entry]))
    assert '"qzwording"' in diff and '"qzextn"' in diff
    assert {a["synonym"] for a in accepted} == {"qzwording", "qzmeas", "qzextn"}
    compile(new_source, "deterministic.py", "exec")  # patched module is valid Python


def test_regression_meets_baseline():
    agent = _load_self_heal()
    report = agent.run_regression()
    assert agent.compare_to_baseline(report, agent.load_baseline()) == []
    for name in ("boq_grid_multipage", "boq_borderless_messy", "invoice_grid", "quote_borderless", "spec_sheet_grid"):
        assert report["samples"][name]["accuracy"] >= 0.99, name


# ---------------------------------------------------------------------------
# Provider adapters (wire format checked against the official SDKs, no network)
# ---------------------------------------------------------------------------
def _mock_http(handler):
    import httpx2

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


async def test_openai_compatible_adapter_wire_format(settings):
    import httpx2
    from openai import AsyncOpenAI

    from src.extractors.llm_fallback import OpenAICompatibleLLM, llm_extract

    seen = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"], seen["body"] = str(request.url), json.loads(request.content)
        content = json.dumps({"project_name": "P", "contractor": None, "currency": "USD", "stated_subtotal": None,
                              "stated_vat": None, "stated_total": 6,
                              "items": [{"item_code": "1", "description": "Concrete", "unit": "m3", "qty": 2,
                                         "rate": 3, "amount": 6, "section": None, "page": 1}]})
        return httpx2.Response(200, json={
            "id": "c1", "object": "chat.completion", "created": 0, "model": "gpt-6-luna",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}})

    settings.llm_provider, settings.openai_api_key = "openai", "sk-test"
    llm = OpenAICompatibleLLM(settings)
    llm.client = AsyncOpenAI(api_key="sk-test", base_url="https://llm.test/v1", http_client=_mock_http(handler))
    result = await llm_extract(llm, SCHEMAS["boq"], [PagePayload(1, "1 Concrete m3 2 3 6", b"\x89PNG")], settings)
    assert seen["url"].endswith("/chat/completions")
    body = seen["body"]
    assert body["model"] == "gpt-6-luna" and body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert any(part.get("type") == "image_url" for part in body["messages"][1]["content"])
    assert result.document["items"][0]["amount"] == Decimal("6")
    assert result.usage.cost_usd == pytest.approx((1000 * 0.10 + 200 * 0.50) / 1e6)


async def test_anthropic_adapter_wire_format_and_repair_retry(settings):
    import httpx2
    from anthropic import AsyncAnthropic

    from src.extractors.llm_fallback import AnthropicLLM, llm_extract

    bodies = []
    replies = [
        '{"items": [{"description": "Concrete", "qty": "lots"}]}',  # invalid -> triggers one repair attempt
        json.dumps({"product_name": "Valve", "manufacturer": None, "model_number": None, "standards": [],
                    "attributes": [{"section": None, "name": "DN", "value": "150", "unit": "mm", "page": 1}]}),
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "m1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": [{"type": "text", "text": replies[len(bodies) - 1]}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 900, "output_tokens": 100}})

    settings.llm_provider = "anthropic"
    llm = AnthropicLLM(settings)
    llm.client = AsyncAnthropic(api_key="sk-ant-test", base_url="https://llm.test", http_client=_mock_http(handler))
    result = await llm_extract(llm, SCHEMAS["spec_sheet"], [PagePayload(1, "DN 150 mm")], settings)
    assert len(bodies) == 2 and "failed validation" in bodies[1]["messages"][0]["content"][-1]["text"]
    assert bodies[0]["model"] == "claude-haiku-5-5"
    assert bodies[0]["output_config"]["format"]["type"] == "json_schema"
    assert result.document["attributes"][0]["value"] == "150"
    assert result.usage.calls == 2 and result.usage.input_tokens == 1800


# ---------------------------------------------------------------------------
# Real-world layouts (found on public tender BoQs)
# ---------------------------------------------------------------------------
def test_merged_cell_spacer_columns_read_from_header_span():
    """Grid tables with merged cells put values one column left of their header."""
    stats = det.ExtractionStats()
    consumer = det.RowConsumer("boq", stats)
    header = [None, "Item No.", None, None, "Description of Works", None, "Unit", None, "Qty", None,
              "Unit Rate (SDG)", None, "Amount (SDG)", None]
    def row(**cols):
        r = [None] * len(header)
        for i, v in cols.items():
            r[int(i[1:])] = v
        return r

    rows = [
        header,
        row(c0="2-1", c4="Excavation works for strip foundation", c6="m (linear)", c7="55"),
        row(c0="3-1", c4="Blinding concrete 10 cm", c5="m2", c7="55", c9="12.50", c11="687.50"),
    ]
    assert consumer.consume_table(rows, page=1) == 2
    first, second = consumer.items
    assert first["item_code"] == "2-1" and first["unit"] == "m (linear)" and first["qty"] == Decimal("55")
    assert second["item_code"] == "3-1" and second["amount"] == Decimal("687.50")


def test_unpriced_lump_sum_items_are_kept():
    stats = det.ExtractionStats()
    consumer = det.RowConsumer("boq", stats)
    rows = [["Item", "Description", "Unit", "Qty", "Rate", "Amount"],
            ["5", "BACKFILLING WORKS", None, None, None, None],
            ["5-1", "Supply of fill materials, compacted", "Lump sum", "-", "-", None]]
    assert consumer.consume_table(rows, page=1) == 1
    item = consumer.items[0]
    assert item["item_code"] == "5-1" and item["unit"] == "LS" and item["section"] == "BACKFILLING WORKS"
    assert item["qty"] is None and item["rate"] is None and item["amount"] is None
    assert {"rate", "amount"} <= stats.mapped_fields


def test_unpriced_bill_scores_on_what_it_has():
    spec = resolve_schema("boq")
    stats = det.ExtractionStats(page_count=1, header_coverage=1.0, rows_parsed=2,
                                mapped_fields={"item_code", "description", "unit", "qty", "rate", "amount"})
    model = spec.root_model.model_validate({"items": [
        {"item_code": "1", "description": "Site setting-out", "unit": "LS", "page": 1},
        {"item_code": "2-1", "description": "Excavation", "unit": "m", "qty": 55, "page": 1},
    ]})
    assert pipeline_mod.is_unpriced_bill(model, stats)
    score, breakdown, _ = pipeline_mod.score_document(spec, model, stats)
    assert score >= 0.95 and breakdown["completeness"] == 1.0


def test_stacked_cells_are_detected():
    stacked = [["S/No.", "DESCRIPTION", "UNIT", "QTY"],
               ["3.01\n3.02", "Clear site\nExcavate oversite", "SM\nSM", "20\n20"]]
    clean = [["S/No.", "DESCRIPTION", "UNIT", "QTY"], ["3.01", "Clear site of all\nvegetation", "SM", "20"]]
    assert det._is_stacked(stacked)
    assert not det._is_stacked(clean)
