"""Quantity takeoff from vector (CAD-exported) drawing PDFs.

Reads the lines and shapes inside each page and measures them at the drawing's scale:

* **Scale**: read from the title block ("SCALE 1:100", "1:50 @ A1", 1/4" = 1'-0"), corrected
  when the sheet was printed on a smaller paper than stated, or given by the caller.
* **Lengths**: every stroked line, grouped by CAD layer, colour, line weight and dash style
  (walls, pipes, cable runs, kerbs).
* **Areas**: filled regions grouped by layer and fill colour (the colour-coded areas estimators
  draw), and closed outlines grouped by layer and colour.
* **Rooms**: closed outlines with a name written inside, with their area and perimeter, and a
  check against any area figure printed in the room ("12.5 m²").
* **Counts**: repeated symbols (fittings, lights, sockets, columns) found by identical shape,
  and tags such as door and window marks (D1, W02).

Scanned drawings have no vectors; they are reported as such.
"""

from __future__ import annotations

import math
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import pymupdf

PT_TO_M = 0.0254 / 72  # one PDF point on paper, in metres
FT = 0.3048

Pt = tuple[float, float]

# ISO paper long sides in mm, for "1:100 @ A1" printed on another size.
ISO_LONG_MM = {"A0": 1189, "A1": 841, "A2": 594, "A3": 420, "A4": 297}

TITLE_WORDS = {
    "project", "drawing", "drawing no", "drawing title", "title", "scale", "date", "client", "consultant",
    "contractor", "rev", "revision", "drawn", "drawn by", "checked", "checked by", "approved", "sheet", "notes",
    "north", "key plan", "legend", "status", "job no", "project no", "owner", "architect", "engineer",
    "stamp", "description", "issued for", "for construction", "for approval", "general notes",
}
TAG = re.compile(r"^[A-Z]{1,3}-?\d{1,3}[A-Z]?$")
AREA_TEXT = re.compile(r"(\d{1,5}(?:[.,]\d{1,2})?)\s*(?:m2|m²|m\^2|sq\.?\s?m|sqm)\b", re.I)


# ---------------------------------------------------------------------------
# Scale
# ---------------------------------------------------------------------------
@dataclass
class Scale:
    ratio: float  # real length / paper length
    label: str
    imperial: bool = False
    source: str = "drawing"

    @property
    def m_per_pt(self) -> float:
        return self.ratio * PT_TO_M


_RATIO = re.compile(r"(?<![\d.])1\s*:\s*(\d{1,5}(?:\.\d+)?)(?![\d.])")
_SCALE_WORD = re.compile(r"\bscale\b|\bsc\.?\s*[:=]", re.I)
_ARCH = re.compile(r"(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)\s*(?:\"|''|in\b)\s*=\s*1\s*(?:'|ft\b)\s*-?\s*(?:0\s*(?:\"|'')?)?")
_ENG = re.compile(r"(?<![\d/])1\s*(?:\"|''|in\b)\s*=\s*(\d{1,4})\s*(?:'|ft\b)(?!\s*-?\s*\d)")
_AT_PAPER = re.compile(r"@\s*(A[0-4])\b", re.I)
_NTS = re.compile(r"\bN\.?\s?T\.?\s?S\.?\b|not\s+to\s+scale", re.I)


def _inches(text: str) -> float:
    text = text.strip()
    whole = 0.0
    if " " in text:
        w, text = text.split(None, 1)
        whole = float(w)
    if "/" in text:
        a, b = text.split("/")
        return whole + float(a) / float(b)
    return whole + float(text)


def parse_scale(text: str) -> Scale | None:
    """Parse one scale expression: '1:100', '1/4" = 1\'-0"', '1" = 20\'', or a bare '100'."""
    t = text.strip()
    if m := _ARCH.search(t):
        inches = _inches(m.group(1))
        if inches > 0:
            return Scale(12 / inches, m.group(0).strip(), imperial=True)
    if m := _ENG.search(t):
        return Scale(12 * float(m.group(1)), m.group(0).strip(), imperial=True)
    if m := _RATIO.search(t):
        ratio = float(m.group(1))
        if ratio > 0:
            return Scale(ratio, f"1:{m.group(1)}")
    if re.fullmatch(r"\d{1,5}(?:\.\d+)?", t) and float(t) > 0:
        return Scale(float(t), f"1:{t}")
    return None


