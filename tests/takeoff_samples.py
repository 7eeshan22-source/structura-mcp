"""Vector drawing PDFs with known quantities, for the takeoff tests."""

from __future__ import annotations

import pymupdf

MM = 72 / 25.4  # points per paper millimetre


def plan_1_100(scale_text: str = "SCALE 1:100", width_mm: float = 420, height_mm: float = 297,
               rotate: int = 0) -> bytes:
    """A3 ground floor plan at 1:100 (1 m = 10 mm on paper = 28.35 pt)."""
    doc = pymupdf.open()
    page = doc.new_page(width=width_mm * MM, height=height_mm * MM)
    m = 10 * MM * (420 / width_mm) if "@ A3" in scale_text else 10 * MM  # points per real metre
    wall = doc.add_ocg("A-WALL")
    floor = doc.add_ocg("A-FLOR")
    elec = doc.add_ocg("E-LITE")
    ox, oy = 30 * MM, 30 * MM

    def P(x: float, y: float) -> pymupdf.Point:  # real metres -> page point
        return pymupdf.Point(ox + x * m, oy + y * m)

    # Rooms as closed outlines with names inside.
    page.draw_rect(pymupdf.Rect(P(0, 0), P(5, 4)), color=(0, 0, 0), width=0.25)  # OFFICE 5 x 4 = 20 m2
    page.insert_text(P(1.5, 2), "OFFICE", fontsize=9)
    page.insert_text(P(1.5, 2.6), "20.00 m2", fontsize=7)
    page.draw_rect(pymupdf.Rect(P(5, 0), P(8, 4)), color=(0, 0, 0), width=0.25)  # STORE 3 x 4 = 12 m2
    page.insert_text(P(5.8, 2), "STORE", fontsize=9)
    page.insert_text(P(5.8, 2.6), "15.00 m2", fontsize=7)  # wrong on purpose
    hall = [P(0, 4), P(8, 4), P(8, 7), P(3, 7), P(3, 9), P(0, 9)]  # L-shape: 8x3 + 3x2 = 30 m2
    page.draw_polyline(hall + [hall[0]], color=(0, 0, 0), width=0.25, closePath=True)
    page.insert_text(P(1, 6), "MAIN HALL", fontsize=9)

    # Walls on their own layer: 2 x 8 m + 2 x 9 m = 34 m.
    for a, b in ((P(0, 0), P(8, 0)), (P(0, 9), P(8, 9)), (P(0, 0), P(0, 9)), (P(8, 0), P(8, 9))):
        page.draw_line(a, b, color=(1, 0, 0), width=0.7, oc=wall)

    # A filled tiled area: 6 x 2 = 12 m2.
    page.draw_rect(pymupdf.Rect(P(10, 0), P(16, 2)), color=None, fill=(1, 0.8, 0.6), oc=floor)

    # Hatching (lone lines) must not count as symbols.
    for i in range(30):
        page.draw_line(P(10 + i * 0.2, 3), P(10.5 + i * 0.2, 3.5), color=(0.5, 0.5, 0.5), width=0.1)

    # 6 ceiling lights: one path each (circle + cross).
    for x in (1, 2.5, 4, 6, 7, 1.5):
        y = 1 if x != 1.5 else 5.5
        sh = page.new_shape()
        sh.draw_circle(P(x, y), 2.5)
        sh.draw_line(pymupdf.Point(P(x, y).x - 2.5, P(x, y).y), pymupdf.Point(P(x, y).x + 2.5, P(x, y).y))
        sh.draw_line(pymupdf.Point(P(x, y).x, P(x, y).y - 2.5), pymupdf.Point(P(x, y).x, P(x, y).y + 2.5))
        sh.finish(color=(0, 0, 1), width=0.3, oc=elec)
        sh.commit()
    # 4 sockets: two separate paths each (a box, then a triangle inside).
    for x in (0.5, 3, 5.5, 7.5):
        c = P(x, 3.5)
        page.draw_rect(pymupdf.Rect(c.x - 3, c.y - 2, c.x + 3, c.y + 2), color=(0, 0.6, 0), width=0.3)
        page.draw_polyline([pymupdf.Point(c.x - 2, c.y + 1), pymupdf.Point(c.x, c.y - 1),
                            pymupdf.Point(c.x + 2, c.y + 1)], color=(0, 0.6, 0), width=0.3, closePath=True)

    # Door tags.
    for i, tag in enumerate(["D1", "D1", "D1", "D2", "D2", "W01"]):
        page.insert_text(P(0.3 + i * 1.2, 8.3), tag, fontsize=6)

    # Title block with cells and labels that are not rooms.
    tb = pymupdf.Rect(page.rect.width - 190 * MM, page.rect.height - 45 * MM,
                      page.rect.width - 10 * MM, page.rect.height - 10 * MM)
    page.draw_rect(tb, color=(0, 0, 0), width=0.5)
    for i, label in enumerate(["PROJECT", "Warehouse Extension, Sohar", "DRAWING TITLE", "Ground floor plan",
                               scale_text, "DATE 08/12/2026 10:30:00"]):
        row = pymupdf.Rect(tb.x0, tb.y0 + i * 5.8 * MM, tb.x1, tb.y0 + (i + 1) * 5.8 * MM)
        page.draw_rect(row, color=(0, 0, 0), width=0.2)
        page.insert_text((row.x0 + 3, row.y1 - 4), label, fontsize=7)
    # Sheet border.
    page.draw_rect(pymupdf.Rect(10 * MM, 10 * MM, page.rect.width - 10 * MM, page.rect.height - 10 * MM),
                   color=(0, 0, 0), width=0.7)
    if rotate:
        page.set_rotation(rotate)
    data = doc.tobytes()
    doc.close()
    return data


