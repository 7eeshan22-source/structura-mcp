"""A generator of varied scanned floor plans with known answers, for measuring the scan reader.

Each seed gives a different plan: room layout, wall thickness and style, door widths, room names
(some rooms unnamed), written areas (some wrong on purpose), furniture, stairs, hatching, grid
lines, dimensions, scale and paper; then a different scan: resolution, blur, faint ink, noise,
tilt and JPEG compression.
"""

from __future__ import annotations

import io
import math
import random
from dataclasses import dataclass, field
from typing import Any

import pymupdf

MM = 72 / 25.4

NAMES = [
    "OFFICE", "STORE", "KITCHEN", "BEDROOM", "LIVING ROOM", "DINING", "MEETING ROOM", "RECEPTION", "LOBBY",
    "PANTRY", "LAUNDRY", "MAJLIS", "PRAYER ROOM", "GUARD ROOM", "SERVER ROOM", "ELECTRICAL ROOM", "WC", "BATH",
    "MASTER BEDROOM", "STUDY", "CORRIDOR", "CLINIC", "WAITING", "MANAGER", "ARCHIVE", "WORKSHOP", "LAB",
    "CLASSROOM", "LIBRARY", "GYM", "CHANGING ROOM", "DRIVER ROOM", "MAID ROOM", "FAMILY HALL", "TOILET",
]
PAPERS = {"A3": (420, 297), "A2": (594, 420), "A1": (841, 594)}


@dataclass
class Room:
    x0: float
    y0: float
    x1: float
    y1: float  # interior faces, metres
    name: str | None = None
    stated: float | None = None

    @property
    def area(self) -> float:
        return (self.x1 - self.x0) * (self.y1 - self.y0)


@dataclass
class Plan:
    seed: int
    pdf: bytes
    scale: int
    rooms: list[Room]
    settings: dict[str, Any] = field(default_factory=dict)


def _split(rng: random.Random, rect: tuple[float, float, float, float], depth: int, out: list) -> None:
    x0, y0, x1, y1 = rect
    w, h = x1 - x0, y1 - y0
    if depth == 0 or max(w, h) < 4.2 or (depth < 2 and rng.random() < 0.25):
        out.append(rect)
        return
    if w >= h:
        cut = rng.uniform(x0 + max(1.9, 0.3 * w), x1 - max(1.9, 0.3 * w))
        _split(rng, (x0, y0, cut, y1), depth - 1, out)
        _split(rng, (cut, y0, x1, y1), depth - 1, out)
    else:
        cut = rng.uniform(y0 + max(1.9, 0.3 * h), y1 - max(1.9, 0.3 * h))
        _split(rng, (x0, y0, x1, cut), depth - 1, out)
        _split(rng, (x0, cut, x1, y1), depth - 1, out)


def _shared(a: tuple, b: tuple) -> tuple[str, float, float, float] | None:
    """The edge two cells share: ('v', x, y_from, y_to) or ('h', y, x_from, x_to)."""
    e = 1e-6
    for xa, xb in ((a[2], b[0]), (b[2], a[0])):
        if abs(xa - xb) < e:
            lo, hi = max(a[1], b[1]), min(a[3], b[3])
            if hi - lo > 0.05:
                return ("v", xa, lo, hi)
    for ya, yb in ((a[3], b[1]), (b[3], a[1])):
        if abs(ya - yb) < e:
            lo, hi = max(a[0], b[0]), min(a[2], b[2])
            if hi - lo > 0.05:
                return ("h", ya, lo, hi)
    return None


