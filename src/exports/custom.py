"""Buyer-chosen columns: pick, order and rename the fields you want in one table.

Columns can be any line-item field (``qty``, ``unit_price``...), any plain document field
written as ``doc.<field>`` (``doc.invoice_number``, ``doc.currency``), the name of a party
(``doc.supplier.name``, ``doc.seller.name``, ``doc.buyer.name``) or ``file`` for the file name.
Several documents of the same type become one table, one row per line item.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from src.schemas import SchemaSpec

PARTY_FIELDS = ("supplier", "seller", "buyer", "client", "contractor")


def _plain_fields(model: type[BaseModel]) -> list[str]:
    out = []
    for name, info in model.model_fields.items():
        ann = str(info.annotation)
        if "list[" in ann or "List[" in ann:
            continue
        out.append(name)
    return out


def available_columns(spec: SchemaSpec) -> list[dict[str, str]]:
    cols = [{"field": "file", "label": "File"}]
    cols += [{"field": c, "label": c.replace("_", " ").capitalize()} for c in spec.csv_columns]
    for name in _plain_fields(spec.root_model):
        info = spec.root_model.model_fields[name]
        if name in PARTY_FIELDS or "Party" in str(info.annotation):
            cols.append({"field": f"doc.{name}.name", "label": f"{name.capitalize()} name"})
        elif name != spec.line_items_field:
            cols.append({"field": f"doc.{name}", "label": name.replace("_", " ").capitalize()})
    for computed in ("computed_total", "computed_subtotal", "totals_reconcile"):
        if computed in spec.root_model.model_computed_fields:
            cols.append({"field": f"doc.{computed}", "label": computed.replace("_", " ").capitalize()})
    return cols


def _get(document: dict[str, Any], path: str) -> Any:
    value: Any = document
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value if not isinstance(value, (dict, list)) else None


def build_table(spec: SchemaSpec, documents: list[tuple[str, dict[str, Any]]],
                columns: list[dict[str, str]]) -> tuple[list[str], list[list[Any]]]:
    allowed = {c["field"] for c in available_columns(spec)}
    unknown = [c["field"] for c in columns if c["field"] not in allowed]
    if unknown:
        raise ValueError(f"Unknown column(s) for {spec.name}: {', '.join(unknown)}.")
    headers = [c.get("label") or next(a["label"] for a in available_columns(spec) if a["field"] == c["field"])
               for c in columns]
    rows: list[list[Any]] = []
    for name, doc in documents:
        items = doc.get(spec.line_items_field) or [{}]
        for item in items:
            row = []
            for c in columns:
                f = c["field"]
                if f == "file":
                    row.append(name)
                elif f.startswith("doc."):
                    row.append(_get(doc, f[4:]))
                else:
                    v = item.get(f) if isinstance(item, dict) else None
                    row.append(v if not isinstance(v, (dict, list)) else None)
            rows.append(row)
    return headers, rows
