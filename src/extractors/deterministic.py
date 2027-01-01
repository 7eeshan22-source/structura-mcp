"""Deterministic PDF extraction: PyMuPDF + pdfplumber table & line-item parser.

Strategy per page (first engine that yields line items wins):

1. PyMuPDF ``page.find_tables()`` - ruled/grid tables, fastest and most precise.
2. pdfplumber ``extract_tables()`` - second opinion for tables PyMuPDF splits badly.
3. Word-geometry "virtual table" - borderless tables: header words become column
   anchors and every following word is snapped to the nearest column.

A header-to-field mapping found on one page is carried to the next page so tables
that continue across pages without a repeated header are stitched together.
Totals rows (sub-total, VAT, grand total, carried/brought forward) are captured
and never emitted as line items. Header fields (invoice number, dates, parties,
currency, VAT IDs...) come from regexes over the page text.

Nothing here costs money; ``pipeline.py`` scores the result and decides whether the
LLM fallback is worth paying for.
"""

from __future__ import annotations

import difflib
import hashlib
import io
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import pdfplumber
import pymupdf

from src import regions

logger = logging.getLogger(__name__)


class ExtractionError(Exception):
    """Raised for documents that cannot be processed at all (agent-correctable)."""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# --- BEGIN HEADER_SYNONYMS (managed by scripts/self_heal_agent.py) ---
HEADER_SYNONYMS: dict[str, dict[str, tuple[str, ...]]] = {
    "boq": {
        "item_code": ("item", "item no", "item ref", "ref", "reference", "code", "no", "sr no", "s no", "sl no", "item code", "pos", "position", "clause"),
        "description": ("description", "description of work", "description of works", "particulars", "work item", "details", "item description", "specification", "scope", "narrative"),
        "unit": ("unit", "units", "uom", "u o m", "unit of measure", "measure", "meas"),
        "qty": ("qty", "quantity", "quantities", "qnty", "qty measured", "est qty", "estimated quantity", "no of units"),
        "rate": ("rate", "unit rate", "unit price", "price", "rate per unit", "unit cost"),
        "amount": ("amount", "total", "total amount", "extended amount", "sum", "cost", "total cost", "value", "line total", "extension", "extn"),
    },
    "invoice": {
        "item_code": ("item", "item no", "item code", "sku", "part no", "part number", "code", "article", "article no", "product code", "ref", "s no", "sr no", "sl no", "serial no"),
        "description": ("description", "item description", "goods", "description of goods", "product", "particulars", "details", "service",
                        "item name", "item details", "product name", "product description"),
        "hs_code": ("hs code", "hs", "hts", "tariff code", "commodity code", "hs no"),
        "country_of_origin": ("origin", "country of origin", "coo", "made in"),
        "unit": ("unit", "uom", "units"),
        "qty": ("qty", "quantity", "qnty", "pcs", "units qty"),
        "unit_price": ("unit price", "price", "rate", "unit cost", "price per unit", "unit rate", "net price"),
        "vat_rate": ("vat", "vat %", "vat rate", "tax %", "tax rate", "gst %", "gst rate", "vat percent"),
        "net_amount": ("amount", "net amount", "net", "line total", "total", "net total", "amount excl vat", "value", "extended price"),
        "_ignore": ("vat amount", "tax amount", "gst amount", "gross amount", "amount incl vat", "total incl vat"),
    },
    "quote": {
        "item_code": ("item", "item no", "item code", "sku", "part no", "code", "ref", "line", "s no", "sr no", "sl no", "serial no"),
        "description": ("description", "item description", "product", "particulars", "details", "material", "scope",
                        "item name", "item details", "product name"),
        "brand_model": ("brand", "make", "model", "brand model", "make model", "manufacturer", "offered brand"),
        "unit": ("unit", "uom", "units"),
        "qty": ("qty", "quantity", "qnty", "required qty"),
        "unit_price": ("unit price", "price", "rate", "unit rate", "unit cost", "offer price"),
        "amount": ("amount", "total", "total price", "line total", "extended price", "value", "total amount"),
        "lead_time_days": ("lead time", "lead time days", "delivery", "delivery days", "lead time (days)", "delivery time"),
    },
    "spec_sheet": {
        "section": ("section", "group", "category"),
        "name": ("property", "parameter", "characteristic", "attribute", "feature", "description", "specification item", "test"),
        "value": ("value", "specification", "spec", "data", "result", "typical value", "rating"),
        "unit": ("unit", "units", "uom"),
    },
}
# --- END HEADER_SYNONYMS ---

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "boq": ("description", "unit", "qty", "rate", "amount"),
    "invoice": ("description", "qty", "unit_price", "net_amount"),
    "quote": ("description", "qty", "unit_price", "amount"),
    "spec_sheet": ("name", "value"),
}
NUMERIC_FIELDS = {"qty", "rate", "amount", "unit_price", "net_amount", "vat_rate", "lead_time_days"}
DESCRIPTION_FIELD = {"boq": "description", "invoice": "description", "quote": "description", "spec_sheet": "name"}
LINE_ITEMS_FIELD = {"boq": "items", "invoice": "line_items", "quote": "items", "spec_sheet": "attributes"}

UNIT_ALIASES = {
    "m²": "m2", "sq.m": "m2", "sqm": "m2", "sq m": "m2", "m^2": "m2", "sq.m.": "m2",
    "m³": "m3", "cu.m": "m3", "cum": "m3", "cu m": "m3", "m^3": "m3", "cu.m.": "m3",
    "no": "nr", "no.": "nr", "nos": "nr", "nos.": "nr", "nr.": "nr", "each": "nr", "ea": "nr",
    "pcs": "nr", "pc": "nr", "pce": "nr", "number": "nr",
    "l.s.": "LS", "ls": "LS", "l.s": "LS", "lump sum": "LS", "lumpsum": "LS", "sum": "LS",
    "lm": "m", "rm": "m", "l.m.": "m", "lin.m": "m", "m.": "m",
    "tonne": "t", "tonnes": "t", "ton": "t", "tons": "t", "mt": "t",
    "kgs": "kg", "ltr": "l", "litre": "l", "liter": "l", "hrs": "hr", "hours": "hr", "hour": "hr",
}
UNIT_ALIASES.update(regions.UNIT_ALIASES)
KNOWN_UNITS = set(UNIT_ALIASES.values()) | set(regions.EXTRA_KNOWN_UNITS) | {
    "m", "m2", "m3", "nr", "kg", "t", "l", "hr", "day", "days", "wk", "week", "month", "item",
    "set", "lot", "pair", "roll", "bag", "box", "LS", "prov", "ps", "pc sum", "mm", "km",
}

