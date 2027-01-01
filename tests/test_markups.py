"""Markups on drawings: reading measured markups, and drawing a takeoff back onto the PDF."""

from __future__ import annotations

import io
import zipfile

import pymupdf
import pytest

from src.takeoff.markups import AUTHOR, read_markups
from tests.takeoff_samples import plan_1_100

# A Bluebeam-style calibration: 1 pt on paper = 0.138889 ft (1" = 10'), lengths in ft, areas in sf.
MEASURE_FT = ("<< /Type /Measure /Subtype /RL /R (1 in = 10 ft) /X [ << /U (ft) /C 0.138889 /D 100 >> ] "
              "/D [ << /U (ft) /C 1 >> ] /A [ << /U (sf) /C 1 >> ] >>")


def marked_up_pdf() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=842, height=595)
    page.insert_text((700, 570), "SCALE 1:100", fontsize=9)
    # Measured area markup, calibrated in feet.
    poly = page.add_polygon_annot([(100, 100), (200, 100), (200, 150), (100, 150)])
    poly.set_colors(stroke=(1, 0, 0), fill=(1, 0, 0))
    poly.set_info(title="Ahmed", subject="Floor tiling", content="Lobby")
    poly.update()
    doc.xref_set_key(poly.xref, "Measure", MEASURE_FT)
    # Two uncalibrated length markups: measured with the sheet scale (1:100).
    for y in (300, 330):
        line = page.add_polyline_annot([(100, y), (100 + 72 / 25.4 * 100, y)])  # 100 mm on paper = 10 m
        line.set_colors(stroke=(0, 0, 1))
        line.set_info(title="Ahmed", subject="Skirting")
        line.update()
    # A count-style markup with no geometry to measure.
    note = page.add_text_annot((400, 400), "Check this door")
    note.set_info(title="Sara", subject="Note")
    note.update()
    data = doc.tobytes()
    doc.close()
    return data


def test_read_calibrated_and_sheet_scale_markups() -> None:
    with pymupdf.open(stream=marked_up_pdf(), filetype="pdf") as doc:
        result = read_markups(doc)
    page = result["pages"][0]
    assert page["sheet_scale"] == "1:100"
    by_subject = {m["subject"]: m for m in page["markups"]}
    tiling = by_subject["Floor tiling"]
    assert tiling["area_unit"] == "sf" and tiling["area"] == pytest.approx(5000 * 0.138889 ** 2, abs=0.01)
    assert tiling["length"] == pytest.approx(300 * 0.138889, abs=0.01) and tiling["length_unit"] == "ft"
    assert tiling["calibration"] == "1 in = 10 ft" and tiling["color"] == "#FF0000"
    assert tiling["author"] == "Ahmed" and tiling["comment"] == "Lobby"
    skirting = [m for m in page["markups"] if m["subject"] == "Skirting"]
    assert [round(m["length"], 2) for m in skirting] == [10.0, 10.0]
    assert all(m["calibration"] == "sheet scale 1:100" for m in skirting)
    summary = {g["subject"]: g for g in page["summary"]}
    assert summary["Skirting"]["count"] == 2 and summary["Skirting"]["total_length"] == pytest.approx(20.0, abs=0.01)
    assert summary["Note"]["count"] == 1 and "total_length" not in summary["Note"]


def test_given_scale_overrides_the_sheet_and_pages_filter() -> None:
    with pymupdf.open(stream=marked_up_pdf(), filetype="pdf") as doc:
        result = read_markups(doc, scale="1:50")
        skirting = [m for m in result["pages"][0]["markups"] if m["subject"] == "Skirting"]
        assert round(skirting[0]["length"], 2) == 5.0
        assert read_markups(doc, pages=[2])["pages"] == []


@pytest.mark.parametrize("rotate", [0, 90])
def test_overlay_draws_rooms_counts_and_legend(rotate: int) -> None:
    from src.takeoff.markups import overlay_for

    pdf = plan_1_100(rotate=rotate)
    annotated, result = overlay_for(pdf, None, None, None)
    rooms = {r["name"]: r for r in result["pages"][0]["rooms"]}
    with pymupdf.open(stream=annotated, filetype="pdf") as doc:
        page = doc[0]
        assert page.rotation == rotate  # the sheet keeps its orientation
        page.set_rotation(0)
        ours = [a for a in page.annots() if a.info.get("title") == AUTHOR]
        polygons = [a for a in ours if a.type[1] == "Polygon"]
        circles = [a for a in ours if a.type[1] == "Circle"]
        legends = [a for a in ours if a.info.get("subject") == "Takeoff legend"]
        assert len(polygons) == len(rooms) == 3
        assert len(circles) == sum(c["count"] for c in result["pages"][0]["counts"])
        assert len(legends) == 1 and "OFFICE: 20.00 m²" in legends[0].info["content"]
        office = next(a for a in polygons if a.info["content"].startswith("OFFICE"))
        got = sorted((round(p[0], 1), round(p[1], 1)) for p in office.vertices)
        want = sorted((round(x, 1), round(y, 1)) for x, y in rooms["OFFICE"]["outline_pt"])
        assert got == want
        store = next(a for a in polygons if a.info["content"].startswith("STORE"))
        assert "written 15.0" in store.info["content"]  # the drawing's own figure is wrong
    with pymupdf.open(stream=annotated, filetype="pdf") as doc:
        assert read_markups(doc)["pages"][0]["markups"] == []  # our overlay isn't read back as user markups


def test_overlay_and_markups_endpoints(services) -> None:
    from fastapi.testclient import TestClient

    from src.main import create_app

    with TestClient(create_app(services)) as client:
        admin = {"X-Admin-Token": "admin-secret"}
        key = client.post("/admin/keys", json={"customer": "muscat-qs", "plan": "prepaid", "credits": 5},
                          headers=admin).json()
        auth = {"Authorization": f"Bearer {key['api_key']}"}
        plan = {"file": ("ground floor.pdf", plan_1_100(), "application/pdf")}

        r = client.post("/v1/takeoff/overlay", headers=auth, files=plan)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "application/pdf" and r.content[:5] == b"%PDF-"
        assert 'filename="ground floor-takeoff.pdf"' in r.headers["content-disposition"]
        assert r.headers["x-pages-charged"] == "1" and r.headers["x-credit-balance-pages"] == "4"
        # The takeoff numbers for the same drawing are now free for 24 hours.
        again = client.post("/v1/takeoff", headers=auth, files=plan).json()
        assert again["billing"]["repeat_within_24h_free"] is True and again["billing"]["pages_charged"] == 0

        m = client.post("/v1/takeoff/markups", headers=auth,
                        files={"file": ("marked.pdf", marked_up_pdf(), "application/pdf")})
        assert m.status_code == 200, m.text
        body = m.json()
        assert body["kind"] == "drawing_markups" and body["billing"]["credit_balance_pages"] == 3
        assert len(body["pages"][0]["markups"]) == 4

        xl = client.post("/v1/export/xlsx/markups", json=body)
        assert xl.status_code == 200 and xl.content[:2] == b"PK"
        with zipfile.ZipFile(io.BytesIO(xl.content)) as zf:
            book = zf.read("xl/workbook.xml").decode()
        assert 'name="Totals"' in book and 'name="Markups"' in book
        assert client.post("/v1/export/xlsx/markups", json={"kind": "drawing_takeoff"}).status_code in (400, 422)
        assert client.post("/v1/takeoff/markups", headers=auth, files=plan, data={"scale": "huge"}).status_code in (400, 422)
