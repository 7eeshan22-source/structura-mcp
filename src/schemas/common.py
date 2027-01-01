"""Shared schema building blocks.

Monetary values are held as ``Decimal`` internally (no float drift when summing
hundreds of BoQ lines) but serialise to JSON numbers so downstream agents get
plain numeric fields.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

Num = Annotated[
    Decimal,
    PlainSerializer(lambda v: float(v), return_type=float, when_used="json"),
]

ExtractionMethod = Literal["deterministic", "llm", "hybrid"]

ARITHMETIC_TOLERANCE = Decimal("0.02")  # relative tolerance for qty * rate == amount


class StrictModel(BaseModel):
    """Base for all output models: unknown keys are rejected, whitespace is trimmed."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)


class Party(StrictModel):
    name: str | None = Field(None, description="Legal or trading name")
    address: str | None = None
    tax_id: str | None = Field(None, description="VAT / GST / TIN registration number")
    email: str | None = None
    phone: str | None = None


def amounts_agree(qty: Decimal | None, rate: Decimal | None, amount: Decimal | None) -> bool | None:
    """True/False when all three are present, None when the check cannot run."""
    if qty is None or rate is None or amount is None:
        return None
    expected = qty * rate
    if expected == 0 and amount == 0:
        return True
    denom = max(abs(expected), abs(amount), Decimal("1"))
    return abs(expected - amount) / denom <= ARITHMETIC_TOLERANCE


def sum_or_none(values: list[Decimal | None]) -> Decimal | None:
    present = [v for v in values if v is not None]
    return sum(present, Decimal("0")) if present else None


def totals_agree(stated: Decimal | None, computed: Decimal | None) -> bool | None:
    if stated is None or computed is None:
        return None
    denom = max(abs(stated), Decimal("1"))
    return abs(stated - computed) / denom <= Decimal("0.005")


def jsonable(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", exclude_none=False)
