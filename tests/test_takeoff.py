"""Quantity takeoff from vector drawing PDFs: scale, rooms, areas, lengths, counts, tags, billing."""

from __future__ import annotations

import io
import zipfile

import pymupdf
import pytest

from src.takeoff.vector import find_scale, parse_scale, takeoff
from tests.takeoff_samples import plan_1_100, scanned_drawing


def measure(pdf: bytes, scale: str | None = None) -> dict:
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        return takeoff(doc, scale=scale)["pages"][0]


@pytest.mark.parametrize(("text", "ratio", "imperial"), [
    ("1:100", 100, False),
    ("SCALE 1 : 50", 50, False),
    ('1/4" = 1\'-0"', 48, True),
    ('3/16" = 1\'-0"', 64, True),
    ('1 1/2" = 1\'-0"', 8, True),
    ('1" = 20\'', 240, True),
    ("200", 200, False),
])
def test_parse_scale(text: str, ratio: float, imperial: bool) -> None:
    s = parse_scale(text)
    assert s is not None and s.ratio == pytest.approx(ratio) and s.imperial is imperial


def test_scale_choice_prefers_title_block_and_ignores_times() -> None:
    text = "DETAIL A 1:20\nTIME 10:30:00\nSCALE 1:100\nGRID 1:100"
    s, notes = find_scale(text, 420)
    assert s is not None and s.label == "1:100" and s.source == "title block"
    assert any("1:20" in n for n in notes)
    assert find_scale("NOT TO SCALE", 420)[0] is None


def test_plan_rooms_areas_lengths_counts() -> None:
    page = measure(plan_1_100())
    assert page["scale"] == "1:100" and page["paper"].startswith("A3") and page["units"] == "m"

    rooms = {r["name"]: r for r in page["rooms"]}
    assert set(rooms) == {"OFFICE", "STORE", "MAIN HALL"}  # title block labels are not rooms
    assert rooms["OFFICE"]["area_m2"] == pytest.approx(20) and rooms["OFFICE"]["perimeter_m"] == pytest.approx(18)
    assert rooms["OFFICE"]["area_matches_stated"] is True
    assert rooms["STORE"]["area_m2"] == pytest.approx(12) and rooms["STORE"]["area_matches_stated"] is False
    assert rooms["MAIN HALL"]["area_m2"] == pytest.approx(30) and rooms["MAIN HALL"]["perimeter_m"] == pytest.approx(26)

    walls = next(g for g in page["lengths"] if g["layer"] == "A-WALL")
    assert walls["length_m"] == pytest.approx(34) and walls["color"] == "#FF0000" and walls["pieces"] == 4

    tiles = next(g for g in page["areas"] if g["layer"] == "A-FLOR")
    assert tiles["source"] == "fill" and tiles["area_m2"] == pytest.approx(12)

    counts = sorted((c["count"], c["layer"]) for c in page["counts"])
    assert counts == [(4, None), (6, "E-LITE")]  # lights; sockets drawn as two paths each count once

    assert {t["tag"]: t["count"] for t in page["tags"]} == {"D1": 3, "D2": 2, "W01": 1}


def test_scale_for_bigger_paper_is_adjusted() -> None:
    """'1:100 @ A1' printed on A3 is really 1:200 on this sheet."""
    page = measure(plan_1_100("SCALE 1:100 @ A1"))
    assert page["scale_ratio"] == pytest.approx(200, rel=0.01)
    assert any("adjusted" in n for n in page["notes"])
    office = next(r for r in page["rooms"] if r["name"] == "OFFICE")
    assert office["area_m2"] == pytest.approx(80, rel=0.02)  # same paper size, twice the real length


def test_given_scale_wins_and_rotation_is_handled() -> None:
    page = measure(plan_1_100(rotate=90), scale="1:50")
    assert page["scale_source"] == "given" and page["scale"] == "1:50"
    office = next(r for r in page["rooms"] if r["name"] == "OFFICE")
    assert office["area_m2"] == pytest.approx(5)  # 20 m2 at 1:100 is 5 m2 at 1:50


def test_no_scale_gives_paper_sizes() -> None:
    page = measure(plan_1_100(scale_text="NTS"))
    assert page["scale"] is None and page["units"] == "mm on paper"
    office = next(r for r in page["rooms"] if r["name"] == "OFFICE")
    assert office["area_mm2"] == pytest.approx(2000, rel=0.01)  # 50 x 40 mm on paper
    assert any("scale" in n for n in page["notes"])


def test_scanned_drawing_is_reported() -> None:
    page = measure(scanned_drawing())
    assert page["rooms"] == [] and any("scanned" in n for n in page["notes"])


def test_imperial_values_in_feet() -> None:
    page = measure(plan_1_100(), scale='1/8" = 1\'-0"')  # ratio 96
    office = next(r for r in page["rooms"] if r["name"] == "OFFICE")
    assert office["area_ft2"] == pytest.approx(office["area_m2"] / 0.3048 ** 2, rel=1e-3)


def test_takeoff_endpoint_bills_pages_and_exports(services) -> None:
    from fastapi.testclient import TestClient

    from src.main import create_app

    with TestClient(create_app(services)) as client:
        admin = {"X-Admin-Token": "admin-secret"}
        key = client.post("/admin/keys", json={"customer": "dhofar-contracting", "plan": "prepaid", "credits": 5},
                          headers=admin).json()
        auth = {"Authorization": f"Bearer {key['api_key']}"}
        files = {"file": ("plan.pdf", plan_1_100(), "application/pdf")}
        assert client.post("/v1/takeoff", files=files).status_code in (401, 402)

        r = client.post("/v1/takeoff", headers=auth, files=files)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["billing"]["pages_charged"] == 1 and body["billing"]["credit_balance_pages"] == 4
        assert {x["name"] for x in body["pages"][0]["rooms"]} == {"OFFICE", "STORE", "MAIN HALL"}

        bad = client.post("/v1/takeoff", headers=auth, files=files, data={"scale": "big"})
        assert bad.status_code in (400, 422) and "scale" in bad.text
        assert client.post("/v1/takeoff", headers=auth, files=files, data={"pages": "x"}).status_code in (400, 422)

        xl = client.post("/v1/export/xlsx/takeoff", json=body)
        assert xl.status_code == 200 and xl.content[:2] == b"PK"
        with zipfile.ZipFile(io.BytesIO(xl.content)) as zf:
            book = zf.read("xl/workbook.xml").decode()
        for name in ("Sheets", "Rooms", "Areas", "Lengths", "Counts", "Tags"):
            assert f'name="{name}"' in book
        assert client.post("/v1/export/xlsx/takeoff", json={"x": 1}).status_code in (400, 422)
