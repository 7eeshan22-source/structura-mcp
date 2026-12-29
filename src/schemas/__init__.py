"""Schema registry: every extractable document type is registered here."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import cached_property
from types import ModuleType
from typing import Any

from pydantic import BaseModel

from src.schemas import boq, invoice, quote, spec_sheet


@dataclass(frozen=True)
class SchemaSpec:
    name: str
    version: str
    description: str
    root_model: type[BaseModel]
    line_item_model: type[BaseModel]
    line_items_field: str
    csv_columns: list[str]

    def json_schema(self) -> dict[str, Any]:
        return self.root_model.model_json_schema(mode="serialization")

    def input_json_schema(self) -> dict[str, Any]:
        return self.root_model.model_json_schema(mode="validation")

    @cached_property
    def fingerprint(self) -> str:
        """Changes whenever the schema shape or version changes -> invalidates cache entries.

        Cached: building the pydantic JSON schema costs milliseconds and the cache keys of every parse use it."""
        blob = json.dumps({"v": self.version, "s": self.input_json_schema()}, sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _spec(mod: ModuleType) -> SchemaSpec:
    return SchemaSpec(
        name=mod.SCHEMA_NAME,
        version=mod.SCHEMA_VERSION,
        description=mod.DESCRIPTION,
        root_model=mod.ROOT_MODEL,
        line_item_model=mod.LINE_ITEM_MODEL,
        line_items_field=mod.LINE_ITEMS_FIELD,
        csv_columns=mod.CSV_COLUMNS,
    )


SCHEMAS: dict[str, SchemaSpec] = {s.name: s for s in map(_spec, (boq, invoice, quote, spec_sheet))}
SCHEMA_ALIASES = {
    "bill_of_quantities": "boq", "bq": "boq", "boqs": "boq",
    "commercial_invoice": "invoice", "tax_invoice": "invoice", "vat_invoice": "invoice",
    "supplier_quote": "quote", "quotation": "quote", "rfq": "quote",
    "purchase_order": "quote", "po": "quote", "delivery_note": "quote", "delivery_order": "quote", "grn": "quote",
    "goods_received_note": "quote",
    "spec": "spec_sheet", "datasheet": "spec_sheet", "data_sheet": "spec_sheet", "specsheet": "spec_sheet",
}


def resolve_schema(name: str) -> SchemaSpec | None:
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    key = SCHEMA_ALIASES.get(key, key)
    return SCHEMAS.get(key)


def schema_catalog() -> list[dict[str, Any]]:
    return [
        {
            "name": s.name,
            "version": s.version,
            "fingerprint": s.fingerprint,
            "description": s.description,
            "line_items_field": s.line_items_field,
            "csv_columns": s.csv_columns,
            "json_schema": s.json_schema(),
        }
        for s in SCHEMAS.values()
    ]


COMPUTED_KEYS = frozenset({"arithmetic_ok", "computed_total", "computed_subtotal", "totals_reconcile"})


def strip_computed(data: Any) -> Any:
    """Remove derived (computed) keys so a previously emitted document re-validates strictly."""
    if isinstance(data, dict):
        return {k: strip_computed(v) for k, v in data.items() if k not in COMPUTED_KEYS}
    if isinstance(data, list):
        return [strip_computed(v) for v in data]
    return data
