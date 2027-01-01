"""Where each value came from, and which cells need a second look.

After a document is read (by the deterministic engines or the AI pass), every line item is
found again on its page: the description words fix the row, and each number in the row is
matched to the word that holds it. The result is one entry per line item:

    {"index": 3, "page": 2, "page_size": [595.0, 842.0], "bbox": [x0, y0, x1, y1],
     "fields": {"description": [...], "qty": [...], "amount": [...]},
     "flags": [{"field": "amount", "reason": "..."}]}

Boxes are in PDF points from the top-left corner of the page, so a viewer scales them by
its own rendered width / page width. Entries never change the document itself.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

import pymupdf

from src.extractors import deterministic as det

# Numeric fields per schema, in the order a row is usually laid out.
NUMBER_FIELDS = {
    "boq": ("qty", "rate", "amount"),
    "invoice": ("qty", "unit_price", "vat_rate", "net_amount"),
    "quote": ("qty", "unit_price", "amount", "lead_time_days"),
    "spec_sheet": (),
}
ARITHMETIC = {
    "boq": ("qty", "rate", "amount"),
    "invoice": ("qty", "unit_price", "net_amount"),
    "quote": ("qty", "unit_price", "amount"),
}
TEXT_FIELDS = {
    "boq": ("item_code", "unit"),
    "invoice": ("item_code", "unit"),
    "quote": ("item_code", "unit"),
    "spec_sheet": ("value", "unit"),
}
MAX_ITEMS = 5000
# Units seen on ordinary invoices and quotes that the bill reader does not list.
EXTRA_UNITS = {"trip", "load", "job", "visit", "service", "pack", "carton", "drum", "can", "sheet", "length", "coil"}

Box = list[float]


def _token(text: str) -> str:
    return re.sub(r"[^\w%./-]+", "", text.lower()).strip(".,;:")


def _union(boxes: list[Box]) -> Box:
    return [round(min(b[0] for b in boxes), 1), round(min(b[1] for b in boxes), 1),
            round(max(b[2] for b in boxes), 1), round(max(b[3] for b in boxes), 1)]


def _num(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


class _Page:
    def __init__(self, page: pymupdf.Page) -> None:
        self.size = [round(page.rect.width, 1), round(page.rect.height, 1)]
        raw = page.get_text("words", sort=True)
        self.words: list[tuple[Box, str, str]] = [
            ([w[0], w[1], w[2], w[3]], w[4], _token(w[4])) for w in raw if _token(w[4])
        ]
        self.cursor = 0  # line items are in reading order: search forward from the last row found

    def find_phrase(self, text: str) -> tuple[int, list[Box]] | None:
        tokens = [t for t in (_token(t) for t in text.split()) if t]
        if not tokens:
            return None
        # Long descriptions wrap inside their cell, so try the first four words, then fewer.
        for size in (4, 2, 1):
            if size == 1 and len(tokens[0]) < 4:
                break
            hit = self._find_tokens(tokens[:size])
            if hit:
                return hit
        return None

    def _find_tokens(self, tokens: list[str]) -> tuple[int, list[Box]] | None:
        for start in (self.cursor, 0):
            for i in range(start, len(self.words)):
                if self.words[i][2] != tokens[0]:
                    continue
                boxes = [self.words[i][0]]
                j, ok = i, True
                for tok in tokens[1:]:
                    j += 1
                    if j >= len(self.words) or self.words[j][2] != tok:
                        ok = False
                        break
                    boxes.append(self.words[j][0])
                if ok:
                    return i, boxes
        return None

    def near_row(self, band: tuple[float, float], test) -> Box | None:
        """The word closest to the row band (same line first, then a wrapped line or two) that passes test."""
        top, bottom = band
        height = max(bottom - top, 4.0)
        best: tuple[float, Box] | None = None
        for box, text, _ in self.words:
            mid = (box[1] + box[3]) / 2
            if mid < top - height * 0.6 or mid > bottom + height * 2.6:
                continue
            if not test(text):
                continue
            distance = 0.0 if top - 1 <= mid <= bottom + 1 else min(abs(mid - top), abs(mid - bottom))
            if best is None or distance < best[0]:
                best = (distance, box)
        return best[1] if best else None


def _matches_number(value: Decimal, decimal_comma: bool):
    def test(text: str) -> bool:
        parsed = det.parse_number(text, decimal_comma)
        return parsed is not None and abs(parsed) == abs(value)
    return test


def locate(pdf: bytes, schema: str, document: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per line item with its page, row box, per-field boxes and review flags."""
    items_field = det.LINE_ITEMS_FIELD.get(schema)
    items = (document.get(items_field) or []) if items_field else []
    if not items:
        return []
    desc_field = det.DESCRIPTION_FIELD[schema]
    out: list[dict[str, Any]] = []
    try:
        doc = pymupdf.open(stream=pdf, filetype="pdf")
    except Exception:
        return [{"index": i, "page": it.get("page"), "flags": _flags(schema, it, {}, located=False)}
                for i, it in enumerate(items[:MAX_ITEMS])]
    with doc:
        decimal_comma = det.detect_decimal_comma("\n".join(doc[i].get_text() for i in range(min(doc.page_count, 3))))
        pages: dict[int, _Page] = {}
        for index, item in enumerate(items[:MAX_ITEMS]):
            number = item.get("page")
            if not isinstance(number, int) or not 1 <= number <= doc.page_count:
                out.append({"index": index, "page": number, "flags": _flags(schema, item, {}, located=False)})
                continue
            page = pages.get(number) or pages.setdefault(number, _Page(doc[number - 1]))
            fields: dict[str, Box] = {}
            description = re.sub(r"^\(continued\)\s*", "", str(item.get(desc_field) or ""))
            found = page.find_phrase(description)
            band: tuple[float, float] | None = None
            if found:
                position, boxes = found
                page.cursor = position + 1
                fields[desc_field] = _union(boxes)
                band = (fields[desc_field][1], fields[desc_field][3])
            if band is None:
                # No description words: anchor the row on its largest number instead.
                for fld in reversed(NUMBER_FIELDS[schema]):
                    value = _num(item.get(fld))
                    if value is None or value == 0:
                        continue
                    hit = next((b for b, t, _ in page.words[page.cursor:] if _matches_number(value, decimal_comma)(t)), None)
                    if hit:
                        band = (hit[1], hit[3])
                        break
            if band is not None:
                for fld in NUMBER_FIELDS[schema]:
                    value = _num(item.get(fld))
                    if value is None:
                        continue
                    box = page.near_row(band, _matches_number(value, decimal_comma))
                    if box:
                        fields[fld] = [round(v, 1) for v in box]
                for fld in TEXT_FIELDS[schema]:
                    value = item.get(fld)
                    if not value:
                        continue
                    want = _token(str(value).split()[0])
                    box = page.near_row(band, lambda t, want=want: _token(t) == want)
                    if box:
                        fields[fld] = [round(v, 1) for v in box]
            entry: dict[str, Any] = {"index": index, "page": number, "page_size": page.size}
            if fields:
                entry["bbox"] = _union(list(fields.values()))
                entry["fields"] = fields
            entry["flags"] = _flags(schema, item, fields, located=bool(fields))
            out.append(entry)
    return out


