"""Excel (.xlsx) export: priced BoQs with live totals, quote comparisons, and the free endpoints."""

from __future__ import annotations

import csv
import io
import shutil
import subprocess
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from src.exports.xlsx_export import comparison_to_xlsx, document_to_xlsx
from src.exports.xlsx_writer import Cell, Sheet, build_xlsx, col_letter, safe_sheet_name
from src.extractors import deterministic as det
from src.schemas import SCHEMAS, strip_computed
from src.schemas.quote import SupplierQuote
from tests.test_gulf_formats import omani_boq, omani_vat_invoice

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def parsed(pdf: bytes, schema: str):
    spec = SCHEMAS[schema]
    return spec, spec.root_model.model_validate(strip_computed(det.extract(pdf, schema).document))


def cells(data: bytes, sheet: int = 1) -> dict[str, dict]:
    """A1 ref -> {'v': value text, 'f': formula, 's': style id, 't': type}."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = ET.fromstring(zf.read(f"xl/worksheets/sheet{sheet}.xml"))
    out = {}
    for c in root.iter(f"{{{NS['m']}}}c"):
        text = "".join(t.text or "" for t in c.iter(f"{{{NS['m']}}}t"))
        v = c.find("m:v", NS)
        f = c.find("m:f", NS)
        out[c.get("r")] = {"v": text or (v.text if v is not None else None), "f": f.text if f is not None else None,
                           "s": c.get("s"), "t": c.get("t")}
    return out


def find(cs: dict[str, dict], text: str) -> str:
    return next(r for r, c in cs.items() if c["v"] == text)


def row_of(r: str) -> int:
    return int("".join(ch for ch in r if ch.isdigit()))


def test_writer_basics() -> None:
    assert [col_letter(i) for i in (0, 25, 26, 51, 702)] == ["A", "Z", "AA", "AZ", "AAA"]
    taken: set[str] = set()
    assert safe_sheet_name("Al Noor [Salalah]: quote/2026?", taken) == "Al Noor Salalah quote 2026"
    assert safe_sheet_name("al noor salalah quote 2026", taken) == "al noor salalah quote 2026 (2)"
    assert len(safe_sheet_name("x" * 50, taken)) == 31
    data = build_xlsx([Sheet("S", rows=[[Cell("=HYPERLINK(\"http://evil\")"), Cell("a\x01b")]])])
    cs = cells(data)
    assert cs["A1"]["f"] is None and cs["A1"]["t"] == "inlineStr"  # text that looks like a formula stays text
    assert cs["B1"]["v"] == "ab"  # control characters that break XML are dropped
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert {"[Content_Types].xml", "xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet1.xml"} <= set(
            zf.namelist())


def test_omani_boq_workbook_has_sections_and_live_totals() -> None:
    spec, boq = parsed(omani_boq("split"), "boq")
    data = document_to_xlsx(spec, boq)
    cs = cells(data)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        styles = zf.read("xl/styles.xml").decode()
        workbook = zf.read("xl/workbook.xml").decode()
    assert 'formatCode="#,##0.000"' in styles  # rials keep their 3 decimals
    assert 'fullCalcOnLoad="1"' in workbook and "_xlnm.Print_Titles" in workbook

    sec_a = find(cs, "SECTION A - EARTHWORKS")
    total_a = find(cs, "Total for SECTION A - EARTHWORKS")
    amount = cs[f"F{row_of(total_a)}"]
    assert amount["f"] == f"SUBTOTAL(9,F{row_of(sec_a) + 1}:F{row_of(total_a) - 1})"
    assert float(amount["v"]) == 4010.25

    grand = cs[f"F{row_of(find(cs, 'Total of all lines'))}"]
    assert grand["f"].startswith("SUBTOTAL(9,") and float(grand["v"]) == 42995.25
    diff = cs[f"F{row_of(find(cs, 'Difference: printed minus lines'))}"]
    assert float(diff["v"]) == 0

    a1 = row_of(find(cs, "A1"))
    assert float(cs[f"F{a1}"]["v"]) == 2323.75 and cs[f"F{a1}"]["f"] is None  # printed amount kept as a value
    assert cs[f"G{a1}"]["f"] == f"D{a1}*E{a1}" and cs[f"H{a1}"]["f"] == f"F{a1}-G{a1}"


def test_unpriced_bill_fills_amounts_as_rates_are_typed() -> None:
    doc = {"currency": "OMR", "items": [
        {"item_code": "1", "description": "Plaster to walls", "unit": "m2", "qty": 420},
        {"item_code": "2", "description": "Paint to walls", "unit": "m2", "qty": 420, "rate": 1.25},
    ]}
    spec = SCHEMAS["boq"]
    cs = cells(document_to_xlsx(spec, spec.root_model.model_validate(doc)))
    r1, r2 = row_of(find(cs, "1")), row_of(find(cs, "2"))
    assert cs[f"F{r1}"]["f"] == f'IF(E{r1}="","",D{r1}*E{r1})' and not cs[f"F{r1}"]["v"]
    assert cs[f"F{r2}"]["f"] == f'IF(E{r2}="","",D{r2}*E{r2})' and float(cs[f"F{r2}"]["v"]) == 525


def test_mismatched_line_is_highlighted() -> None:
    doc = {"currency": "AED", "items": [
        {"item_code": "1", "description": "Good line", "qty": 10, "rate": 5, "amount": 50},
        {"item_code": "2", "description": "Bad line", "qty": 10, "rate": 5, "amount": 80},
    ]}
    spec = SCHEMAS["boq"]
    cs = cells(document_to_xlsx(spec, spec.root_model.model_validate(doc)))
    good, bad = row_of(find(cs, "1")), row_of(find(cs, "2"))
    assert cs[f"F{good}"]["s"] != cs[f"F{bad}"]["s"]
    assert float(cs[f"H{bad}"]["v"]) == 30


def test_invoice_workbook_and_details() -> None:
    spec, inv = parsed(omani_vat_invoice(), "invoice")
    data = document_to_xlsx(spec, inv)
    cs = cells(data)
    total = cs[f"I{row_of(find(cs, 'Total of all lines'))}"]
    assert total["f"].startswith("SUM(I") and float(total["v"]) == 3082.5
    details = cells(data, 2)
    assert any(c["v"] == "INV-2026-0412" for c in details.values())
    assert any(c["v"] == "OM1100123456" for c in details.values())


def quote(name: str, prices: dict[str, float], currency: str = "OMR") -> SupplierQuote:
    items = [{"item_code": k, "description": f"Item {k}", "qty": 10, "unit_price": v, "amount": v * 10}
             for k, v in prices.items()]
    return SupplierQuote.model_validate({"supplier": {"name": name}, "currency": currency, "items": items})


def test_comparison_workbook() -> None:
    quotes = [quote("Al Noor", {"C1": 1.65, "R12": 265}), quote("Gulf Steel", {"C1": 1.70, "R12": 258}),
              quote("Al Noor", {"C1": 1.60})]
    data = comparison_to_xlsx(quotes)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        sheets = [n for n in zf.namelist() if n.startswith("xl/worksheets/")]
        workbook = zf.read("xl/workbook.xml").decode()
    assert len(sheets) == 4 and 'name="Al Noor (2)"' in workbook
    cs = cells(data)
    c1 = row_of(find(cs, "C1"))
    lowest = next(c for r, c in cs.items() if row_of(r) == c1 and c["f"] and "MIN(" in c["f"] and "MAX" not in c["f"])
    assert float(lowest["v"]) == 1.6
    # the supplier that left R12 out gets the highest other price for it: 16 + 2650
    same = row_of(find(cs, "Total for the same work, before tax"))
    values = sorted(float(c["v"]) for r, c in cs.items() if row_of(r) == same and c["v"] not in ("", None) and str(c["v"]).replace(".", "").isdigit())
    assert values == [2597, 2666, 2666.5]


@pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice not installed")
def test_spreadsheet_app_opens_and_recalculates(tmp_path: Path) -> None:
    """A real spreadsheet program opens the file and its formulas give the right totals."""
    spec, boq = parsed(omani_boq("split"), "boq")
    src = tmp_path / "boq.xlsx"
    src.write_bytes(document_to_xlsx(spec, boq))
    subprocess.run(["soffice", "--headless", f"-env:UserInstallation=file://{tmp_path}/lo", "--convert-to",
                    "csv", "--outdir", str(tmp_path), str(src)], check=True, capture_output=True, timeout=180)
    rows = list(csv.reader((tmp_path / "boq.csv").read_text(encoding="utf-8", errors="replace").splitlines()))
    by_label = {r[1]: r for r in rows if len(r) > 5}
    assert float(by_label["Total for SECTION A - EARTHWORKS"][5]) == pytest.approx(4010.25)
    assert float(by_label["Total of all lines"][5]) == pytest.approx(42995.25)
    assert float(by_label["Difference: printed minus lines"][5]) == pytest.approx(0)


def test_export_endpoints(services) -> None:
    from fastapi.testclient import TestClient

    from src.main import create_app

    _, boq = parsed(omani_boq("split"), "boq")
    with TestClient(create_app(services)) as client:
        r = client.post("/v1/export/xlsx", json={"schema": "boq", "document": boq.model_dump(mode="json")})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == XLSX and r.content[:2] == b"PK"
        assert "structura-boq.xlsx" in r.headers["content-disposition"]

        bad = client.post("/v1/export/xlsx", json={"schema": "boq", "document": {"items": [{"qty": 1}]}})
        assert bad.status_code in (400, 422) and "validation" in bad.text
        unknown = client.post("/v1/export/xlsx", json={"schema": "drawing", "document": {}})
        assert unknown.status_code in (400, 404, 422) and "boq" in unknown.text

        quotes = [quote("A", {"X": 1}).model_dump(mode="json"), quote("B", {"X": 2}).model_dump(mode="json")]
        cmp = client.post("/v1/export/xlsx/compare", json=quotes)
        assert cmp.status_code == 200 and cmp.headers["content-type"] == XLSX
        assert client.post("/v1/export/xlsx/compare", json=quotes[:1]).status_code in (400, 422)

        page = client.get("/app").text
        assert "/v1/export/xlsx" in page and "/v1/export/xlsx/compare" in page and "/v1/takeoff" in page


def test_batch_workbook_has_summary_and_one_sheet_per_file() -> None:
    from src.exports.xlsx_export import batch_to_xlsx

    spec_b, boq = parsed(omani_boq("split"), "boq")
    spec_i, inv = parsed(omani_vat_invoice(), "invoice")
    q = quote("Gulf Steel", {"C1": 1.7})
    data = batch_to_xlsx([("site-a.pdf", spec_b, boq.model_dump(mode="json")),
                          ("inv-0412.pdf", spec_i, inv.model_dump(mode="json")),
                          ("gulf.pdf", SCHEMAS["quote"], q.model_dump(mode="json"))])
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        sheets = [n for n in zf.namelist() if n.startswith("xl/worksheets/sheet")]
        workbook = zf.read("xl/workbook.xml").decode()
    assert len(sheets) == 4
    assert 'name="Summary"' in workbook and 'name="site-a"' in workbook and 'name="inv-0412"' in workbook
    summary = cells(data, 1)
    assert any(c["v"] == "site-a.pdf" for c in summary.values())
    assert any(c["v"] == "Invoice" for c in summary.values())


def test_batch_export_endpoint(services) -> None:
    from fastapi.testclient import TestClient

    from src.main import create_app

    _, boq = parsed(omani_boq("split"), "boq")
    files = [{"name": "a.pdf", "schema": "boq", "document": boq.model_dump(mode="json")},
             {"name": "b.pdf", "schema": "quote", "document": quote("B", {"X": 2}).model_dump(mode="json")}]
    with TestClient(create_app(services)) as client:
        r = client.post("/v1/export/xlsx/batch", json={"files": files})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == XLSX and r.content[:2] == b"PK"
        assert client.post("/v1/export/xlsx/batch", json={"files": []}).status_code in (400, 422)
        bad = client.post("/v1/export/xlsx/batch", json={"files": [{**files[0], "schema": "takeoff"}]})
        assert bad.status_code in (400, 404, 422)
        assert "/v1/export/xlsx/batch" in client.get("/app").text
