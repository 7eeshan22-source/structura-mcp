"""Measure scanned (image-only) drawings with free, self-hosted tools.

OpenCV finds the walls and the rooms between them; Tesseract reads the room names, written
areas, tags and the scale. No paid AI service is involved. This works best on clean scans of
plans drawn with solid or filled walls; each room carries a confidence so a person can check
the doubtful ones.
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any

import pymupdf

PT_PER_IN = 72.0
GEOMETRY_PIXELS = 5000  # long side of the image used for walls and rooms
OCR_PIXELS = 7000  # long side of the image Tesseract reads
OCR_TIMEOUT_S = 120


def available() -> bool:
    """Scanned reading needs OpenCV and the Tesseract program."""
    if shutil.which("tesseract") is None:
        return False
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False
    return True


@dataclass
class Word:
    text: str
    conf: float
    x0: float  # page points
    y0: float
    x1: float
    y1: float


@dataclass
class TextLine:
    text: str
    conf: float  # mean word confidence, 0-100
    centre: tuple[float, float]  # page points
    words: list[Word]


def _render(page: pymupdf.Page, long_px: int, max_dpi: float, angle: float = 0.0) -> tuple[Any, float]:
    """Grey image of the page and its dpi, turned by ``angle`` degrees to undo a skewed scan."""
    import cv2
    import numpy as np

    long_in = max(page.rect.width, page.rect.height) / PT_PER_IN
    dpi = int(min(max_dpi, long_px / long_in))
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    if pix.stride != pix.width:
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, : pix.width]
    img = img.copy()
    if abs(angle) >= 0.05:
        h, w = img.shape
        turn = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
        img = cv2.warpAffine(img, turn, (w, h), flags=cv2.INTER_LINEAR, borderValue=255)
    return img, dpi


def _clean(img: Any, dpi: float) -> Any:
    """Black-and-white version of a scan with scanner specks removed (thin lines kept)."""
    import cv2
    import numpy as np

    img = cv2.GaussianBlur(img, (3, 3), 0)
    _, ink = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))  # mend lines broken by the scan
    n, labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    speck = max(2, int(dpi / 25.4 * 0.5))  # under 0.5 mm across on paper
    small = (stats[:, cv2.CC_STAT_WIDTH] < speck) & (stats[:, cv2.CC_STAT_HEIGHT] < speck)
    small[0] = False
    ink[small[labels]] = 0
    return ink


def skew_angle(page: pymupdf.Page) -> float:
    """How far a scan is turned, in degrees, from its long straight lines (walls, borders)."""
    import cv2
    import numpy as np

    img, dpi = _render(page, 2500, 100)
    ink = _clean(img, dpi)
    found = cv2.HoughLinesP(ink, 1, np.pi / 1800, threshold=150, minLineLength=max(img.shape) // 12, maxLineGap=4)
    if found is None:
        return 0.0
    angles, weights = [], []
    for x0, y0, x1, y1 in found.reshape(-1, 4):
        a = float(np.degrees(np.arctan2(y1 - y0, x1 - x0)))
        a = (a + 45) % 90 - 45  # horizontal and vertical lines alike
        if abs(a) <= 10:
            angles.append(a)
            weights.append(float(np.hypot(x1 - x0, y1 - y0)))
    if not angles:
        return 0.0
    order = np.argsort(angles)
    cum = np.cumsum(np.array(weights)[order])
    return round(float(np.array(angles)[order][np.searchsorted(cum, cum[-1] / 2)]), 2)


def _without_long_lines(img: Any, dpi: float) -> Any:
    """White out long straight lines (walls, table borders) so Tesseract sees the text alone."""
    import cv2

    _, ink = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    run = max(15, int(dpi * 0.25))  # a quarter inch of straight ink is a line, not a letter
    lines = cv2.bitwise_or(
        cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (run, 1))),
        cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, run))),
    )
    lines = cv2.dilate(lines, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)))
    out = img.copy()
    out[lines > 0] = 255
    return out


def ocr(page: pymupdf.Page, angle: float = 0.0) -> list[TextLine]:
    """Words and lines on the page via Tesseract, in page points (of the straightened scan)."""
    import cv2

    img, dpi = _render(page, OCR_PIXELS, 300, angle)
    ink = _clean(img, dpi)
    img = _without_long_lines(255 - ink, dpi)
    ok, png = cv2.imencode(".png", img)
    if not ok:
        return []
    proc = subprocess.run(
        ["tesseract", "stdin", "stdout", "--psm", "11", "-l", "eng", "tsv"],
        input=png.tobytes(), capture_output=True, timeout=OCR_TIMEOUT_S, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode(errors="replace")[:300])
    k = PT_PER_IN / dpi
    lines: dict[tuple[str, str, str], list[Word]] = {}
    reader = csv.DictReader(io.StringIO(proc.stdout.decode(errors="replace")), delimiter="\t", quoting=csv.QUOTE_NONE)
    for row in reader:
        text = (row.get("text") or "").strip()
        try:
            conf = float(row.get("conf") or -1)
        except ValueError:
            continue
        if not text or conf < 0:
            continue
        x, y, w, h = (int(row[c]) for c in ("left", "top", "width", "height"))
        lines.setdefault((row["block_num"], row["par_num"], row["line_num"]), []).append(
            Word(text, conf, x * k, y * k, (x + w) * k, (y + h) * k))
    groups = []
    for words in lines.values():
        words.sort(key=lambda w: w.x0)
        # Tesseract can join two labels that sit side by side in neighbouring rooms; a gap of
        # wider than one and a half letter heights starts a new line.
        group = [words[0]]
        for word in words[1:]:
            if word.x0 - group[-1].x1 > 1.5 * max(group[-1].y1 - group[-1].y0, word.y1 - word.y0):
                groups.append(group)
                group = []
            group.append(word)
        groups.append(group)
    out = []
    for words in groups:
        text = " ".join(w.text for w in words)
        conf = sum(w.conf for w in words) / len(words)
        cx = (min(w.x0 for w in words) + max(w.x1 for w in words)) / 2
        cy = (min(w.y0 for w in words) + max(w.y1 for w in words)) / 2
        out.append(TextLine(text, conf, (cx, cy), words))
    return out


TITLE_WORDS = re.compile(r"\b(?:scale|drawing|dwg|date|project|title|sheet|drawn|checked|rev)\b", re.I)


def ocr_title_block(page: pymupdf.Page, lines: list[TextLine], angle: float = 0.0) -> list[str]:
    """Read the title block again, closer up, for a scale the first pass missed.

    Small print like a lone '1:100' is easily lost on a whole-sheet read of a poor scan. This
    reads only the area around the title block (or the lower right of the sheet) at 400 dpi.
    """
    import cv2
    import numpy as np

    rect = page.rect
    anchors = [ln for ln in lines if TITLE_WORDS.search(ln.text)]
    if anchors:
        xs = [w.x0 for ln in anchors for w in ln.words] + [w.x1 for ln in anchors for w in ln.words]
        ys = [w.y0 for ln in anchors for w in ln.words] + [w.y1 for ln in anchors for w in ln.words]
        clip = pymupdf.Rect(min(xs) - 30, min(ys) - 60, max(xs) + 200, max(ys) + 60)
    else:
        clip = pymupdf.Rect(rect.x0 + rect.width * 0.55, rect.y0 + rect.height * 0.6, rect.x1, rect.y1)
    clip &= rect
    if clip.is_empty or clip.width * clip.height > 0.25 * rect.width * rect.height:
        return []
    pix = page.get_pixmap(dpi=400, clip=clip, colorspace=pymupdf.csGRAY, alpha=False)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, : pix.width].copy()
    if abs(angle) >= 0.05:
        h, w = img.shape
        img = cv2.warpAffine(img, cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0), (w, h),
                             flags=cv2.INTER_LINEAR, borderValue=255)
    img = _without_long_lines(255 - _clean(img, 400), 400)
    ok, png = cv2.imencode(".png", img)
    if not ok:
        return []
    out: list[str] = []
    for psm in ("6", "11"):
        proc = subprocess.run(["tesseract", "stdin", "stdout", "--psm", psm, "-l", "eng"],
                              input=png.tobytes(), capture_output=True, timeout=OCR_TIMEOUT_S, check=False)
        if proc.returncode == 0:
            out += [t.strip() for t in proc.stdout.decode(errors="replace").splitlines() if t.strip()]
    return out


def _ink(page: pymupdf.Page, words: list[Word], angle: float = 0.0) -> tuple[Any, float, Any]:
    """The straightened page as a 0/255 ink mask with the read text blanked out, its dpi and the
    grey picture it came from."""
    import cv2

    img, dpi = _render(page, GEOMETRY_PIXELS, 200, angle)
    ink = _clean(img, dpi)
    px = dpi / PT_PER_IN
    for w in words:
        # Marks read as "=>" or "|", and short unsure reads like "am", are usually bits of the
        # drawing (a wall stub, a door leaf) that Tesseract tried to read: keep those. Numbers
        # (areas, tags, dimensions) are text, however short.
        letters = sum(ch.isalnum() for ch in w.text)
        numeric = any(ch.isdigit() for ch in w.text) or w.text.lower().strip(".,") in {"m2", "m²", "sqm"}
        if letters >= 3 or numeric or (letters and w.conf >= 85):
            cv2.rectangle(ink, (int(w.x0 * px) - 1, int(w.y0 * px) - 1), (int(w.x1 * px) + 1, int(w.y1 * px) + 1), 0, -1)
    return ink, dpi, img


def _walls(ink: Any, px_per_m: float | None, px_per_mm_paper: float) -> tuple[Any, float]:
    """Thick strokes (walls) without thin lines (door swings, furniture, dimensions, hatching).

    Double-line walls are joined first, so walls drawn as two thin lines also count. Returns the
    wall mask and the typical wall thickness in pixels.
    """
    import cv2
    import numpy as np

    join = int(round((0.3 * px_per_m) if px_per_m else 3 * px_per_mm_paper)) | 1
    joined = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (join, join)))
    keep = max(3, int(round((0.08 * px_per_m) if px_per_m else 0.8 * px_per_mm_paper))) | 1
    walls = cv2.morphologyEx(joined, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (keep, keep)))
    dist = cv2.distanceTransform(walls, cv2.DIST_L2, 5)
    ridge = (dist > 0) & (dist >= cv2.dilate(dist, np.ones((3, 3), np.uint8)) - 1e-6)
    if not ridge.any():
        return walls, 0.0
    n, labels, stats, _ = cv2.connectedComponentsWithStats(walls, connectivity=8)
    # The wall thickness is taken from the biggest piece, the building's own walls: the sheet's
    # frame and title block lines are many but thin, and would make every wall look too fat.
    biggest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA])) if n > 1 else 0
    peaks = dist[ridge & (labels == biggest)]
    half = float(np.median(peaks if peaks.size else dist[ridge]))
    # Close-set thin lines (shelving, hatching, stairs) join into fat blobs; walls stay wall-thick.
    # Short scraps (bits of furniture, a lone column) are left out too: they'd cut rooms into pockets.
    if n > 1:
        fattest = np.zeros(n, np.float32)
        on = walls > 0
        np.maximum.at(fattest, labels[on], dist[on])
        scrap = int((0.6 * px_per_m) if px_per_m else 6 * px_per_mm_paper)
        fat = (fattest > max(3.0 * half, half + 4)) | (
            np.maximum(stats[:, cv2.CC_STAT_WIDTH], stats[:, cv2.CC_STAT_HEIGHT]) < scrap)
        # Hatching (tiles, wet areas, earth) is drawn in slanted lines; walls are drawn straight
        # across or down the sheet, so a blob whose ink is mostly slanted is not a wall.
        line = max(5, int(round((0.15 * px_per_m) if px_per_m else 1.5 * px_per_mm_paper)))
        straight = (cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, line), np.uint8))
                    | cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((line, 1), np.uint8))) > 0
        drawn = (ink > 0) & on
        inked = np.bincount(labels[drawn], minlength=n)
        level = np.bincount(labels[drawn & straight], minlength=n)
        fat |= (inked > 0) & (level < 0.5 * np.maximum(inked, 1))
        fat[0] = False
        if fat.any():
            walls = walls.copy()
            walls[fat[labels]] = 0
    return walls, 2 * half


def _bridge_openings(walls: Any, span_px: int, band_px: float, wall_px: float = 0.0) -> Any:
    """Draw a wall across each door or opening: a gap of up to ``span_px`` in line with a wall.

    Going down each column (and along each row), a gap is bridged when a wall running the same
    way ends at it: a door in a wall, or an opening between a wall end and the wall across. A gap
    between two walls running across (the inside of a room or corridor) is never filled, and a
    bridge wider than about one wall thickness is dropped.
    """
    import cv2
    import numpy as np

    run = max(3, int(round(band_px * 0.8))) | 1
    out = walls.copy()
    # Down, across, then down again: a door next to an opening already bridged the other way (a
    # short jamb between an outside door and an inside one) is seen on the second look.
    for vertical in (True, False, True):
        walls = out.copy()
        on = walls > 0
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, run) if vertical else (run, 1))
        along = cv2.morphologyEx(walls, cv2.MORPH_OPEN, kernel)  # walls running this way
        along = (cv2.dilate(along, np.ones((5, 5), np.uint8)) > 0) & on  # ragged scanned ends too
        if wall_px > 0:
            # A door jamb is only as wide as its wall. A wall meeting a short stub of another
            # wall (between two doors, say) also stops there, but across a stub's whole length.
            wide = max(5, int(round(1.6 * wall_px)) + 3) | 1
            across_k = cv2.getStructuringElement(cv2.MORPH_RECT, (wide, 1) if vertical else (1, wide))
            along &= cv2.morphologyEx(walls, cv2.MORPH_OPEN, across_k) == 0
        w_, a_ = (on, along) if vertical else (on.T, along.T)
        # A wall end in line with the gap stands free on both sides; the face of a wall running
        # across carries on to one side or both (one side where a door is cut in it next to a
        # junction). With every drawn line used as a wall, a door leaf standing open at the jamb
        # also runs to one side, so there only a wall running on to both sides counts.
        d = max(3, int(round(band_px)))
        thick = cv2.dilate(w_.astype(np.uint8), np.ones((7, 1), np.uint8)) > 0  # ragged faces
        across_wall = np.zeros_like(w_)
        left, right = thick[:, :-2 * d], thick[:, 2 * d:]
        across_wall[:, d:-d] = (left | right) if wall_px > 0 else (left & right)
        end = a_ & ~across_wall
        bridge = np.zeros(w_.shape, np.uint8)
        for x in range(w_.shape[1]):
            idx = np.flatnonzero(w_[:, x])
            if idx.size < 2:
                continue
            top, bottom = idx[:-1], idx[1:]
            gap = bottom - top - 1
            ends = end[top, x].astype(np.int8) + end[bottom, x]
            # Between two wall ends in line: a door, or a double door, up to the full span. From
            # one wall end to the face of the wall across: a door at a corner, at most 1.5 m.
            pick = (gap > 0) & (((ends == 2) & (gap <= span_px)) | ((ends == 1) & (gap <= 0.75 * span_px)))
            for t, b in zip(top[pick], bottom[pick], strict=True):
                bridge[t + 1:b, x] = 255
        if not vertical:
            bridge = np.ascontiguousarray(bridge.T)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(bridge, connectivity=8)
        across = stats[:, cv2.CC_STAT_WIDTH] if vertical else stats[:, cv2.CC_STAT_HEIGHT]
        keep = across <= band_px
        keep[0] = False
        out[keep[labels]] = 255
    return out


def _subpixel_area(region: Any, grey: Any, drawn: Any, ink_level: float, wall_px: float = 0.0) -> float:
    """Pixel count of a room, measured to the wall faces.

    Walls drawn as outlines (two lines, or a grey fill with a black edge) have their face on the
    middle of the line, so half the line's width is added all round. Solid walls have their face
    on the edge of the ink: a scanned edge is a few pixels of grey, so the pixels either side of
    the black-and-white cut are counted by how light they are.
    """
    import cv2
    import numpy as np

    inside = region > 0
    if not inside.any():
        return 0.0
    kernel = np.ones((3, 3), np.uint8)
    paper = float(np.percentile(grey[inside], 75))
    if paper - ink_level < 40:
        return float(inside.sum())
    # Shade of each one-pixel ring outward from the room; only pixels at the drawing are counted
    # as room (a doorway's paper is not).
    near = cv2.dilate(drawn.astype(np.uint8), kernel) > 0
    shades: list[float] = []
    rings = []
    grown, before = region, inside
    for _ in range(max(4, int(0.6 * wall_px)) + 1):
        grown = cv2.dilate(grown, kernel)
        ring = (grown > 0) & ~before
        before = grown > 0
        if not (ring & near).any():
            break
        rings.append(ring & near)
        shades.append(float(np.median(grey[ring])))
    if not shades:
        return float(inside.sum())
    near_end = min(5, len(shades))
    darkest = int(np.argmin(shades[:near_end]))
    line = shades[darkest]
    if paper - line < 25:
        return float(inside.sum())
    touching = int(rings[0].sum())
    beyond = shades[darkest + 1:]
    level = max(beyond) if beyond else line
    if level - line >= 0.15 * (paper - line):
        # The shade comes back up past the darkest ring: either a drawn line (a double-line wall,
        # or the black edge of a grey fill) or a solid wall thin enough to see through. A line is
        # at most a few pixels wide at half its depth; a solid wall is as wide as the wall.
        half = line + 0.5 * (level - line)
        lo = darkest
        while lo > 0 and shades[lo - 1] < half:
            lo -= 1
        hi = darkest
        while hi + 1 < len(shades) and shades[hi + 1] < half:
            hi += 1
        if hi - lo + 1 <= 3:
            # A drawn line: the room runs to the middle of it.
            weights = [max(0.0, level - shade) for shade in shades[:hi + 2]]
            total = sum(weights)
            if total > 0 and touching:
                middle = sum((i + 1) * w for i, w in enumerate(weights)) / total
                return float(inside.sum()) + touching * max(0.0, middle - 0.5)
    # A solid wall: its face is the edge of the ink. The pixels either side of the cut are grey
    # on a scan, so each counts by how light it is against the wall's own shade.
    light = np.clip((grey.astype(np.float32) - line) / (paper - line), 0.0, 1.0)
    edge = inside & ~(cv2.erode(region, kernel) > 0)
    total = float(inside.sum() - edge.sum() + light[edge].sum())
    for ring, shade in zip(rings, shades, strict=True):
        if shade <= line + 0.1 * (paper - line):
            break
        total += float(light[ring].sum())
    return total


COMMON_SCALES = {"5", "10", "20", "25", "50", "75", "100", "125", "150", "200", "250", "500", "1000", "1250",
                 "2000", "2500", "5000"}
_SCALE_WORD = re.compile(r"\b(?:scale|sc)\b", re.I)
_LONE_RATIO = re.compile(r"^\s*1\s*[^\w\s]?\s+(\d{2,4})\s*(@\s*A[0-4])?\s*$|^\s*1\s*[^\w\s](\d{2,4})\s*(@\s*A[0-4])?\s*$")


def scale_reading(text: str) -> str:
    """Undo OCR slips in a scale: 'SCALE 1 100', 'SCALE tf 100', 'SCALE 1100' -> 'SCALE 1:100'.

    Only a usual drawing scale (1:50, 1:100, 1:200 ...) is accepted: after the word scale, or
    alone on its line as '1 100' (a lone '1100' could be a dimension, so it is left alone).
    """
    if re.search(r"(?<![\d.])1\s*:\s*\d", text):
        return text
    if m := _LONE_RATIO.match(text):
        n, at = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        return f"1:{n}" + (f" {at}" if at else "") if n in COMMON_SCALES else text
    word = _SCALE_WORD.search(text)
    if not word:
        return text
    tail = text[word.end():]
    at = re.search(r"@\s*(A[0-4])\b", tail, re.I)
    nums = re.findall(r"\d+", tail.split("@")[0])
    n = None
    if len(nums) >= 2 and nums[0] in ("1", "11") and nums[1] in COMMON_SCALES:
        n = nums[1]
    elif nums and nums[0] in COMMON_SCALES:
        n = nums[0]  # the '1:' was misread as letters ('tf 100')
    elif nums and nums[0].startswith("1") and nums[0][1:] in COMMON_SCALES:
        n = nums[0][1:]  # the colon was lost ('1100')
    if n is None:
        return text
    return f"SCALE 1:{n}" + (f" @ {at.group(1).upper()}" if at else "")


def _area_reading(text: str) -> str:
    """Undo common OCR slips in written areas: '20:00-m2' -> '20.00 m2'."""
    text = re.sub(r"(\d)[:;](\d{1,2})\b", r"\1.\2", text)
    text = re.sub(r"(\d)\s*[-~_—]+\s*(?=m)", r"\1 ", text)
    text = re.sub(r"\b(\d{1,5}) (\d{2}) (?=m)", r"\1.\2 ", text)  # a lost decimal point
    return re.sub(r"\bm[zZ]\b|\bmÂ²", "m2", text)


@dataclass
class ScanResult:
    rooms: list[dict[str, Any]]
    lengths: list[dict[str, Any]]
    tags: list[dict[str, Any]]
    notes: list[str]


def measure(page: pymupdf.Page, lines: list[TextLine], m_per_pt: float | None, imperial: bool,
            is_room_name: Any, is_title_text: Any, area_text: Any, tag_re: Any, angle: float = 0.0) -> ScanResult:
    """Rooms, wall length and tags from a scanned page. ``m_per_pt`` is None when there is no scale."""
    from collections import Counter

    import cv2
    import numpy as np

    words = [w for ln in lines for w in ln.words]
    ink, dpi, grey = _ink(page, words, angle)
    drawn = ink > 0
    ink_level = float(np.percentile(grey[drawn], 10)) if drawn.any() else 0.0
    pt_per_px = PT_PER_IN / dpi
    px_per_mm_paper = dpi / 25.4
    px_per_m = (1 / (m_per_pt * pt_per_px)) if m_per_pt else None
    notes: list[str] = []

    walls, thickness = _walls(ink, px_per_m, px_per_mm_paper)
    k = m_per_pt * pt_per_px if m_per_pt else 25.4 / dpi  # metres (or paper mm) per pixel

    span = int(round((2.0 * px_per_m) if px_per_m else 20 * px_per_mm_paper))

    def find_rooms(walls: Any, thick: float) -> tuple[list[dict[str, Any]], int]:
        # Draw a wall across doors and openings up to 2 m (double doors), then close small cracks.
        walls = _bridge_openings(walls, span, max(1.8 * thick + 2, (0.45 * px_per_m) if px_per_m else 4.5 * px_per_mm_paper),
                                 thick)
        g = int(round((0.3 * px_per_m) if px_per_m else 3 * px_per_mm_paper))
        closed = cv2.dilate(walls, cv2.getStructuringElement(cv2.MORPH_RECT, (2 * g + 1, 2 * g + 1)))
        free = cv2.bitwise_not(closed)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(free, connectivity=4)
        h, w = labels.shape
        page_px = h * w
        regrow = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * g + 3, 2 * g + 3))
        not_wall = cv2.bitwise_not(walls)
        # Outlines go back onto the page as it is, so undo the straightening for them.
        back = cv2.invertAffineTransform(cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0))

        def label_at(pt: tuple[float, float]) -> int:
            x, y = int(pt[0] / pt_per_px), int(pt[1] / pt_per_px)
            r = 0
            while r <= 3 * g:  # a name sitting on a closed-up area: look around it
                y0, y1, x0, x1 = max(0, y - r), min(h, y + r + 1), max(0, x - r), min(w, x + r + 1)
                found = labels[y0:y1, x0:x1]
                found = found[found > 0]
                if found.size:
                    return int(np.bincount(found).argmax())
                r = r * 2 + 2
            return 0

        rooms: dict[int, dict[str, Any]] = {}
        names_seen = placed = 0
        for ln in sorted(lines, key=lambda ln: ln.centre[1]):
            text = ln.text.strip()
            tokens = text.split()
            if sum(bool(tag_re.match(t.strip("()[],.;"))) or len(t) <= 2 for t in tokens) * 2 > len(tokens) \
                    and text.upper() not in ("WC", "W.C", "W.C."):
                continue  # a row of tags like "D1 D2", not a name
            if not is_room_name(text) or is_title_text(text) or ln.conf < 45:
                continue
            names_seen += 1
            lab = label_at(ln.centre)
            if lab == 0:
                continue
            x, y, bw, bh, area = stats[lab]
            if x == 0 or y == 0 or x + bw >= w or y + bh >= h or area > 0.6 * page_px:
                continue  # outside the building or the sheet margin
            placed += 1
            if lab in rooms:
                rooms[lab].setdefault("_also", []).append(text)
                continue
            rooms[lab] = {"name": text, "_conf": ln.conf}

        out = []
        for lab, room in rooms.items():
            region = (labels == lab).astype(np.uint8) * 255
            region = cv2.bitwise_and(cv2.dilate(region, regrow), not_wall)
            area_px = _subpixel_area(region, grey, drawn, ink_level, thick)
            contours, _ = cv2.findContours(region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            perim_px = sum(cv2.arcLength(c, True) for c in contours)
            if contours:
                biggest = max(contours, key=cv2.contourArea)
                simple = cv2.approxPolyDP(biggest, max(2.0, 0.004 * cv2.arcLength(biggest, True)), True)
                pts = cv2.transform(simple.reshape(-1, 1, 2).astype(np.float64), back).reshape(-1, 2)
                room["outline_pt"] = [[round(float(x) * pt_per_px, 1), round(float(y) * pt_per_px, 1)] for x, y in pts]
            if m_per_pt:
                room["area_m2"] = round(area_px * k * k, 2)
                room["perimeter_m"] = round(perim_px * k, 2)
                if imperial:
                    room["area_ft2"] = round(room["area_m2"] / 0.09290304, 1)
                    room["perimeter_ft"] = round(room["perimeter_m"] / 0.3048, 1)
            else:
                room["area_mm2"] = round(area_px * k * k, 1)
                room["perimeter_mm"] = round(perim_px * k, 1)
            confidence = 0.8 if m_per_pt else 0.6
            if room["_conf"] < 75:
                confidence -= 0.15
            if room.get("_also"):
                confidence -= 0.2
                room["note"] = "This space also holds " + ", ".join(room["_also"]) + "; they may be one open area."
            room["_lab"] = lab
            room["_confidence"] = confidence
            out.append(room)

        for ln in lines:
            found = area_text.search(_area_reading(ln.text))
            if not (found and m_per_pt):
                continue
            lab = label_at(ln.centre)
            room = next((r for r in out if r["_lab"] == lab), None)
            if room is None:
                continue
            stated = float(found.group(1).replace(",", "."))
            if stated <= 0:
                continue
            room["stated_area_m2"] = stated
            room["area_matches_stated"] = abs(stated - room["area_m2"]) <= max(0.5, 0.05 * stated)
            room["_confidence"] = 0.95 if room["area_matches_stated"] else room["_confidence"] - 0.25

        for room in out:
            room["confidence"] = round(max(0.1, min(0.99, room.pop("_confidence"))), 2)
            room["source"] = "scan"
            for key in ("_conf", "_also", "_lab"):
                room.pop(key, None)
        return out, names_seen, placed

    out, names_seen, placed = find_rooms(walls, thickness)
    if placed < 0.6 * names_seen and walls is not ink:
        # Thin or double walls at a small scale can be lost: try again with every drawn line as a wall.
        again, _, placed_again = find_rooms(ink, 0.0)
        if placed_again > placed:
            out = again
            for room in out:
                room["confidence"] = round(max(0.1, room["confidence"] - 0.15), 2)
            notes.append("The walls were thin, so every drawn line was used as a wall; door swings and "
                         "furniture may have cut some rooms short.")
            thickness = 0.0


    lengths: list[dict[str, Any]] = []
    if thickness > 0 and walls is not ink:
        wall_px = cv2.countNonZero(walls)
        run_px = wall_px / thickness
        entry: dict[str, Any] = {"group": "walls (read from scan)", "pieces": None}
        if m_per_pt:
            entry["length_m"] = round(run_px * k, 1)
            entry["thickness_m"] = round(thickness * k, 2)
            if imperial:
                entry["length_ft"] = round(entry["length_m"] / 0.3048, 1)
        else:
            entry["length_mm"] = round(run_px * k, 1)
        entry["confidence"] = 0.6
        entry["note"] = "Estimated from the wall ink and its typical thickness; check before pricing."
        lengths.append(entry)

    counts: Counter[str] = Counter()
    for wd in words:
        token = wd.text.strip("()[],.;")
        if wd.conf >= 60 and tag_re.match(token):
            counts[token] += 1
    tags = [{"tag": t, "count": c, "source": "scan"}
            for t, c in sorted(counts.items(), key=lambda kv: (kv[0][0], len(kv[0]), kv[0]))]
    return ScanResult(sorted(out, key=lambda r: r["name"]), lengths, tags, notes)