TOTAL_ROW = re.compile(
    r"^\s*(?:sub[\s\-]?total|total|grand\s+total|net\s+total|total\s+amount|carried\s+(?:forward|to\s+collection)|"
    r"brought\s+forward|c/f|b/f|collection|page\s+total|amount\s+due|balance\s+due|total\s+due|"
    r"vat|tax|gst|hst|sales\s+tax|discount|tva|iva|mwst|ust|btw|moms|mva|alv|kdv|ppn|sst|total\s+(?:ht|ttc)|"
    r"zwischensumme|nettobetrag|gesamtbetrag|endbetrag|bruttobetrag|base\s+imponible|importe\s+total|imponibile|totale)\b",
    re.I,
)
# Header words that name the description column when no 'Description' column exists.
ITEM_AS_DESCRIPTION = {"item", "items", "goods", "product", "material", "materials", "article", "service"}
SKIP_ROW = re.compile(r"^\s*(?:carried\s+(?:forward|to\s+collection)|brought\s+forward|c/f|b/f|page\s+total|to\s+collection)\b", re.I)
CODE_PREFIX = re.compile(
    r"^\s*(\d{2} \d{2} \d{2}(?:\.\d{2})?|[A-Z]{1,3}\d{4}(?:[.\-/]\d{1,3}){0,2}|[A-Z]{0,3}\d{1,3}(?:[.\-/]\d{1,3}){0,3}[a-z]?"
    r"|[A-Z](?:[.\-]\d{1,3}){1,3})\s+(\S.*)$"
)
CURRENCY_CODES = regions.SAFE_CODES
# Local ways Gulf documents write their currency ("Rate (R.O.)", "Rial Omani", "Dhs", "K.D."...).
GULF_CURRENCY_PATTERNS = (
    (re.compile(r"(?<![A-Za-z])R\.\s?O\.?(?![A-Za-z])|\(\s*RO\s*\)|\bRial[s]?\s+Omani\b|\bOmani\s+Rial[s]?\b|\bBai[sz]a[s]?\b"), "OMR"),
    (re.compile(r"\bDhs?\.?(?=[\s)\d]|$)|\bUAE\s+Dirham[s]?\b"), "AED"),
    (re.compile(r"\bSaudi\s+Riyal[s]?\b|\bHalala[s]?\b"), "SAR"),
    (re.compile(r"\bQatar[i]?\s+Riyal[s]?\b"), "QAR"),
    (re.compile(r"(?<![A-Za-z])K\.\s?D\.?(?![A-Za-z])|\bKuwaiti\s+Dinar[s]?\b"), "KWD"),
    (re.compile(r"(?<![A-Za-z])B\.\s?D\.?(?![A-Za-z])|\bBahraini\s+Dinar[s]?\b"), "BHD"),
)
# Sub-unit columns used in Gulf bills: "Rate R.O. | Bz." means 2 | 750 = 2.750.
SUBUNIT_HEADER = re.compile(r"^(?:bz|bzs|baiza|baizas|baisa|baisas|fils|halala|halalas|hls)$")
SUBUNIT_PARENTS = ("rate", "amount", "unit_price", "net_amount")
_CURRENCY_STRIP = re.compile(r"(?i)\b(?:" + "|".join(CURRENCY_CODES) + r")\b|[" + regions.SYMBOL_CHARS + r"]")
_EMPTY_NUMERIC = {"", "-", "–", "—", "n/a", "na", "nil", "incl", "incl.", "included", "rate only", "ro", "tbc", "tba", "by others", "excluded", "excl", "excl."}


def _is_currency_label(text: str) -> bool:
    """A cell that is only a currency label, e.g. 'R.O.', '(AED)', 'USD'."""
    stripped = re.sub(r"[\s().]", "", text)
    return bool(stripped) and len(stripped) <= 4 and not re.search(r"\d", stripped) and currency_from_text(text) is not None


# ---------------------------------------------------------------------------
# Primitive parsers
# ---------------------------------------------------------------------------
def detect_decimal_comma(text: str) -> bool:
    """True when the document predominantly writes numbers as 1.234,56 (EU style)."""
    eu = len(re.findall(r"\d\.\d{3},\d{1,2}\b|(?<![\d.,])\d{1,3},\d{2}(?![\d.,])", text))
    en = len(re.findall(r"\d,\d{3}\.\d{1,2}\b|(?<![\d.,])\d{1,3}\.\d{2}(?![\d.,])", text))
    return eu > en


def parse_number(value: Any, decimal_comma: bool = False) -> Decimal | None:
    """Parse '1,234.56', '1.234,56', '(1 200.00)', 'USD 45', '20%', "1'200" ... into Decimal.

    ``decimal_comma`` resolves the ambiguous '1.250' / '1,250' cases for EU-style documents.
    """
    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    text = str(value).strip()
    if text.lower() in _EMPTY_NUMERIC:
        return None
    negative = (text.startswith("(") and text.endswith(")")) or text.endswith("-") and len(text) > 1
    text = text.strip("()").rstrip("-")
    text = regions.CELL_CURRENCY_STRIP.sub("", text)
    text = _CURRENCY_STRIP.sub("", text)
    for space in (" ", "\u00a0", "\u202f", "\u2009", "'", "’"):
        text = text.replace(space, "")
    text = text.rstrip("%")
    if text.startswith("-"):
        negative, text = True, text[1:]
    if not text or not re.fullmatch(r"[\d.,]+", text) or not re.search(r"\d", text):
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        if decimal_comma and text.count(",") == 1:
            text = text.replace(",", ".")
        elif re.fullmatch(r"\d{1,3}(,\d{3})+", text) or re.fullmatch(r"\d{1,2}(,\d{2})*,\d{2},\d{3}", text):
            text = text.replace(",", "")  # 1,234,567 or the Indian 12,34,567
        elif text.count(",") == 1:
            text = text.replace(",", ".")
        else:
            return None
    elif "." in text and (decimal_comma or text.count(".") > 1):
        if re.fullmatch(r"\d{1,3}(\.\d{3})+", text):
            text = text.replace(".", "")
        else:
            return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return -number if negative else number


def looks_numeric(value: Any) -> bool:
    return value is not None and bool(re.search(r"\d", str(value))) and parse_number(value) is not None


