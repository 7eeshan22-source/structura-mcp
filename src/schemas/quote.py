"""Supplier Comparison Quote schema.

A single PDF quote parses to ``SupplierQuote``. ``compare_quotes`` lines up several
parsed quotes item-by-item so a buyer (or agent) can pick the cheapest compliant offer.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal

from pydantic import Field, computed_field

from src.schemas.common import Num, Party, StrictModel, amounts_agree, sum_or_none, totals_agree

SCHEMA_NAME = "quote"
SCHEMA_VERSION = "1.0.0"
DESCRIPTION = (
    "Supplier quotation / price offer: supplier, validity, payment & delivery terms, "
    "line items with qty, unit price, amount and lead time; comparable across suppliers."
)


class QuoteLineItem(StrictModel):
    item_code: str | None = None
    description: str = Field(..., min_length=1)
    brand_model: str | None = Field(None, description="Manufacturer / model offered")
    unit: str | None = None
    qty: Num | None = None
    unit_price: Num | None = None
    amount: Num | None = None
    lead_time_days: int | None = Field(None, ge=0)
    page: int | None = Field(None, ge=1)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def arithmetic_ok(self) -> bool | None:
        return amounts_agree(self.qty, self.unit_price, self.amount)


class SupplierQuote(StrictModel):
    supplier: Party = Field(default_factory=Party)
    quote_number: str | None = None
    quote_date: date | None = None
    valid_until: date | None = None
    currency: str | None = None
    payment_terms: str | None = None
    delivery_terms: str | None = None
    items: list[QuoteLineItem] = Field(default_factory=list)
    subtotal: Num | None = None
    tax: Num | None = None
    total: Num | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def computed_subtotal(self) -> Num | None:
        return sum_or_none([i.amount for i in self.items])

    @computed_field  # type: ignore[prop-decorator]
    @property
    def totals_reconcile(self) -> bool | None:
        return totals_agree(self.subtotal, self.computed_subtotal) or totals_agree(
            self.total, self.computed_subtotal
        )


class ComparedOffer(StrictModel):
    supplier: str
    unit_price: Num | None = None
    amount: Num | None = None
    lead_time_days: int | None = None


class ComparisonRow(StrictModel):
    key: str
    description: str
    offers: list[ComparedOffer]
    best_supplier: str | None = None


class QuoteComparison(StrictModel):
    currency_mismatch: bool
    rows: list[ComparisonRow]
    supplier_totals: dict[str, Num | None]
    cheapest_supplier: str | None = None
    # The same work for everyone: each line a supplier left out is priced at the highest other quote for it.
    # Sums of the lines, before tax. None when the quotes share no line, or use different currencies.
    not_quoted: dict[str, int] = {}
    added_for_missing: dict[str, Num] | None = None
    same_work_totals: dict[str, Num] | None = None
    cheapest_on_same_work: str | None = None


def _item_key(item: QuoteLineItem) -> str:
    if item.item_code:
        return item.item_code.strip().upper()
    return re.sub(r"[^a-z0-9]+", " ", item.description.lower()).strip()[:60]


def _names(quotes: list[SupplierQuote]) -> list[str]:
    """One name for each quote. Two quotes from the same supplier stay apart: "Al Noor" and "Al Noor (2)"."""
    names: list[str] = []
    for i, q in enumerate(quotes):
        base = name = q.supplier.name or f"supplier_{i + 1}"
        n = 2
        while name in names:
            name, n = f"{base} ({n})", n + 1
        names.append(name)
    return names


_FILLER = {"a", "an", "and", "for", "in", "of", "the", "to", "with"}


def _wording(text: str) -> str:
    """The words that matter, so "Supply & fix bars 12 mm" and "supply and fix bar 12mm" are one item.

    Close is not enough: a floor tile is not a wall tile, and a 12 mm bar is not a 16 mm bar.
    """
    words = re.findall(r"\d+(?:\.\d+)?|[^\W\d_]+", text.lower())
    return " ".join(sorted(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words if w not in _FILLER))


def _groups(names: list[str], quotes: list[SupplierQuote]) -> list[tuple[QuoteLineItem, dict[str, QuoteLineItem]]]:
    """The same item across quotes: by wording first, then by item code."""
    groups: list[tuple[QuoteLineItem, dict[str, QuoteLineItem]]] = []

    def take(name: str, item: QuoteLineItem, same: Callable[[QuoteLineItem], bool]) -> bool:
        for first, offers in groups:
            if name not in offers and same(first):
                offers[name] = item
                return True
        return False

    for name, quote in zip(names, quotes, strict=True):
        rest = [i for i in quote.items
                if not take(name, i, lambda f, w=_wording(i.description): w != "" and _wording(f.description) == w)]  # type: ignore[misc]
        new = [i for i in rest if not (i.item_code and take(name, i, lambda f, k=_item_key(i): bool(f.item_code) and _item_key(f) == k))]  # type: ignore[misc]
        groups += [(i, {name: i}) for i in new]
    return groups


def _amount(item: QuoteLineItem) -> Decimal | None:
    if item.amount is None and item.qty is not None and item.unit_price is not None:
        return item.qty * item.unit_price
    return item.amount


def compare_quotes(quotes: list[SupplierQuote]) -> QuoteComparison:
    names = _names(quotes)
    groups = _groups(names, quotes)
    rows: list[ComparisonRow] = []
    # What each supplier priced, what the others would charge for the lines it left out, and how many those are.
    priced_sum, added = dict.fromkeys(names, Decimal(0)), dict.fromkeys(names, Decimal(0))
    missing = dict.fromkeys(names, 0)
    shared = False
    for first, items in groups:
        offers = [ComparedOffer(supplier=n, unit_price=i.unit_price, amount=i.amount, lead_time_days=i.lead_time_days)
                  for n, i in items.items()]
        priced = [o for o in offers if o.unit_price is not None]
        rows.append(ComparisonRow(
            key=_item_key(first), description=first.description, offers=offers,
            best_supplier=min(priced, key=lambda o: o.unit_price).supplier if priced else None))  # type: ignore[arg-type,return-value]
        amounts = {n: v for n, i in items.items() if (v := _amount(i)) is not None}
        if not amounts:
            continue
        shared = shared or len(amounts) > 1
        for n in names:
            if n in amounts:
                priced_sum[n] += amounts[n]
            else:
                missing[n] += 1
                added[n] += max(amounts.values())
    totals = {n: (q.total if q.total is not None else q.computed_subtotal) for n, q in zip(names, quotes, strict=True)}
    priced_totals = {n: t for n, t in totals.items() if t is not None}
    currencies = {q.currency for q in quotes if q.currency}
    same_work = {n: priced_sum[n] + added[n] for n in names}
    fair = shared and len(currencies) <= 1
    return QuoteComparison(
        not_quoted=missing if fair else {},
        added_for_missing=added if fair else None,
        same_work_totals=same_work if fair else None,
        cheapest_on_same_work=min(same_work, key=same_work.__getitem__) if fair else None,
        currency_mismatch=len(currencies) > 1,
        rows=rows,
        supplier_totals=totals,
        cheapest_supplier=min(priced_totals, key=priced_totals.__getitem__) if priced_totals else None,
    )


ROOT_MODEL = SupplierQuote
LINE_ITEM_MODEL = QuoteLineItem
LINE_ITEMS_FIELD = "items"
CSV_COLUMNS = [
    "item_code", "description", "brand_model", "unit", "qty", "unit_price", "amount",
    "lead_time_days", "page", "arithmetic_ok",
]
