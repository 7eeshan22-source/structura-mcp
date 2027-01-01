"""Construction comparisons that work on already-parsed documents (no pages charged).

* ``diff_boq`` lines up two revisions of a Bill of Quantities and reports what was added,
  removed or changed (quantity, rate, amount, unit or wording), with the money effect.
* ``quote_against_boq`` checks a supplier quote against the bill it prices: lines the quote
  leaves out, extra lines, quantities or units that differ, and the quote total against the bill.

Lines are matched by item code first; lines without a usable code are matched by their
description (exact after normalising, then the closest wording above a similarity threshold).
"""

from __future__ import annotations

import re
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any

from src.schemas.boq import BillOfQuantities, BoQLineItem
from src.schemas.quote import QuoteLineItem, SupplierQuote

SIMILAR = 0.82  # description similarity needed to pair lines that have no common item code
QTY_TOLERANCE = Decimal("0.005")  # relative difference below which two quantities count as equal


def _code(code: str | None) -> str | None:
    if not code:
        return None
    cleaned = re.sub(r"\s+", "", code).upper().rstrip(".")
    return cleaned or None


def _words(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _unit(unit: str | None) -> str:
    u = re.sub(r"[^a-z0-9]+", "", (unit or "").lower())
    return {"sqm": "m2", "m²": "m2", "cum": "m3", "m³": "m3", "no": "nr", "nos": "nr", "number": "nr",
            "each": "nr", "ea": "nr", "lm": "m", "rm": "m", "lumpsum": "ls", "item": "ls", "sum": "ls"}.get(u, u)


def _num(v: Decimal | None) -> float | None:
    return None if v is None else float(v)


def _same(a: Decimal | None, b: Decimal | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if a == b:
        return True
    scale = max(abs(a), abs(b))
    return scale > 0 and abs(a - b) / scale <= QTY_TOLERANCE


def _pair(left: list[Any], right: list[Any]) -> tuple[list[tuple[Any, Any]], list[Any], list[Any]]:
    """Match items by code, then exact wording, then closest wording. Returns pairs, left-only, right-only."""
    pairs: list[tuple[Any, Any]] = []
    free_right = list(right)

    def take(pred) -> Any | None:
        for i, r in enumerate(free_right):
            if pred(r):
                return free_right.pop(i)
        return None

    unmatched: list[Any] = []
    for item in left:
        code = _code(item.item_code)
        hit = take(lambda r, c=code: c is not None and _code(r.item_code) == c) if code else None
        if hit is None:
            unmatched.append(item)
        else:
            pairs.append((item, hit))
    still: list[Any] = []
    for item in unmatched:
        words = _words(item.description)
        hit = take(lambda r, w=words: w != "" and _words(r.description) == w)
        if hit is None:
            still.append(item)
        else:
            pairs.append((item, hit))
    left_only: list[Any] = []
    for item in still:
        words = _words(item.description)
        best, best_score = None, 0.0
        for r in free_right:
            score = SequenceMatcher(None, words, _words(r.description)).ratio()
            if score > best_score:
                best, best_score = r, score
        if best is not None and best_score >= SIMILAR:
            free_right.remove(best)
            pairs.append((item, best))
        else:
            left_only.append(item)
    return pairs, left_only, free_right


def _sum(values: list[Decimal | None]) -> Decimal:
    return sum((v for v in values if v is not None), Decimal(0))


# ---------------------------------------------------------------------------
# Bill revisions
# ---------------------------------------------------------------------------
def _line(item: BoQLineItem) -> dict[str, Any]:
    return {"item_code": item.item_code, "description": item.description, "unit": item.unit,
            "qty": _num(item.qty), "rate": _num(item.rate), "amount": _num(item.amount), "section": item.section}


def diff_boq(old: BillOfQuantities, new: BillOfQuantities) -> dict[str, Any]:
    pairs, removed, added = _pair(old.items, new.items)
    rows: list[dict[str, Any]] = []
    changed = 0
    for a, b in pairs:
        what = [f for f, x, y in (("qty", a.qty, b.qty), ("rate", a.rate, b.rate), ("amount", a.amount, b.amount))
                if not _same(x, y)]
        if _unit(a.unit) != _unit(b.unit):
            what.append("unit")
        if _words(a.description) != _words(b.description):
            what.append("description")
        delta = (b.amount or Decimal(0)) - (a.amount or Decimal(0))
        if what:
            changed += 1
        rows.append({"status": "changed" if what else "same", "changes": what, "old": _line(a), "new": _line(b),
                     "qty_change": _num(b.qty - a.qty) if a.qty is not None and b.qty is not None else None,
                     "amount_change": float(delta)})
    for a in removed:
        rows.append({"status": "removed", "changes": [], "old": _line(a), "new": None, "qty_change": None,
                     "amount_change": -float(a.amount or 0)})
    for b in added:
        rows.append({"status": "added", "changes": [], "old": None, "new": _line(b), "qty_change": None,
                     "amount_change": float(b.amount or 0)})
    old_total, new_total = _sum([i.amount for i in old.items]), _sum([i.amount for i in new.items])
    currency = new.currency or old.currency
    return {
        "currency": currency,
        "currency_mismatch": bool(old.currency and new.currency and old.currency != new.currency),
        "summary": {"lines_old": len(old.items), "lines_new": len(new.items), "added": len(added),
                    "removed": len(removed), "changed": changed, "unchanged": len(pairs) - changed,
                    "total_old": float(old_total), "total_new": float(new_total),
                    "total_change": float(new_total - old_total)},
        "rows": [r for r in rows if r["status"] != "same"] + [r for r in rows if r["status"] == "same"],
    }


# ---------------------------------------------------------------------------
# Quote against the bill it prices
# ---------------------------------------------------------------------------
def _qline(item: QuoteLineItem) -> dict[str, Any]:
    return {"item_code": item.item_code, "description": item.description, "unit": item.unit, "qty": _num(item.qty),
            "unit_price": _num(item.unit_price), "amount": _num(item.amount)}


def quote_against_boq(boq: BillOfQuantities, quote: SupplierQuote) -> dict[str, Any]:
    pairs, missing, extra = _pair(boq.items, quote.items)
    rows: list[dict[str, Any]] = []
    qty_issues = unit_issues = 0
    for b, q in pairs:
        problems = []
        if b.qty is not None and q.qty is not None and not _same(b.qty, q.qty):
            problems.append("qty")
            qty_issues += 1
        if b.unit and q.unit and _unit(b.unit) != _unit(q.unit):
            problems.append("unit")
            unit_issues += 1
        priced = q.amount if q.amount is not None else (q.qty * q.unit_price if q.qty is not None and q.unit_price is not None else None)
        at_bill_qty = b.qty * q.unit_price if b.qty is not None and q.unit_price is not None else None
        rows.append({"status": "check" if problems else "ok", "problems": problems, "bill": _line(b), "quote": _qline(q),
                     "qty_difference": _num(q.qty - b.qty) if b.qty is not None and q.qty is not None else None,
                     "quote_amount": _num(priced), "price_at_bill_qty": _num(at_bill_qty)})
    for b in missing:
        rows.append({"status": "missing", "problems": ["not in quote"], "bill": _line(b), "quote": None,
                     "qty_difference": None, "quote_amount": None, "price_at_bill_qty": None})
    for q in extra:
        rows.append({"status": "extra", "problems": ["not in bill"], "bill": None, "quote": _qline(q),
                     "qty_difference": None, "quote_amount": _num(q.amount), "price_at_bill_qty": None})
    order = {"missing": 0, "check": 1, "extra": 2, "ok": 3}
    rows.sort(key=lambda r: order[r["status"]])
    covered = sum((r["price_at_bill_qty"] or 0) for r in rows if r["status"] in ("ok", "check"))
    quote_total = quote.total if quote.total is not None else quote.computed_subtotal
    return {
        "supplier": quote.supplier.name,
        "currency": quote.currency or boq.currency,
        "currency_mismatch": bool(quote.currency and boq.currency and quote.currency != boq.currency),
        "summary": {"bill_lines": len(boq.items), "quoted": len(pairs), "missing_from_quote": len(missing),
                    "extra_in_quote": len(extra), "qty_differences": qty_issues, "unit_differences": unit_issues,
                    "coverage_pct": round(100 * len(pairs) / len(boq.items), 1) if boq.items else None,
                    "quote_total": _num(quote_total), "quote_priced_at_bill_qty": round(covered, 3)},
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Purchase order, delivery note and invoice (three-way match)
# ---------------------------------------------------------------------------
class _Line:
    """One line of any parsed document (quote, invoice or bill), reduced to what a match needs."""

    __slots__ = ("item_code", "description", "unit", "qty", "price", "amount")

    def __init__(self, raw: dict[str, Any]) -> None:
        self.item_code = raw.get("item_code")
        self.description = raw.get("description") or ""
        self.unit = raw.get("unit")
        self.qty = _dec(raw.get("qty"))
        self.price = _dec(raw.get("unit_price", raw.get("rate")))
        self.amount = _dec(raw.get("amount", raw.get("net_amount")))
        if self.price is None and self.amount is not None and self.qty:
            self.price = self.amount / self.qty

    def view(self) -> dict[str, Any]:
        return {"item_code": self.item_code, "description": self.description, "unit": self.unit,
                "qty": _num(self.qty), "unit_price": _num(self.price), "amount": _num(self.amount)}


def _dec(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except ArithmeticError:
        return None


def _lines(doc: dict[str, Any]) -> list[_Line]:
    items = doc.get("items") if isinstance(doc.get("items"), list) else doc.get("line_items")
    return [_Line(i) for i in (items or []) if isinstance(i, dict) and (i.get("description") or i.get("item_code"))]


def _doc_total(doc: dict[str, Any], lines: list[_Line]) -> Decimal | None:
    for key in ("subtotal", "computed_subtotal"):
        if _dec(doc.get(key)) is not None:
            return _dec(doc.get(key))
    amounts = [ln.amount if ln.amount is not None else (ln.qty * ln.price if ln.qty is not None and ln.price is not None
               else None) for ln in lines]
    return _sum(amounts) if any(a is not None for a in amounts) else None


def _more(a: Decimal | None, b: Decimal | None) -> bool:
    """True when a is clearly above b (beyond the rounding tolerance)."""
    return a is not None and b is not None and a > b and not _same(a, b)


def _party(doc: dict[str, Any]) -> str | None:
    for key in ("supplier", "seller"):
        party = doc.get(key)
        if isinstance(party, dict) and party.get("name"):
            return party["name"]
    return None


def three_way_match(order: dict[str, Any], invoice: dict[str, Any], delivery: dict[str, Any] | None = None) -> dict[str, Any]:
    """Check a supplier invoice against the purchase order and, when given, the delivery note.

    Every invoice line is matched to the order line and the delivery line it bills for. A line is
    held when it is not on the order, was not delivered, bills more than was ordered or delivered,
    charges a higher price than the order, or uses a different unit. ``payable`` prices each line at
    the lower of the invoice and order price, for no more than was ordered and delivered.
    """
    po, inv = _lines(order), _lines(invoice)
    dn = _lines(delivery) if delivery is not None else None
    po_pairs, inv_not_ordered, po_not_billed = _pair(inv, po)
    by_inv_po = {id(i): p for i, p in po_pairs}
    by_inv_dn: dict[int, _Line] = {}
    dn_not_billed: list[_Line] = []
    if dn is not None:
        dn_pairs, _, dn_not_billed = _pair(inv, dn)
        by_inv_dn = {id(i): d for i, d in dn_pairs}

    rows: list[dict[str, Any]] = []
    payable_total = Decimal(0)
    counts = {"not_on_order": 0, "not_delivered": 0, "over_ordered": 0, "over_delivered": 0, "price_above_order": 0,
              "unit_differs": 0}
    for line in inv:
        p, d = by_inv_po.get(id(line)), by_inv_dn.get(id(line))
        problems: list[str] = []
        if p is None:
            problems.append("not on the order")
            counts["not_on_order"] += 1
        if dn is not None and d is None:
            problems.append("not delivered")
            counts["not_delivered"] += 1
        if p is not None and _more(line.qty, p.qty):
            problems.append("billed more than ordered")
            counts["over_ordered"] += 1
        if d is not None and _more(line.qty, d.qty):
            problems.append("billed more than delivered")
            counts["over_delivered"] += 1
        if p is not None and _more(line.price, p.price):
            problems.append("price above the order")
            counts["price_above_order"] += 1
        units = {_unit(x.unit) for x in (line, p, d) if x is not None and x.unit}
        if len(units) > 1:
            problems.append("different unit")
            counts["unit_differs"] += 1
        billed = line.amount if line.amount is not None else (
            line.qty * line.price if line.qty is not None and line.price is not None else None)
        payable: Decimal | None = None
        if p is not None and (dn is None or d is not None):
            limits = [q for q in (line.qty, p.qty, d.qty if d is not None else None) if q is not None]
            prices = [x for x in (line.price, p.price) if x is not None]
            if limits and prices:
                payable = min(limits) * min(prices)
        elif p is None or (dn is not None and d is None):
            payable = Decimal(0)
        if payable is not None:
            payable_total += payable
        rows.append({"status": "hold" if problems else "ok", "problems": problems, "invoice": line.view(),
                     "order": p.view() if p is not None else None,
                     "delivery": d.view() if d is not None else None,
                     "billed": _num(billed), "payable": _num(payable),
                     "difference": _num(billed - payable) if billed is not None and payable is not None else None})
    for p in po_not_billed:
        delivered = None
        if dn is not None:
            delivered = next((d for d in dn_not_billed if _code(d.item_code) and _code(d.item_code) == _code(p.item_code))
                             or (d for d in dn_not_billed if _words(d.description) == _words(p.description)), None)
            if delivered is not None:
                dn_not_billed.remove(delivered)
        rows.append({"status": "not billed", "problems": ["delivered, not billed yet"] if delivered else ["not billed yet"],
                     "invoice": None, "order": p.view(), "delivery": delivered.view() if delivered else None,
                     "billed": None, "payable": None, "difference": None})
    for d in dn_not_billed:
        rows.append({"status": "not billed", "problems": ["delivered but not on the order"], "invoice": None,
                     "order": None, "delivery": d.view(), "billed": None, "payable": None, "difference": None})
    order_rank = {"hold": 0, "ok": 1, "not billed": 2}
    rows.sort(key=lambda r: order_rank[r["status"]])

    invoice_total = _doc_total(invoice, inv)
    held = sum(1 for r in rows if r["status"] == "hold")
    currencies = {c for c in (order.get("currency"), invoice.get("currency"),
                              (delivery or {}).get("currency")) if c}
    return {
        "supplier": _party(invoice) or _party(order),
        "invoice_number": invoice.get("invoice_number"),
        "order_number": invoice.get("purchase_order") or order.get("quote_number") or order.get("reference"),
        "currency": invoice.get("currency") or order.get("currency"),
        "currency_mismatch": len(currencies) > 1,
        "three_way": dn is not None,
        "verdict": "ready to pay" if held == 0 and inv else "hold",
        "summary": {"invoice_lines": len(inv), "order_lines": len(po), "delivery_lines": len(dn) if dn is not None else None,
                    "lines_ok": sum(1 for r in rows if r["status"] == "ok"), "lines_on_hold": held,
                    "order_lines_not_billed": len(po_not_billed), **counts,
                    "invoice_total": _num(invoice_total), "payable_total": float(payable_total),
                    "difference": _num(invoice_total - payable_total) if invoice_total is not None else None},
        "rows": rows,
    }
