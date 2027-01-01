"""A small, dependency-free .xlsx (SpreadsheetML) writer.

Only what the exports need: typed cells, live formulas with cached results,
a handful of styles, column widths, frozen header rows, filters and print setup.
Strings are written inline, so text that starts with "=" stays text and is never
evaluated as a formula.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")


def col_letter(idx: int) -> str:
    """0-based column index -> Excel letters (0 -> A, 26 -> AA)."""
    out = ""
    idx += 1
    while idx:
        idx, rem = divmod(idx - 1, 26)
        out = chr(65 + rem) + out
    return out


def ref(row: int, col: int) -> str:
    """0-based row/col -> A1 reference."""
    return f"{col_letter(col)}{row + 1}"


def _text(value: str) -> str:
    return escape(_INVALID_XML.sub("", value), {'"': "&quot;"})


@dataclass(frozen=True)
class Style:
    num_format: str | None = None
    bold: bool = False
    italic: bool = False
    size: float | None = None
    color: str | None = None  # ARGB, e.g. "FF9C5700"
    fill: str | None = None  # ARGB
    wrap: bool = False
    border_top: bool = False


DEFAULT = Style()


@dataclass
class Cell:
    value: str | int | float | Decimal | bool | date | None = None
    style: Style = DEFAULT
    formula: str | None = None  # without the leading "="; value is then the cached result


@dataclass
class Sheet:
    name: str
    rows: list[list[Cell | None]] = field(default_factory=list)
    widths: dict[int, float] = field(default_factory=dict)
    freeze_rows: int = 0
    autofilter: tuple[int, int, int, int] | None = None  # r1, c1, r2, c2 (0-based, inclusive)
    print_title_row: int | None = None  # 0-based row repeated on every printed page
    landscape: bool = True

    def add(self, *cells: Cell | None) -> int:
        self.rows.append(list(cells))
        return len(self.rows) - 1

    def blank(self) -> int:
        return self.add()


def safe_sheet_name(name: str, taken: set[str]) -> str:
    cleaned = re.sub(r"\s+", " ", _BAD_SHEET_CHARS.sub(" ", _INVALID_XML.sub("", name)))
    base = cleaned.strip().strip("'")[:31].strip() or "Sheet"
    candidate, n = base, 2
    while candidate.lower() in taken:
        suffix = f" ({n})"
        candidate, n = base[: 31 - len(suffix)] + suffix, n + 1
    taken.add(candidate.lower())
    return candidate


class _StyleTable:
    def __init__(self) -> None:
        self.styles: list[Style] = [DEFAULT]
        self.index: dict[Style, int] = {DEFAULT: 0}

    def id(self, style: Style) -> int:
        if style not in self.index:
            self.index[style] = len(self.styles)
            self.styles.append(style)
        return self.index[style]

    def xml(self) -> str:
        num_fmts: dict[str, int] = {}
        fonts: list[str] = []
        fills: list[str] = ['<fill><patternFill patternType="none"/></fill>',
                            '<fill><patternFill patternType="gray125"/></fill>']
        borders: list[str] = ["<border><left/><right/><top/><bottom/><diagonal/></border>",
                              '<border><left/><right/><top style="thin"><color rgb="FF808080"/></top>'
                              "<bottom/><diagonal/></border>"]
        font_ids: dict[tuple, int] = {}
        fill_ids: dict[str, int] = {}
        xfs: list[str] = []
        for s in self.styles:
            fkey = (s.bold, s.italic, s.size, s.color)
            if fkey not in font_ids:
                font_ids[fkey] = len(fonts)
                fonts.append(
                    "<font>" + ("<b/>" if s.bold else "") + ("<i/>" if s.italic else "")
                    + f'<sz val="{s.size or 11}"/>'
                    + (f'<color rgb="{s.color}"/>' if s.color else "")
                    + '<name val="Calibri"/><family val="2"/></font>'
                )
            fill_id = 0
            if s.fill:
                if s.fill not in fill_ids:
                    fill_ids[s.fill] = len(fills)
                    fills.append(f'<fill><patternFill patternType="solid"><fgColor rgb="{s.fill}"/>'
                                 '<bgColor indexed="64"/></patternFill></fill>')
                fill_id = fill_ids[s.fill]
            num_id = 0
            if s.num_format:
                num_id = num_fmts.setdefault(s.num_format, 164 + len(num_fmts))
            attrs = (f'numFmtId="{num_id}" fontId="{font_ids[fkey]}" fillId="{fill_id}" '
                     f'borderId="{1 if s.border_top else 0}" xfId="0"')
            attrs += ' applyNumberFormat="1"' if num_id else ""
            attrs += ' applyFont="1"' if font_ids[fkey] else ""
            attrs += ' applyFill="1"' if fill_id else ""
            attrs += ' applyBorder="1"' if s.border_top else ""
            if s.wrap:
                xfs.append(f'<xf {attrs} applyAlignment="1"><alignment wrapText="1" vertical="top"/></xf>')
            else:
                xfs.append(f"<xf {attrs}/>")
        fmt_xml = "".join(f'<numFmt numFmtId="{i}" formatCode="{_text(code)}"/>' for code, i in num_fmts.items())
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + (f'<numFmts count="{len(num_fmts)}">{fmt_xml}</numFmts>' if num_fmts else "")
            + f'<fonts count="{len(fonts)}">{"".join(fonts)}</fonts>'
            + f'<fills count="{len(fills)}">{"".join(fills)}</fills>'
            + f'<borders count="{len(borders)}">{"".join(borders)}</borders>'
            + '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            + f'<cellXfs count="{len(xfs)}">{"".join(xfs)}</cellXfs>'
            + '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            + "</styleSheet>"
        )


def _excel_date(d: date) -> int:
    return (d - date(1899, 12, 30)).days


def _cell_xml(r: int, c: int, cell: Cell, styles: _StyleTable) -> str:
    s = styles.id(cell.style)
    sattr = f' s="{s}"' if s else ""
    where = ref(r, c)
    v = cell.value
    if cell.formula is not None:
        f = f"<f>{_text(cell.formula)}</f>"
        if v is None or v == "":
            return f'<c r="{where}"{sattr} t="str">{f}<v></v></c>'
        if isinstance(v, bool):
            return f'<c r="{where}"{sattr} t="b">{f}<v>{int(v)}</v></c>'
        if isinstance(v, (int, float, Decimal)):
            return f'<c r="{where}"{sattr}>{f}<v>{v}</v></c>'
        return f'<c r="{where}"{sattr} t="str">{f}<v>{_text(str(v))}</v></c>'
    if v is None or v == "":
        return f'<c r="{where}"{sattr}/>' if s else ""
    if isinstance(v, bool):
        return f'<c r="{where}"{sattr} t="b"><v>{int(v)}</v></c>'
    if isinstance(v, (int, float, Decimal)):
        return f'<c r="{where}"{sattr}><v>{v}</v></c>'
    if isinstance(v, date):
        return f'<c r="{where}"{sattr}><v>{_excel_date(v)}</v></c>'
    return f'<c r="{where}"{sattr} t="inlineStr"><is><t xml:space="preserve">{_text(str(v))}</t></is></c>'


def _sheet_xml(sheet: Sheet, styles: _StyleTable) -> str:
    max_col = max((len(r) for r in sheet.rows), default=1)
    dim = f"A1:{ref(max(len(sheet.rows) - 1, 0), max(max_col - 1, 0))}"
    parts = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
             'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
             '<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>'
             f'<dimension ref="{dim}"/>']
    if sheet.freeze_rows:
        top = ref(sheet.freeze_rows, 0)
        parts.append('<sheetViews><sheetView workbookViewId="0">'
                     f'<pane ySplit="{sheet.freeze_rows}" topLeftCell="{top}" activePane="bottomLeft" state="frozen"/>'
                     f'<selection pane="bottomLeft" activeCell="{top}" sqref="{top}"/></sheetView></sheetViews>')
    else:
        parts.append('<sheetViews><sheetView workbookViewId="0"/></sheetViews>')
    parts.append('<sheetFormatPr defaultRowHeight="15"/>')
    if sheet.widths:
        parts.append("<cols>" + "".join(
            f'<col min="{c + 1}" max="{c + 1}" width="{w}" customWidth="1"/>' for c, w in sorted(sheet.widths.items())
        ) + "</cols>")
    parts.append("<sheetData>")
    for r, row in enumerate(sheet.rows):
        cells = "".join(_cell_xml(r, c, cell, styles) for c, cell in enumerate(row) if cell is not None)
        parts.append(f'<row r="{r + 1}">{cells}</row>' if cells else f'<row r="{r + 1}"/>')
    parts.append("</sheetData>")
    if sheet.autofilter:
        r1, c1, r2, c2 = sheet.autofilter
        parts.append(f'<autoFilter ref="{ref(r1, c1)}:{ref(r2, c2)}"/>')
    parts.append('<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>')
    orient = "landscape" if sheet.landscape else "portrait"
    parts.append(f'<pageSetup paperSize="9" orientation="{orient}" fitToWidth="1" fitToHeight="0"/>')
    parts.append("</worksheet>")
    return "".join(parts)


def _quoted(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def build_xlsx(sheets: list[Sheet]) -> bytes:
    if not sheets:
        raise ValueError("A workbook needs at least one sheet.")
    styles = _StyleTable()
    sheet_xml = [_sheet_xml(s, styles) for s in sheets]  # registers styles first
    names: list[str] = []
    defined: list[str] = []
    for i, s in enumerate(sheets):
        names.append(f'<sheet name="{_text(s.name)}" sheetId="{i + 1}" r:id="rId{i + 1}"/>')
        if s.autofilter:
            r1, c1, r2, c2 = s.autofilter
            rng = f"${col_letter(c1)}${r1 + 1}:${col_letter(c2)}${r2 + 1}"
            defined.append(f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i}" hidden="1">'
                           f"{_text(_quoted(s.name))}!{rng}</definedName>")
        if s.print_title_row is not None:
            row = s.print_title_row + 1
            defined.append(f'<definedName name="_xlnm.Print_Titles" localSheetId="{i}">'
                           f"{_text(_quoted(s.name))}!${row}:${row}</definedName>")
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<bookViews><workbookView/></bookViews>'
        f'<sheets>{"".join(names)}</sheets>'
        + (f'<definedNames>{"".join(defined)}</definedNames>' if defined else "")
        + '<calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>'
    )
    rels = "".join(
        f'<Relationship Id="rId{i + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(sheets))
    )
    rels += (f'<Relationship Id="rId{len(sheets) + 1}" '
             'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>')
    overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(len(sheets))
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        f"{overrides}</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels",
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    f"{rels}</Relationships>")
        zf.writestr("xl/styles.xml", styles.xml())
        for i, xml in enumerate(sheet_xml):
            zf.writestr(f"xl/worksheets/sheet{i + 1}.xml", xml)
    return buf.getvalue()
