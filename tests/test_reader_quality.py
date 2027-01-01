"""Reader fixes from the December 2026 quality pass, the click-to-highlight locations and the page preview."""
from __future__ import annotations

import json
from decimal import Decimal

import pymupdf
import pytest

from src.extractors import deterministic as det
from src.extractors.locate import locate

ADMIN = {"X-Admin-Token": "admin-secret"}
CSS = ("body{font-family:sans-serif;font-size:9px} table{border-collapse:collapse;width:100%} td,th{padding:3px} "
       ".g td,.g th{border:0.5px solid #444} .r{text-align:right}")


def pdf_from_html(html: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_htmlbox(pymupdf.Rect(36, 36, 559, 806), html, css=CSS)
    return doc.tobytes()


BORDERLESS_INVOICE = pdf_from_html("""<h2>TAX INVOICE</h2><p>Al Noor Building Supplies LLC<br>PO Box 112, Muscat, Oman</p>
<p><b>Invoice No:</b> INV-2026-0912 &nbsp; <b>Date:</b> 03/11/2026</p>
<table><tr><th>#</th><th>Description</th><th class="r">Qty</th><th class="r">Unit</th><th class="r">Unit Price (OMR)</th>
<th class="r">Amount (OMR)</th></tr>
<tr><td>1</td><td>Ordinary Portland cement 50 kg bags,<br>delivered to site, offloaded</td><td class="r">400</td>
<td class="r">bag</td><td class="r">1.850</td><td class="r">740.000</td></tr>
<tr><td>2</td><td>Deformed rebar B500B 12 mm, 12 m lengths</td><td class="r">6.5</td><td class="r">t</td>
<td class="r">265.000</td><td class="r">1,722.500</td></tr>
<tr><td>3</td><td>Hollow concrete block 200 mm</td><td class="r">2,500</td><td class="r">nr</td><td class="r">0.320</td>
<td class="r">800.000</td></tr>
<tr><td>4</td><td>Delivery charge</td><td class="r">1</td><td class="r">trip</td><td class="r">35.000</td>
<td class="r">35.000</td></tr></table><br>
<table><tr><td></td><td class="r">Subtotal</td><td class="r">3,297.500</td></tr>
<tr><td></td><td class="r">Discount 2%</td><td class="r">-65.950</td></tr>
<tr><td></td><td class="r">VAT 5%</td><td class="r">161.578</td></tr>
<tr><td></td><td class="r"><b>Total Due</b></td><td class="r"><b>3,393.128</b></td></tr></table>""")

GRID_INVOICE = pdf_from_html("""<h2>INVOICE</h2><p>Emirates Steel Trading FZE, Jebel Ali, Dubai, UAE</p>
<p>Invoice # 55821<br>Invoice date: 14 Oct 2026</p>
<table class="g"><tr><th>Code</th><th>Item</th><th>Qty</th><th>Rate</th><th>Total AED</th></tr>
<tr><td>ST-10</td><td>Steel plate 10mm</td><td class="r">12</td><td class="r">410.00</td><td class="r">4,920.00</td></tr>
<tr><td>ST-12</td><td>Steel plate 12mm</td><td class="r">8</td><td class="r">495.00</td><td class="r">3,690.00</td></tr>
<tr><td>AN-50</td><td>Angle 50x50x5</td><td class="r">40</td><td class="r">36.50</td><td class="r">1,460.00</td></tr>
</table><p class="r">Sub Total AED 10,070.00<br>VAT 5% AED 503.50<br>Grand Total AED 10,573.50</p>""")

BILINGUAL_QUOTE = pdf_from_html("""<h2>QUOTATION</h2><p>Quote Ref: Q-7781 &nbsp; Valid for 30 days</p>
<table class="g"><tr><th>S/N</th><th>Description</th><th>Qty</th><th>Unit</th><th>U.Price</th><th>Total</th></tr>
<tr><td>1</td><td>Ceramic floor tile 600x600</td><td class="r">850</td><td>m2</td><td class="r">4.200</td>
<td class="r">3,570.000</td></tr>
<tr><td>2</td><td>Tile adhesive 25kg</td><td class="r">170</td><td>bag</td><td class="r">2.100</td><td class="r">357.000</td></tr>
<tr><td>3</td><td>Grout 5kg</td><td class="r">60</td><td>bag</td><td class="r">1.500</td><td class="r">90.000</td></tr></table>
<p>Total excluding VAT: 4,017.000 R.O.</p>""")


def as_json(document) -> dict:
    return json.loads(json.dumps(document, default=str))


def test_discount_and_total_rows_are_not_line_items() -> None:
    doc = det.extract(BORDERLESS_INVOICE, "invoice").document
    items = doc["line_items"]
    assert len(items) == 4
    assert not any("continued" in (i.get("description") or "") for i in items)
    assert "offloaded" in items[0]["description"]
    assert Decimal(str(doc["discount"])) == Decimal("65.950")
    assert Decimal(str(doc["total"])) == Decimal("3393.128")
    assert doc["seller"]["name"] == "Al Noor Building Supplies LLC"
    assert "buyer" not in doc  # "Total Due" is not a "To:" label


def test_bare_item_header_is_the_description() -> None:
    doc = det.extract(GRID_INVOICE, "invoice").document
    items = doc["line_items"]
    assert [i["description"] for i in items] == ["Steel plate 10mm", "Steel plate 12mm", "Angle 50x50x5"]
    assert items[0]["item_code"] == "ST-10"


def test_total_excluding_vat_is_not_read_as_vat() -> None:
    doc = det.extract(BILINGUAL_QUOTE, "quote").document
    assert len(doc["items"]) == 3
    assert Decimal(str(doc["total"])) == Decimal("4017.000")
    assert not doc.get("vat_total")
    supplier = doc.get("supplier") or {}
    assert (supplier.get("name") if isinstance(supplier, dict) else supplier) != "S/N"


def test_locations_point_at_rows_and_flag_the_wrong_line() -> None:
    doc = as_json(det.extract(GRID_INVOICE, "invoice").document)
    locs = locate(GRID_INVOICE, "invoice", doc)
    assert [loc["index"] for loc in locs] == [0, 1, 2]
    for loc in locs:
        x0, y0, x1, y1 = loc["bbox"]
        assert loc["page"] == 1 and 0 <= x0 < x1 <= 595 and 0 <= y0 < y1 <= 842
        assert "description" in loc["fields"]
    assert locs[0]["flags"] == [] and locs[2]["flags"] == []
    reasons = [f["reason"] for f in locs[1]["flags"]]
    assert reasons == ["Qty × rate is 3,960, the line says 3,690."]
    assert locs[1]["flags"][0]["field"] == "net_amount"
    # each row's box sits below the one before
    assert locs[0]["bbox"][1] < locs[1]["bbox"][1] < locs[2]["bbox"][1]


def test_clean_invoice_has_nothing_to_check() -> None:
    doc = as_json(det.extract(BORDERLESS_INVOICE, "invoice").document)
    locs = locate(BORDERLESS_INVOICE, "invoice", doc)
    assert len(locs) == 4 and all(not loc["flags"] for loc in locs)


@pytest.fixture
def client(services):
    from fastapi.testclient import TestClient

    from src.main import create_app

    with TestClient(create_app(services)) as c:
        yield c


def new_key(client, credits: int) -> dict[str, str]:
    resp = client.post("/admin/keys", json={"customer": "acme", "credits": credits}, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['api_key']}"}


def test_parse_returns_locations_and_cells_to_check(client) -> None:
    headers = new_key(client, 5)
    r = client.post("/v1/parse", headers=headers, data={"schema": "invoice", "output_format": "json"},
                    files={"file": ("grid.pdf", GRID_INVOICE, "application/pdf")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["locations"]) == 3
    assert body["cells_to_check"] == 1


def test_page_preview_is_free_and_needs_a_key(client) -> None:
    headers = new_key(client, 2)
    files = {"file": ("grid.pdf", GRID_INVOICE, "application/pdf")}
    r = client.post("/v1/preview/page", headers=headers, data={"page": "1", "width": "600"}, files=files)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png" and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    pix = pymupdf.Pixmap(r.content)
    assert pix.width == 600 and abs(pix.height - round(600 * 842 / 595)) <= 1
    assert client.get("/v1/usage", headers=headers).json()["credit_balance_pages"] == 2

    assert client.post("/v1/preview/page", data={"page": "1"}, files=files).status_code in (401, 402)
    out_of_range = client.post("/v1/preview/page", headers=headers, data={"page": "3"}, files=files)
    assert out_of_range.status_code in (400, 422) and "page" in out_of_range.text
    not_pdf = client.post("/v1/preview/page", headers=headers, data={"page": "1"},
                          files={"file": ("x.pdf", b"hello", "application/pdf")})
    assert not_pdf.status_code in (400, 415, 422)


def test_app_page_has_the_viewer(client) -> None:
    page = client.get("/app").text
    assert "/v1/preview/page" in page and "to check</span>" in page and "Show only lines to check" in page