def find_scale(page_text: str, page_long_mm: float) -> tuple[Scale | None, list[str]]:
    """Choose the sheet's scale from its text. Returns the scale and any notes about the choice."""
    notes: list[str] = []
    found: list[tuple[bool, Scale, str]] = []  # (near the word "scale", scale, line)
    for line in page_text.splitlines():
        for pattern in (_ARCH, _ENG, _RATIO):
            for m in pattern.finditer(line):
                s = parse_scale(m.group(0))
                if s is None or not (1 <= s.ratio <= 20000):
                    continue
                if pattern is _RATIO and re.search(r"\d\s*:\s*\d+\s*:\s*\d", line):
                    continue  # times like 10:30:00
                found.append((bool(_SCALE_WORD.search(line)), s, line))
    if not found:
        if _NTS.search(page_text):
            notes.append("The drawing says it is not to scale, so measurements are in paper millimetres.")
        return None, notes
    labelled = [f for f in found if f[0]] or found
    counts = Counter(s.label for _, s, _ in labelled)
    label = counts.most_common(1)[0][0]
    near, chosen, line = next(f for f in labelled if f[1].label == label)
    others = sorted({s.label for _, s, _ in found} - {label})
    if others:
        notes.append(f"The sheet shows more than one scale ({', '.join([label, *others])}); "
                     f"{label} was used. Details at other scales will measure wrongly.")
    if at := _AT_PAPER.search(line):
        nominal = ISO_LONG_MM[at.group(1).upper()]
        factor = nominal / page_long_mm
        if abs(factor - 1) > 0.08:
            chosen = Scale(chosen.ratio * factor, f"{chosen.label} @ {at.group(1).upper()}", chosen.imperial)
            notes.append(f"The scale is stated for {at.group(1).upper()} paper but this sheet is smaller or larger, "
                         f"so it was adjusted to 1:{chosen.ratio:g}.")
    chosen.source = "title block" if near else "drawing text"
    return chosen, notes


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------
@dataclass
class Poly:
    pts: list[Pt]
    closed: bool

    def length(self) -> float:
        n = len(self.pts)
        total = sum(math.dist(self.pts[i], self.pts[i + 1]) for i in range(n - 1))
        if self.closed and n > 2:
            total += math.dist(self.pts[-1], self.pts[0])
        return total

    def area(self) -> float:
        p = self.pts
        if len(p) < 3:
            return 0.0
        return abs(sum(p[i][0] * p[i - 1][1] - p[i - 1][0] * p[i][1] for i in range(len(p)))) / 2

    def contains(self, pt: Pt) -> bool:
        x, y = pt
        inside = False
        p = self.pts
        j = len(p) - 1
        for i in range(len(p)):
            (xi, yi), (xj, yj) = p[i], p[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
                inside = not inside
            j = i
        return inside

    def bbox(self) -> tuple[float, float, float, float]:
        xs, ys = [q[0] for q in self.pts], [q[1] for q in self.pts]
        return min(xs), min(ys), max(xs), max(ys)


@dataclass
class Shape:
    polys: list[Poly]
    stroke: str | None
    fill: str | None
    width: float
    dashed: bool
    layer: str
    bbox: tuple[float, float, float, float]

    @property
    def size(self) -> float:
        x0, y0, x1, y1 = self.bbox
        return max(x1 - x0, y1 - y0)


def _hex(color: Any) -> str | None:
    if not color:
        return None
    return "#" + "".join(f"{round(max(0.0, min(1.0, c)) * 255):02X}" for c in color[:3])


def _bezier(p0: Pt, p1: Pt, p2: Pt, p3: Pt, steps: int = 12) -> list[Pt]:
    out = []
    for i in range(1, steps + 1):
        t = i / steps
        a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3
        out.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return out


def _xy(p: Any) -> Pt:
    return (float(p.x), float(p.y))


def shapes_from_page(page: pymupdf.Page) -> list[Shape]:
    shapes: list[Shape] = []
    for d in page.get_drawings():
        polys: list[Poly] = []
        current: list[Pt] = []

        def flush(closed: bool = False, polys: list[Poly] = polys) -> None:
            nonlocal current
            if len(current) >= 2:
                ends_meet = math.dist(current[0], current[-1]) < 0.05
                is_closed = closed or (len(current) >= 4 and ends_meet)
                polys.append(Poly(current[:-1] if is_closed and ends_meet else current, is_closed))
            current = []

        for item in d["items"]:
            kind = item[0]
            if kind == "re":
                flush()
                r = item[1]
                polys.append(Poly([(r.x0, r.y0), (r.x1, r.y0), (r.x1, r.y1), (r.x0, r.y1)], True))
            elif kind == "qu":
                flush()
                q = item[1]
                polys.append(Poly([_xy(q.ul), _xy(q.ur), _xy(q.lr), _xy(q.ll)], True))
            elif kind in ("l", "c"):
                start = _xy(item[1])
                if not current or math.dist(current[-1], start) > 0.05:
                    flush()
                    current = [start]
                if kind == "l":
                    current.append(_xy(item[2]))
                else:
                    current.extend(_bezier(start, _xy(item[2]), _xy(item[3]), _xy(item[4])))
        flush(bool(d.get("closePath")))
        if not polys:
            continue
        fill = _hex(d.get("fill")) if "f" in (d.get("type") or "") else None
        if fill:  # a fill always closes its outline
            polys = [Poly(p.pts, True) if len(p.pts) >= 3 else p for p in polys]
        stroke = _hex(d.get("color")) if "s" in (d.get("type") or "") else None
        r = d.get("rect")
        shapes.append(Shape(
            polys=polys, stroke=stroke, fill=fill, width=round(float(d.get("width") or 0), 2),
            dashed=bool(re.search(r"\d", str(d.get("dashes") or "").split("]")[0])),
            layer=str(d.get("layer") or ""),
            bbox=(float(r.x0), float(r.y0), float(r.x1), float(r.y1)) if r is not None else polys[0].bbox(),
        ))
    return shapes


# ---------------------------------------------------------------------------
# Measuring
# ---------------------------------------------------------------------------
@dataclass
class PageTakeoff:
    page: int
    paper: str
    scale: Scale | None
    notes: list[str] = field(default_factory=list)
    lengths: list[dict[str, Any]] = field(default_factory=list)
    areas: list[dict[str, Any]] = field(default_factory=list)
    rooms: list[dict[str, Any]] = field(default_factory=list)
    counts: list[dict[str, Any]] = field(default_factory=list)
    tags: list[dict[str, Any]] = field(default_factory=list)
    method: str = "vector"


def paper_name(w_pt: float, h_pt: float) -> str:
    long_mm, short_mm = max(w_pt, h_pt) * 25.4 / 72, min(w_pt, h_pt) * 25.4 / 72
    for name, long_side in ISO_LONG_MM.items():
        if abs(long_mm - long_side) < 6:
            return f"{name} ({round(long_mm)} x {round(short_mm)} mm)"
    return f"{round(long_mm)} x {round(short_mm)} mm"


def _area_of(shape: Shape) -> float:
    """Area of a shape's closed outlines, with holes (outlines inside a bigger one) taken out."""
    closed = sorted((p for p in shape.polys if p.closed and len(p.pts) >= 3), key=Poly.area, reverse=True)
    total = 0.0
    for i, p in enumerate(closed):
        cx = sum(q[0] for q in p.pts) / len(p.pts)
        cy = sum(q[1] for q in p.pts) / len(p.pts)
        depth = sum(1 for bigger in closed[:i] if bigger.contains((cx, cy)))
        total += -p.area() if depth % 2 else p.area()
    return max(total, 0.0)


def _group_name(layer: str, color: str | None, extra: str = "") -> str:
    parts = [f"layer {layer}" if layer else "", color or "", extra]
    return ", ".join(x for x in parts if x) or "unstyled"


class Measurer:
    def __init__(self, scale: Scale | None, page_area: float) -> None:
        self.scale = scale
        self.page_area = page_area
        # Without a scale, report paper millimetres.
        self.k = scale.m_per_pt if scale else 25.4 / 72
        self.unit_len = "m" if scale else "mm (paper)"
        self.unit_area = "m2" if scale else "mm2 (paper)"

    def length(self, pt: float) -> float:
        return round(pt * self.k, 3)

    def area(self, pt2: float) -> float:
        return round(pt2 * self.k * self.k, 3)

    def imperial(self, out: dict[str, Any], length_key: str | None = None, area_key: str | None = None) -> None:
        if not (self.scale and self.scale.imperial):
            return
        if length_key:
            out[length_key.replace("_m", "_ft")] = round(out[length_key] / FT, 2)
        if area_key:
            out[area_key.replace("_m2", "_ft2")] = round(out[area_key] / (FT * FT), 2)


def measure_lengths(shapes: list[Shape], m: Measurer) -> list[dict[str, Any]]:
    groups: dict[tuple, dict[str, Any]] = {}
    for s in shapes:
        if not s.stroke:
            continue
        key = (s.layer, s.stroke, s.width, s.dashed)
        g = groups.setdefault(key, {"group": _group_name(s.layer, s.stroke, f"{s.width:g} pt" + (" dashed" if s.dashed else "")),
                                    "layer": s.layer or None, "color": s.stroke, "line_weight_pt": s.width,
                                    "dashed": s.dashed, "pieces": 0, "_pt": 0.0})
        for p in s.polys:
            g["pieces"] += 1
            g["_pt"] += p.length()
    out = []
    for g in groups.values():
        g["length_m" if m.scale else "length_mm"] = m.length(g.pop("_pt"))
        m.imperial(g, "length_m")
        out.append(g)
    return sorted(out, key=lambda g: -(g.get("length_m") or g.get("length_mm") or 0))


def measure_areas(shapes: list[Shape], m: Measurer) -> list[dict[str, Any]]:
    groups: dict[tuple, dict[str, Any]] = {}
    min_pt2 = 0.05 / (m.k * m.k) if m.scale else 25.0  # ignore specks smaller than 0.05 m2
    for s in shapes:
        if s.fill and s.fill != "#FFFFFF":
            source, color = "fill", s.fill
        elif s.stroke and any(p.closed for p in s.polys):
            source, color = "outline", s.stroke
        else:
            continue
        a = _area_of(s)
        if a < min_pt2 or a > 0.8 * m.page_area:  # specks, and the sheet border / page background
            continue
        key = (source, s.layer, color)
        perim = sum(p.length() for p in s.polys if p.closed)
        g = groups.setdefault(key, {"group": _group_name(s.layer, color, source), "source": source,
                                    "layer": s.layer or None, "color": color, "shapes": 0, "_a": 0.0, "_p": 0.0})
        g["shapes"] += 1
        g["_a"] += a
        g["_p"] += perim
    out = []
    for g in groups.values():
        akey, pkey = ("area_m2", "perimeter_m") if m.scale else ("area_mm2", "perimeter_mm")
        g[akey], g[pkey] = m.area(g.pop("_a")), m.length(g.pop("_p"))
        m.imperial(g, "perimeter_m", "area_m2")
        out.append(g)
    return sorted(out, key=lambda g: (g["source"] != "fill", -(g.get("area_m2") or g.get("area_mm2") or 0)))


def _lines(page: pymupdf.Page) -> list[tuple[str, Pt]]:
    out = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            text = " ".join(s["text"] for s in line["spans"]).strip()
            text = re.sub(r"\s+", " ", text)
            if text:
                x0, y0, x1, y1 = line["bbox"]
                out.append((text, ((x0 + x1) / 2, (y0 + y1) / 2)))
    return out


def _is_title_text(text: str) -> bool:
    low = text.lower().strip(" :.|[]()_-")  # a scan often reads the title block's frame as | or [
    return low in TITLE_WORDS or any(low.startswith(w + " ") for w in
                                     ("scale", "date", "drawing", "project", "rev", "dwg", "sheet", "drawn", "checked"))


SHORT_ROOM_NAMES = {"WC", "W.C", "W.C.", "WC.", "MEP", "IT"}


def _is_room_name(text: str) -> bool:
    if text.upper().strip() in SHORT_ROOM_NAMES:
        return True
    letters = sum(ch.isalpha() for ch in text)
    if letters < 3 or len(text) > 40 or TAG.match(text) or AREA_TEXT.search(text):
        return False
    if text.lower().strip(" :.") in TITLE_WORDS or _RATIO.search(text):
        return False
    return letters >= 0.6 * len(text.replace(" ", ""))


def find_rooms(shapes: list[Shape], lines: list[tuple[str, Pt]], m: Measurer) -> list[dict[str, Any]]:
    min_pt2 = (1.0 / (m.k * m.k)) if m.scale else 400.0
    candidates: list[Poly] = []
    for s in shapes:
        for p in s.polys:
            if not p.closed or len(p.pts) < 3:
                continue
            a = p.area()
            if a < min_pt2 or a > 0.6 * m.page_area:
                continue
            x0, y0, x1, y1 = p.bbox()
            w, h = x1 - x0, y1 - y0
            if min(w, h) <= 0 or max(w, h) / min(w, h) > 6:  # long thin cells are title block rows, not rooms
                continue
            candidates.append(p)
    # Outlines holding title block words ("PROJECT", "SCALE 1:100") are the title block, not rooms.
    title_points = [c for text, c in lines if _is_title_text(text)]
    candidates = [p for p in candidates if not any(p.contains(c) for c in title_points)]
    candidates.sort(key=Poly.area)
    rooms: dict[int, dict[str, Any]] = {}
    for text, centre in lines:
        poly_i = next((i for i, p in enumerate(candidates) if p.contains(centre)), None)
        if poly_i is None:
            continue
        room = rooms.get(poly_i)
        if _is_room_name(text) and room is None:
            p = candidates[poly_i]
            room = {"name": text, "_y": centre[1],
                    "outline_pt": [[round(x, 2), round(y, 2)] for x, y in candidates[poly_i].pts]}
            akey, pkey = ("area_m2", "perimeter_m") if m.scale else ("area_mm2", "perimeter_mm")
            room[akey], room[pkey] = m.area(p.area()), m.length(p.length())
            m.imperial(room, "perimeter_m", "area_m2")
            rooms[poly_i] = room
        elif room is not None and _is_room_name(text) and centre[1] < room["_y"]:
            room["name"], room["_y"] = text, centre[1]  # the topmost name inside a room is its title
    for text, centre in lines:
        if found := AREA_TEXT.search(text):
            poly_i = next((i for i, p in enumerate(candidates) if p.contains(centre)), None)
            if poly_i in rooms and m.scale:
                stated = float(found.group(1).replace(",", "."))
                room = rooms[poly_i]
                room["stated_area_m2"] = stated
                room["area_matches_stated"] = abs(stated - room["area_m2"]) <= max(0.5, 0.03 * stated)
    out = []
    for room in rooms.values():
        room.pop("_y")
        out.append(room)
    return sorted(out, key=lambda r: r["name"])


def _signature(s: Shape) -> tuple:
    x0, y0 = s.bbox[0], s.bbox[1]
    polys = tuple(
        (p.closed, tuple((round((q[0] - x0) * 2) / 2, round((q[1] - y0) * 2) / 2) for q in p.pts)) for p in s.polys
    )
    return (s.layer, s.stroke, s.fill, polys)


def _is_symbol_part(s: Shape) -> bool:
    if not 1.0 <= s.size <= 40.0:
        return False
    segments = sum(max(len(p.pts) - (0 if p.closed else 1), 0) for p in s.polys)
    return segments >= 3  # a lone line is hatching or a tick, not a symbol


def find_symbols(shapes: list[Shape]) -> list[dict[str, Any]]:
    groups: dict[tuple, list[Shape]] = defaultdict(list)
    for s in shapes:
        if _is_symbol_part(s):
            groups[_signature(s)].append(s)
    repeated = [g for g in groups.values() if len(g) >= 2][:400]

    def centre(s: Shape) -> Pt:
        return ((s.bbox[0] + s.bbox[2]) / 2, (s.bbox[1] + s.bbox[3]) / 2)

    def overlaps(a: Shape, b: Shape) -> bool:
        return not (a.bbox[2] < b.bbox[0] - 1 or b.bbox[2] < a.bbox[0] - 1 or
                    a.bbox[3] < b.bbox[1] - 1 or b.bbox[3] < a.bbox[1] - 1)

    # A symbol drawn as several separate paths shows up as several groups with the same
    # count sitting on top of each other: merge those into one symbol.
    parent = list(range(len(repeated)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    by_count: dict[int, list[int]] = defaultdict(list)
    for i, g in enumerate(repeated):
        g.sort(key=centre)
        by_count[len(g)].append(i)
    for idxs in by_count.values():
        for a_i, a in enumerate(idxs):
            for b in idxs[a_i + 1:]:
                if root(a) != root(b) and all(any(overlaps(x, y) for y in repeated[b]) for x in repeated[a]):
                    parent[root(b)] = root(a)
    merged: dict[int, list[list[Shape]]] = defaultdict(list)
    for i, g in enumerate(repeated):
        merged[root(i)].append(g)
    out = []
    for n, parts in enumerate(sorted(merged.values(), key=lambda ps: -len(ps[0])), start=1):
        first = parts[0]
        everything = [s for p in parts for s in p]
        layers = sorted({s.layer for s in everything if s.layer})
        colors = sorted({c for s in everything for c in (s.stroke, s.fill) if c})
        one = [p[0] for p in parts]  # the pieces of the first instance
        size_pt = max(max(s.bbox[2] for s in one) - min(s.bbox[0] for s in one),
                      max(s.bbox[3] for s in one) - min(s.bbox[1] for s in one))
        out.append({
            "symbol": f"S{n}", "count": len(first), "layer": ", ".join(layers) or None,
            "colors": colors, "size_mm_on_paper": round(size_pt * 25.4 / 72, 1),
            "at_pt": [[round(v, 1) for v in centre(s)] for s in first[:1000]],
        })
    return out


def find_tags(page: pymupdf.Page) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    for w in page.get_text("words"):
        token = w[4].strip("()[],.;")
        if TAG.match(token):
            counts[token] += 1
    return [{"tag": t, "count": c} for t, c in sorted(counts.items(), key=lambda kv: (kv[0][0], len(kv[0]), kv[0]))]


def takeoff_page(page: pymupdf.Page, scale: Scale | None = None) -> PageTakeoff:
    if page.rotation:
        page.set_rotation(0)  # measure in the page's own coordinates, where text and lines agree
    w, h = page.rect.width, page.rect.height
    notes: list[str] = []
    if scale is None:
        scale, notes = find_scale(page.get_text(), max(w, h) * 25.4 / 72)
    result = PageTakeoff(page=page.number + 1, paper=paper_name(w, h), scale=scale, notes=notes)
    shapes = shapes_from_page(page)
    if not shapes:
        if page.get_images():
            return _scanned_page(page, result, given_scale=scale)
        result.notes.append("No drawn lines were found on this page.")
        return result
    if scale is None:
        result.notes.append("No scale was found, so sizes are in paper millimetres. Give the scale (e.g. 1:100) "
                            "to get real lengths and areas.")
    m = Measurer(scale, w * h)
    lines = _lines(page)
    result.lengths = measure_lengths(shapes, m)
    result.areas = measure_areas(shapes, m)
    result.rooms = find_rooms(shapes, lines, m)
    result.counts = find_symbols(shapes)
    result.tags = find_tags(page)
    if scale and not result.rooms:
        result.notes.append("No rooms were found: rooms are measured when they're drawn as closed outlines "
                            "with the room name inside.")
    return result


def _scanned_page(page: pymupdf.Page, result: PageTakeoff, given_scale: Scale | None) -> PageTakeoff:
    """A scanned sheet: read it with OpenCV and Tesseract on this server."""
    from src.takeoff import raster

    result.method = "scan"
    if not raster.available():
        result.notes.append("This page is a scanned image with no drawn lines, and scanned reading isn't "
                            "set up on this server.")
        return result
    try:
        angle = raster.skew_angle(page)
        lines = raster.ocr(page, angle)
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        result.notes.append("This page is a scanned image and its text couldn't be read.")
        return result
    scale = given_scale
    if scale is None:
        long_mm = max(page.rect.width, page.rect.height) * 25.4 / 72
        # Prefer a scale read as written; then the title block read again close up; only then
        # a scale pieced together from a misread ('Scale 150' may be 1:50 or 1:150).
        first = [ln.text for ln in lines]
        scale, scale_notes = find_scale("\n".join(first), long_mm)
        if scale is None:
            try:
                closer = raster.ocr_title_block(page, lines, angle)
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                closer = []
            for texts, repair in ((closer, False), (closer, True), (first, True)):
                if texts:
                    scale, scale_notes = find_scale(
                        "\n".join(raster.scale_reading(t) if repair else t for t in texts), long_mm)
                if scale is not None:
                    break
        result.notes = [n for n in result.notes if "scale" not in n.lower()] + scale_notes
        if scale is not None:
            scale.source = "scan"
    result.scale = scale
    result.notes.append("This page is a scanned image, so it was read from the picture. Each room has a "
                        "confidence; check the low ones.")
    if abs(angle) >= 0.3:
        result.notes.append(f"The scan was turned {abs(angle):.1f}° and was straightened before reading.")
    if scale is None:
        result.notes.append("No scale was found, so sizes are in paper millimetres. Give the scale (e.g. 1:100) "
                            "to get real lengths and areas.")
    found = raster.measure(page, lines, scale.m_per_pt if scale else None, bool(scale and scale.imperial),
                           _is_room_name, _is_title_text, AREA_TEXT, TAG, angle)
    result.rooms, result.lengths, result.tags = found.rooms, found.lengths, found.tags
    result.notes += found.notes
    if not result.rooms:
        result.notes.append("No rooms were found on the scan: rooms are found when walls enclose a space with "
                            "its name written inside.")
    return result


def takeoff(doc: pymupdf.Document, scale: str | None = None, pages: list[int] | None = None) -> dict[str, Any]:
    given: Scale | None = None
    if scale:
        given = parse_scale(scale)
        if given is None:
            raise ValueError(f"Couldn't read the scale '{scale}'. Use a form like 1:100 or 1/4\" = 1'-0\".")
        given.source = "given"
    out_pages = []
    for i in range(doc.page_count):
        if pages and i + 1 not in pages:
            continue
        p = takeoff_page(doc[i], given)
        out_pages.append({
            "page": p.page, "paper": p.paper,
            "scale": p.scale.label if p.scale else None,
            "scale_ratio": round(p.scale.ratio, 4) if p.scale else None,
            "scale_source": p.scale.source if p.scale else None,
            "units": ("m" if p.scale else "mm on paper"), "method": p.method,
            "notes": p.notes, "rooms": p.rooms, "areas": p.areas, "lengths": p.lengths,
            "counts": p.counts, "tags": p.tags,
        })
    return {"kind": "drawing_takeoff", "coordinates": "PDF points on the unrotated page, origin top-left",
            "pages": out_pages}
