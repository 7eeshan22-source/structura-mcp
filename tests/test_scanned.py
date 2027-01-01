"""Scanned drawings: read with OpenCV and Tesseract on the server, no paid AI."""

from __future__ import annotations

import pymupdf
import pytest

from src.takeoff import raster
from src.takeoff.vector import takeoff
from tests.takeoff_samples import SCANNED_PLAN_ROOMS, scanned_plan

pytestmark = pytest.mark.skipif(not raster.available(), reason="Tesseract or OpenCV not installed")


def read(pdf: bytes, scale: str | None = None) -> dict:
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        return takeoff(doc, scale=scale)["pages"][0]


def assert_rooms_close(page: dict, tolerance_pct: float, at_least: int = 3) -> None:
    measured = {r["name"].upper(): r for r in page["rooms"]}
    matched = [n for n in SCANNED_PLAN_ROOMS if n in measured]
    assert len(matched) >= at_least, page["rooms"]
    for name in matched:
        truth = SCANNED_PLAN_ROOMS[name]
        assert measured[name]["area_m2"] == pytest.approx(truth, rel=tolerance_pct / 100), name
        assert 0 < measured[name]["confidence"] <= 0.99 and measured[name]["source"] == "scan"
    assert set(measured) <= set(SCANNED_PLAN_ROOMS)  # title block words and tags are not rooms


def test_clean_scan_reads_scale_rooms_and_written_areas() -> None:
    page = read(scanned_plan())
    assert page["method"] == "scan" and page["scale"] == "1:100" and page["scale_source"] == "scan"
    assert_rooms_close(page, 1.5, at_least=4)
    rooms = {r["name"]: r for r in page["rooms"]}
    assert rooms["OFFICE"]["area_matches_stated"] is True and rooms["OFFICE"]["confidence"] >= 0.9
    assert rooms["STORE"]["area_matches_stated"] is False and rooms["STORE"]["confidence"] < 0.6
    assert len(rooms["OFFICE"]["outline_pt"]) >= 4
    walls = page["lengths"][0]
    assert walls["length_m"] == pytest.approx(50.3, rel=0.05) and walls["thickness_m"] == pytest.approx(0.2, abs=0.03)
    assert any(t["tag"] == "D2" for t in page["tags"])


@pytest.mark.parametrize("kw", [
    {"dpi": 150},
    {"noise": 18},
    {"skew_deg": 3},
    {"wall_style": "double"},
    {"dpi": 150, "noise": 15, "skew_deg": 1, "wall_style": "double"},
])
def test_harder_scans_stay_close(kw: dict) -> None:
    assert_rooms_close(read(scanned_plan(**kw)), 4)


def test_tilted_scan_is_straightened_and_outline_lands_on_the_page() -> None:
    page = read(scanned_plan(skew_deg=3))
    assert any("straightened" in n for n in page["notes"])
    office = next(r for r in page["rooms"] if r["name"] == "OFFICE")
    xs = [p[0] for p in office["outline_pt"]]
    # OFFICE sits 40-90 mm from the sheet's left edge (113-255 pt), give or take the tilt.
    assert 90 < min(xs) < 135 and 235 < max(xs) < 275


def test_given_scale_when_the_sheet_has_none() -> None:
    no_scale = read(scanned_plan(scale_text="NOT TO SCALE"))
    assert no_scale["scale"] is None and "area_mm2" in no_scale["rooms"][0]
    assert_rooms_close(read(scanned_plan(scale_text="NOT TO SCALE"), scale="1:100"), 1.5)


def test_marked_up_pdf_of_a_scan() -> None:
    from src.takeoff.markups import overlay

    pdf = scanned_plan()
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        result = takeoff(doc)
    with pymupdf.open(stream=overlay(pdf, result), filetype="pdf") as marked:
        polygons = [a for a in marked[0].annots() if a.type[1] == "Polygon"]
    assert len(polygons) == len(result["pages"][0]["rooms"]) >= 4
