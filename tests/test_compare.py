"""Bill revision compare, quote-against-bill check and buyer-chosen columns (all free, no pages charged)."""

from __future__ import annotations

import csv
import io

from fastapi.testclient import TestClient

from src.compare import diff_boq, quote_against_boq
from src.exports.custom import available_columns, build_table
from src.exports.xlsx_export import boq_diff_to_xlsx, custom_to_xlsx, quote_check_to_xlsx
from src.schemas import SCHEMAS
from src.schemas.boq import BillOfQuantities
from src.schemas.quote import SupplierQuote

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def bill(lines: list[tuple], currency: str = "OMR") -> BillOfQuantities:
    return BillOfQuantities(currency=currency, items=[
        {"item_code": c, "description": d, "unit": u, "qty": q, "rate": r, "amount": round(q * r, 3)}
        for c, d, u, q, r in lines])


REV_A = [("A1.1", "Excavation in ordinary soil", "m3", 420, 3.25),
         ("A1.2", "Backfill with approved material", "m3", 180, 4.8),
         ("A1.3", "Blinding concrete 50mm thick", "m2", 64, 58.5),
         (None, "Anti-termite treatment to slab", "m2", 300, 1.2)]
REV_B = [("A1.1", "Excavation in ordinary soil", "m3", 450, 3.25),        # qty up
         ("A1.2", "Backfill with approved material", "m3", 180, 4.8),     # same
         (None, "Anti termite treatment to the slab", "sqm", 300, 1.2),   # reworded; matched by wording, unit alias
         ("A1.4", "Damp proof membrane 1000 gauge", "m2", 300, 0.9)]      # added; A1.3 removed


def test_diff_boq_finds_added_removed_changed_and_money_effect() -> None:
    result = diff_boq(bill(REV_A), bill(REV_B))
    s = result["summary"]
    assert (s["added"], s["removed"], s["changed"], s["unchanged"]) == (1, 1, 2, 1)  # wording change counts
    assert abs(s["total_change"] - (s["total_new"] - s["total_old"])) < 1e-6
    changed = next(r for r in result["rows"] if r["status"] == "changed" and r["old"]["item_code"] == "A1.1")
    reworded = next(r for r in result["rows"] if r["status"] == "changed" and r["old"]["item_code"] is None)
    assert reworded["changes"] == ["description"]  # sqm and m2 are the same unit
    assert changed["old"]["item_code"] == "A1.1" and changed["changes"] == ["qty", "amount"]
    assert changed["qty_change"] == 30 and abs(changed["amount_change"] - 97.5) < 1e-6
    assert next(r for r in result["rows"] if r["status"] == "removed")["old"]["item_code"] == "A1.3"
    assert next(r for r in result["rows"] if r["status"] == "added")["new"]["item_code"] == "A1.4"
    assert result["rows"][-1]["status"] == "same"  # changes first, unchanged last
    assert result["currency_mismatch"] is False
    assert diff_boq(bill(REV_A), bill(REV_B, "AED"))["currency_mismatch"] is True
    assert boq_diff_to_xlsx(result)[:2] == b"PK"


def test_quote_against_bill_flags_missing_extra_qty_and_unit() -> None:
    boq = bill(REV_A)
    quote = SupplierQuote(supplier={"name": "Al Noor"}, currency="OMR", items=[
        {"item_code": "A1.1", "description": "Excavation", "unit": "m3", "qty": 400, "unit_price": 3.0, "amount": 1200},
        {"item_code": "A1.2", "description": "Backfill", "unit": "m2", "qty": 180, "unit_price": 4.5, "amount": 810},
        {"description": "Anti-termite treatment to slab", "unit": "m2", "qty": 300, "unit_price": 1.0, "amount": 300},
        {"description": "Site cleaning", "unit": "ls", "qty": 1, "unit_price": 150, "amount": 150},
    ])
    result = quote_against_boq(boq, quote)
    s = result["summary"]
    assert (s["quoted"], s["missing_from_quote"], s["extra_in_quote"]) == (3, 1, 1)
    assert (s["qty_differences"], s["unit_differences"]) == (1, 1)
    assert s["coverage_pct"] == 75.0
    assert s["quote_total"] == 2460  # sum of quote lines when no stated total
    assert abs(s["quote_priced_at_bill_qty"] - (420 * 3.0 + 180 * 4.5 + 300 * 1.0)) < 1e-6
    assert [r["status"] for r in result["rows"]][:2] == ["missing", "check"]
    assert result["rows"][0]["bill"]["item_code"] == "A1.3"
    assert result["supplier"] == "Al Noor"
    assert quote_check_to_xlsx(result)[:2] == b"PK"


