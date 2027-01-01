"""Pictures, Excel, Word and CSV files are turned into PDFs the readers already understand."""

from __future__ import annotations

import io
import zipfile

import pymupdf
import pytest
from fastapi.testclient import TestClient

from src.convert import sniff, to_pdf
from src.errors import AgentError
from src.extractors import deterministic as det

QUOTE_ROWS = [["QUOTATION"], ["Gulf Tiles LLC, Muscat"], ["Quote Ref: Q-901"], [],
              ["S/N", "Description", "Qty", "Unit", "Unit Price", "Total"],
              [1, "Ceramic floor tile 600x600", 850, "m2", 4.2, 3570],
              [2, "Tile adhesive 25kg", 170, "bag", 2.1, 357],
              [3, "Grout 5kg", 60, "bag", 1.5, 90], [], ["", "", "", "", "Total", 4017]]


def xlsx(rows: list[list], name: str = "Quote", extra: dict[str, bytes] | None = None) -> bytes:
    def cell(r: int, c: int, v: object) -> str:
        ref = chr(65 + c) + str(r + 1)
        if isinstance(v, (int, float)):
            return f'<c r="{ref}"><v>{v}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{v}</t></is></c>'

    sheet = "".join(f'<row r="{i + 1}">' + "".join(cell(i, j, v) for j, v in enumerate(r)) + "</row>"
                    for i, r in enumerate(rows))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   f'<sheet name="{name}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
                   '2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="x"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/'
                   f'2006/main"><sheetData>{sheet}</sheetData></worksheet>')
        for path, data in (extra or {}).items():
            z.writestr(path, data)
    return buf.getvalue()


def docx(paragraphs: list[str], table: list[list[str]]) -> bytes:
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    paras = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    rows = "".join("<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>" for c in r) + "</w:tr>"
                   for r in table)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", f"<w:document {w}><w:body>{paras}<w:tbl>{rows}</w:tbl></w:body></w:document>")
    return buf.getvalue()


def png() -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False)
    pix.clear_with(200)
    return pix.tobytes("png")


def test_sniff_knows_each_type() -> None:
    assert sniff(b"%PDF-1.7 ...", "a.pdf") == "pdf"
    assert sniff(png(), "scan.png") == "png"
    assert sniff(xlsx(QUOTE_ROWS), "q.xlsx") == "xlsx"
    assert sniff(docx(["PO"], [["a", "b"]]), None) == "docx"
    assert sniff(b"Item,Qty,Rate\nA,1,2\n", "po.csv") == "csv"
    assert sniff(b"\x00\x01garbage", "x.bin") == "unknown"


def test_excel_quote_reads_without_ai_and_is_repeatable() -> None:
    data = xlsx(QUOTE_ROWS)
    pdf = to_pdf(data, "quote.xlsx")
    assert pdf.startswith(b"%PDF") and pdf == to_pdf(data, "quote.xlsx")  # same bytes, so the cache key is stable
    doc = det.extract(pdf, "quote").document
    items = doc.get("items") or []
    assert len(items) == 3
    assert [round(float(i["qty"])) for i in items] == [850, 170, 60]


def test_word_and_csv_purchase_orders_read() -> None:
    table = [["Item", "Description", "Unit", "Qty", "Rate", "Amount"],
             ["1", "Cement OPC 50kg", "bag", "300", "2.9", "870"],
             ["2", "Steel rebar 16mm", "ton", "4", "260", "1040"]]
    for data, name in ((docx(["PURCHASE ORDER", "Supplier: Al Noor Trading"], table), "po.docx"),
                       ("\n".join(",".join(r) for r in table).encode(), "po.csv")):
        items = det.extract(to_pdf(data, name), "quote").document.get("items") or []
        assert len(items) == 2, name
        assert {round(float(i["qty"])) for i in items} == {300, 4}


def test_picture_becomes_one_page_pdf() -> None:
    pdf = to_pdf(png(), "photo.png")
    with pymupdf.open(stream=pdf, filetype="pdf") as d:
        assert d.page_count == 1
    assert pdf == to_pdf(png(), "photo.png")


@pytest.mark.parametrize("data,name", [
    (b"\x00\x01not a document", "x.bin"),
    (xlsx(QUOTE_ROWS, extra={"xl/sharedStrings.xml": b'<!DOCTYPE x [<!ENTITY e "boom">]><sst/>'}), "evil.xlsx"),
])
def test_bad_or_unsafe_files_are_refused(data: bytes, name: str) -> None:
    with pytest.raises(AgentError):
        to_pdf(data, name)


def test_zip_bomb_is_refused() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", "<workbook/>")
        z.writestr("xl/worksheets/sheet1.xml", "<a>" + " " * (70 * 1024 * 1024) + "</a>")
    with pytest.raises(AgentError):
        to_pdf(buf.getvalue(), "big.xlsx")


def test_upload_an_excel_file_and_see_the_trust_page(services) -> None:
    from src.main import create_app

    with TestClient(create_app(services)) as client:
        admin = {"X-Admin-Token": "admin-secret"}
        key = client.post("/admin/keys", json={"customer": "t", "plan": "prepaid", "credits": 20}, headers=admin).json()
        auth = {"Authorization": f"Bearer {key['api_key']}"}
        resp = client.post("/v1/parse", headers=auth, data={"schema": "quote"},
                           files={"file": ("quote.xlsx", xlsx(QUOTE_ROWS), "application/vnd.openxmlformats-"
                                           "officedocument.spreadsheetml.sheet")})
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["document"]["items"]) == 3
        bad = client.post("/v1/parse", headers=auth, data={"schema": "quote"},
                          files={"file": ("x.bin", b"\x00\x01nope", "application/octet-stream")})
        assert bad.status_code in (400, 422) and "Excel" in bad.text
        trust = client.get("/trust")
        assert trust.status_code == 200 and "not saved" in trust.text
        assert "/trust" in client.get("/llms.txt").text
