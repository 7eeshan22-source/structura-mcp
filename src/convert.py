"""Turn photos, scans, spreadsheets and Word files into a PDF the readers already understand.

Everything that is not a PDF is converted once, at intake, so parsing, page counting, billing,
caching and the page viewer all keep working on one format:

* Pictures (JPEG, PNG, TIFF incl. multi-page, GIF, BMP, WebP) become one PDF page per picture or
  frame. They carry no text layer, so the AI reader (when switched on) reads them like scans.
* Excel workbooks (.xlsx/.xlsm), Word documents (.docx) and CSV/TSV text are laid out as plain
  tables on A4 landscape pages with a real text layer, so the table reader handles them without
  the AI reader. Each sheet starts on a new page under its name.

The output is deterministic: the same file always gives the same PDF bytes, so repeats within
24 hours stay free and cached results are reused.
"""

from __future__ import annotations

import csv
import html
import io
import posixpath
import re
import zipfile
from xml.etree import ElementTree as ET

import pymupdf

from src.errors import AgentError

MAX_ROWS = 5000  # per sheet or table
MAX_COLS = 60
MAX_UNZIPPED = 60 * 1024 * 1024  # total bytes we will inflate from one Office file
MAX_CELL_CHARS = 400

IMAGE_TYPES = {"png", "jpeg", "tiff", "gif", "bmp", "webp"}
ACCEPTED = "PDF, JPEG, PNG, TIFF, GIF, BMP, WebP, Excel (.xlsx), Word (.docx), CSV or TSV"

_NS = {
    "s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "pr": "http://schemas.openxmlformats.org/package/2006/relationships",
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
}


def sniff(data: bytes, filename: str | None = None, content_type: str | None = None) -> str:
    """Name the kind of file: pdf, an image type, xlsx, docx, csv, tsv or unknown."""
    head = data[:16]
    if data.lstrip()[:5].startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:2] == b"BM":
        return "bmp"
    if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if head[:4] == b"PK\x03\x04":
        try:
            names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
        except zipfile.BadZipFile:
            return "unknown"
        if "xl/workbook.xml" in names:
            return "xlsx"
        if "word/document.xml" in names:
            return "docx"
        return "unknown"
    ext = (filename or "").lower().rsplit(".", 1)[-1] if filename and "." in filename else ""
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ext == "tsv" or ctype == "text/tab-separated-values":
        return "tsv"
    if ext == "csv" or ctype in ("text/csv", "application/csv"):
        return "csv"
    if ext in ("txt", "") and _looks_delimited(data):
        return "csv"
    return "unknown"


def _looks_delimited(data: bytes) -> bool:
    try:
        text = data[:20000].decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    lines = [ln for ln in text.splitlines() if ln.strip()][:20]
    if len(lines) < 2:
        return False
    for sep in (",", ";", "\t"):
        counts = [ln.count(sep) for ln in lines]
        if min(counts) >= 1 and max(counts) - min(counts) <= 1:
            return True
    return False


def to_pdf(data: bytes, filename: str | None = None, content_type: str | None = None) -> bytes:
    """Return PDF bytes for any accepted file. PDFs pass through untouched."""
    kind = sniff(data, filename, content_type)
    if kind == "pdf":
        return data
    if kind in IMAGE_TYPES:
        return _image_to_pdf(data, kind)
    if kind == "xlsx":
        return _tables_to_pdf(_read_xlsx(data))
    if kind == "docx":
        return _tables_to_pdf(_read_docx(data))
    if kind in ("csv", "tsv"):
        return _tables_to_pdf([("", _read_delimited(data, "\t" if kind == "tsv" else None))])
    shown = filename or content_type or "This file"
    # "invalid_pdf" keeps the code agents already handle for files that are not documents.
    raise AgentError("invalid_pdf", f"{shown[:120]} is not a file type StructuraMCP can read.",
                     f"Send one of: {ACCEPTED}. Old .xls and .doc files can be saved as .xlsx or .docx first.")


