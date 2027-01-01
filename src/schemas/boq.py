"""Bill of Quantities schema (item_code, description, unit, qty, rate, amount)."""

from __future__ import annotations

from pydantic import Field, computed_field

from src.schemas.common import Num, StrictModel, amounts_agree, sum_or_none, totals_agree

SCHEMA_NAME = "boq"
SCHEMA_VERSION = "1.0.0"
DESCRIPTION = (
    "Construction Bill of Quantities: priced or unpriced line items grouped by section/trade, "
    "with item_code, description, unit, qty, rate and amount, plus stated totals."
)


class BoQLineItem(StrictModel):
    item_code: str | None = Field(None, description="Item reference, e.g. 'A1.2' or '3.04'")
    description: str = Field(..., min_length=1, description="Work item description")
    unit: str | None = Field(None, description="Unit of measure, e.g. m2, m3, nr, item, LS")
    qty: Num | None = Field(None, description="Measured quantity")
    rate: Num | None = Field(None, description="Unit rate")
    amount: Num | None = Field(None, description="Extended amount (qty x rate)")
    section: str | None = Field(None, description="Bill / section / trade heading")
    page: int | None = Field(None, ge=1, description="1-based source page")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def arithmetic_ok(self) -> bool | None:
        return amounts_agree(self.qty, self.rate, self.amount)


class BillOfQuantities(StrictModel):
    project_name: str | None = None
    contractor: str | None = None
    currency: str | None = Field(None, description="ISO-4217 code when detectable")
    items: list[BoQLineItem] = Field(default_factory=list)
    stated_subtotal: Num | None = None
    stated_vat: Num | None = None
    stated_total: Num | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def computed_total(self) -> Num | None:
        return sum_or_none([i.amount for i in self.items])

    @computed_field  # type: ignore[prop-decorator]
    @property
    def totals_reconcile(self) -> bool | None:
        computed = self.computed_total
        return totals_agree(self.stated_subtotal, computed) or totals_agree(self.stated_total, computed)


ROOT_MODEL = BillOfQuantities
LINE_ITEM_MODEL = BoQLineItem
LINE_ITEMS_FIELD = "items"
CSV_COLUMNS = ["section", "item_code", "description", "unit", "qty", "rate", "amount", "page", "arithmetic_ok"]
