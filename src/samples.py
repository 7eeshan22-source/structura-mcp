"""Built-in sample documents for the no-sign-up playground.

The home page lets a visitor read a real PDF before they have a key. Only these samples can be
read that way, so the free playground costs nothing but a little CPU (each result is cached), and
no visitor file is ever read without a key.

The PDFs are drawn here with PyMuPDF, so the repository carries no binary files. They are made-up
documents for made-up companies. Each one has something worth seeing: the bill has one line whose
quantity x rate is wrong, the invoice carries VAT, and the quote has lead times.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from typing import Any

import pymupdf

FONT, BOLD = "helv", "hebo"
PAGE = (595, 842)
INK = (0.09, 0.13, 0.17)
FORM = (0.05, 0.23, 0.18)
TINT = (0.86, 0.92, 0.85)


@dataclass(frozen=True)
class Sample:
    name: str
    schema: str
    title: str
    blurb: str
    file_name: str


SAMPLES: dict[str, Sample] = {
    "boq": Sample("boq", "boq", "Bill of Quantities",
                  "Two sections of a substructure bill. One line's quantity x rate doesn't match its amount.",
                  "sample-bill-of-quantities.pdf"),
    "invoice": Sample("invoice", "invoice", "Tax invoice",
                      "A supplier's VAT invoice with item codes, HS codes, VAT and a total due.",
                      "sample-tax-invoice.pdf"),
    "quote": Sample("quote", "quote", "Supplier quotation",
                    "A supplier's quote with brands, unit prices and lead times.",
                    "sample-supplier-quote.pdf"),
}


def _money(v: Decimal, places: int = 2) -> str:
    return f"{v:,.{places}f}"


class _Sheet:
    def __init__(self) -> None:
        self.doc = pymupdf.open()
        self.page = self.doc.new_page(width=PAGE[0], height=PAGE[1])

    def text(self, x: float, y: float, s: str, size: float = 8.5, bold: bool = False, right: bool = False,
             color: tuple[float, float, float] = INK) -> None:
        font = BOLD if bold else FONT
        if right:
            x -= pymupdf.get_text_length(s, fontname=font, fontsize=size)
        self.page.insert_text((x, y), s, fontsize=size, fontname=font, color=color)

    def table(self, cols: list[float], top: float, headers: list[str], rows: list[list[str]],
              align: list[str], row_h: float = 17.0) -> float:
        """A ruled table; returns the y below its last row."""
        self.page.draw_rect(pymupdf.Rect(cols[0], top, cols[-1], top + row_h), color=None, fill=TINT)
        ys = [top]
        y = top
        for r, cells in enumerate([headers, *rows]):
            for i, cell in enumerate(cells):
                if not cell:
                    continue
                if align[i] == "r" and r:
                    self.text(cols[i + 1] - 4, y + row_h - 5, cell, right=True)
                else:
                    self.text(cols[i] + 4, y + row_h - 5, cell, bold=r == 0, color=FORM if r == 0 else INK)
            y += row_h
            ys.append(y)
        for x in cols:
            self.page.draw_line((x, top), (x, y), color=FORM, width=0.6)
        for yy in ys:
            self.page.draw_line((cols[0], yy), (cols[-1], yy), color=FORM, width=0.6)
        return y

    def bytes(self) -> bytes:
        self.doc.set_metadata({"title": "StructuraMCP sample", "creator": "StructuraMCP", "producer": "StructuraMCP"})
        data = self.doc.tobytes(garbage=3, deflate=True, no_new_id=True)
        self.doc.close()
        return data


BOQ_LINES = [
    # (item, description, unit, qty, rate, printed amount); A1.3's amount is printed wrong on purpose.
    ("A1.1", "Excavate to reduce levels, max 1.5 m deep", "m3", "420", "3.25", None),
    ("A1.2", "Concrete blinding 75 mm thick", "m2", "180", "4.80", None),
    ("A1.3", "Reinforced concrete C35 in footings", "m3", "64", "58.50", "3474.00"),
    ("A1.4", "Formwork to sides of footings", "m2", "96", "6.25", None),
    ("B2.1", "Blockwork 200 mm hollow, in walls", "m2", "1240", "2.15", None),
    ("B2.2", "Damp proof course 150 mm wide", "m", "310", "0.90", None),
]


def _boq_pdf() -> bytes:
    s = _Sheet()
    s.text(40, 52, "BILL OF QUANTITIES No. 1: SUBSTRUCTURE", size=13, bold=True)
    s.text(40, 68, "Project: Harbour View Clinic, Phase 2")
    s.text(555, 52, "Tender issue", size=9, right=True, color=FORM)
    s.text(555, 68, "Currency: USD", size=9, right=True)
    cols = [40, 85, 330, 370, 420, 475, 555]
    headers = ["Item", "Description", "Unit", "Qty", "Rate", "Amount"]
    rows: list[list[str]] = []
    total = Decimal("0")
    for item, desc, unit, qty, rate, printed in BOQ_LINES:
        amount = Decimal(printed) if printed else Decimal(qty) * Decimal(rate)
        total += amount
        rows.append([item, desc, unit, f"{Decimal(qty):,}", _money(Decimal(rate)), _money(amount)])
    y = s.table(cols, 90, headers, rows, ["l", "l", "l", "r", "r", "r"])
    s.text(330, y + 18, "Total", bold=True)
    s.text(551, y + 18, _money(total), bold=True, right=True)
    s.text(40, y + 52, "Sample document made by StructuraMCP for its playground. Companies and figures are made up.",
           size=7, color=FORM)
    return s.bytes()


INVOICE_LINES = [
    ("HV-210", "Galvanised steel lintel 1200 mm", "7308.90", "pcs", "40", "18.60", "20"),
    ("HV-305", "Wall tie stainless 200 mm, box of 250", "7318.15", "box", "12", "34.00", "20"),
    ("HV-412", "Cavity tray with stop ends", "3925.90", "pcs", "60", "4.75", "20"),
    ("DEL-01", "Delivery to site", "", "LS", "1", "85.00", "20"),
]


def _invoice_pdf() -> bytes:
    s = _Sheet()
    s.text(40, 52, "Northgate Building Supplies Ltd", size=12, bold=True)
    s.text(40, 66, "7 Mill Lane, Bristol BS1 6QA, United Kingdom")
    s.text(40, 78, "VAT Reg No: GB 246 8135 79")
    s.text(380, 52, "TAX INVOICE", size=14, bold=True, color=FORM)
    s.text(380, 70, "Invoice No: NBS-2026-1182")
    s.text(380, 82, "Invoice Date: 03/12/2026")
    s.text(380, 94, "Due Date: 02/01/2027")
    s.text(380, 106, "PO Number: PO-55190")
    s.text(40, 112, "Bill To: Harbour View Clinic Contractors Ltd")
    s.text(40, 124, "21 Quay Street, Bristol BS1 4DB")
    cols = [40, 92, 262, 306, 340, 380, 440, 480, 555]
    headers = ["Item Code", "Description", "HS Code", "UOM", "Qty", "Unit Price", "VAT %", "Net Amount"]
    rows = []
    subtotal = vat = Decimal("0")
    for code, desc, hs, unit, qty, price, rate in INVOICE_LINES:
        net = (Decimal(qty) * Decimal(price)).quantize(Decimal("0.01"))
        subtotal += net
        vat += (net * Decimal(rate) / 100).quantize(Decimal("0.01"))
        rows.append([code, desc[:34], hs, unit, qty, _money(Decimal(price)), rate, _money(net)])
    y = s.table(cols, 150, headers, rows, ["l", "l", "l", "l", "r", "r", "r", "r"])
    s.text(400, y + 20, "Subtotal:")
    s.text(555, y + 20, f"GBP {_money(subtotal)}", right=True)
    s.text(400, y + 34, "VAT @ 20%:")
    s.text(555, y + 34, f"GBP {_money(vat)}", right=True)
    s.text(400, y + 48, "Total Due:", bold=True)
    s.text(555, y + 48, f"GBP {_money(subtotal + vat)}", bold=True, right=True)
    s.text(40, y + 80, "Sample document made by StructuraMCP for its playground. Companies and figures are made up.",
           size=7, color=FORM)
    return s.bytes()


QUOTE_LINES = [
    ("1", "uPVC soil pipe 110 mm, 3 m", "Polypipe", "nr", "48", "21.40", "7"),
    ("2", "Inspection chamber 450 mm", "Wavin", "nr", "6", "96.00", "14"),
    ("3", "Gully trap with grating", "Polypipe", "nr", "10", "38.50", "7"),
    ("4", "Pipe coupling 110 mm", "Wavin", "nr", "60", "3.20", "3"),
]


def _quote_pdf() -> bytes:
    s = _Sheet()
    s.text(40, 52, "Riverside Drainage Supplies", size=12, bold=True)
    s.text(40, 66, "Unit 4, Wharf Road, Gloucester GL2 5DQ")
    s.text(380, 52, "QUOTATION", size=14, bold=True, color=FORM)
    s.text(380, 70, "Quotation No: RDS-Q-7731")
    s.text(380, 82, "Date: 01 Dec 2026")
    s.text(380, 94, "Valid Until: 31 Dec 2026")
    s.text(40, 100, "To: Harbour View Clinic Contractors Ltd")
    cols = [40, 62, 200, 252, 280, 310, 366, 450, 555]
    headers = ["No.", "Description", "Brand", "Unit", "Qty", "Unit Price", "Lead Time (days)", "Amount"]
    rows = []
    total = Decimal("0")
    for no, desc, brand, unit, qty, price, lead in QUOTE_LINES:
        amount = Decimal(qty) * Decimal(price)
        total += amount
        rows.append([no, desc, brand, unit, qty, _money(Decimal(price)), lead, _money(amount)])
    y = s.table(cols, 130, headers, rows, ["l", "l", "l", "l", "r", "r", "r", "r"])
    s.text(400, y + 20, "Grand Total:", bold=True)
    s.text(555, y + 20, _money(total), bold=True, right=True)
    s.text(40, y + 44, "Prices in GBP, excluding VAT. Delivery included.")
    s.text(40, y + 74, "Sample document made by StructuraMCP for its playground. Companies and figures are made up.",
           size=7, color=FORM)
    return s.bytes()


_BUILDERS = {"boq": _boq_pdf, "invoice": _invoice_pdf, "quote": _quote_pdf}


@cache
def sample_pdf(name: str) -> bytes:
    if name not in _BUILDERS:
        raise KeyError(name)
    return _BUILDERS[name]()


def catalog(base_url: str = "") -> list[dict[str, Any]]:
    base = base_url.rstrip("/")
    return [{"name": s.name, "schema": s.schema, "title": s.title, "description": s.blurb, "pages": 1,
             "file_name": s.file_name, "pdf_url": f"{base}/v1/samples/{s.name}.pdf",
             "preview_url": f"{base}/v1/samples/{s.name}/preview.png",
             "parse_url": f"{base}/v1/samples/{s.name}/parse"} for s in SAMPLES.values()]


_results: dict[str, dict[str, Any]] = {}
_locks: dict[str, asyncio.Lock] = {}


async def parse_sample(services: Any, name: str) -> dict[str, Any]:
    """Read a built-in sample with the real parser, free and without a key.

    Deterministic only (no LLM), and cached per process, so repeated clicks cost nothing."""
    from src.services import result_payload

    sample = SAMPLES[name]
    if name in _results:
        return {**_results[name], "cache_hit": True}
    lock = _locks.setdefault(name, asyncio.Lock())
    async with lock:
        if name not in _results:
            pdf = sample_pdf(name)
            outcome = await services.pipeline.parse(pdf, sample.schema, key_id=None, allow_llm=False)
            result = result_payload(outcome, sample.schema, output_format="both")
            result["billing"] = {"pages_charged": 0, "amount_usd": 0.0, "sample": True,
                                 "note": "Built-in samples are free. Your own files need a key."}
            result["sample"] = {"name": sample.name, "title": sample.title, "file_name": sample.file_name}
            _results[name] = result
    return _results[name]


def clear_cache() -> None:
    _results.clear()