def scanned_drawing() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=420 * MM, height=297 * MM)
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False)
    pix.clear_with(200)
    page.insert_image(page.rect, pixmap=pix)
    data = doc.tobytes()
    doc.close()
    return data


def _plan_with_walls(page: pymupdf.Page, scale_text: str, wall_style: str) -> None:
    """A 1:100 plan with 0.2 m walls, 0.9 m door openings, door swings and furniture lines.

    Rooms between wall faces: OFFICE 5 x 4 = 20 m2, STORE 4.8 x 4 = 19.2 m2,
    MAIN HALL 10 x 3.8 = 38 m2, WC 2 x 1.8 = 3.6 m2 (inside the hall's corner).
    """
    m = 10 * MM
    ox, oy = 40 * MM, 40 * MM

    def R(x0: float, y0: float, x1: float, y1: float) -> pymupdf.Rect:
        return pymupdf.Rect(ox + x0 * m, oy + y0 * m, ox + x1 * m, oy + y1 * m)

    walls = [
        R(-0.2, -0.2, 10.2, 0), R(-0.2, 8, 4, 8.2), R(4.9, 8, 10.2, 8.2),  # top, bottom with front door
        R(-0.2, 0, 0, 8), R(10, 0, 10.2, 8),  # sides
        R(5, 0, 5.2, 1.5), R(5, 2.4, 5.2, 4),  # office / store, door 1.5-2.4
        R(0, 4, 2, 4.2), R(2.9, 4, 7, 4.2), R(7.9, 4, 10, 4.2),  # rooms / hall, doors at 2-2.9 and 7-7.9
        R(7.8, 6, 8, 8), R(8.9, 6, 10, 6.2),  # WC walls: 2.0 x 1.8 inside, door 8-8.9 in its top wall
    ]
    for r in walls:
        if wall_style == "solid":
            page.draw_rect(r, color=None, fill=(0, 0, 0))
        else:  # two thin lines, the usual CAD way
            page.draw_rect(r, color=(0, 0, 0), width=0.35)
    # Door swings and leaves (thin), a desk and shelving (thin): none of these are walls.
    for cx, cy in ((5.1, 1.5), (2, 4.1), (7, 4.1), (4, 8.1), (8, 6.1)):
        page.draw_circle(pymupdf.Point(ox + cx * m, oy + cy * m), 0.9 * m, color=(0, 0, 0), width=0.18)
    page.draw_rect(R(1, 0.5, 2.6, 1.3), color=(0, 0, 0), width=0.18)
    for i in range(5):
        page.draw_line(pymupdf.Point(ox + 6 * m, oy + (0.4 + i * 0.3) * m),
                       pymupdf.Point(ox + 9.5 * m, oy + (0.4 + i * 0.3) * m), color=(0, 0, 0), width=0.18)

    def label(x: float, y: float, text: str, size: float = 11) -> None:
        page.insert_text(pymupdf.Point(ox + x * m, oy + y * m), text, fontsize=size)

    label(1.4, 2.6, "OFFICE")
    label(1.4, 3.3, "20.00 m2", 9)
    label(6.4, 2.6, "STORE")
    label(6.4, 3.3, "25.00 m2", 9)  # wrong on purpose
    label(2.5, 6.3, "MAIN HALL")
    label(8.5, 7.2, "WC", 10)
    for i, tag in enumerate(["D1", "D1", "D2"]):
        label(0.5 + i * 1.5, 5.0, tag, 10)

    tb = pymupdf.Rect(page.rect.width - 170 * MM, page.rect.height - 40 * MM,
                      page.rect.width - 10 * MM, page.rect.height - 10 * MM)
    page.draw_rect(tb, color=(0, 0, 0), width=0.5)
    for i, text in enumerate(["PROJECT Clinic fit-out, Muscat", "DRAWING Ground floor plan", scale_text]):
        row = pymupdf.Rect(tb.x0, tb.y0 + i * 10 * MM, tb.x1, tb.y0 + (i + 1) * 10 * MM)
        page.draw_rect(row, color=(0, 0, 0), width=0.3)
        page.insert_text((row.x0 + 4, row.y1 - 8), text, fontsize=11)
    page.draw_rect(pymupdf.Rect(10 * MM, 10 * MM, page.rect.width - 10 * MM, page.rect.height - 10 * MM),
                   color=(0, 0, 0), width=0.7)