def test_custom_columns_pick_order_and_rename() -> None:
    spec = SCHEMAS["boq"]
    fields = {c["field"] for c in available_columns(spec)}
    assert {"file", "qty", "rate", "doc.currency", "doc.computed_total"} <= fields
    docs = [("rev-a.pdf", bill(REV_A).model_dump(mode="json")), ("rev-b.pdf", bill(REV_B).model_dump(mode="json"))]
    headers, rows = build_table(spec, docs, [{"field": "file", "label": "Drawing set"}, {"field": "item_code"},
                                             {"field": "qty", "label": "Quantity"}, {"field": "doc.currency"}])
    assert headers[0] == "Drawing set" and headers[2] == "Quantity"
    assert len(rows) == 8 and rows[0] == ["rev-a.pdf", "A1.1", 420.0, "OMR"]
    try:
        build_table(spec, docs, [{"field": "doc.secret"}])
    except ValueError as exc:
        assert "doc.secret" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("unknown column accepted")
    assert custom_to_xlsx("T", headers, rows)[:2] == b"PK"


def test_compare_and_custom_endpoints_are_free(services) -> None:
    from src.main import create_app

    a, b = bill(REV_A).model_dump(mode="json"), bill(REV_B).model_dump(mode="json")
    quote = {"supplier": {"name": "Al Noor"}, "items": [
        {"item_code": "A1.1", "description": "Excavation", "unit": "m3", "qty": 420, "unit_price": 3, "amount": 1260}]}
    with TestClient(create_app(services)) as client:
        r = client.post("/v1/compare/boq", json={"old": a, "new": b})
        assert r.status_code == 200, r.text
        assert r.json()["summary"]["added"] == 1
        r = client.post("/v1/export/xlsx/boq-diff", json={"old": a, "new": b})
        assert r.status_code == 200 and r.headers["content-type"] == XLSX
        r = client.post("/v1/compare/quote-vs-boq", json={"boq": a, "quote": quote})
        assert r.status_code == 200 and r.json()["summary"]["missing_from_quote"] == 3
        r = client.post("/v1/export/xlsx/quote-vs-boq", json={"boq": a, "quote": quote})
        assert r.status_code == 200 and r.content[:2] == b"PK"
        bad = client.post("/v1/compare/boq", json={"old": {"items": [{"qty": 1}]}, "new": b})
        assert bad.status_code in (400, 422)

        cols = client.get("/v1/schemas/boq/columns").json()["columns"]
        assert any(c["field"] == "doc.computed_total" for c in cols)
        assert client.get("/v1/schemas/takeoff/columns").status_code == 404
        body = {"schema": "boq", "documents": [{"name": "a.pdf", "document": a}],
                "columns": [{"field": "item_code", "label": "Item"}, {"field": "amount"}], "format": "csv"}
        r = client.post("/v1/export/custom", json=body)
        assert r.status_code == 200, r.text
        table = list(csv.reader(io.StringIO(r.text.lstrip("﻿"))))
        assert table[0] == ["Item", "Amount"] and table[1] == ["A1.1", "1365.0"]
        assert client.post("/v1/export/custom", json={**body, "format": "xlsx"}).content[:2] == b"PK"
        assert client.post("/v1/export/custom", json={**body, "format": "json"}).json()["columns"] == ["Item", "Amount"]
        unknown = client.post("/v1/export/custom", json={**body, "columns": [{"field": "nope"}]})
        assert unknown.status_code in (400, 422) and "nope" in unknown.text


