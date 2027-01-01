"""Commercial Invoice & VAT schema."""

from __future__ import annotations

from datetime import date

from pydantic import Field, computed_field

from src.schemas.common import Num, Party, StrictModel, amounts_agree, sum_or_none, totals_agree

SCHEMA_NAME = "invoice"
SCHEMA_VERSION = "1.0.0"
DESCRIPTION = (
    "Commercial / tax invoice: seller and buyer parties with VAT IDs, line items with "
    "qty, unit price, VAT rate and net amount, a VAT breakdown by rate and stated totals."
)


class InvoiceLineItem(StrictModel):
    item_code: str | None = Field(None, description="SKU / part number")
    description: str = Field(..., min_length=1)
    hs_code: str | None = Field(None, description="Harmonized System tariff code")
    country_of_origin: str | None = None
    unit: str | None = None
    qty: Num | None = None
    unit_price: Num | None = None
    vat_rate: Num | None = Field(None, description="VAT rate in percent, e.g. 20 for 20%")
    net_amount: Num | None = Field(None, description="Line amount before VAT")
    page: int | None = Field(None, ge=1)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def arithmetic_ok(self) -> bool | None:
        return amounts_agree(self.qty, self.unit_price, self.net_amount)


class VatLine(StrictModel):
    rate: Num = Field(..., description="VAT rate in percent")
    taxable_amount: Num | None = None
    vat_amount: Num | None = None


class CommercialInvoice(StrictModel):
    invoice_number: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    purchase_order: str | None = None
    seller: Party = Field(default_factory=Party)
    buyer: Party = Field(default_factory=Party)
    currency: str | None = None
    incoterms: str | None = None
    line_items: list[InvoiceLineItem] = Field(default_factory=list)
    vat_breakdown: list[VatLine] = Field(default_factory=list)
    subtotal: Num | None = None
    discount: Num | None = Field(None, description="Discount taken off the subtotal, as a positive amount")
    vat_total: Num | None = None
    total: Num | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def computed_subtotal(self) -> Num | None:
        return sum_or_none([i.net_amount for i in self.line_items])

    @computed_field  # type: ignore[prop-decorator]
    @property
    def totals_reconcile(self) -> bool | None:
        sub_ok = totals_agree(self.subtotal, self.computed_subtotal)
        if self.subtotal is not None and self.vat_total is not None and self.total is not None:
            grand_ok = totals_agree(self.total, self.subtotal - (self.discount or 0) + self.vat_total)
            return bool(grand_ok) and (sub_ok is not False)
        return sub_ok


ROOT_MODEL = CommercialInvoice
LINE_ITEM_MODEL = InvoiceLineItem
LINE_ITEMS_FIELD = "line_items"
CSV_COLUMNS = [
    "item_code", "description", "hs_code", "country_of_origin", "unit", "qty",
    "unit_price", "vat_rate", "net_amount", "page", "arithmetic_ok",
]