SCANNED_PLAN_ROOMS = {"OFFICE": 20.0, "STORE": 19.2, "MAIN HALL": 38.0 - 3.6 - 0.2 * 2.0 - 0.2 * 1.1, "WC": 3.6}


def scanned_plan(scale_text: str = "SCALE 1:100", wall_style: str = "solid", dpi: int = 200,
                 noise: float = 6.0, skew_deg: float = 0.4) -> bytes:
    """The plan above printed and scanned: an image-only A3 page with noise and a slight skew."""
    import numpy as np

    src = pymupdf.open()
    _plan_with_walls(src.new_page(width=420 * MM, height=297 * MM), scale_text, wall_style)
    pix = src[0].get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, : pix.width].astype(float)
    if skew_deg:
        import cv2
        h, w = img.shape
        rot = cv2.getRotationMatrix2D((w / 2, h / 2), skew_deg, 1.0)
        img = cv2.warpAffine(img, rot, (w, h), borderValue=255)
    rng = np.random.default_rng(7)
    img = np.clip(img * 0.92 + 12 + rng.normal(0, noise, img.shape), 0, 255).astype(np.uint8)
    scan = pymupdf.Pixmap(pymupdf.csGRAY, pix.width, pix.height, img.tobytes(), False)
    doc = pymupdf.open()
    page = doc.new_page(width=420 * MM, height=297 * MM)
    page.insert_image(page.rect, pixmap=scan)
    data = doc.tobytes(deflate=True)
    doc.close()
    src.close()
    return data