# -- Purchase order, delivery note and invoice ----------------------------------------------
PO = {"currency": "OMR", "quote_number": "PO-77", "supplier": {"name": "Al Noor"}, "items": [
    {"item_code": "A1", "description": "Cement OPC 50kg", "unit": "bag", "qty": 100, "unit_price": 5},
    {"item_code": "B2", "description": "Steel rebar 12mm", "unit": "ton", "qty": 2, "unit_price": 700},
    {"description": "Washed sand", "unit": "m3", "qty": 10, "unit_price": 20}]}
DN = {"items": [{"item_code": "A1", "description": "Cement OPC 50kg", "unit": "bag", "qty": 90},
                {"item_code": "B2", "description": "Steel rebar 12mm", "unit": "ton", "qty": 2}]}
INV = {"currency": "OMR", "invoice_number": "INV-9", "subtotal": 1990, "line_items": [
    {"item_code": "A1", "description": "Cement OPC 50kg", "unit": "bag", "qty": 100, "unit_price": 5, "amount": 500},
    {"item_code": "B2", "description": "Steel rebar 12mm", "unit": "ton", "qty": 2, "unit_price": 720, "amount": 1440},
    {"description": "Transport charge", "qty": 1, "unit_price": 50, "amount": 50}]}


def test_three_way_match_holds_each_kind_of_problem() -> None:
    from src.compare import three_way_match

    r = three_way_match(PO, INV, DN)
    s = r["summary"]
    assert r["verdict"] == "hold" and r["three_way"] and r["supplier"] == "Al Noor"
    assert (s["over_delivered"], s["price_above_order"], s["not_on_order"], s["not_delivered"]) == (1, 1, 1, 1)
    assert s["order_lines_not_billed"] == 1
    assert s["invoice_total"] == 1990 and s["payable_total"] == 1850 and s["difference"] == 140
    by_code = {(row["invoice"] or {}).get("item_code"): row for row in r["rows"] if row["invoice"]}
    assert by_code["A1"]["problems"] == ["billed more than delivered"] and by_code["A1"]["payable"] == 450
    assert by_code["B2"]["problems"] == ["price above the order"] and by_code["B2"]["payable"] == 1400


def test_two_way_match_passes_a_clean_invoice() -> None:
    from src.compare import three_way_match

    clean = {"line_items": [{"item_code": "A1", "description": "Cement OPC 50kg", "unit": "bag", "qty": 100,
                             "unit_price": 5, "amount": 500}]}
    r = three_way_match(PO, clean)
    assert r["verdict"] == "ready to pay" and not r["three_way"]
    assert r["summary"]["payable_total"] == 500 and r["summary"]["order_lines_not_billed"] == 2
    assert three_way_match(PO, {"items": []})["verdict"] == "hold"  # nothing to pay against


def test_three_way_endpoints_mcp_and_excel(services) -> None:
    from src.exports.xlsx_export import three_way_to_xlsx
    from src.main import create_app

    with TestClient(create_app(services)) as client:
        r = client.post("/v1/compare/three-way", json={"purchase_order": PO, "invoice": INV, "delivery": DN})
        assert r.status_code == 200, r.text and r.json()["verdict"] == "hold"
        x = client.post("/v1/export/xlsx/three-way", json={"purchase_order": PO, "invoice": INV})
        assert x.status_code == 200 and x.headers["content-type"] == XLSX and x.content[:2] == b"PK"
        assert client.post("/v1/compare/three-way", json={"invoice": INV}).status_code == 422
    from src.compare import three_way_match

    assert three_way_to_xlsx(three_way_match(PO, INV, DN))[:2] == b"PK"


def test_batch_export_takes_500_documents(services) -> None:
    from src.main import create_app

    doc = bill(REV_A).model_dump(mode="json")
    files = [{"name": f"bill-{i}.pdf", "schema": "boq", "document": doc} for i in range(500)]
    with TestClient(create_app(services)) as client:
        r = client.post("/v1/export/xlsx/batch", json={"files": files})
        assert r.status_code == 200, r.text[:300]
        assert client.post("/v1/export/xlsx/batch", json={"files": files + files[:1]}).status_code == 422
