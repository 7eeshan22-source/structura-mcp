"""Synthetic "messy" sample PDFs with ground truth, used by tests and the nightly regression.

Each sample is generated deterministically with PyMuPDF so the repository carries no
binary fixtures. ``SAMPLES`` maps a sample id to a builder returning
``(pdf_bytes, schema, expected)`` where ``expected`` holds the ground-truth fields the
regression scorer compares against.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pymupdf

FONT = "helv"
FS = 8.5
A4 = (595, 842)


def _w(text: str, size: float = FS) -> float:
    return pymupdf.get_text_length(text, fontname=FONT, fontsize=size)


class Canvas:
    def __init__(self) -> None:
        self.doc = pymupdf.open()
        self.page: pymupdf.Page | None = None
        self.new_page()

    def new_page(self) -> None:
        self.page = self.doc.new_page(width=A4[0], height=A4[1])

    def text(self, x: float, y: float, s: str, size: float = FS, right: bool = False) -> None:
        assert self.page is not None
        if right:
            x -= _w(s, size)
        self.page.insert_text((x, y), s, fontsize=size, fontname=FONT)

    def line(self, x0: float, y0: float, x1: float, y1: float) -> None:
        assert self.page is not None
        self.page.draw_line((x0, y0), (x1, y1), color=(0, 0, 0), width=0.6)

    def grid_row(self, cols: list[float], y: float, h: float, cells: list[str], align: list[str]) -> None:
        for i, cell in enumerate(cells):
            if not cell:
                continue
            if align[i] == "r":
                self.text(cols[i + 1] - 3, y + h - 4, cell, right=True)
            else:
                self.text(cols[i] + 3, y + h - 4, cell)

    def grid_lines(self, cols: list[float], top: float, bottom: float, row_ys: list[float]) -> None:
        for x in cols:
            self.line(x, top, x, bottom)
        for y in row_ys:
            self.line(cols[0], y, cols[-1], y)

    def bytes(self) -> bytes:
        data = self.doc.tobytes()
        self.doc.close()
        return data


def _fmt(v: Decimal | None, comma_decimal: bool = False) -> str:
    if v is None:
        return ""
    s = f"{v:,.2f}"
    if comma_decimal:
        s = s.replace(",", "X").replace(".", ",").replace("X", ".")
    return s


# ---------------------------------------------------------------------------
BOQ_ROWS: list[tuple[str | None, str, str | None, str | None, str | None]] = [
    (None, "BILL NO. 1 - SUBSTRUCTURE", None, None, None),
    ("1.01", "Excavate oversite to remove topsoil 150mm deep", "m2", "1250", "4.50"),
    ("1.02", "Excavate trench for strip foundation not exceeding 1.5m deep", "m3", "86.5", "18.75"),
    ("1.03", "Disposal of excavated material off site", "m3", "212", "12.00"),
    ("1.04", "Hardcore filling 225mm thick compacted in layers", "m2", "980", "9.80"),
    ("1.05", "Mass concrete grade C20 in strip footings", "m3", "42.25", "145.00"),
    ("1.06", "Damp proof membrane 1200 gauge polythene", "m2", "1100", "2.35"),
    (None, "BILL NO. 2 - SUPERSTRUCTURE", None, None, None),
    ("2.01", "Reinforced concrete grade C30 in columns", "m3", "18.4", "210.00"),
    ("2.02", "High yield steel reinforcement bars 12mm diameter", "t", "6.75", "1150.00"),
    ("2.03", "Formwork to sides of columns", "m2", "260", "28.50"),
    ("2.04", "Blockwork 200mm thick hollow concrete blocks", "m2", "1430", "32.00"),
    ("2.05", "Lintels precast concrete 1200mm long", "nr", "64", "38.00"),
    ("2.06", "Cement sand screed 50mm thick to floors", "m2", "1050", "11.25"),
    ("2.07", "Steel roof trusses fabricated and erected", "t", "12.5", "1980.00"),
    ("2.08", "Roof sheeting 0.5mm profiled aluminium", "m2", "1180", "24.60"),
]


def _boq_expected() -> dict[str, Any]:
    items = []
    for code, desc, unit, qty, rate in BOQ_ROWS:
        if code is None:
            continue
        q, r = Decimal(qty), Decimal(rate)  # type: ignore[arg-type]
        items.append({"item_code": code, "description": desc, "unit": unit, "qty": q, "rate": r,
                      "amount": (q * r).quantize(Decimal("0.01"))})
    total = sum((i["amount"] for i in items), Decimal("0"))
    return {"items": items, "stated_total": total, "project_name": "Riverside Clinic Extension"}


def boq_grid_multipage() -> tuple[bytes, str, dict[str, Any]]:
    """Ruled BoQ across two pages; header repeated on page 2, carried/brought forward rows."""
    expected = _boq_expected()
    c = Canvas()
    c.text(40, 50, "BILL OF QUANTITIES", size=14)
    c.text(40, 68, "Project: Riverside Clinic Extension")
    c.text(40, 80, "All rates in USD")
    cols = [40, 80, 300, 340, 400, 470, 555]
    headers = ["Item", "Description", "Unit", "Qty", "Rate", "Amount"]
    align = ["l", "l", "l", "r", "r", "r"]
    h = 16.0
    split = 9
    rows = BOQ_ROWS
    running = Decimal("0")

    def draw(page_rows: list[tuple], y0: float, closing: tuple[str, Decimal], opening: Decimal | None) -> None:
        nonlocal running
        y = y0
        ys = [y]
        c.grid_row(cols, y, h, headers, ["l"] * 6)
        y += h
        ys.append(y)
        if opening is not None:
            c.grid_row(cols, y, h, ["", "Brought forward", "", "", "", _fmt(opening)], align)
            y += h
            ys.append(y)
        for code, desc, unit, qty, rate in page_rows:
            if code is None:
                c.grid_row(cols, y, h, ["", desc, "", "", "", ""], align)
            else:
                amount = (Decimal(qty) * Decimal(rate)).quantize(Decimal("0.01"))
                running += amount
                c.grid_row(cols, y, h, [code, desc[:48], unit, qty, _fmt(Decimal(rate)), _fmt(amount)], align)
            y += h
            ys.append(y)
        c.grid_row(cols, y, h, ["", closing[0], "", "", "", _fmt(closing[1])], align)
        y += h
        ys.append(y)
        c.grid_lines(cols, y0, y, ys)

    first = rows[:split]
    draw(first, 100, ("Carried forward", Decimal("0")), None)
    carried = running
    # rewrite carried forward value: redraw text is simpler by computing beforehand
    c.doc.delete_page(0)
    c.new_page()
    c.text(40, 50, "BILL OF QUANTITIES", size=14)
    c.text(40, 68, "Project: Riverside Clinic Extension")
    c.text(40, 80, "All rates in USD")
    running = Decimal("0")
    draw(first, 100, ("Carried forward", carried), None)
    c.new_page()
    draw(rows[split:], 60, ("Grand Total", expected["stated_total"]), carried)
    return c.bytes(), "boq", expected


def boq_borderless_messy() -> tuple[bytes, str, dict[str, Any]]:
    """Borderless BoQ, EU decimal commas, wrapped descriptions, headers with currency."""
    expected = _boq_expected()
    c = Canvas()
    c.text(40, 50, "PRICED BILL - TENDER SUBMISSION", size=13)
    c.text(40, 66, "Project: Riverside Clinic Extension")
    xs = {"ref": 40, "desc": 85, "unit": 330, "qty": 400, "rate": 470, "amount": 555}
    y = 100
    c.text(xs["ref"], y, "Ref")
    c.text(xs["desc"], y, "Description of Works")
    c.text(xs["unit"], y, "U.O.M")
    c.text(xs["qty"], y, "Quantity", right=True)
    c.text(xs["rate"], y, "Rate (EUR)", right=True)
    c.text(xs["amount"], y, "Amount (EUR)", right=True)
    y += 18
    for code, desc, unit, qty, rate in BOQ_ROWS:
        if code is None:
            c.text(xs["desc"], y, desc)
            y += 14
            continue
        amount = (Decimal(qty) * Decimal(rate)).quantize(Decimal("0.01"))
        words = desc.split()
        first, second = " ".join(words[: len(words) // 2 + 1]), " ".join(words[len(words) // 2 + 1:])
        if len(desc) > 40:
            c.text(xs["ref"], y, code)
            c.text(xs["desc"], y, first)
            c.text(xs["unit"], y, unit)  # type: ignore[arg-type]
            c.text(xs["qty"], y, _fmt(Decimal(qty), True).rstrip("0").rstrip(","), right=True)
            c.text(xs["rate"], y, _fmt(Decimal(rate), True), right=True)
            c.text(xs["amount"], y, _fmt(amount, True), right=True)
            y += 11
            c.text(xs["desc"], y, second)
        else:
            c.text(xs["ref"], y, code)
            c.text(xs["desc"], y, desc)
            c.text(xs["unit"], y, unit)  # type: ignore[arg-type]
            c.text(xs["qty"], y, _fmt(Decimal(qty), True).rstrip("0").rstrip(","), right=True)
            c.text(xs["rate"], y, _fmt(Decimal(rate), True), right=True)
            c.text(xs["amount"], y, _fmt(amount, True), right=True)
        y += 16
        if y > 780:
            c.new_page()
            y = 60
    c.text(xs["desc"], y + 6, "Grand Total")
    c.text(xs["amount"], y + 6, _fmt(expected["stated_total"], True), right=True)
    return c.bytes(), "boq", expected


def boq_unknown_headers() -> tuple[bytes, str, dict[str, Any]]:
    """Grid BoQ whose header vocabulary is not in the synonym table (self-heal target).

    The nightly self-heal run is expected to learn these headers, so unit tests that need
    headers which stay unknown use ``boq_alien_headers`` instead.
    """
    return _boq_with_headers(["Pos.", "Narrative", "Meas.", "Qty", "Unit Cost", "Extn"])


def boq_alien_headers() -> tuple[bytes, str, dict[str, Any]]:
    """Like ``boq_unknown_headers`` but with headers no synonym table will ever contain.

    Deliberately not in SAMPLES, so the self-heal regression never learns them and the
    tests for the low-confidence path keep exercising it after a synonym patch.
    """
    return _boq_with_headers(["Pos.", "Qzwording", "Qzmeas", "Qty", "Unit Cost", "Qzextn"])


def _boq_with_headers(headers: list[str]) -> tuple[bytes, str, dict[str, Any]]:
    expected = _boq_expected()
    c = Canvas()
    c.text(40, 50, "SCHEDULE OF PRICES", size=13)
    c.text(40, 66, "Project: Riverside Clinic Extension")
    cols = [40, 80, 300, 340, 400, 470, 555]
    align = ["l", "l", "l", "r", "r", "r"]
    h = 16.0
    y = 90.0
    ys = [y]
    c.grid_row(cols, y, h, headers, ["l"] * 6)
    y += h
    ys.append(y)
    for code, desc, unit, qty, rate in BOQ_ROWS:
        if code is None:
            c.grid_row(cols, y, h, ["", desc, "", "", "", ""], align)
        else:
            amount = (Decimal(qty) * Decimal(rate)).quantize(Decimal("0.01"))
            c.grid_row(cols, y, h, [code, desc[:48], unit, qty, _fmt(Decimal(rate)), _fmt(amount)], align)
        y += h
        ys.append(y)
    c.grid_row(cols, y, h, ["", "Grand Total", "", "", "", _fmt(expected["stated_total"])], align)
    y += h
    ys.append(y)
    c.grid_lines(cols, 90, y, ys)
    return c.bytes(), "boq", expected


INVOICE_LINES = [
    ("SKU-1001", "Galvanised steel angle 50x50x5mm", "7216.50", "pcs", "120", "8.40", "20"),
    ("SKU-1002", "Hex bolt M12x60 grade 8.8 zinc plated", "7318.15", "box", "35", "22.50", "20"),
    ("SKU-1003", "Anchor bolt M16 chemical set", "7318.15", "pcs", "200", "3.15", "20"),
    ("SKU-1004", "Site delivery and offloading", "", "LS", "1", "150.00", "0"),
]


def invoice_grid() -> tuple[bytes, str, dict[str, Any]]:
    c = Canvas()
    c.text(40, 50, "Acme Structural Supplies Ltd", size=12)
    c.text(40, 64, "12 Foundry Road, Leeds LS1 4AB, United Kingdom")
    c.text(40, 76, "VAT Reg No: GB 123 4567 89")
    c.text(380, 50, "TAX INVOICE", size=14)
    c.text(380, 68, "Invoice No: INV-2026-0417")
    c.text(380, 80, "Invoice Date: 14/11/2026")
    c.text(380, 92, "Due Date: 14/12/2026")
    c.text(380, 104, "PO Number: PO-88213")
    c.text(40, 110, "Bill To: Northwind Construction plc")
    c.text(40, 122, "4 Harbour Street, Hull HU1 2AA")
    c.text(40, 134, "VAT No: GB 987 6543 21")
    c.text(40, 146, "Incoterms: DAP Hull")
    cols = [40, 95, 260, 305, 340, 380, 440, 480, 555]
    headers = ["Item Code", "Description", "HS Code", "UOM", "Qty", "Unit Price", "VAT %", "Net Amount"]
    align = ["l", "l", "l", "l", "r", "r", "r", "r"]
    h = 16.0
    y = 170.0
    ys = [y]
    c.grid_row(cols, y, h, headers, ["l"] * 8)
    y += h
    ys.append(y)
    items = []
    subtotal = Decimal("0")
    vat = Decimal("0")
    for code, desc, hs, unit, qty, price, rate in INVOICE_LINES:
        net = (Decimal(qty) * Decimal(price)).quantize(Decimal("0.01"))
        subtotal += net
        vat += (net * Decimal(rate) / 100).quantize(Decimal("0.01"))
        items.append({"item_code": code, "description": desc, "qty": Decimal(qty), "unit_price": Decimal(price),
                      "net_amount": net, "vat_rate": Decimal(rate)})
        c.grid_row(cols, y, h, [code, desc[:34], hs, unit, qty, _fmt(Decimal(price)), rate, _fmt(net)], align)
        y += h
        ys.append(y)
    c.grid_lines(cols, 170, y, ys)
    total = subtotal + vat
    c.text(400, y + 20, "Subtotal:")
    c.text(555, y + 20, f"GBP {_fmt(subtotal)}", right=True)
    c.text(400, y + 34, "VAT @ 20%:")
    c.text(555, y + 34, f"GBP {_fmt(vat)}", right=True)
    c.text(400, y + 48, "Total Due:")
    c.text(555, y + 48, f"GBP {_fmt(total)}", right=True)
    expected = {"line_items": items, "invoice_number": "INV-2026-0417", "subtotal": subtotal, "vat_total": vat,
                "total": total, "currency": "GBP"}
    return c.bytes(), "invoice", expected


QUOTE_LINES = [
    ("Q-01", "Ductile iron pipe DN150 class K9", "Saint-Gobain", "m", "420", "38.20", "21"),
    ("Q-02", "Gate valve DN150 PN16 flanged", "AVK", "nr", "12", "265.00", "28"),
    ("Q-03", "Fire hydrant pillar type", "Kennedy", "nr", "6", "540.00", "35"),
    ("Q-04", "Mechanical joint coupling DN150", "Viking Johnson", "nr", "60", "41.75", "14"),
]


def quote_borderless() -> tuple[bytes, str, dict[str, Any]]:
    c = Canvas()
    c.text(40, 50, "Gulf Pipeline Trading LLC", size=12)
    c.text(40, 64, "PO Box 5521, Dubai, UAE")
    c.text(40, 76, "TRN: 100234567800003")
    c.text(380, 50, "QUOTATION", size=14)
    c.text(380, 68, "Quotation No: GPT/Q/2026/311")
    c.text(380, 80, "Date: 02 Nov 2026")
    c.text(380, 92, "Valid Until: 02 Dec 2026")
    xs = {"code": 40, "desc": 80, "brand": 270, "unit": 345, "qty": 400, "price": 460, "amount": 520, "lead": 580}
    y = 130
    c.text(xs["code"], y, "Item")
    c.text(xs["desc"], y, "Description")
    c.text(xs["brand"], y, "Brand")
    c.text(xs["unit"], y, "Unit")
    c.text(xs["qty"], y, "Qty", right=True)
    c.text(xs["price"], y, "Unit Price", right=True)
    c.text(xs["amount"], y, "Amount", right=True)
    c.text(xs["lead"], y, "Lead Time", right=True)
    y += 18
    items = []
    subtotal = Decimal("0")
    for code, desc, brand, unit, qty, price, lead in QUOTE_LINES:
        amount = (Decimal(qty) * Decimal(price)).quantize(Decimal("0.01"))
        subtotal += amount
        items.append({"item_code": code, "description": desc, "qty": Decimal(qty), "unit_price": Decimal(price),
                      "amount": amount, "lead_time_days": int(lead)})
        c.text(xs["code"], y, code)
        c.text(xs["desc"], y, desc)
        c.text(xs["brand"], y, brand)
        c.text(xs["unit"], y, unit)
        c.text(xs["qty"], y, qty, right=True)
        c.text(xs["price"], y, _fmt(Decimal(price)), right=True)
        c.text(xs["amount"], y, _fmt(amount), right=True)
        c.text(xs["lead"], y, lead, right=True)
        y += 16
    tax = (subtotal * Decimal("0.05")).quantize(Decimal("0.01"))
    c.text(380, y + 20, "Subtotal: AED " + _fmt(subtotal))
    c.text(380, y + 34, "VAT 5%: AED " + _fmt(tax))
    c.text(380, y + 48, "Grand Total: AED " + _fmt(subtotal + tax))
    c.text(40, y + 80, "Payment Terms: 30 days from delivery")
    c.text(40, y + 94, "Delivery Terms: DAP Jebel Ali site")
    expected = {"items": items, "quote_number": "GPT/Q/2026/311", "subtotal": subtotal, "total": subtotal + tax,
                "currency": "AED"}
    return c.bytes(), "quote", expected


SPEC_ROWS = [
    ("Nominal diameter", "150", "mm"),
    ("Pressure rating", "16", "bar"),
    ("Body material", "Ductile iron EN-GJS-500-7", ""),
    ("Operating temperature", "-10 to 70", "°C"),
    ("Coating", "Fusion bonded epoxy 250 µm", ""),
    ("Weight", "38.5", "kg"),
]


def spec_sheet_grid() -> tuple[bytes, str, dict[str, Any]]:
    c = Canvas()
    c.text(40, 50, "Product: Resilient Seated Gate Valve DN150", size=12)
    c.text(40, 66, "Manufacturer: AVK International")
    c.text(40, 78, "Model No: 06/30-150")
    c.text(40, 90, "Complies with EN 1074-2 and ISO 7259")
    cols = [40, 230, 430, 520]
    y = 110.0
    h = 16.0
    ys = [y]
    c.grid_row(cols, y, h, ["Parameter", "Value", "Unit"], ["l", "l", "l"])
    y += h
    ys.append(y)
    for name, value, unit in SPEC_ROWS:
        c.grid_row(cols, y, h, [name, value, unit], ["l", "l", "l"])
        y += h
        ys.append(y)
    c.grid_lines(cols, 110, y, ys)
    expected = {"attributes": [{"name": n, "value": v, "unit": u or None} for n, v, u in SPEC_ROWS],
                "manufacturer": "AVK International"}
    return c.bytes(), "spec_sheet", expected


def scanned_like() -> tuple[bytes, str, dict[str, Any]]:
    """A page with no text layer (image only) - deterministic extraction must defer to the LLM."""
    src = pymupdf.open()
    page = src.new_page(width=A4[0], height=A4[1])
    page.insert_text((40, 60), "Item 1.01 Excavate 100 m3 @ 10.00 = 1,000.00", fontsize=10, fontname=FONT)
    pix = page.get_pixmap(dpi=72)
    out = pymupdf.open()
    p2 = out.new_page(width=A4[0], height=A4[1])
    p2.insert_image(p2.rect, pixmap=pix)
    data = out.tobytes()
    src.close()
    out.close()
    return data, "boq", {"items": []}


SAMPLES: dict[str, Callable[[], tuple[bytes, str, dict[str, Any]]]] = {
    "boq_grid_multipage": boq_grid_multipage,
    "boq_borderless_messy": boq_borderless_messy,
    "boq_unknown_headers": boq_unknown_headers,
    "invoice_grid": invoice_grid,
    "quote_borderless": quote_borderless,
    "spec_sheet_grid": spec_sheet_grid,
}