def _flags(schema: str, item: dict[str, Any], fields: dict[str, Box], located: bool) -> list[dict[str, str]]:
    """Plain reasons a person should look at a cell. An empty list means nothing to check."""
    flags: list[dict[str, str]] = []
    desc_field = det.DESCRIPTION_FIELD[schema]
    if str(item.get(desc_field) or "").startswith("(continued)"):
        flags.append({"field": desc_field, "reason": "No description on this row; it may belong to the line above."})
    if schema in ARITHMETIC:
        q_f, r_f, a_f = ARITHMETIC[schema]
        qty, rate, amount = _num(item.get(q_f)), _num(item.get(r_f)), _num(item.get(a_f))
        if qty is not None and rate is not None and amount is not None:
            expected = qty * rate
            denom = max(abs(expected), abs(amount), Decimal(1))
            if abs(expected - amount) / denom > Decimal("0.005"):
                flags.append({"field": a_f, "reason": f"Qty × rate is {_plain(expected)}, the line says {_plain(amount)}."})
        elif qty is not None and rate is not None and amount is None:
            flags.append({"field": a_f, "reason": "Qty and rate are read but the amount is missing."})
        elif amount is None and qty is None and rate is None and schema != "boq":
            flags.append({"field": a_f, "reason": "No numbers were read on this line."})
    unit = item.get("unit")
    normalized = det.normalize_unit(unit) if unit else None
    if unit and normalized not in det.KNOWN_UNITS and str(normalized).lower() not in EXTRA_UNITS and schema != "spec_sheet":
        flags.append({"field": "unit", "reason": f"Unit '{unit}' is not a usual unit; check it."})
    if not located:
        flags.append({"field": desc_field, "reason": "This line could not be found again on its page; check it against the PDF."})
    else:
        for fld in NUMBER_FIELDS.get(schema, ()):
            if _num(item.get(fld)) not in (None, Decimal(0)) and fld not in fields:
                flags.append({"field": fld, "reason": "This number was not found on the row in the PDF; check it."})
    return flags


def _plain(value: Decimal) -> str:
    return f"{value:,.3f}".rstrip("0").rstrip(".")