def _image_to_pdf(data: bytes, kind: str) -> bytes:
    try:
        with pymupdf.open(stream=data, filetype=kind) as img:
            pdf_bytes = img.convert_to_pdf()
    except Exception as exc:  # pymupdf raises several types for broken pictures
        raise AgentError("unreadable_image", "The picture could not be opened.",
                         "Send the original JPEG, PNG or TIFF file, not a screenshot of a preview.") from exc
    with pymupdf.open("pdf", pdf_bytes) as doc:
        return _stable_bytes(doc)


def _stable_bytes(doc: pymupdf.Document) -> bytes:
    doc.set_metadata({"producer": "StructuraMCP", "creator": "StructuraMCP", "creationDate": "", "modDate": ""})
    return doc.tobytes(garbage=3, deflate=True, no_new_id=True)


# ---------------------------------------------------------------------------
# Office files
# ---------------------------------------------------------------------------
def _open_zip(data: bytes) -> zipfile.ZipFile:
    zf = zipfile.ZipFile(io.BytesIO(data))
    if sum(i.file_size for i in zf.infolist()) > MAX_UNZIPPED:
        raise AgentError("file_too_large", "The Office file unpacks to more than 60 MB.",
                         "Split the workbook or remove pictures and unused sheets.")
    return zf


def _xml(zf: zipfile.ZipFile, name: str) -> ET.Element | None:
    try:
        raw = zf.read(name)
    except KeyError:
        return None
    if b"<!DOCTYPE" in raw[:2048] or b"<!ENTITY" in raw[:4096]:
        raise AgentError("unsupported_file", "The Office file contains XML entity declarations.",
                         "Open it in Excel or Word and save it again as a normal .xlsx or .docx file.")
    return ET.fromstring(raw)


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref or "")
    if not letters:
        return -1
    n = 0
    for ch in letters.group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def _clip(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_CELL_CHARS]


def _read_xlsx(data: bytes) -> list[tuple[str, list[list[str]]]]:
    zf = _open_zip(data)
    shared: list[str] = []
    sst = _xml(zf, "xl/sharedStrings.xml")
    if sst is not None:
        for si in sst.findall("s:si", _NS):
            shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['s']}}}t")))
    book = _xml(zf, "xl/workbook.xml")
    rels = _xml(zf, "xl/_rels/workbook.xml.rels")
    targets = {}
    if rels is not None:
        for rel in rels.findall("pr:Relationship", _NS):
            target = rel.get("Target", "")
            path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
            targets[rel.get("Id")] = path
    sheets: list[tuple[str, list[list[str]]]] = []
    if book is None:
        return sheets
    for sheet in book.findall("s:sheets/s:sheet", _NS):
        if sheet.get("state") in ("hidden", "veryHidden"):
            continue
        path = targets.get(sheet.get(f"{{{_NS['r']}}}id"))
        root = _xml(zf, path) if path else None
        if root is None:
            continue
        rows: list[list[str]] = []
        for row in root.iter(f"{{{_NS['s']}}}row"):
            if len(rows) >= MAX_ROWS:
                break
            cells: dict[int, str] = {}
            for i, c in enumerate(row.findall("s:c", _NS)):
                col = _col_index(c.get("r", ""))
                col = i if col < 0 else col
                if col >= MAX_COLS:
                    continue
                kind = c.get("t")
                v = c.find("s:v", _NS)
                if kind == "s" and v is not None and (v.text or "").isdigit():
                    idx = int(v.text)
                    text = shared[idx] if idx < len(shared) else ""
                elif kind == "inlineStr":
                    text = "".join(t.text or "" for t in c.iter(f"{{{_NS['s']}}}t"))
                elif kind == "b" and v is not None:
                    text = "TRUE" if v.text == "1" else "FALSE"
                else:
                    text = v.text if v is not None and v.text else ""
                    if kind not in ("str", "e") and re.fullmatch(r"-?\d+\.\d{6,}(E-?\d+)?", text):
                        text = f"{float(text):.6f}".rstrip("0").rstrip(".")
                cells[col] = _clip(text)
            if cells:
                width = max(cells) + 1
                rows.append([cells.get(k, "") for k in range(width)])
        if any(any(c for c in r) for r in rows):
            sheets.append((sheet.get("name", ""), rows))
    return sheets