def normalize_unit(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    key = text.lower()
    return UNIT_ALIASES.get(key, text if text in KNOWN_UNITS else key if key in KNOWN_UNITS else text)


_DATE_FORMATS = (
    "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%m/%d/%Y", "%d %B %Y", "%d %b %Y",
    "%B %d, %Y", "%b %d, %Y", "%d-%b-%Y", "%d-%b-%y", "%d %b, %Y", "%Y/%m/%d",
)
DATE_PATTERN = (
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}|\d{1,2}[\s\-][A-Za-z]{3,9}[\s\-,]+\d{2,4}"
    r"|[A-Za-z]{3,9}\s+\d{1,2},\s*\d{4})"
)


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    text = re.sub(r"\s+", " ", value.strip().rstrip(".,"))
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def normalize_header(text: Any) -> str:
    if text is None:
        return ""
    t = str(text).lower().replace("\n", " ")
    t = re.sub(r"\((?:in\s+)?(?:" + "|".join(c.lower() for c in CURRENCY_CODES) + r"|[" + regions.SYMBOL_CHARS + r"])\)", "", t)
    t = re.sub(r"\b(?:" + "|".join(c.lower() for c in CURRENCY_CODES) + r")\b", "", t)
    t = re.sub(r"(?<![a-z])(?:r\.\s?o\.?|k\.\s?d\.?|b\.\s?d\.?)(?![a-z])|\(\s*(?:ro|dhs?)\s*\)", " ", t)
    t = re.sub(r"[^a-z0-9% ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def currency_from_text(text: str) -> str | None:
    counts = regions.currency_counts(text)
    for pattern, code in GULF_CURRENCY_PATTERNS:
        n = len(pattern.findall(text))
        if n:
            counts[code] = counts.get(code, 0) + n
    return max(counts, key=counts.__getitem__) if counts else None


class HeaderMatcher:
    """Maps a raw header cell to a schema field using the synonym table."""

    def __init__(self, schema: str, synonyms: dict[str, dict[str, tuple[str, ...]]] | None = None) -> None:
        table = (synonyms or HEADER_SYNONYMS)[schema]
        self.schema = schema
        self.exact: dict[str, str] = {}
        self.phrases: list[tuple[str, str]] = []
        for fld, words in table.items():
            for w in words:
                norm = normalize_header(w)
                self.exact.setdefault(norm, fld)
                self.phrases.append((norm, fld))
        self.phrases.sort(key=lambda p: -len(p[0]))

    def match(self, cell: Any) -> str | None:
        """Return field name, '_ignore', or None."""
        norm = normalize_header(cell)
        if not norm or len(norm) > 60:
            return None
        if norm in self.exact:
            return self.exact[norm]
        for phrase, fld in self.phrases:
            if len(phrase) >= 3 and re.search(rf"(?:^| ){re.escape(phrase)}(?: |$)", norm):
                return fld
        close = difflib.get_close_matches(norm, list(self.exact), n=1, cutoff=0.86)
        return self.exact[close[0]] if close else None


# ---------------------------------------------------------------------------
# Raw document model
# ---------------------------------------------------------------------------
@dataclass
class Segment:
    x0: float
    x1: float
    text: str


@dataclass
class PageText:
    number: int
    text: str
    lines: list[list[Segment]]
    has_text_layer: bool


@dataclass
class ColumnMapping:
    columns: dict[int, str]  # column index -> field
    ncols: int
    header_texts: list[str]
    unmapped: list[str]
    anchors: list[tuple[float, float]] | None = None  # virtual-table header geometry
    subunits: dict[int, tuple[str, int]] = field(default_factory=dict)  # column -> (parent field, divisor)

    def spans(self) -> dict[int, list[int]]:
        """Columns each mapped header may read from, nearest first.

        Grid tables with merged cells often add empty spacer columns, so a value can sit one or
        two columns away from its header (e.g. header 'Item No.' at index 1, codes at index 0).
        Each mapped header owns the columns between its neighbours; the exact index wins.
        """
        idxs = sorted(set(self.columns) | set(self.subunits))
        out: dict[int, list[int]] = {}
        for k, h in enumerate(idxs):
            lo = idxs[k - 1] + 1 if k else 0
            hi = idxs[k + 1] - 1 if k + 1 < len(idxs) else self.ncols - 1
            out[h] = sorted(range(lo, hi + 1), key=lambda c: (abs(c - h), c > h))
        return out


@dataclass
class ExtractionStats:
    page_count: int = 0
    tables_found: int = 0
    engines_used: set[str] = field(default_factory=set)
    header_coverage: float = 0.0
    rows_seen: int = 0
    rows_parsed: int = 0
    rows_rejected: int = 0
    numeric_failures: int = 0
    scanned_pages: list[int] = field(default_factory=list)
    pages_with_items: set[int] = field(default_factory=set)
    numeric_pages_without_items: list[int] = field(default_factory=list)
    unmapped_headers: list[dict[str, Any]] = field(default_factory=list)
    rejected_samples: list[dict[str, Any]] = field(default_factory=list)
    mapped_fields: set[str] = field(default_factory=set)  # fields found in any table header

    def as_dict(self) -> dict[str, Any]:
        return {
            "page_count": self.page_count,
            "tables_found": self.tables_found,
            "engines_used": sorted(self.engines_used),
            "header_coverage": round(self.header_coverage, 3),
            "rows_seen": self.rows_seen,
            "rows_parsed": self.rows_parsed,
            "rows_rejected": self.rows_rejected,
            "numeric_failures": self.numeric_failures,
            "scanned_pages": self.scanned_pages,
            "pages_with_items": sorted(self.pages_with_items),
            "numeric_pages_without_items": self.numeric_pages_without_items,
            "unmapped_headers": self.unmapped_headers[:20],
            "rejected_samples": self.rejected_samples[:20],
        }


@dataclass
class DeterministicResult:
    schema: str
    document: dict[str, Any]
    stats: ExtractionStats
    page_texts: list[PageText]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def open_pdf(data: bytes, max_pages: int | None = None) -> pymupdf.Document:
    if not data:
        raise ExtractionError("empty_document", "The uploaded document is empty.",
                              "Send the PDF bytes (base64 for MCP, multipart 'file' for REST).")
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise ExtractionError("invalid_pdf", "The payload is not a PDF (missing %PDF header).",
                              "Check the URL returns application/pdf, not an HTML login or error page, "
                              "and that base64 was not double-encoded.")
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # pymupdf raises several internal types
        raise ExtractionError("corrupt_pdf", f"The PDF could not be opened: {exc}",
                              "Re-export the PDF or send the original file.") from exc
    if doc.needs_pass:
        raise ExtractionError("encrypted_pdf", "The PDF is password protected.",
                              "Remove the password (print to PDF) and retry.")
    if doc.page_count == 0:
        raise ExtractionError("empty_document", "The PDF has no pages.", "Send a PDF with at least one page.")
    if max_pages and doc.page_count > max_pages:
        raise ExtractionError("too_many_pages", f"The PDF has {doc.page_count} pages; the limit is {max_pages}.",
                              f"Split the document into parts of at most {max_pages} pages.")
    return doc


def page_count(data: bytes) -> int:
    with open_pdf(data) as doc:
        return doc.page_count


# ---------------------------------------------------------------------------
# Page text & word geometry
# ---------------------------------------------------------------------------
def _page_lines(page: pymupdf.Page) -> list[list[Segment]]:
    words = page.get_text("words")
    if not words:
        return []
    words.sort(key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    lines: list[list[tuple]] = []
    current: list[tuple] = []
    current_y: float | None = None
    for w in words:
        y_mid = (w[1] + w[3]) / 2
        if current_y is None or abs(y_mid - current_y) <= max(2.5, (w[3] - w[1]) * 0.45):
            current.append(w)
            current_y = y_mid if current_y is None else (current_y + y_mid) / 2
        else:
            lines.append(current)
            current, current_y = [w], y_mid
    if current:
        lines.append(current)
    result: list[list[Segment]] = []
    for line in lines:
        line.sort(key=lambda w: w[0])
        segs: list[Segment] = []
        for w in line:
            height = max(w[3] - w[1], 6.0)
            if segs and w[0] - segs[-1].x1 <= height * 0.9:
                segs[-1].x1 = w[2]
                segs[-1].text += " " + w[4]
            else:
                segs.append(Segment(w[0], w[2], w[4]))
        result.append(segs)
    return result


def read_pages(doc: pymupdf.Document) -> list[PageText]:
    pages = []
    for i, page in enumerate(doc, start=1):
        text = page.get_text("text") or ""
        pages.append(PageText(number=i, text=text, lines=_page_lines(page), has_text_layer=len(text.strip()) > 20))
    return pages


# ---------------------------------------------------------------------------
# Row -> item conversion
# ---------------------------------------------------------------------------
class RowConsumer:
    """Stateful conversion of table rows into schema line items across pages."""

    def __init__(self, schema: str, stats: ExtractionStats) -> None:
        self.schema = schema
        self.stats = stats
        self.matcher = HeaderMatcher(schema)
        self.items: list[dict[str, Any]] = []
        self.totals: dict[str, Decimal] = {}
        self.section: str | None = None
        self.mapping: ColumnMapping | None = None
        self.pending_desc: list[str] = []
        self.last_row_was_item = False
        self.best_coverage = 0.0
        self.header_currency: str | None = None
        self.decimal_comma = False

    def num(self, value: Any) -> Decimal | None:
        return parse_number(value, self.decimal_comma)

    # -- header detection ----------------------------------------------------
    def detect_header(self, row: list[Any]) -> ColumnMapping | None:
        columns: dict[int, str] = {}
        unmapped: list[str] = []
        duplicates: list[tuple[int, str]] = []
        for idx, cell in enumerate(row):
            if cell is None or not str(cell).strip():
                continue
            if SUBUNIT_HEADER.match(normalize_header(cell)):
                continue
            fld = self.matcher.match(cell)
            if fld and fld not in columns.values():
                columns[idx] = fld
            elif fld:
                duplicates.append((idx, fld))
            else:
                unmapped.append(str(cell).strip())
        desc = DESCRIPTION_FIELD[self.schema]
        if desc not in columns.values():
            self._item_column_as_description(row, columns, duplicates)
        real = {k: v for k, v in columns.items() if v != "_ignore"}
        if desc not in real.values() or len(real) < 2:
            return None
        if any(looks_numeric(c) and not normalize_header(c).isalpha() for c in row if c):
            numeric_cells = sum(1 for c in row if c and looks_numeric(c))
            if numeric_cells >= 2:
                return None
        for cell in row:
            code = currency_from_text(str(cell or ""))
            if code:
                self.header_currency = code
        mapping = ColumnMapping(columns=columns, ncols=len(row), header_texts=[str(c or "") for c in row], unmapped=unmapped)
        self.attach_subunits(mapping, row)
        return mapping

    def _item_column_as_description(self, row: list[Any], columns: dict[int, str],
                                    duplicates: list[tuple[int, str]]) -> None:
        """'Code | Item | Qty | Rate | Total': with no description column, a bare 'Item' header
        holds the description, and the code column keeps the item code."""
        desc = DESCRIPTION_FIELD[self.schema]
        candidates = [idx for idx in [*columns, *(i for i, _ in duplicates)]
                      if normalize_header(row[idx]) in ITEM_AS_DESCRIPTION]
        if len(candidates) != 1:
            return
        idx = candidates[0]
        previous = columns.get(idx)
        columns[idx] = desc
        if previous == "item_code":
            spare = next((i for i, f in duplicates if f == "item_code" and i != idx), None)
            if spare is not None:
                columns[spare] = "item_code"

    def attach_subunits(self, mapping: ColumnMapping, row: list[Any]) -> bool:
        """Link 'Bz.' / 'Fils' / 'Halala' columns to the money column on their left.

        Works for the header row itself and for a second header row under merged 'Rate' /
        'Amount' cells (e.g. 'R.O. | Bz. | R.O. | Bz.'). Returns True when any was found.
        """
        found = False
        for idx, cell in enumerate(row):
            word = normalize_header(cell)
            if not SUBUNIT_HEADER.match(word):
                continue
            parent_idx = max((i for i, f in mapping.columns.items() if i < idx and f in SUBUNIT_PARENTS), default=None)
            if parent_idx is None:
                continue
            divisor = 100 if word.startswith("hal") or word == "hls" or (word == "fils" and self.header_currency == "AED") else 1000
            mapping.subunits[idx] = (mapping.columns[parent_idx], divisor)
            found = True
        return found

    def _merge_subunits(self, cells: dict[str, Any], row: list[Any], mapping: ColumnMapping) -> None:
        if not mapping.subunits:
            return
        # In a grid, the main-unit value may have been read from the sub-unit column (spans):
        # re-read each parent strictly left of its sub-unit column.
        for sub_idx, (parent, divisor) in mapping.subunits.items():
            parent_idx = next((i for i, f in mapping.columns.items() if f == parent), None)
            if parent_idx is None:
                continue
            def filled(c: int) -> bool:
                return c < len(row) and row[c] is not None and bool(str(row[c]).strip())

            # Text-aligned tables can shift right-aligned values one column right of their header.
            main = next((row[c] for c in range(sub_idx - 1, parent_idx - 1, -1) if filled(c)), None)
            owned = sorted(set(mapping.columns) | set(mapping.subunits))
            next_owned = next((c for c in owned if c > sub_idx), mapping.ncols)
            sub = next((row[c] for c in range(sub_idx, next_owned) if filled(c)), None)
            sub_text = re.sub(r"\s+", "", str(sub)) if sub is not None else ""
            main_value = self.num(main) if main is not None else None
            if main_value is None and sub_text.isdigit():
                main_value = Decimal(0)
            if main_value is None:
                continue
            if sub_text.isdigit() and len(sub_text) <= len(str(divisor)) - 1 and main_value == main_value.to_integral_value():
                sign = -1 if main_value < 0 else 1
                value = main_value + sign * Decimal(int(sub_text)) / divisor
                cells[parent] = str(value.quantize(Decimal(1) / divisor))
            elif main is not None:
                cells[parent] = re.sub(r"\s+", " ", str(main)).strip()

    def _register_mapping(self, mapping: ColumnMapping, page: int) -> None:
        required = REQUIRED_COLUMNS[self.schema]
        mapped = set(mapping.columns.values())
        coverage = sum(1 for f in required if f in mapped) / len(required)
        self.best_coverage = max(self.best_coverage, coverage)
        self.stats.mapped_fields |= mapped
        self.mapping = mapping
        if mapping.unmapped:
            self.stats.unmapped_headers.append(
                {"page": page, "schema": self.schema, "headers": mapping.unmapped, "all_headers": mapping.header_texts}
            )

    # -- rows --------------------------------------------------------------------
    def consume_table(self, rows: list[list[Any]], page: int, mapping: ColumnMapping | None = None) -> int:
        """Consume rows of one table. Returns number of items produced."""
        produced = 0
        start = 0
        if mapping is None:
            for i, row in enumerate(rows[:6]):
                found = self.detect_header(row)
                if found:
                    self._register_mapping(found, page)
                    self._attach_unmapped_samples(rows[i + 1: i + 9], found)
                    start = i + 1
                    if i + 1 < len(rows):
                        self.attach_subunits(found, rows[i + 1])
                    break
            else:
                if self.mapping is None or not rows or self.mapping.ncols != max(len(r) for r in rows):
                    self._log_header_candidate(rows, page)
                    return 0
        else:
            self.mapping = mapping
            self.stats.mapped_fields |= set(mapping.columns.values())
        active = self.mapping
        if active is None:
            return 0
        for row in rows[start:]:
            if self.detect_header(row):  # repeated header on continuation page
                continue
            if active.subunits:
                # 'R.O. | Bz.' sub-header labels; text-aligned tables may share the row with a heading.
                row = [None if c is not None and str(c).strip() and (
                    SUBUNIT_HEADER.match(normalize_header(c)) or _is_currency_label(str(c))) else c for c in row]
                if not any(str(c or "").strip() for c in row):
                    continue
            produced += self._consume_row(row, active, page)
        return produced

    def _log_header_candidate(self, rows: list[list[Any]], page: int) -> None:
        """Record a table whose header we could not map, for scripts/self_heal_agent.py."""
        for i, row in enumerate(rows[:4]):
            texts = [str(c).strip() if c else "" for c in row]
            filled = [t for t in texts if t]
            if len(filled) < 2 or any(looks_numeric(t) for t in filled) or any(len(t) > 40 for t in filled):
                continue
            body = rows[i + 1: i + 9]
            if not any(any(looks_numeric(c) for c in r if c) for r in body):
                continue
            unmapped = [t for t in filled if not self.matcher.match(t)]
            self.stats.unmapped_headers.append(
                {"page": page, "schema": self.schema, "headers": unmapped, "all_headers": texts,
                 "sample_rows": [[None if c is None else str(c) for c in r] for r in body],
                 "header_rejected": True}
            )
            return

    def _attach_unmapped_samples(self, sample_rows: list[list[Any]], mapping: ColumnMapping) -> None:
        if not mapping.unmapped or not self.stats.unmapped_headers:
            return
        entry = self.stats.unmapped_headers[-1]
        entry["sample_rows"] = [[None if c is None else str(c) for c in r] for r in sample_rows]

    def _consume_row(self, row: list[Any], mapping: ColumnMapping, page: int) -> int:
        self.stats.rows_seen += 1
        cells: dict[str, Any] = {}
        spans = mapping.spans() if mapping.anchors is None else {i: [i] for i in mapping.columns}
        for idx, fld in mapping.columns.items():
            if fld == "_ignore":
                continue
            for col in spans.get(idx, [idx]):
                value = row[col] if col < len(row) else None
                if value is not None and str(value).strip():
                    cells[fld] = re.sub(r"\s+", " ", str(value)).strip()
                    break
        self._merge_subunits(cells, row, mapping)
        if not cells:
            return 0
        desc_field = DESCRIPTION_FIELD[self.schema]
        description = cells.get(desc_field, "")
        label_text = description or cells.get("item_code", "")
        if not label_text:
            # Summary blocks ("Discount 2%", "Total Due") often put their label under another column.
            label_text = next((re.sub(r"\s+", " ", str(c)).strip() for c in row
                               if c is not None and str(c).strip() and not looks_numeric(c)), "")
            if not TOTAL_ROW.match(label_text):
                label_text = ""

        if self.schema != "spec_sheet" and label_text and TOTAL_ROW.match(label_text):
            self._record_total(label_text, cells, row)
            self.last_row_was_item = False
            return 0
        if self.schema == "spec_sheet":
            return self._consume_spec_row(cells, page)

        numeric: dict[str, Decimal | None] = {}
        failures = 0
        for fld in NUMERIC_FIELDS & cells.keys():
            parsed = self.num(cells[fld])
            if parsed is None and cells[fld].lower() not in _EMPTY_NUMERIC:
                failures += 1
            numeric[fld] = parsed
        if "item_code" not in cells and description:
            m = CODE_PREFIX.match(description)
            if m and any(v is not None for v in numeric.values()):
                cells["item_code"], description = m.group(1), m.group(2)
        has_numbers = any(v is not None for v in numeric.values())

        if not has_numbers:
            if failures:
                self.stats.rows_rejected += 1
                self.stats.numeric_failures += failures
                self.stats.rejected_samples.append({"page": page, "schema": self.schema, "cells": cells})
                return 0
            if not description:
                return 0
            if self.schema == "boq" and cells.get("item_code") and cells.get("unit"):
                # Unpriced tender bill or lump-sum item: a real line item with blank quantities/rates.
                if self.pending_desc:
                    description = " ".join([*self.pending_desc, description]).strip()
                    self.pending_desc = []
                item = {desc_field: description, "page": page, "item_code": cells["item_code"],
                        "unit": normalize_unit(cells["unit"]), "qty": None, "rate": None, "amount": None}
                if self.section:
                    item["section"] = self.section
                self.items.append(item)
                self.stats.rows_parsed += 1
                self.stats.pages_with_items.add(page)
                self.last_row_was_item = True
                return 1
            if self._is_heading(description) and not cells.get("unit"):
                self.section = description.rstrip(":").strip()
                self.pending_desc = []
                self.last_row_was_item = False
            elif self.last_row_was_item and "item_code" not in cells and len(description) < 160:
                key = desc_field
                self.items[-1][key] = f"{self.items[-1][key]} {description}".strip()
            else:
                self.pending_desc.append(description)
                self.last_row_was_item = False
            return 0

        if self.pending_desc:
            description = " ".join([*self.pending_desc, description]).strip()
            self.pending_desc = []
        if not description:
            if self.items and not cells.get("item_code"):
                description = "(continued) " + self.items[-1][desc_field]
            else:
                self.stats.rows_rejected += 1
                self.stats.rejected_samples.append({"page": page, "schema": self.schema, "cells": cells})
                return 0
        if failures:
            self.stats.numeric_failures += failures
        item: dict[str, Any] = {desc_field: description, "page": page}
        if cells.get("item_code"):
            item["item_code"] = cells["item_code"]
        if cells.get("unit"):
            item["unit"] = normalize_unit(cells["unit"])
        for fld in ("hs_code", "country_of_origin", "brand_model"):
            if cells.get(fld):
                item[fld] = cells[fld]
        for fld, val in numeric.items():
            if fld == "lead_time_days":
                item[fld] = int(val) if val is not None and val >= 0 else None
            else:
                item[fld] = val
        if self.schema == "boq" and self.section:
            item["section"] = self.section
        self.items.append(item)
        self.stats.rows_parsed += 1
        self.stats.pages_with_items.add(page)
        self.last_row_was_item = True
        return 1

    def _consume_spec_row(self, cells: dict[str, Any], page: int) -> int:
        name, value = cells.get("name"), cells.get("value")
        if name and not value and not cells.get("unit"):
            self.section = name.rstrip(":")
            return 0
        if not name or not value:
            return 0
        unit = cells.get("unit")
        if not unit:
            m = re.fullmatch(r"([<>≤≥±~]?\s*[\d.,\-–/x ]+)\s*([A-Za-z°%µΩ/²³]+[A-Za-z0-9°%/²³]*)", value)
            if m and parse_number(m.group(1).split("-")[0].split("–")[0]) is not None:
                value, unit = m.group(1).strip(), m.group(2)
        self.items.append({"name": name, "value": value, "unit": unit, "section": self.section, "page": page})
        self.stats.rows_parsed += 1
        self.stats.pages_with_items.add(page)
        return 1

    @staticmethod
    def _is_heading(text: str) -> bool:
        letters = [c for c in text if c.isalpha()]
        upper_ratio = sum(c.isupper() for c in letters) / len(letters) if letters else 0
        return (
            text.endswith(":")
            or upper_ratio > 0.8
            or bool(re.match(r"^(?:bill|section|element|group\s+element|work\s+section|part|trade|division|schedule|class\s+[A-Z]\b)"
                         r"\s*(?:no\.?\s*)?[\dA-Z:]", text, re.I))
        )

    def _record_total(self, label: str, cells: dict[str, Any], row: list[Any]) -> None:
        if SKIP_ROW.match(label):
            return
        values = [self.num(cells[f]) for f in ("amount", "net_amount", "rate", "unit_price", "qty") if f in cells]
        values = [v for v in values if v is not None]
        if not values:
            values = [v for v in (self.num(c) for c in row if c) if v is not None]
        if not values:
            return
        value = values[0]
        low = label.lower()
        if re.match(r"\s*(?:vat|tax|gst|hst|sales\s+tax|tva|iva|mwst|ust|btw|moms|mva|alv|kdv|ppn|sst)\b", low):
            key = "vat"
        elif re.search(r"sub|net total|total\s+ht|zwischensumme|nettobetrag|base\s+imponible|imponibile", low):
            key = "subtotal"
        elif "discount" in low:
            key = "discount"
            value = abs(value)
        else:
            key = "total"
        self.totals[key] = value


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------
def _pymupdf_tables(page: pymupdf.Page) -> list[list[list[Any]]]:
    try:
        finder = page.find_tables()
    except Exception as exc:  # find_tables can fail on malformed vector graphics
        logger.debug("pymupdf find_tables failed on page %s: %s", page.number + 1, exc)
        return []
    tables = []
    for table in finder.tables:
        rows = table.extract()
        if rows and len(rows) >= 2 and max(len(r) for r in rows) >= 2:
            tables.append(rows)
    return tables


_STACK_TOKEN = re.compile(r"^(?:[A-Z]{0,3}[\d.,/()-]+[a-z]?|[A-Za-z.²³]{1,6})$")


def _is_stacked(rows: list[list[Any]]) -> bool:
    """True when a table engine merged several BoQ lines into one cell (no ruling between rows).

    The tell: in one row, two or more cells hold several short codes/numbers/units, one per line
    (e.g. item '2.02\n2.03\n2.04', qty '20\n20'). Such a table can't be split reliably, so the
    page falls back to the word-geometry engine, which works line by line.
    """
    for row in rows:
        stacked = 0
        for cell in row:
            if cell is None:
                continue
            lines = [ln.strip() for ln in str(cell).split("\n") if ln.strip()]
            if len(lines) >= 2 and all(len(ln) <= 20 and _STACK_TOKEN.match(ln) for ln in lines):
                stacked += 1
        if stacked >= 2:
            return True
    return False


def _pdfplumber_tables(plumber_page: Any) -> list[list[list[Any]]]:
    try:
        tables = plumber_page.extract_tables()
    except Exception as exc:
        logger.debug("pdfplumber extract_tables failed: %s", exc)
        return []
    return [t for t in tables if t and len(t) >= 2 and max(len(r) for r in t) >= 2]


def _virtual_rows(lines: list[list[Segment]], consumer: RowConsumer) -> tuple[list[list[Any]], ColumnMapping | None]:
    """Build rows from word geometry. Uses header anchors found here or carried from a prior page."""
    anchors_mapping: ColumnMapping | None = None
    start = 0
    for i, segs in enumerate(lines):
        mapping = consumer.detect_header([s.text for s in segs])
        if mapping:
            mapping.anchors = [(s.x0, s.x1) for s in segs]
            anchors_mapping = mapping
            start = i + 1
            if i + 1 < len(lines):
                merged = _merge_subunit_header(segs, lines[i + 1], consumer)
                if merged is not None:
                    anchors_mapping, start = merged, i + 2
            break
    if anchors_mapping is None:
        carried = consumer.mapping
        if carried is None or carried.anchors is None:
            return [], None
        anchors_mapping = carried
    anchors = anchors_mapping.anchors or []
    rows: list[list[Any]] = []
    for segs in lines[start:]:
        row: list[Any] = [None] * len(anchors)
        for seg in segs:
            idx = _snap(seg, anchors)
            row[idx] = seg.text if row[idx] is None else f"{row[idx]} {seg.text}"
        rows.append(row)
    return rows, anchors_mapping


def _merge_subunit_header(head: list[Segment], sub: list[Segment], consumer: RowConsumer) -> ColumnMapping | None:
    """Borderless two-row money header: 'Rate | Amount' over 'R.O. | Bz. | R.O. | Bz.'.

    Each sub-row label takes over the column geometry under its parent header, so values
    snap to the main-unit and sub-unit columns instead of the single parent anchor.
    """
    texts = [s.text for s in sub]
    if not texts or not any(SUBUNIT_HEADER.match(normalize_header(t)) for t in texts):
        return None
    if not all(SUBUNIT_HEADER.match(normalize_header(t)) or currency_from_text(t) for t in texts):
        return None
    start_x = min(s.x0 for s in sub) - 4
    combined: list[Segment] = [h for h in head if h.x1 < start_x]
    covered = [h for h in head if h.x1 >= start_x]
    for seg in sub:
        if SUBUNIT_HEADER.match(normalize_header(seg.text)):
            combined.append(Segment(seg.x0, seg.x1, seg.text))
            continue
        parent = max((h for h in covered if h.x0 <= seg.x1 + 4), key=lambda h: h.x0, default=None)
        combined.append(Segment(seg.x0, seg.x1, parent.text if parent else seg.text))
    combined.sort(key=lambda s: s.x0)
    mapping = consumer.detect_header([s.text for s in combined])
    if mapping is None or not mapping.subunits:
        return None
    mapping.anchors = [(s.x0, s.x1) for s in combined]
    return mapping


def _snap(seg: Segment, anchors: list[tuple[float, float]]) -> int:
    center = (seg.x0 + seg.x1) / 2
    for idx, (x0, x1) in enumerate(anchors):
        if x0 - 2 <= center <= x1 + 2:
            return idx
    if looks_numeric(seg.text):  # numbers are usually right-aligned: match on right edge
        return min(range(len(anchors)), key=lambda i: abs(anchors[i][1] - seg.x1))
    candidates = [i for i, (x0, _) in enumerate(anchors) if x0 <= seg.x0 + 4]
    return candidates[-1] if candidates else 0


# ---------------------------------------------------------------------------
# Header fields from free text
# ---------------------------------------------------------------------------
def _find(pattern: str, text: str, group: int = 1) -> str | None:
    m = re.search(pattern, text, re.I | re.M)
    return m.group(group).strip() if m else None


def _party_block(label_pattern: str, text: str) -> dict[str, Any]:
    m = re.search(rf"^\s*(?:{label_pattern})\b\s*[:\-]?\s*(.*)$", text, re.I | re.M)
    if not m:
        return {}
    first = m.group(1).strip()
    following = text[m.end():].splitlines()
    lines = ([first] if first else []) + [ln.strip() for ln in following[:5]]
    block: list[str] = []
    for ln in lines:
        if not ln or re.match(r"^(?:invoice|date|due|ship|bill|buyer|seller|supplier|customer|from|to|vat|tax|po)\b", ln, re.I) and block:
            break
        block.append(ln)
    if not block:
        return {}
    party: dict[str, Any] = {"name": block[0]}
    if len(block) > 1:
        party["address"] = ", ".join(block[1:4])
    return party


_NOT_A_NAME = re.compile(r"^\s*(?:page|date|ref|tel|phone|fax|e-?mail|www\.|https?:|p\.?o\.?\s*box|valid|delivery|payment|terms)\b", re.I)


def _first_name_line(head: str, schema: str, skip: str) -> str | None:
    """The first line that can stand in for the company name, looked for above the item table only:
    never a column heading, a label such as 'Tel' or 'Date', or a line of the table itself."""
    matcher = HeaderMatcher(schema)
    for raw in head.splitlines():
        text = raw.strip()
        if not text:
            continue
        if matcher.match(text) is not None:
            break  # reached the table's headings
        if re.search(skip, text, re.I) or _NOT_A_NAME.match(text) or looks_numeric(text):
            continue
        if len(re.findall(r"[A-Za-z]", text)) >= 4:
            return text
    return None


def extract_header_fields(schema: str, pages: list[PageText]) -> dict[str, Any]:
    head = "\n".join(p.text for p in pages[:2])
    full = "\n".join(p.text for p in pages)
    out: dict[str, Any] = {}
    currency = currency_from_text(full)
    if currency:
        out["currency"] = currency
    tax_ids = re.findall(
        r"(?:VAT|TRN|GST(?:IN)?|Tax\s*ID|TIN|ABN|EIN)\s*(?:Reg(?:istration)?\.?\s*)?(?:No\.?|Number|#)?\s*[:\-]?\s*([A-Z]{0,3}\s?\d[\dA-Z \-]{5,20}\d)",
        head, re.I,
    )
    if schema == "boq":
        out["project_name"] = _find(r"^\s*(?:project|project name|works|contract)\s*[:\-]\s*(.+)$", head)
        out["contractor"] = _find(r"^\s*(?:contractor|tenderer|bidder)\s*[:\-]\s*(.+)$", head)
    elif schema == "invoice":
        out["invoice_number"] = _find(r"(?:tax\s+)?invoice\s*(?:no\.?|number|#)\s*[:\-]?\s*([A-Z0-9][\w\-/]*\d[\w\-/]*)", head)
        out["invoice_date"] = parse_date(_find(r"(?:invoice\s+date|date\s+of\s+issue|issue\s+date|^\s*date)\s*[:\-]?\s*" + DATE_PATTERN, head))
        out["due_date"] = parse_date(_find(r"(?:due\s+date|payment\s+due|due\s+by)\s*[:\-]?\s*" + DATE_PATTERN, head))
        out["purchase_order"] = _find(r"(?:P\.?O\.?|purchase\s+order)\s*(?:no\.?|number|#)?\s*[:\-]\s*([A-Z0-9][\w\-/]+)", head)
        out["incoterms"] = _find(r"\b(EXW|FCA|FAS|FOB|CFR|CIF|CPT|CIP|DAP|DPU|DDP)\b(?:\s+[A-Z][\w ]{0,30})?", head, 0)
        seller = _party_block(r"seller|supplier|from|sold\s+by|exporter|vendor", head)
        buyer = _party_block(r"buyer|bill\s+to|billed\s+to|customer|sold\s+to|consignee|importer|to", head)
        if not seller.get("name"):
            first_line = _first_name_line(head, schema, r"invoice")
            if first_line:
                seller["name"] = first_line
        if tax_ids:
            seller["tax_id"] = re.sub(r"\s+", "", tax_ids[0])
            if len(tax_ids) > 1:
                buyer["tax_id"] = re.sub(r"\s+", "", tax_ids[1])
        out["seller"], out["buyer"] = seller, buyer
    elif schema == "quote":
        out["quote_number"] = _find(r"(?:quot(?:e|ation)|offer|proposal|ref(?:erence)?)\s*(?:no\.?|number|#)\s*[:\-]?\s*([A-Z0-9][\w\-/]*\d[\w\-/]*)", head)
        out["quote_date"] = parse_date(_find(r"(?:quot(?:e|ation)\s+date|^\s*date)\s*[:\-]?\s*" + DATE_PATTERN, head))
        out["valid_until"] = parse_date(_find(r"(?:valid\s+(?:until|till|to)|validity|expir(?:y|es))\s*(?:date)?\s*[:\-]?\s*" + DATE_PATTERN, full))
        out["payment_terms"] = _find(r"^\s*payment(?:\s+terms)?\s*[:\-]\s*(.+)$", full)
        out["delivery_terms"] = _find(r"^\s*(?:delivery(?:\s+terms)?|incoterms?)\s*[:\-]\s*(.+)$", full)
        supplier = _party_block(r"supplier|vendor|from|quoted\s+by", head)
        if not supplier.get("name"):
            first_line = _first_name_line(head, schema, r"quot")
            if first_line:
                supplier["name"] = first_line
        if tax_ids:
            supplier["tax_id"] = re.sub(r"\s+", "", tax_ids[0])
        out["supplier"] = supplier
    elif schema == "spec_sheet":
        out["product_name"] = _find(r"^\s*(?:product(?:\s+name)?|item|title)\s*[:\-]\s*(.+)$", head) or next(
            (ln.strip() for ln in head.splitlines() if len(ln.strip()) > 3), None
        )
        out["manufacturer"] = _find(r"^\s*(?:manufacturer|brand|make)\s*[:\-]\s*(.+)$", head)
        out["model_number"] = _find(r"^\s*(?:model(?:\s+(?:no\.?|number))?|part\s+(?:no\.?|number)|type)\s*[:\-]\s*(.+)$", head)
        standards = re.findall(r"\b((?:EN|BS\s?EN|ISO|ASTM|BS|DIN|IEC|ANSI|UL|NFPA|AS/NZS|ASME)\s?[A-Z]?\s?\d{2,6}(?:[-:/.]\d+)*)", full)
        out["standards"] = sorted({re.sub(r"\s+", " ", s) for s in standards})
    return {k: v for k, v in out.items() if v not in (None, "", {}, [])}


def _text_totals(schema: str, pages: list[PageText], decimal_comma: bool = False) -> dict[str, Decimal]:
    tail = "\n".join(p.text for p in pages[-2:])
    # An optional "(R.O.)" / "(AED)" / "(in USD)" label may sit between the label and the amount.
    amount = (r"(?:\s*\([^()\d\n]{1,12}\))?\s*[:\-]?\s*(?:[A-Z]{3}\s*|R\.\s?O\.?\s*|Rs\.?\s*|RM\s*|[A-Z]{1,2}\$\s*|["
              + regions.SYMBOL_CHARS + r"]\s*)?\s*(\(?-?[\d][\d,.'’ \u00a0\u202f]*\d\)?)")
    tax = r"(?:vat|tax|gst|hst|tva|iva|mwst|ust|btw|moms|mva|alv|kdv|ppn|sst)"
    found: dict[str, Decimal] = {}
    patterns = {
        "subtotal": rf"(?:sub[\s\-]?total|net\s+total|total\s+(?:excl(?:uding|usive)?|before|ex)\.?\s+(?:of\s+)?{tax}|total\s+ht|"
                    rf"zwischensumme|nettobetrag|base\s+imponible|imponibile)\s*{amount}",
        "vat": rf"(?<!excl )(?<!excl\. )(?<!excluding )(?<!exclusive of )(?<!before )(?<!ex )(?<!of )"
               rf"\b{tax}(?:\s*(?:@|at|à|zu)?\s*[\d.,]+\s*%)?(?:\s+amount)?\s*{amount}",
        "discount": rf"\b(?:discount|less\s+discount|rebate)(?:\s*(?:@|at)?\s*[\d.,]+\s*%)?\s*{amount}",
        "total": rf"(?:grand\s+total|total\s+(?:amount\s+)?(?:due|payable|incl\.?\s+{tax})|amount\s+due|total\s+ttc|gesamtbetrag|"
                 rf"endbetrag|bruttobetrag|importe\s+total|total\s+(?:bid|tender|contract)(?:\s+(?:sum|price|amount))?|"
                 rf"(?:bid|tender|contract)\s+(?:total|sum|price)|^\s*total)\s*{amount}",
    }
    for key, pattern in patterns.items():
        matches = re.findall(pattern, tail, re.I | re.M)
        for raw in reversed(matches):
            value = parse_number(raw, decimal_comma)
            if value is not None:
                found[key] = abs(value) if key == "discount" else value
                break
    return found


def _vat_breakdown(pages: list[PageText]) -> list[dict[str, Any]]:
    text = "\n".join(p.text for p in pages[-2:])
    rows = []
    for rate, base, vat in re.findall(
        r"(?:vat|tax|gst)\s*(?:@|at)?\s*([\d.]+)\s*%\s*(?:on\s+)?(?:\([^()\d\n]{1,12}\)\s*)?(?:[A-Z]{3}\s*)?"
        r"(?:([\d][\d,.]*\d|\d)(?:\s+|\s*[:\-=]\s*))?(?:[A-Z]{3}\s*)?([\d][\d,.]*\d|\d)(?![\d])",
        text, re.I,
    ):
        r, b, v = parse_number(rate), parse_number(base) if base else None, parse_number(vat)
        if r is not None and v is not None:
            if b is not None and v > b:
                b, v = None, v
            rows.append({"rate": r, "taxable_amount": b, "vat_amount": v})
    return rows


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def extract(data: bytes, schema: str, max_pages: int | None = None) -> DeterministicResult:
    if schema not in HEADER_SYNONYMS:
        raise ExtractionError("unsupported_schema", f"Unknown schema '{schema}'.", f"Use one of {sorted(HEADER_SYNONYMS)}.")
    stats = ExtractionStats()
    consumer = RowConsumer(schema, stats)
    with open_pdf(data, max_pages) as doc:
        stats.page_count = doc.page_count
        pages = read_pages(doc)
        consumer.decimal_comma = detect_decimal_comma("\n".join(p.text for p in pages))
        plumber = None
        try:
            for page_text in pages:
                page = doc[page_text.number - 1]
                if not page_text.has_text_layer:
                    stats.scanned_pages.append(page_text.number)
                    continue
                produced = 0
                tables = [t for t in _pymupdf_tables(page) if not _is_stacked(t)]
                if tables:
                    stats.tables_found += len(tables)
                    for rows in tables:
                        n = consumer.consume_table(rows, page_text.number)
                        if n:
                            stats.engines_used.add("pymupdf")
                        produced += n
                if not produced:
                    if plumber is None:
                        plumber = pdfplumber.open(io.BytesIO(data))
                    ptables = [t for t in _pdfplumber_tables(plumber.pages[page_text.number - 1]) if not _is_stacked(t)]
                    stats.tables_found += len(ptables) if not tables else 0
                    for rows in ptables:
                        n = consumer.consume_table(rows, page_text.number)
                        if n:
                            stats.engines_used.add("pdfplumber")
                        produced += n
                if not produced:
                    rows, mapping = _virtual_rows(page_text.lines, consumer)
                    if rows and mapping:
                        if mapping is not consumer.mapping:
                            consumer._register_mapping(mapping, page_text.number)
                        n = consumer.consume_table(rows, page_text.number, mapping=mapping)
                        if n:
                            stats.engines_used.add("words")
                        produced += n
                if not produced and _numeric_density(page_text.text) > 0.08:
                    stats.numeric_pages_without_items.append(page_text.number)
        finally:
            if plumber is not None:
                plumber.close()

    stats.header_coverage = consumer.best_coverage
    document = extract_header_fields(schema, pages)
    if consumer.header_currency and "currency" not in document and schema != "spec_sheet":
        document["currency"] = consumer.header_currency
    document[LINE_ITEMS_FIELD[schema]] = consumer.items
    totals = {**_text_totals(schema, pages, consumer.decimal_comma), **consumer.totals} if schema != "spec_sheet" else {}
    if schema == "boq":
        document.update(stated_subtotal=totals.get("subtotal"), stated_vat=totals.get("vat"), stated_total=totals.get("total"))
    elif schema == "invoice":
        document.update(subtotal=totals.get("subtotal"), vat_total=totals.get("vat"), total=totals.get("total"),
                        discount=totals.get("discount"))
        breakdown = _vat_breakdown(pages)
        if breakdown:
            document["vat_breakdown"] = breakdown
    elif schema == "quote":
        total = totals.get("total")
        if total is None and totals.get("vat") is None and totals.get("subtotal") is not None:
            total = totals["subtotal"]  # "Total excluding VAT" with no tax shown is the quote total
        document.update(subtotal=totals.get("subtotal"), tax=totals.get("vat"), total=total)
    return DeterministicResult(schema=schema, document=document, stats=stats, page_texts=pages)


def _numeric_density(text: str) -> float:
    tokens = text.split()
    if len(tokens) < 15:
        return 0.0
    return sum(1 for t in tokens if looks_numeric(t)) / len(tokens)
