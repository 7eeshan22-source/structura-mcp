"""Technical specification sheet schema (attribute / value / unit triples)."""

from __future__ import annotations

from pydantic import Field

from src.schemas.common import StrictModel

SCHEMA_NAME = "spec_sheet"
SCHEMA_VERSION = "1.0.0"
DESCRIPTION = (
    "Technical / product data sheet: product identity plus a flat list of specification "
    "attributes (name, value, unit, section) and referenced standards."
)


class SpecAttribute(StrictModel):
    section: str | None = None
    name: str = Field(..., min_length=1)
    value: str = Field(..., min_length=1)
    unit: str | None = None
    page: int | None = Field(None, ge=1)


class SpecSheet(StrictModel):
    product_name: str | None = None
    manufacturer: str | None = None
    model_number: str | None = None
    standards: list[str] = Field(default_factory=list, description="e.g. EN 1090, ASTM A123")
    attributes: list[SpecAttribute] = Field(default_factory=list)


ROOT_MODEL = SpecSheet
LINE_ITEM_MODEL = SpecAttribute
LINE_ITEMS_FIELD = "attributes"
CSV_COLUMNS = ["section", "name", "value", "unit", "page"]