def _para_text(p: ET.Element) -> str:
    parts = []
    for node in p.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "t" and node.text:
            parts.append(node.text)
        elif tag == "tab":
            parts.append(" ")
    return _clip("".join(parts))


def _read_docx(data: bytes) -> list[tuple[str, list[list[str]]]]:
    """Word body in reading order: each paragraph is a one-cell row, each table keeps its grid."""
    zf = _open_zip(data)
    root = _xml(zf, "word/document.xml")
    body = root.find("w:body", _NS) if root is not None else None
    if body is None:
        return []
    blocks: list[tuple[str, list[list[str]]]] = []
    loose: list[list[str]] = []
    for child in body:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            text = _para_text(child)
            if text:
                loose.append([text])
        elif tag == "tbl":
            if loose:
                blocks.append(("", loose))
                loose = []
            rows = []
            for tr in child.findall("w:tr", _NS)[:MAX_ROWS]:
                row = [_clip(" ".join(_para_text(p) for p in tc.findall(".//w:p", _NS)))
                       for tc in tr.findall("w:tc", _NS)[:MAX_COLS]]
                if any(row):
                    rows.append(row)
            if rows:
                blocks.append(("", rows))
    if loose:
        blocks.append(("", loose))
    return blocks


def _read_delimited(data: bytes, sep: str | None) -> list[list[str]]:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if sep is None:
        try:
            sep = csv.Sniffer().sniff(text[:20000], delimiters=",;\t|").delimiter
        except csv.Error:
            sep = ","
    rows = []
    for row in csv.reader(io.StringIO(text), delimiter=sep):
        if len(rows) >= MAX_ROWS:
            break
        cells = [_clip(c) for c in row[:MAX_COLS]]
        if any(cells):
            rows.append(cells)
    return rows


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------
_CSS = """
* { font-family: sans-serif; }
body { font-size: 8pt; }
h2 { font-size: 11pt; margin: 0 0 6pt 0; }
p { margin: 0 0 4pt 0; }
table { border-collapse: collapse; width: 100%; margin: 0 0 10pt 0; }
td { border: 0.6pt solid #444; padding: 2pt 3pt; vertical-align: top; }
"""


def _block_html(title: str, rows: list[list[str]]) -> str:
    out = [f"<h2>{html.escape(title)}</h2>"] if title else []
    if rows and all(len(r) == 1 for r in rows):
        out += [f"<p>{html.escape(r[0])}</p>" for r in rows]
        return "".join(out)
    width = max(len(r) for r in rows) if rows else 0
    out.append("<table>")
    for r in rows:
        cells = "".join(f"<td>{html.escape(c)}</td>" for c in r + [""] * (width - len(r)))
        out.append(f"<tr>{cells}</tr>")
    out.append("</table>")
    return "".join(out)


def _tables_to_pdf(blocks: list[tuple[str, list[list[str]]]]) -> bytes:
    blocks = [(t, r) for t, r in blocks if r]
    if not blocks:
        raise AgentError("empty_document", "The file has no text or table cells to read.",
                         "Check you sent the right file; a workbook needs at least one visible sheet with data.")
    page = pymupdf.paper_rect("a4-l")
    where = page + (28, 28, -28, -28)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    for i, (title, _rows) in enumerate(blocks):
        # Each named sheet starts on a fresh page; Word blocks flow on.
        starts_page = i == 0 or bool(title)
        if not starts_page:
            continue
        group = [blocks[i]]
        j = i + 1
        while j < len(blocks) and not blocks[j][0]:
            group.append(blocks[j])
            j += 1
        story = pymupdf.Story(html="".join(_block_html(t, r) for t, r in group), user_css=_CSS)
        more = True
        while more:
            device = writer.begin_page(page)
            more, _ = story.place(where)
            story.draw(device)
            writer.end_page()
    writer.close()
    with pymupdf.open("pdf", buf.getvalue()) as doc:
        return _stable_bytes(doc)
