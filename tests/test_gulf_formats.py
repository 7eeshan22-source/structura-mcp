"""Gulf (Oman / GCC) document conventions.

Omani and other Gulf bills price in currencies with 3 decimals (R.O. / baiza, K.D. / fils,
B.D. / fils) and often split each money column into a main-unit and a sub-unit column
("Rate R.O. | Bz."). Headers write the currency locally ("Amount (R.O.)"), and invoices
number rows "S.No". These tests build such documents and check nothing is lost.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.extractors import deterministic as det
from tests.fixtures.samples import Canvas

ROWS: list[tuple[str | None, str, str | None, str | None, str | None]] = [
    (None, "SECTION A - EARTHWORKS", None, None, None),
    ("A1", "Excavation in any material for foundations", "m3", "845", "2.750"),
    ("A2", "Backfilling with selected excavated material", "m3", "610", "1.850"),
    ("A3", "Anti-termite treatment to excavation", "m2", "1240", "0.450"),
    (None, "SECTION B - CONCRETE WORKS", None, None, None),
    ("B1", "Blinding concrete grade C15 75mm thick", "m3", "92.5", "28.000"),
    ("B2", "Reinforced concrete C35 in raft foundation", "m3", "410", "46.500"),
    ("B3", "High yield steel reinforcement to BS 4449", "t", "38.25", "285.000"),
    ("B4", "Formwork to sides of foundations", "m2", "520", "4.250"),
    ("B5", "Bituminous waterproofing to substructure", "m2", "1350", "3.125"),
]
MILLI = Decimal("0.001")


def _expected() -> tuple[list[dict], Decimal]:
    items = []
    for code, _desc, _unit, qty, rate in ROWS:
        if code is None:
            continue
        q, r = Decimal(qty), Decimal(rate)  # type: ignore[arg-type]
        items.append({"item_code": code, "qty": q, "rate": r, "amount": (q * r).quantize(MILLI)})
    return items, sum((i["amount"] for i in items), Decimal(0))


def _split(value: Decimal) -> tuple[str, str]:
    whole, baiza = divmod(int(value * 1000), 1000)
    return f"{whole:,}", f"{baiza:03d}"


def omani_boq(layout: str, grid: bool = True) -> bytes:
    """layout: 'single' (Rate (R.O.)), 'split' (Rate R.O. | Bz.), 'two_row' (merged header + R.O./Bz. row)."""
    c = Canvas()
    c.text(40, 50, "BILL OF QUANTITIES", size=14)
    c.text(40, 68, "Project: Warehouse at Raysut Industrial Estate, Salalah")
    if layout == "single":
        cols = [40, 75, 300, 335, 385, 455, 555]
        headers = [["Item", "Description", "Unit", "Qty", "Rate (R.O.)", "Amount (R.O.)"]]
    elif layout == "split":
        cols = [40, 75, 280, 310, 355, 400, 430, 500, 555]
        headers = [["Item", "Description", "Unit", "Qty", "Rate R.O.", "Bz.", "Amount R.O.", "Bz."]]
    else:
        cols = [40, 75, 280, 310, 355, 400, 430, 500, 555]
        headers = [["Item", "Description", "Unit", "Qty", "Rate", "", "Amount", ""],
                   ["", "", "", "", "R.O.", "Bz.", "R.O.", "Bz."]]
    n = len(cols) - 1
    align = ["l", "l", "l"] + ["r"] * (n - 3)
    h, y = 16.0, 100.0
    ys = [y]
    for header in headers:
        c.grid_row(cols, y, h, header, ["l"] * n)
        y += h
        ys.append(y)
    _, total = _expected()
    for code, desc, unit, qty, rate in ROWS:
        if code is None:
            cells = ["", desc] + [""] * (n - 2)
        else:
            r = Decimal(rate)  # type: ignore[arg-type]
            amount = (Decimal(qty) * r).quantize(MILLI)  # type: ignore[arg-type]
            if layout == "single":
                cells = [code, desc, unit, qty, f"{r:,.3f}", f"{amount:,.3f}"]
            else:
                cells = [code, desc[:40], unit, qty, *_split(r), *_split(amount)]
        c.grid_row(cols, y, h, cells, align)  # type: ignore[arg-type]
        y += h
        ys.append(y)
    closing = ["", "Total carried to Summary"] + [""] * (n - 2)
    if layout == "single":
        closing[-1] = f"{total:,.3f}"
    else:
        closing[-2], closing[-1] = _split(total)
    c.grid_row(cols, y, h, closing, align)
    ys.append(y + h)
    if grid:
        c.grid_lines(cols, ys[0], ys[-1], ys)
    return c.bytes()


@pytest.mark.parametrize(("layout", "grid"), [("single", True), ("split", True), ("two_row", True), ("two_row", False)])
def test_omani_boq_keeps_baiza(layout: str, grid: bool) -> None:
    result = det.extract(omani_boq(layout, grid), "boq")
    doc = result.document
    expected, total = _expected()
    got = [{k: i.get(k) for k in ("item_code", "qty", "rate", "amount")} for i in doc["items"]]
    assert got == expected
    assert doc["currency"] == "OMR"
    assert doc["stated_total"] == total
    assert {i["section"] for i in doc["items"]} == {"SECTION A - EARTHWORKS", "SECTION B - CONCRETE WORKS"}


def omani_vat_invoice() -> bytes:
    c = Canvas()
    c.text(40, 50, "TAX INVOICE", size=14)
    c.text(40, 70, "Al Noor Building Materials LLC, Salalah, Sultanate of Oman")
    c.text(40, 82, "VATIN: OM1100123456")
    c.text(380, 70, "Invoice No: INV-2026-0412")
    c.text(380, 82, "Invoice Date: 08/12/2026")
    c.text(40, 100, "Bill To: Dhofar Contracting LLC")
    cols = [40, 75, 300, 345, 420, 555]
    rows = [("1", "OPC Cement 50kg bags", "400", "1.650"), ("2", "Steel rebar 12mm (ton)", "6.5", "265.000"),
            ("3", "Hollow blocks 20cm", "2500", "0.280")]
    h, y = 16.0, 130.0
    ys = [y]
    c.grid_row(cols, y, h, ["S.No", "Description", "Qty", "Unit Price (R.O.)", "Amount (R.O.)"], ["l"] * 5)
    y += h
    ys.append(y)
    for no, desc, qty, price in rows:
        amount = (Decimal(qty) * Decimal(price)).quantize(MILLI)
        c.grid_row(cols, y, h, [no, desc, qty, f"{Decimal(price):,.3f}", f"{amount:,.3f}"], ["l", "l", "r", "r", "r"])
        y += h
        ys.append(y)
    c.grid_lines(cols, ys[0], ys[-1], ys)
    c.text(340, y + 20, "Sub Total (R.O.)  3,082.500")
    c.text(340, y + 34, "VAT @ 5%  154.125")
    c.text(340, y + 48, "Grand Total (R.O.)  3,236.625")
    return c.bytes()


def test_omani_vat_invoice() -> None:
    doc = det.extract(omani_vat_invoice(), "invoice").document
    assert doc["currency"] == "OMR"
    assert doc["seller"]["tax_id"] == "OM1100123456"
    assert [i["item_code"] for i in doc["line_items"]] == ["1", "2", "3"]
    assert all("hs_code" not in i for i in doc["line_items"])
    assert [i["net_amount"] for i in doc["line_items"]] == [Decimal("660.000"), Decimal("1722.500"), Decimal("700.000")]
    assert doc["subtotal"] == Decimal("3082.500")
    assert doc["vat_total"] == Decimal("154.125")
    assert doc["total"] == Decimal("3236.625")
    assert doc["vat_breakdown"] == [{"rate": Decimal("5"), "taxable_amount": None, "vat_amount": Decimal("154.125")}]


@pytest.mark.parametrize(
    ("text", "code"),
    [("Rate (R.O.)", "OMR"), ("All amounts in Rial Omani", "OMR"), ("Amount (RO)", "OMR"),
     ("Total Dhs 1,200", "AED"), ("Amount K.D.", "KWD"), ("Saudi Riyals", "SAR")],
)
def test_gulf_currency_notation(text: str, code: str) -> None:
    assert det.currency_from_text(text) == code


def test_rate_only_is_still_not_a_currency() -> None:
    assert det.parse_number("RO") is None  # "rate only" in a rate column
    assert det.currency_from_text("Item 4.2 RO") is None


def test_upload_page_and_invoice_billing_flow(services) -> None:
    """The browser page loads, and a key created after a bank transfer can read an Omani BoQ."""
    from fastapi.testclient import TestClient

    from src.main import create_app

    with TestClient(create_app(services)) as client:
        page = client.get("/app")
        assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
        assert "/v1/parse" in page.text and "Download Excel" in page.text

        # Customer paid by bank transfer: admin issues a prepaid key, then tops it up.
        admin = {"X-Admin-Token": "admin-secret"}
        key = client.post("/admin/keys", json={"customer": "dhofar-contracting", "plan": "prepaid", "credits": 1},
                          headers=admin).json()
        topped = client.post(f"/admin/keys/{key['key_id']}/credits", params={"pages": 99}, headers=admin).json()
        assert topped["credit_balance_pages"] == 100

        resp = client.post("/v1/parse", headers={"Authorization": f"Bearer {key['api_key']}"},
                           files={"file": ("boq.pdf", omani_boq("split"), "application/pdf")},
                           data={"schema": "boq", "output_format": "json"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["document"]["currency"] == "OMR"
        assert body["document"]["totals_reconcile"] is True
        assert body["needs_review"] is False
        assert body["billing"]["credit_balance_pages"] == 99
