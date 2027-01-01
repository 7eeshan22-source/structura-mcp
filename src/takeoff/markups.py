"""Markups on drawings: read the ones already in a PDF, and draw a takeoff back onto it.

Reading: Bluebeam, Acrobat and most PDF viewers save markups as PDF annotations. Measurement
markups (area, length, perimeter, count) carry a /Measure dictionary with the calibrated
scale. We list every markup with its subject, author, colour, comment and page, measure the
geometry with that calibration (or the sheet's scale when there is none), and total them by
subject and colour, like a markups list.

Drawing: ``overlay`` adds a takeoff's rooms, symbols and a legend to the PDF as ordinary,
editable annotations, so the estimator can check every quantity on the sheet and move or
delete any of them in their own PDF viewer.
"""

from __future__ import annotations

import math
import re
from typing import Any

import pymupdf

from src.takeoff.vector import FT, Poly, Scale, find_scale, parse_scale, takeoff

AUTHOR = "StructuraMCP"
AREA_TYPES = {"Polygon", "Square", "Circle"}
LENGTH_TYPES = {"PolyLine", "Line"}
_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)"

# Colours for rooms and symbol groups in the overlay, picked to stay readable on white paper.
PALETTE = [(0.12, 0.47, 0.71), (1.0, 0.5, 0.05), (0.17, 0.63, 0.17), (0.84, 0.15, 0.16), (0.58, 0.4, 0.74),
           (0.55, 0.34, 0.29), (0.89, 0.47, 0.76), (0.09, 0.75, 0.81), (0.74, 0.74, 0.13)]


# ---------------------------------------------------------------------------
# Reading markups
# ---------------------------------------------------------------------------
def _resolve(doc: pymupdf.Document, xref: int, key: str) -> str | None:
    kind, value = doc.xref_get_key(xref, key)
    if kind == "null":
        return None
    if kind == "xref":
        return doc.xref_object(int(value.split()[0]), compressed=True)
    return value


def _number_format(source: str, key: str) -> tuple[float, str] | None:
    """First /C factor and /U unit of the number-format array named ``key`` in a Measure dict."""
    m = re.search(rf"/{key}\s*\[\s*<<(.*?)>>", source, re.S)
    if not m:
        return None
    body = m.group(1)
    c = re.search(rf"/C\s*({_NUM})", body)
    u = re.search(r"/U\s*\(([^)]*)\)", body)
    return (float(c.group(1)) if c else 1.0, u.group(1).strip() if u else "")


def measure_calibration(doc: pymupdf.Document, xref: int) -> dict[str, Any] | None:
    """The calibration a viewer stored with a measurement markup, if any."""
    src = _resolve(doc, xref, "Measure")
    if not src or "/X" not in src:
        return None
    x = _number_format(src, "X")
    if x is None:
        return None
    y = _number_format(src, "Y") or x
    d = _number_format(src, "D") or (1.0, x[1])
    a = _number_format(src, "A")
    ratio = re.search(r"/R\s*\(([^)]*)\)", src)
    return {
        "per_pt_x": x[0], "per_pt_y": y[0],
        "length_factor": x[0] * d[0], "length_unit": d[1] or x[1],
        "area_factor": x[0] * y[0] * (a[0] if a else 1.0),
        "area_unit": (a[1] if a and a[1] else f"{x[1]}2" if x[1] else ""),
        "label": ratio.group(1) if ratio else None,
    }


def _ellipse_area(r: pymupdf.Rect) -> float:
    return math.pi * r.width * r.height / 4


def _ellipse_perimeter(r: pymupdf.Rect) -> float:
    a, b = r.width / 2, r.height / 2
    return math.pi * (3 * (a + b) - math.sqrt((3 * a + b) * (a + 3 * b)))


def _geometry(annot: pymupdf.Annot) -> tuple[float | None, float | None]:
    """(length or perimeter in pt, area in pt²) of a markup's shape."""
    kind = annot.type[1]
    border = (annot.border or {}).get("width") or 0
    if kind in ("Polygon", "PolyLine", "Line") and annot.vertices:
        pts = [(float(p[0]), float(p[1])) for p in annot.vertices]
        poly = Poly(pts, closed=kind == "Polygon")
        return poly.length(), (poly.area() if kind == "Polygon" else None)
    if kind in ("Square", "Circle"):
        r = pymupdf.Rect(annot.rect)
        r = pymupdf.Rect(r.x0 + border / 2, r.y0 + border / 2, r.x1 - border / 2, r.y1 - border / 2)
        if kind == "Square":
            return 2 * (r.width + r.height), r.width * r.height
        return _ellipse_perimeter(r), _ellipse_area(r)
    return None, None