def make_plan(seed: int, scan: bool = True) -> Plan:
    rng = random.Random(seed)
    scale = rng.choice([50, 100, 100, 100, 200])
    bw = rng.uniform(7, 13) if scale == 50 else rng.uniform(9, 22) if scale == 100 else rng.uniform(18, 40)
    bh = rng.uniform(6, 9) if scale == 50 else rng.uniform(7, 15) if scale == 100 else rng.uniform(12, 26)
    cells: list = []
    _split(rng, (0.0, 0.0, bw, bh), rng.choice([2, 3, 3, 4]), cells)
    t_in = rng.choice([0.1, 0.15, 0.2, 0.2])
    t_out = rng.choice([0.2, 0.25, 0.3])
    style = rng.choice(["solid", "solid", "double", "grey"])
    need_mm = (max(bw, bh) + 4) * 1000 / scale + 60
    paper = next(p for p, (lw, _) in PAPERS.items() if lw >= need_mm) if need_mm <= 841 else "A1"
    pw, ph = PAPERS[paper]
    doc = pymupdf.open()
    page = doc.new_page(width=pw * MM, height=ph * MM)
    k = 1000 / scale * MM  # points per metre
    ox, oy = 35 * MM + 1.5 * k, 35 * MM + 1.5 * k

    def P(x: float, y: float) -> pymupdf.Point:
        return pymupdf.Point(ox + x * k, oy + y * k)

    def wall(x0: float, y0: float, x1: float, y1: float) -> None:
        r = pymupdf.Rect(P(x0, y0), P(x1, y1))
        if style == "solid":
            page.draw_rect(r, color=None, fill=(0, 0, 0))
        elif style == "grey":
            page.draw_rect(r, color=(0, 0, 0), fill=(0.55, 0.55, 0.55), width=0.3)
        else:
            page.draw_rect(r, color=(0, 0, 0), width=0.35)

    def thin(a: pymupdf.Point, b: pymupdf.Point, width: float = 0.18, dashes: str | None = None) -> None:
        page.draw_line(a, b, color=(0, 0, 0), width=width, dashes=dashes)

    # Outer walls, outside the building line, with a front door.
    door_side = rng.choice(["top", "bottom"])
    dx = rng.uniform(1, bw - 2)
    dw = rng.uniform(0.9, 1.4)
    for side, (x0, y0, x1, y1) in {"top": (-t_out, -t_out, bw + t_out, 0), "bottom": (-t_out, bh, bw + t_out, bh + t_out),
                                   "left": (-t_out, 0, 0, bh), "right": (bw, 0, bw + t_out, bh)}.items():
        if side == door_side:
            wall(x0, y0, dx, y1)
            wall(dx + dw, y0, x1, y1)
        else:
            wall(x0, y0, x1, y1)

    # Inner walls with doors: every room reachable, plus some extra doors.
    pairs = [(i, j, s) for i in range(len(cells)) for j in range(i + 1, len(cells)) if (s := _shared(cells[i], cells[j]))]
    rng.shuffle(pairs)
    parent = list(range(len(cells)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    h = t_in / 2
    for i, j, (kind, at, lo, hi) in pairs:
        joined = find(i) != find(j)
        door = None
        width = rng.uniform(0.75, 1.1)
        if (joined or rng.random() < 0.25) and hi - lo > width + 0.5:
            start = rng.uniform(lo + 0.2, hi - 0.2 - width)
            door = (start, start + width)
            parent[find(i)] = find(j)
        spans = [(lo - h, hi + h)] if door is None else [(lo - h, door[0]), (door[1], hi + h)]
        for a, b in spans:
            if b - a <= 0:
                continue
            if kind == "v":
                wall(at - h, a, at + h, b)
            else:
                wall(a, at - h, b, at + h)
        if door:  # swing and leaf, thin
            hinge = (at, door[0]) if kind == "v" else (door[0], at)
            r = (door[1] - door[0]) * k
            c = P(*hinge)
            sweep = rng.choice([0, 90, 180, 270])
            pts = [pymupdf.Point(c.x + r * math.cos(math.radians(sweep + a)), c.y + r * math.sin(math.radians(sweep + a)))
                   for a in range(0, 91, 10)]
            page.draw_polyline(pts, color=(0, 0, 0), width=0.15)
            thin(c, pts[-1], 0.25)

    # Rooms: interior faces, names, written areas, furniture.
    rooms: list[Room] = []
    names = rng.sample(NAMES, k=min(len(NAMES), len(cells)))
    for n, (x0, y0, x1, y1) in enumerate(cells):
        room = Room(x0 + (h if x0 > 0 else 0), y0 + (h if y0 > 0 else 0),
                    x1 - (h if x1 < bw - 1e-6 else 0), y1 - (h if y1 < bh - 1e-6 else 0))
        rooms.append(room)
        cx, cy = (room.x0 + room.x1) / 2, (room.y0 + room.y1) / 2
        if rng.random() < 0.12:
            continue  # unnamed (a shaft, a void): must not be reported
        name = names[n]
        size = rng.choice([8, 9, 10, 11, 12])
        room_w_pt = (room.x1 - room.x0) * k
        while size > 6 and pymupdf.get_text_length(name, fontsize=size) > 0.8 * room_w_pt:
            size -= 1
        if pymupdf.get_text_length(name, fontsize=size) > 0.85 * room_w_pt or (room.y1 - room.y0) * k < 3.5 * size:
            continue
        room.name = name
        # Keep the label clear of the furniture drawn below.
        tw = pymupdf.get_text_length(name, fontsize=size)
        lx, ly = P(cx, cy).x - tw / 2, P(cx, cy).y
        page.insert_text((lx, ly), name, fontsize=size)
        if rng.random() < 0.45:
            stated = round(room.area, 2) if rng.random() < 0.8 else round(room.area * rng.uniform(1.15, 1.4), 2)
            room.stated = stated
            page.insert_text((lx, ly + size * 1.4), f"{stated:.2f} m2", fontsize=max(6, size - 2))
        # Furniture in a corner away from the label.
        fx, fy = room.x0 + 0.3, room.y0 + 0.3
        fw, fh = min(1.6, (room.x1 - room.x0) * 0.3), min(0.8, (room.y1 - room.y0) * 0.25)
        what = rng.random()
        if what < 0.3:
            page.draw_rect(pymupdf.Rect(P(fx, fy), P(fx + fw, fy + fh)), color=(0, 0, 0), width=0.18)
        elif what < 0.45:
            page.draw_circle(P(fx + 0.4, fy + 0.4), 0.35 * k, color=(0, 0, 0), width=0.18)
        elif what < 0.6:  # stairs: close-set treads
            for i in range(int(fw / 0.25) + 1):
                thin(P(fx + i * 0.25, fy), P(fx + i * 0.25, fy + max(fh, 0.6)))
        elif what < 0.7:  # tiled wet area hatching
            for i in range(12):
                thin(P(fx + i * 0.1, fy), P(fx + i * 0.1 + 0.3, fy + 0.3), 0.1)

    # Structural grid (thin dash-dot lines through the building) with bubbles.
    if rng.random() < 0.5:
        for i, gx in enumerate(sorted(rng.sample([c[0] for c in cells if c[0] > 0] or [bw / 2], k=1)) + [0.0, bw]):
            a, b = P(gx, -1.2), P(gx, bh + 1.2)
            thin(a, b, 0.12, "[6 2 1 2] 0")
            page.draw_circle(pymupdf.Point(a.x, a.y - 2.5 * MM), 2.5 * MM, color=(0, 0, 0), width=0.2)
            page.insert_text((a.x - 1.2 * MM, a.y - 1.6 * MM), str(i + 1), fontsize=7)
    # Overall dimension below the building.
    dy = bh + t_out + 0.8
    thin(P(0, dy), P(bw, dy), 0.15)
    for x in (0, bw):
        thin(P(x - 0.15, dy + 0.15), P(x + 0.15, dy - 0.15), 0.3)
    page.insert_text((P(bw / 2, dy).x - 8, P(bw / 2, dy).y - 3), f"{round(bw * 1000)}", fontsize=7)

    # Title block.
    scale_text = rng.choice([f"SCALE 1:{scale}", f"Scale: 1:{scale}", f"SCALE 1:{scale} @ {paper}", f"1:{scale}"])
    tb = pymupdf.Rect(page.rect.width - 160 * MM, page.rect.height - 42 * MM, page.rect.width - 10 * MM, page.rect.height - 10 * MM)
    page.draw_rect(tb, color=(0, 0, 0), width=0.5)
    for i, text in enumerate([f"PROJECT Villa {seed}, Seeb", f"DRAWING NO A-{100 + seed % 50}", scale_text, "DATE 08/12/2026"]):
        row = pymupdf.Rect(tb.x0, tb.y0 + i * 8 * MM, tb.x1, tb.y0 + (i + 1) * 8 * MM)
        page.draw_rect(row, color=(0, 0, 0), width=0.3)
        page.insert_text((row.x0 + 4, row.y1 - 7), text, fontsize=9)
    page.draw_rect(pymupdf.Rect(10 * MM, 10 * MM, page.rect.width - 10 * MM, page.rect.height - 10 * MM), color=(0, 0, 0), width=0.7)

    settings = {"scale": scale, "paper": paper, "walls": style, "t_in": t_in, "rooms": len(cells)}
    if not scan:
        data = doc.tobytes()
        return Plan(seed, data, scale, rooms, settings)
    data = scan_page(doc, rng, settings)
    return Plan(seed, data, scale, rooms, settings)


def scan_page(src: pymupdf.Document, rng: random.Random, settings: dict[str, Any]) -> bytes:
    """Print-and-scan the first page: resolution, blur, faint ink, noise, tilt, JPEG."""
    import cv2
    import numpy as np

    page = src[0]
    long_in = max(page.rect.width, page.rect.height) / 72
    dpi = rng.choice([150, 200, 200, 300])
    dpi = min(dpi, int(9000 / long_in))
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, : pix.width].astype(np.float32)
    skew = rng.uniform(-2.5, 2.5) if rng.random() < 0.7 else 0.0
    if skew:
        hh, ww = img.shape
        img = cv2.warpAffine(img, cv2.getRotationMatrix2D((ww / 2, hh / 2), skew, 1.0), (ww, hh), borderValue=255)
    if rng.random() < 0.5:
        img = cv2.GaussianBlur(img, (3, 3), 0)
    faint = rng.uniform(0, 0.45) if rng.random() < 0.4 else 0.0  # grey ink from a light print
    img = img * (1 - faint) + 255 * faint
    noise = rng.uniform(3, 18)
    nprng = np.random.default_rng(rng.randrange(1 << 30))
    img = np.clip(img + 10 + nprng.normal(0, noise, img.shape), 0, 255).astype(np.uint8)
    quality = rng.choice([60, 75, 90])
    ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    assert ok
    settings.update({"dpi": dpi, "skew": round(skew, 2), "faint": round(faint, 2), "noise": round(noise, 1), "jpeg": quality})
    doc = pymupdf.open()
    out = doc.new_page(width=page.rect.width, height=page.rect.height)
    out.insert_image(out.rect, stream=jpg.tobytes())
    buf = io.BytesIO()
    doc.save(buf, deflate=True)
    return buf.getvalue()


def score(plan: Plan, page: dict[str, Any], k_pt_per_m: float | None = None) -> dict[str, Any]:
    """Compare a takeoff page with the plan's truth."""
    from difflib import SequenceMatcher

    scale_ok = page.get("scale_ratio") is not None and abs(page["scale_ratio"] - plan.scale) < 0.5
    named = [r for r in plan.rooms if r.name]
    reported = page.get("rooms", [])
    paper = PAPERS[plan.settings["paper"]]
    k = 1000 / plan.scale * MM
    ox, oy = 35 * MM + 1.5 * k, 35 * MM + 1.5 * k
    found, wrong = [], []
    for rep in reported:
        pts = rep.get("outline_pt") or []
        if not pts:
            wrong.append(rep)
            continue
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        mx, my = (cx - ox) / k, (cy - oy) / k
        truth = next((r for r in plan.rooms if r.x0 - 0.2 <= mx <= r.x1 + 0.2 and r.y0 - 0.2 <= my <= r.y1 + 0.2), None)
        if truth is None or truth.name is None:
            wrong.append(rep)
            continue
        name_ok = SequenceMatcher(None, rep["name"].upper(), truth.name).ratio() >= 0.8
        err = (rep.get("area_m2", 0) - truth.area) / truth.area if "area_m2" in rep else None
        found.append({"truth": truth.name, "read": rep["name"], "name_ok": name_ok, "err": err,
                      "confidence": rep.get("confidence"), "area": truth.area})
    del paper
    return {"seed": plan.seed, "settings": plan.settings, "scale_ok": scale_ok, "named": len(named),
            "found": found, "wrong": [r.get("name") for r in wrong]}
