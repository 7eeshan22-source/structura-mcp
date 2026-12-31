"""Turn parsed documents into working Excel workbooks.

A BoQ becomes a priced bill with section headings, live section and grand totals
(SUBTOTAL formulas), a "Qty x Rate" check column and the stated totals beside the
computed ones. Unpriced lines get a live Amount formula, so a contractor can type
rates straight into the sheet. Quotes, invoices and spec sheets get a formatted
line table plus a Details sheet; several quotes can be exported side by side.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from src.exports.xlsx_writer import Cell, Sheet, Style, build_xlsx, ref, safe_sheet_name
from src.regions import currency_decimals
from src.schemas import SchemaSpec
from src.schemas.quote import QuoteComparison, SupplierQuote, compare_quotes

MONEY_FIELDS = {"rate", "amount", "unit_price", "net_amount", "taxable_amount", "vat_amount"}

HEADER = Style(bold=True, fill="FFDDE4EE", wrap=True)
TITLE = Style(bold=True, size=14)
LABEL = Style(bold=True)
WRAP = Style(wrap=True)
SECTION = Style(bold=True, fill="FFF1F4F8")
NOTE = Style(italic=True, color="FF666666")
FLAG = Style(fill="FFFFE7A8")
GOOD = Style(fill="FFD9F2DC")

LABELS = {
    "item_code": "Item", "description": "Description", "unit": "Unit", "qty": "Qty", "rate": "Rate",
    "amount": "Amount", "unit_price": "Unit price", "net_amount": "Net amount", "vat_rate": "VAT %",
    "hs_code": "HS code", "country_of_origin": "Origin", "brand_model": "Brand / model",
    "lead_time_days": "Lead time (days)", "page": "Page", "section": "Section", "name": "Attribute",
    "value": "Value", "arithmetic_ok": "Qty x price agrees",
}
WIDTHS = {"description": 60, "name": 30, "value": 40, "brand_model": 24, "section": 24, "item_code": 10,
          "country_of_origin": 14, "hs_code": 12, "lead_time_days": 12}


def decimals_for(currency: str | None) -> int:
    return currency_decimals(currency)


def money_format(currency: str | None) -> str:
    places = decimals_for(currency)
    return "#,##0." + "0" * places if places else "#,##0"


def _num(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001 - anything non-numeric is simply "no value"
        return None


def _q(v: Decimal, currency: str | None) -> Decimal:
    return v.quantize(Decimal(1).scaleb(-decimals_for(currency)))


def _details_sheet(document: dict[str, Any], skip: str, taken: set[str], title: str = "Details") -> Sheet:
    """Header fields (supplier, numbers, dates, terms, totals) as a two-column list."""
    sheet = Sheet(safe_sheet_name(title, taken), widths={0: 28, 1: 60}, landscape=False)
    for key, value in document.items():
        if key == skip or isinstance(value, list) and not value:
            continue
        label = key.replace("_", " ").capitalize()
        if isinstance(value, dict):
            for sub, v in value.items():
                if v not in (None, ""):
                    sheet.add(Cell(f"{label}: {sub.replace('_', ' ')}", LABEL), Cell(v, WRAP))
        elif isinstance(value, list):
            for entry in value:
                text = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in entry.items() if v is not None) \
                    if isinstance(entry, dict) else str(entry)
                sheet.add(Cell(label, LABEL), Cell(text, WRAP))
        elif value is not None:
            sheet.add(Cell(label, LABEL), Cell(value, WRAP))
    if not sheet.rows:
        sheet.add(Cell("No header details were found in this document.", NOTE))
    return sheet


# ---------------------------------------------------------------------------
# Bill of Quantities
# ---------------------------------------------------------------------------
def boq_sheet(document: dict[str, Any], taken: set[str], name: str = "BoQ") -> Sheet:
    currency = document.get("currency")
    money = Style(num_format=money_format(currency))
    money_bold = Style(num_format=money_format(currency), bold=True, border_top=True)
    money_flag = Style(num_format=money_format(currency), fill="FFFFE7A8")
    s = Sheet(safe_sheet_name(name, taken),
              widths={0: 10, 1: 60, 2: 8, 3: 11, 4: 13, 5: 15, 6: 15, 7: 13, 8: 7})
    D, E, F, G, LAST = 3, 4, 5, 6, 8  # column indexes: Qty, Rate, Amount, Qty x Rate, Page

    s.add(Cell("Bill of Quantities", TITLE))
    for label, key in (("Project", "project_name"), ("Contractor", "contractor"), ("Currency", "currency")):
        if document.get(key):
            s.add(Cell(label, LABEL), Cell(document[key]))
    s.add(Cell("Amount is the figure printed in the bill. Qty x Rate and Difference are live checks; "
               "a yellow line means the printed amount doesn't match qty x rate.", NOTE))
    s.blank()
    header = s.add(*(Cell(t, HEADER) for t in
                     ("Item", "Description", "Unit", "Qty", "Rate", "Amount", "Qty x Rate", "Difference", "Page")))
    s.freeze_rows = header + 1
    s.print_title_row = header

    items = document.get("items") or []
    first_item_row: int | None = None
    section_start: int | None = None
    current: str | None = None
    section_cache = Decimal(0)
    grand_cache = Decimal(0)

    def close_section() -> None:
        nonlocal section_start, section_cache
        if section_start is not None and current:
            last = len(s.rows) - 1
            s.add(None, Cell(f"Total for {current}", LABEL), None, None, None,
                  Cell(_q(section_cache, currency), money_bold,
                       formula=f"SUBTOTAL(9,{ref(section_start, F)}:{ref(last, F)})"))
        section_start, section_cache = None, Decimal(0)

    for item in items:
        sec = item.get("section")
        if sec and sec != current:
            close_section()
            current = sec
            s.add(None, Cell(sec, SECTION), *(Cell(None, SECTION) for _ in range(7)))
        r = len(s.rows)
        if first_item_row is None:
            first_item_row = r
        if section_start is None and current:
            section_start = r
        qty, rate, amount = _num(item.get("qty")), _num(item.get("rate")), _num(item.get("amount"))
        bad = item.get("arithmetic_ok") is False
        mstyle = money_flag if bad else money
        row: list[Cell | None] = [Cell(item.get("item_code")), Cell(item.get("description"), WRAP),
                                  Cell(item.get("unit")), Cell(qty), Cell(rate, money)]
        if amount is not None:
            row.append(Cell(amount, mstyle))
            if qty is not None and rate is not None:
                product = _q(qty * rate, currency)
                row.append(Cell(product, mstyle, formula=f"{ref(r, D)}*{ref(r, E)}"))
                row.append(Cell(amount - product, mstyle, formula=f"{ref(r, F)}-{ref(r, G)}"))
            else:
                row += [None, None]
        elif qty is not None:
            # Unpriced line: the amount fills itself in when a rate is typed.
            cached = _q(qty * rate, currency) if rate is not None else None
            row.append(Cell(cached, money, formula=f'IF({ref(r, E)}="","",{ref(r, D)}*{ref(r, E)})'))
            row += [None, None]
            amount = cached
        else:
            row += [None, None, None]
        row.append(Cell(item.get("page")))
        s.add(*row)
        if amount is not None:
            section_cache += amount
            grand_cache += amount
    close_section()

    if first_item_row is None:
        s.add(None, Cell("No line items were found in this document.", NOTE))
        return s
    last_row = len(s.rows) - 1
    s.autofilter = (header, 0, last_row, LAST)
    s.blank()
    computed = s.add(None, Cell("Total of all lines", LABEL), None, None, None,
                     Cell(_q(grand_cache, currency), money_bold,
                          formula=f"SUBTOTAL(9,{ref(first_item_row, F)}:{ref(last_row, F)})"))
    stated_rows = {}
    for label, key in (("Subtotal printed in the bill", "stated_subtotal"),
                       ("VAT printed in the bill", "stated_vat"),
                       ("Total printed in the bill", "stated_total")):
        if document.get(key) is not None:
            stated_rows[key] = s.add(None, Cell(label, LABEL), None, None, None,
                                     Cell(_num(document[key]), money))
    # Lines should add up to the printed subtotal, or to the printed total when no VAT line is shown.
    check: str | None = "stated_subtotal" if "stated_subtotal" in stated_rows else (
        "stated_total" if "stated_total" in stated_rows and "stated_vat" not in stated_rows else None)
    if check is not None:
        diff = (_num(document[check]) or Decimal(0)) - _q(grand_cache, currency)
        s.add(None, Cell("Difference: printed minus lines", LABEL), None, None, None,
              Cell(diff, money_flag if abs(diff) > Decimal("0.005") else money,
                   formula=f"{ref(stated_rows[check], F)}-{ref(computed, F)}"))
    return s


# ---------------------------------------------------------------------------
# Quotes, invoices, spec sheets
# ---------------------------------------------------------------------------
_TITLES = {"quote": "Supplier quote", "invoice": "Invoice", "spec_sheet": "Spec sheet"}
_AMOUNT_FIELD = {"quote": "amount", "invoice": "net_amount"}
_STATED = {
    "quote": (("Subtotal printed", "subtotal"), ("Tax printed", "tax"), ("Total printed", "total")),
    "invoice": (("Subtotal printed", "subtotal"), ("VAT printed", "vat_total"), ("Total printed", "total")),
}


def line_sheet(spec: SchemaSpec, document: dict[str, Any], taken: set[str], name: str | None = None) -> Sheet:
    currency = document.get("currency")
    money = Style(num_format=money_format(currency))
    money_bold = Style(num_format=money_format(currency), bold=True, border_top=True)
    money_flag = Style(num_format=money_format(currency), fill="FFFFE7A8")
    cols = [c for c in spec.csv_columns if c != "arithmetic_ok"]
    has_check = "arithmetic_ok" in spec.csv_columns
    s = Sheet(safe_sheet_name(name or _TITLES.get(spec.name, spec.name), taken),
              widths={i: WIDTHS.get(c, 13) for i, c in enumerate(cols)})
    s.add(Cell(_TITLES.get(spec.name, spec.name.title()), TITLE))
    party = (document.get("supplier") or document.get("seller") or {}) if isinstance(
        document.get("supplier") or document.get("seller"), dict) else {}
    if party.get("name"):
        s.add(Cell("From", LABEL), Cell(party["name"]))
    for label, key in (("Number", "quote_number"), ("Number", "invoice_number"), ("Product", "product_name"),
                       ("Currency", "currency")):
        if document.get(key):
            s.add(Cell(label, LABEL), Cell(document[key]))
    if has_check:
        s.add(Cell("A yellow line means qty x price doesn't match the printed amount.", NOTE))
    s.blank()
    header = s.add(*(Cell(LABELS.get(c, c.replace("_", " ").capitalize()), HEADER) for c in cols))
    s.freeze_rows = header + 1
    s.print_title_row = header
    items = document.get(spec.line_items_field) or []
    for item in items:
        bad = has_check and item.get("arithmetic_ok") is False
        row = []
        for c in cols:
            v = item.get(c)
            if c in MONEY_FIELDS:
                row.append(Cell(_num(v), money_flag if bad else money))
            elif c in ("qty", "vat_rate"):
                row.append(Cell(_num(v)))
            else:
                row.append(Cell(v, WRAP if c in ("description", "value") else Style()))
        s.add(*row)
    if not items:
        s.add(Cell("No line items were found in this document.", NOTE))
        return s
    first, last = header + 1, len(s.rows) - 1
    s.autofilter = (header, 0, last, len(cols) - 1)
    amount_field = _AMOUNT_FIELD.get(spec.name)
    if amount_field in cols:
        ac = cols.index(amount_field)
        lc = max(ac - 1, 0)
        total = sum((x for x in (_num(i.get(amount_field)) for i in items) if x is not None), Decimal(0))
        s.blank()
        pad: list[Cell | None] = [None] * lc
        computed = s.add(*pad, Cell("Total of all lines", LABEL),
                         Cell(_q(total, currency), money_bold, formula=f"SUM({ref(first, ac)}:{ref(last, ac)})"))
        stated_sub = None
        for label, key in _STATED.get(spec.name, ()):
            if document.get(key) is not None:
                r = s.add(*pad, Cell(label, LABEL), Cell(_num(document[key]), money))
                if key == "subtotal":
                    stated_sub = r
        if stated_sub is not None:
            diff = (_num(document.get("subtotal")) or Decimal(0)) - _q(total, currency)
            s.add(*pad, Cell("Difference: printed subtotal minus lines", LABEL),
                  Cell(diff, money_flag if abs(diff) > Decimal("0.005") else money,
                       formula=f"{ref(stated_sub, ac)}-{ref(computed, ac)}"))
    return s


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------
def _plain(document: BaseModel | dict[str, Any]) -> dict[str, Any]:
    return document.model_dump(mode="json") if isinstance(document, BaseModel) else document


def document_to_xlsx(spec: SchemaSpec, document: BaseModel | dict[str, Any]) -> bytes:
    """One parsed document -> workbook with the line sheet and a Details sheet."""
    doc = _plain(document)
    taken: set[str] = set()
    main = boq_sheet(doc, taken) if spec.name == "boq" else line_sheet(spec, doc, taken)
    return build_xlsx([main, _details_sheet(doc, spec.line_items_field, taken)])


def comparison_sheet(comparison: QuoteComparison, quotes: list[SupplierQuote], taken: set[str]) -> Sheet:
    currencies = {q.currency for q in quotes if q.currency}
    currency = next(iter(currencies)) if len(currencies) == 1 else None
    money = Style(num_format=money_format(currency))
    money_best = Style(num_format=money_format(currency), fill="FFD9F2DC", bold=True)
    money_bold = Style(num_format=money_format(currency), bold=True, border_top=True)
    suppliers = list(comparison.supplier_totals)
    n = len(suppliers)
    low_col, best_col, gap_col = 2 + n, 3 + n, 4 + n
    s = Sheet(safe_sheet_name("Comparison", taken),
              widths={0: 10, 1: 50, **{2 + i: 16 for i in range(n)}, low_col: 14, best_col: 20, gap_col: 14})
    s.add(Cell("Quote comparison: unit prices", TITLE))
    if comparison.currency_mismatch:
        s.add(Cell("These quotes use different currencies, so the prices aren't directly comparable.",
                   Style(bold=True, color="FF9C0006")))
    elif currency:
        s.add(Cell("Currency", LABEL), Cell(currency))
    s.add(Cell("Green marks the lowest unit price on each line. Spread is highest minus lowest.", NOTE))
    s.blank()
    header = s.add(Cell("Item", HEADER), Cell("Description", HEADER), *(Cell(x, HEADER) for x in suppliers),
                   Cell("Lowest", HEADER), Cell("Lowest from", HEADER), Cell("Spread", HEADER))
    s.freeze_rows = header + 1
    s.print_title_row = header
    for row in comparison.rows:
        r = len(s.rows)
        prices = {o.supplier: o.unit_price for o in row.offers}
        present = [p for p in prices.values() if p is not None]
        low = min(present) if present else None
        cells: list[Cell | None] = [Cell(row.key), Cell(row.description, WRAP)]
        for sup in suppliers:
            p = prices.get(sup)
            cells.append(Cell(p, money_best if p is not None and p == low and len(present) > 1 else money))
        rng = f"{ref(r, 2)}:{ref(r, 1 + n)}"
        cells.append(Cell(low if low is not None else "", money,
                          formula=f'IF(COUNT({rng})=0,"",MIN({rng}))'))
        cells.append(Cell(row.best_supplier))
        spread = (max(present) - low) if present and low is not None else None
        cells.append(Cell(spread if spread is not None else "", money,
                          formula=f'IF(COUNT({rng})<2,"",MAX({rng})-MIN({rng}))'))
        s.add(*cells)
    last = len(s.rows) - 1
    s.autofilter = (header, 0, last, gap_col)
    s.blank()
    s.add(None, Cell("Quote total", LABEL),
          *(Cell(_num(comparison.supplier_totals.get(x)), money_bold) for x in suppliers),
          None, Cell(comparison.cheapest_supplier, LABEL))
    if comparison.same_work_totals is not None:
        added, same = comparison.added_for_missing or {}, comparison.same_work_totals
        s.add(None, Cell("Lines not priced", LABEL), *(Cell(comparison.not_quoted.get(x, 0)) for x in suppliers))
        s.add(None, Cell("Added for those lines", LABEL), *(Cell(_num(added.get(x)), money) for x in suppliers))
        s.add(None, Cell("Total for the same work, before tax", LABEL),
              *(Cell(_num(same.get(x)), money_bold) for x in suppliers), None, Cell(comparison.cheapest_on_same_work, LABEL))
        s.add(None, Cell("A line that a supplier left out is priced at the highest other quote for it. Ask the supplier to confirm.",
                         NOTE))
    return s


def comparison_to_xlsx(quotes: list[SupplierQuote]) -> bytes:
    """Side-by-side comparison sheet, then one sheet per quote."""
    from src.schemas import SCHEMAS

    taken: set[str] = set()
    comparison = compare_quotes(quotes)
    sheets = [comparison_sheet(comparison, quotes, taken)]
    for i, q in enumerate(quotes):
        name = q.supplier.name or f"Supplier {i + 1}"
        sheets.append(line_sheet(SCHEMAS["quote"], _plain(q), taken, name=name))
    return build_xlsx(sheets)


_TOTAL_KEYS = ("stated_total", "total", "computed_total")


def batch_to_xlsx(files: list[tuple[str, SchemaSpec, dict[str, Any]]]) -> bytes:
    """Several parsed documents in one workbook: a Summary sheet, then one sheet per file."""
    taken: set[str] = {"Summary"}
    summary = Sheet("Summary", widths={0: 40, 1: 18, 2: 10, 3: 18, 4: 14, 5: 10, 6: 16})
    summary.add(Cell("Documents in this workbook", TITLE))
    summary.add(Cell("One row per file. Each file has its own sheet; a flagged line is highlighted there.", NOTE))
    summary.blank()
    header = summary.add(*(Cell(h, HEADER) for h in (
        "File", "Type", "Lines", "Lines to check (qty x rate)", "Totals match", "Currency", "Total")))
    summary.freeze_rows = header + 1
    sheets: list[Sheet] = []
    for name, spec, doc in files:
        items = doc.get(spec.line_items_field) or []
        bad = sum(1 for i in items if isinstance(i, dict) and i.get("arithmetic_ok") is False)
        reconcile = doc.get("totals_reconcile")
        total = next((doc[k] for k in _TOTAL_KEYS if doc.get(k) is not None), None)
        currency = doc.get("currency")
        summary.add(Cell(name), Cell(_TITLES.get(spec.name, "Bill of Quantities" if spec.name == "boq" else spec.name)),
                    Cell(len(items)), Cell(bad, FLAG if bad else Style()),
                    Cell("" if reconcile is None else ("yes" if reconcile else "NO"),
                         Style() if reconcile is None else (GOOD if reconcile else FLAG)),
                    Cell(currency or ""), Cell(_num(total), Style(num_format=money_format(currency))))
        sheet_name = name.rsplit(".", 1)[0] if name.lower().endswith(".pdf") else name
        sheets.append(boq_sheet(doc, taken, name=sheet_name) if spec.name == "boq"
                      else line_sheet(spec, doc, taken, name=sheet_name))
    summary.autofilter = (header, 0, len(summary.rows) - 1, 6)
    return build_xlsx([summary, *sheets])


# ---------------------------------------------------------------------------
# Drawing takeoff
# ---------------------------------------------------------------------------
def _table(name: str, taken: set[str], title: str, columns: list[tuple[str, str, float]],
           rows: list[dict[str, Any]], total_cols: tuple[str, ...] = (), note: str | None = None) -> Sheet:
    """columns: (key, header, width). Numbers in total_cols get a live SUM row."""
    s = Sheet(safe_sheet_name(name, taken), widths={i: w for i, (_, _, w) in enumerate(columns)})
    s.add(Cell(title, TITLE))
    if note:
        s.add(Cell(note, NOTE))
    s.blank()
    header = s.add(*(Cell(h, HEADER) for _, h, _ in columns))
    s.freeze_rows, s.print_title_row = header + 1, header
    qty = Style(num_format="#,##0.00")
    for row in rows:
        flag = row.get("area_matches_stated") is False or bool(row.get("_flag"))
        cells: list[Cell | None] = []
        for key, _, _ in columns:
            v = row.get(key)
            if isinstance(v, list):
                v = ", ".join(map(str, v))
            if isinstance(v, bool):
                v = "Yes" if v else "No"
            num = isinstance(v, (int, float)) and not isinstance(v, bool) and key not in ("page",)
            cells.append(Cell(v, (FLAG if flag else qty) if num and key != "count" else (FLAG if flag else Style())))
        s.add(*cells)
    if not rows:
        s.add(Cell("Nothing of this kind was found.", NOTE))
        return s
    first, last = header + 1, len(s.rows) - 1
    s.autofilter = (header, 0, last, len(columns) - 1)
    if total_cols:
        totals: list[Cell | None] = [Cell("Total", LABEL)] + [None] * (len(columns) - 1)
        for i, (key, _, _) in enumerate(columns):
            if key in total_cols:
                cached = sum(float(r.get(key) or 0) for r in rows)
                totals[i] = Cell(round(cached, 3), Style(num_format="#,##0.00", bold=True, border_top=True),
                                 formula=f"SUM({ref(first, i)}:{ref(last, i)})")
        s.blank()
        s.add(*totals)
    return s


def takeoff_to_xlsx(result: dict[str, Any]) -> bytes:
    """Rooms, areas, lengths and counts from /v1/takeoff, one sheet each, with live totals."""
    pages = [p for p in result.get("pages") or [] if isinstance(p, dict)]
    taken: set[str] = set()

    def rows(kind: str) -> list[dict[str, Any]]:
        return [{"page": p.get("page"), **r} for p in pages for r in (p.get(kind) or []) if isinstance(r, dict)]

    metric = all(p.get("scale") for p in pages)
    a, ln = ("area_m2", "length_m") if metric else ("area_mm2", "length_mm")
    per = "perimeter_m" if metric else "perimeter_mm"
    au, lu = ("m2", "m") if metric else ("mm2 on paper", "mm on paper")
    sheets = [
        _table("Sheets", taken, "Drawing sheets", [("page", "Page", 7), ("paper", "Paper", 22), ("scale", "Scale", 14),
                                                   ("scale_source", "Scale from", 14), ("notes", "Notes", 90)],
               [{k: p.get(k) for k in ("page", "paper", "scale", "scale_source", "notes")} for p in pages]),
        _table("Rooms", taken, "Rooms", [("page", "Page", 7), ("name", "Room", 30), (a, f"Area ({au})", 14),
                                         (per, f"Perimeter ({lu})", 16), ("stated_area_m2", "Area written (m2)", 16),
                                         ("area_matches_stated", "Matches", 10), ("confidence", "Confidence", 12),
                                         ("source", "Read from", 12)],
               rows("rooms"), total_cols=(a,), note="Yellow rows: the measured area differs from the area written "
                                                     "in the room."),
        _table("Areas", taken, "Areas by layer and colour",
               [("page", "Page", 7), ("group", "Group", 40), ("source", "From", 10), ("shapes", "Shapes", 9),
                (a, f"Area ({au})", 14), (per, f"Perimeter ({lu})", 16)], rows("areas")),
        _table("Lengths", taken, "Lengths by layer, colour and line weight",
               [("page", "Page", 7), ("group", "Group", 44), ("pieces", "Pieces", 9), (ln, f"Length ({lu})", 16)],
               rows("lengths")),
        _table("Counts", taken, "Symbol counts", [("page", "Page", 7), ("symbol", "Symbol", 9), ("count", "Count", 9),
                                                  ("layer", "Layer", 20), ("colors", "Colours", 20),
                                                  ("size_mm_on_paper", "Size on paper (mm)", 18)], rows("counts")),
        _table("Tags", taken, "Tags (door, window and other marks)",
               [("page", "Page", 7), ("tag", "Tag", 12), ("count", "Count", 9)], rows("tags")),
    ]
    return build_xlsx(sheets)


def markups_to_xlsx(result: dict[str, Any]) -> bytes:
    """Markups from /v1/takeoff/markups: a totals sheet by subject and colour, then every markup."""
    from src.takeoff.markups import markups_to_rows

    taken: set[str] = set()
    summary = [{"page": p.get("page"), **g} for p in result.get("pages") or [] if isinstance(p, dict)
               for g in p.get("summary") or [] if isinstance(g, dict)]
    sheets = [
        _table("Totals", taken, "Markup totals by subject and colour",
               [("page", "Page", 7), ("subject", "Subject", 30), ("color", "Colour", 10), ("count", "Count", 9),
                ("total_length", "Length", 14), ("length_unit", "Unit", 8), ("total_area", "Area", 14),
                ("area_unit", "Unit", 8)], summary),
        _table("Markups", taken, "Every markup",
               [("page", "Page", 7), ("subject", "Subject", 30), ("type", "Type", 12), ("color", "Colour", 10),
                ("length", "Length", 14), ("length_unit", "Unit", 8), ("area", "Area", 14), ("area_unit", "Unit", 8),
                ("comment", "Comment", 40), ("author", "Author", 16), ("calibration", "Scale used", 18)],
               markups_to_rows(result)),
    ]
    return build_xlsx(sheets)


# ---------------------------------------------------------------------------
# Bill revisions, quote against bill, and buyer-chosen columns
# ---------------------------------------------------------------------------
_STATUS = {"added": "Added", "removed": "Removed", "changed": "Changed", "same": "Same",
           "missing": "Not in quote", "extra": "Not in bill", "check": "Check", "ok": "OK"}


def _side(row: dict[str, Any], side: str, key: str) -> Any:
    part = row.get(side) or {}
    return part.get(key)


def _summary_sheet(title: str, pairs: list[tuple[str, Any]], taken: set[str]) -> Sheet:
    s = Sheet(safe_sheet_name("Summary", taken), widths={0: 34, 1: 18})
    s.add(Cell(title, TITLE))
    s.blank()
    for label, value in pairs:
        if value is not None:
            s.add(Cell(label, LABEL), Cell(value))
    return s


def boq_diff_to_xlsx(result: dict[str, Any]) -> bytes:
    sm = result["summary"]
    taken: set[str] = set()
    summary = _summary_sheet("Bill revision: what changed", [
        ("Currency", result.get("currency")), ("Lines before", sm["lines_old"]), ("Lines after", sm["lines_new"]),
        ("Added", sm["added"]), ("Removed", sm["removed"]), ("Changed", sm["changed"]),
        ("Unchanged", sm["unchanged"]), ("Total before", sm["total_old"]), ("Total after", sm["total_new"]),
        ("Change in total", sm["total_change"])], taken)
    rows = [{"status": _STATUS[r["status"]], "item": _side(r, "new", "item_code") or _side(r, "old", "item_code"),
             "description": _side(r, "new", "description") or _side(r, "old", "description"),
             "what": r["changes"], "qty_old": _side(r, "old", "qty"), "qty_new": _side(r, "new", "qty"),
             "rate_old": _side(r, "old", "rate"), "rate_new": _side(r, "new", "rate"),
             "amount_old": _side(r, "old", "amount"), "amount_new": _side(r, "new", "amount"),
             "amount_change": r["amount_change"], "_flag": r["status"] != "same"} for r in result["rows"]]
    cols = [("status", "Status", 12), ("item", "Item", 10), ("description", "Description", 50),
            ("what", "What changed", 18), ("qty_old", "Qty before", 12), ("qty_new", "Qty after", 12),
            ("rate_old", "Rate before", 12), ("rate_new", "Rate after", 12), ("amount_old", "Amount before", 14),
            ("amount_new", "Amount after", 14), ("amount_change", "Change", 14)]
    lines = _table("Lines", taken, "Every line, changes first", cols, rows, total_cols=("amount_change",),
                   note="Yellow lines were added, removed or changed between the two versions.")
    return build_xlsx([summary, lines])


def quote_check_to_xlsx(result: dict[str, Any]) -> bytes:
    sm = result["summary"]
    taken: set[str] = set()
    summary = _summary_sheet("Quote checked against the bill", [
        ("Supplier", result.get("supplier")), ("Currency", result.get("currency")),
        ("Bill lines", sm["bill_lines"]), ("Lines quoted", sm["quoted"]),
        ("Bill lines missing from the quote", sm["missing_from_quote"]),
        ("Quote lines not in the bill", sm["extra_in_quote"]), ("Quantity differences", sm["qty_differences"]),
        ("Unit differences", sm["unit_differences"]), ("Coverage %", sm["coverage_pct"]),
        ("Quote total", sm["quote_total"]), ("Quote priced at bill quantities", sm["quote_priced_at_bill_qty"])],
        taken)
    rows = [{"status": _STATUS[r["status"]], "problems": r["problems"],
             "item": _side(r, "bill", "item_code") or _side(r, "quote", "item_code"),
             "description": _side(r, "bill", "description") or _side(r, "quote", "description"),
             "unit_bill": _side(r, "bill", "unit"), "unit_quote": _side(r, "quote", "unit"),
             "qty_bill": _side(r, "bill", "qty"), "qty_quote": _side(r, "quote", "qty"),
             "unit_price": _side(r, "quote", "unit_price"), "quote_amount": r["quote_amount"],
             "at_bill_qty": r["price_at_bill_qty"], "_flag": r["status"] != "ok"} for r in result["rows"]]
    cols = [("status", "Status", 13), ("problems", "Why", 16), ("item", "Item", 10),
            ("description", "Description", 48), ("unit_bill", "Unit (bill)", 10), ("unit_quote", "Unit (quote)", 11),
            ("qty_bill", "Qty (bill)", 12), ("qty_quote", "Qty (quote)", 12), ("unit_price", "Unit price", 12),
            ("quote_amount", "Quote amount", 14), ("at_bill_qty", "Price at bill qty", 15)]
    lines = _table("Lines", taken, "Every bill line, problems first", cols, rows,
                   total_cols=("quote_amount", "at_bill_qty"),
                   note="Yellow lines are missing, extra, or have a different quantity or unit.")
    return build_xlsx([summary, lines])


def three_way_to_xlsx(result: dict[str, Any]) -> bytes:
    """Invoice checked against the purchase order (and delivery note): a summary, then every line, holds first."""
    sm = result["summary"]
    taken: set[str] = set()
    kind = "order and delivery note" if result.get("three_way") else "order"
    summary = _summary_sheet(f"Invoice checked against the {kind}", [
        ("Verdict", "Ready to pay" if result.get("verdict") == "ready to pay" else "Hold"),
        ("Supplier", result.get("supplier")), ("Invoice number", result.get("invoice_number")),
        ("Order number", result.get("order_number")), ("Currency", result.get("currency")),
        ("Currencies differ", "Yes" if result.get("currency_mismatch") else None),
        ("Invoice lines", sm["invoice_lines"]), ("Lines that match", sm["lines_ok"]),
        ("Lines on hold", sm["lines_on_hold"]), ("Order lines not billed yet", sm["order_lines_not_billed"]),
        ("Not on the order", sm["not_on_order"]), ("Not delivered", sm["not_delivered"] if result.get("three_way") else None),
        ("Billed more than ordered", sm["over_ordered"]),
        ("Billed more than delivered", sm["over_delivered"] if result.get("three_way") else None),
        ("Price above the order", sm["price_above_order"]), ("Different unit", sm["unit_differs"]),
        ("Invoice total", sm["invoice_total"]), ("Payable as ordered and delivered", sm["payable_total"]),
        ("Difference", sm["difference"])], taken)
    label = {"hold": "Hold", "ok": "OK", "not billed": "Not billed"}
    rows = [{"status": label.get(r["status"], r["status"]), "problems": ", ".join(r["problems"]),
             "item": _side(r, "invoice", "item_code") or _side(r, "order", "item_code") or _side(r, "delivery", "item_code"),
             "description": _side(r, "invoice", "description") or _side(r, "order", "description")
             or _side(r, "delivery", "description"),
             "qty_order": _side(r, "order", "qty"), "qty_delivered": _side(r, "delivery", "qty"),
             "qty_billed": _side(r, "invoice", "qty"), "price_order": _side(r, "order", "unit_price"),
             "price_billed": _side(r, "invoice", "unit_price"), "billed": r["billed"], "payable": r["payable"],
             "difference": r["difference"], "_flag": r["status"] != "ok"} for r in result["rows"]]
    cols = [("status", "Status", 11), ("problems", "Why", 30), ("item", "Item", 10), ("description", "Description", 44),
            ("qty_order", "Qty ordered", 12)]
    if result.get("three_way"):
        cols.append(("qty_delivered", "Qty delivered", 13))
    cols += [("qty_billed", "Qty billed", 12), ("price_order", "Order price", 12), ("price_billed", "Billed price", 12),
             ("billed", "Billed", 14), ("payable", "Payable", 14), ("difference", "Difference", 14)]
    lines = _table("Lines", taken, "Every line, holds first", cols, rows, total_cols=("billed", "payable", "difference"),
                   note="Yellow lines need a look before you pay. Payable uses the lower price, for no more than "
                        "was ordered and delivered.")
    return build_xlsx([summary, lines])


def custom_to_xlsx(title: str, headers: list[str], rows: list[list[Any]]) -> bytes:
    s = Sheet("Data", widths={i: max(10, min(50, len(h) + 4)) for i, h in enumerate(headers)})
    s.add(Cell(title, TITLE))
    s.blank()
    header = s.add(*(Cell(h, HEADER) for h in headers))
    s.freeze_rows, s.print_title_row = header + 1, header
    for row in rows:
        s.add(*(Cell(v if not isinstance(v, bool) else ("yes" if v else "no")) for v in row))
    if rows:
        s.autofilter = (header, 0, len(s.rows) - 1, len(headers) - 1)
    return build_xlsx([s])