def _hex(rgb: Any) -> str | None:
    if not rgb:
        return None
    return "#" + "".join(f"{round(max(0.0, min(1.0, c)) * 255):02X}" for c in rgb[:3])


def read_markups(doc: pymupdf.Document, scale: str | None = None, pages: list[int] | None = None) -> dict[str, Any]:
    given = parse_scale(scale) if scale else None
    if scale and given is None:
        raise ValueError(f"Couldn't read the scale '{scale}'.")
    pages_out = []
    for page in doc:
        if pages and page.number + 1 not in pages:
            continue
        if page.rotation:
            page.set_rotation(0)
        sheet: Scale | None = given
        notes: list[str] = []
        if sheet is None:
            sheet, notes = find_scale(page.get_text(), max(page.rect.width, page.rect.height) * 25.4 / 72)
        markups = []
        for annot in page.annots() or []:
            kind = annot.type[1]
            if kind in ("Link", "Widget", "Popup"):
                continue
            info = annot.info
            if info.get("title") == AUTHOR:
                continue  # our own overlay: not the user's markups
            colors = annot.colors or {}
            item: dict[str, Any] = {
                "type": kind, "subject": info.get("subject") or kind, "author": info.get("title") or None,
                "comment": (info.get("content") or "").strip() or None,
                "color": _hex(colors.get("stroke")), "fill": _hex(colors.get("fill")),
                "at_pt": [round((annot.rect.x0 + annot.rect.x1) / 2, 1), round((annot.rect.y0 + annot.rect.y1) / 2, 1)],
            }
            length_pt, area_pt = _geometry(annot)
            cal = measure_calibration(doc, annot.xref)
            if cal:
                item["calibration"] = cal["label"] or "stored in the markup"
                if length_pt is not None:
                    item["length"] = round(length_pt * cal["length_factor"], 3)
                    item["length_unit"] = cal["length_unit"]
                if area_pt is not None and kind in AREA_TYPES:
                    item["area"] = round(area_pt * cal["area_factor"], 3)
                    item["area_unit"] = cal["area_unit"]
            elif sheet is not None and (length_pt is not None or area_pt is not None):
                k = sheet.m_per_pt
                item["calibration"] = f"sheet scale {sheet.label}"
                if length_pt is not None:
                    item["length"] = round(length_pt * k / (FT if sheet.imperial else 1), 3)
                    item["length_unit"] = "ft" if sheet.imperial else "m"
                if area_pt is not None and kind in AREA_TYPES:
                    item["area"] = round(area_pt * k * k / (FT * FT if sheet.imperial else 1), 3)
                    item["area_unit"] = "ft2" if sheet.imperial else "m2"
            markups.append(item)
        pages_out.append({"page": page.number + 1, "sheet_scale": sheet.label if sheet else None, "notes": notes,
                          "markups": markups, "summary": summarise(markups)})
    return {"kind": "drawing_markups", "pages": pages_out}


def summarise(markups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Totals per subject and colour, the way a markups list groups them."""
    groups: dict[tuple, dict[str, Any]] = {}
    for m in markups:
        key = (m["subject"], m["color"], m.get("length_unit"), m.get("area_unit"))
        g = groups.setdefault(key, {"subject": m["subject"], "color": m["color"], "count": 0})
        g["count"] += 1
        for field, unit in (("length", "length_unit"), ("area", "area_unit")):
            if m.get(field) is not None:
                g[f"total_{field}"] = round(g.get(f"total_{field}", 0) + m[field], 3)
                g[unit] = m[unit]
    return sorted(groups.values(), key=lambda g: (g["subject"].lower(), g["color"] or ""))


# ---------------------------------------------------------------------------
# Drawing a takeoff onto the PDF
# ---------------------------------------------------------------------------
def _fmt(v: float) -> str:
    return f"{v:,.2f}"


def overlay(pdf: bytes, result: dict[str, Any]) -> bytes:
    """Return the PDF with the takeoff's rooms, symbols and a legend added as editable markups."""
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    try:
        for p in result.get("pages") or []:
            if not isinstance(p, dict) or not 1 <= int(p.get("page") or 0) <= doc.page_count:
                continue
            page = doc[int(p["page"]) - 1]
            rotation = page.rotation
            if rotation:
                page.set_rotation(0)  # takeoff coordinates are on the unrotated page
            _draw_page(page, p)
            if rotation:
                page.set_rotation(rotation)
        return doc.tobytes(garbage=1, deflate=True)
    finally:
        doc.close()


def _label(page: pymupdf.Page, at: tuple[float, float], text: str, color: tuple, size: float = 7) -> None:
    width = max(len(line) for line in text.splitlines()) * size * 0.55 + 6
    height = (text.count("\n") + 1) * size * 1.3 + 4
    rect = pymupdf.Rect(at[0] - width / 2, at[1] - height / 2, at[0] + width / 2, at[1] + height / 2)
    a = page.add_freetext_annot(rect, text, fontsize=size, text_color=color, fill_color=(1, 1, 1),
                                align=pymupdf.TEXT_ALIGN_CENTER, opacity=0.9)
    a.set_info(title=AUTHOR, subject="Takeoff label")
    a.update()


def _draw_page(page: pymupdf.Page, p: dict[str, Any]) -> None:
    rooms = p.get("rooms") or []
    if any("area_ft2" in r for r in rooms):
        area_key, unit = "area_ft2", "ft²"
    elif p.get("scale"):
        area_key, unit = "area_m2", "m²"
    else:
        area_key, unit = "area_mm2", "mm² on paper"
    legend: list[str] = [f"StructuraMCP takeoff, scale {p.get('scale') or 'not found'}"]
    for i, room in enumerate(rooms):
        pts = room.get("outline_pt") or []
        if len(pts) < 3:
            continue
        color = PALETTE[i % len(PALETTE)]
        a = page.add_polygon_annot([pymupdf.Point(x, y) for x, y in pts])
        a.set_colors(stroke=color, fill=color)
        a.set_opacity(0.25)
        a.set_border(width=1)
        text = f"{room['name']}: {_fmt(room.get(area_key) or 0)} {unit}"
        if room.get("area_matches_stated") is False:
            text += f" (written {room.get('stated_area_m2')} m²)"
        a.set_info(title=AUTHOR, subject="Room area", content=text)
        a.update()
        cx = sum(x for x, _ in pts) / len(pts)
        cy = sum(y for _, y in pts) / len(pts)
        _label(page, (cx, cy + 12), f"{room['name']}\n{_fmt(room.get(area_key) or 0)} {unit}", color)
        legend.append(text)
    for i, sym in enumerate(p.get("counts") or []):
        color = PALETTE[(i + 3) % len(PALETTE)]
        r = max(4.0, (sym.get("size_mm_on_paper") or 2) * 72 / 25.4 / 2 + 2)
        for n, (x, y) in enumerate(sym.get("at_pt") or [], start=1):
            c = page.add_circle_annot(pymupdf.Rect(x - r, y - r, x + r, y + r))
            c.set_colors(stroke=color)
            c.set_border(width=1)
            c.set_info(title=AUTHOR, subject=f"Count {sym['symbol']}", content=f"{sym['symbol']} #{n}")
            c.update()
        legend.append(f"{sym['symbol']}: {sym['count']} (layer {sym.get('layer') or 'none'})")
    for t in (p.get("tags") or [])[:12]:
        legend.append(f"Tag {t['tag']}: {t['count']}")
    if len(legend) > 1:
        size = 7
        height = len(legend) * size * 1.35 + 8
        width = max(len(line) for line in legend) * size * 0.5 + 10
        rect = pymupdf.Rect(20, 20, 20 + width, 20 + height)
        a = page.add_freetext_annot(rect, "\n".join(legend), fontsize=size, text_color=(0, 0, 0),
                                    fill_color=(1, 1, 0.85), opacity=0.95)
        a.set_info(title=AUTHOR, subject="Takeoff legend")
        a.update()


def overlay_for(pdf: bytes, scale: str | None, pages: list[int] | None, max_pages: int | None) -> tuple[bytes, dict]:
    from src.extractors.deterministic import open_pdf

    with open_pdf(pdf, max_pages) as doc:
        result = takeoff(doc, scale=scale, pages=pages)
    return overlay(pdf, result), result


def markups_to_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """One flat row per markup, for CSV or Excel."""
    rows = []
    for p in result.get("pages") or []:
        for m in p.get("markups") or []:
            rows.append({"page": p.get("page"), "subject": m.get("subject"), "type": m.get("type"),
                         "color": m.get("color"), "length": m.get("length"), "length_unit": m.get("length_unit"),
                         "area": m.get("area"), "area_unit": m.get("area_unit"), "comment": m.get("comment"),
                         "author": m.get("author"), "calibration": m.get("calibration")})
    return rows


