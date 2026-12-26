"""A job's table as a real ``.xlsx`` (ENTSCHEIDUNGEN upgrade list „Aufträge“): standard library only.

Every cell is an inline TEXT string — Excel never evaluates it, so a cell like ``=HYPERLINK(…)`` stays the
characters it is (no formula, no macro: ``.xlsx``, never ``.xlsm``; no links, no external parts). The
``.csv.txt`` next to it stays the source later steps read.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from xml.sax.saxutils import escape

MAX_CELL = 32_767  # Excel's limit per cell
MAX_ROWS = 100_000
MAX_COLS = 200
#: characters XML 1.0 cannot carry at all (a single one would make Excel refuse the whole file)
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿\ud800-\udfff]")
_OOXML_ESCAPE = re.compile(r"_(x[0-9A-Fa-f]{4}_)")
_FIXED = {
    "[Content_Types].xml": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    ),
    "_rels/.rels": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    ),
    "xl/workbook.xml": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Tabelle" sheetId="1" r:id="rId1"/></sheets></workbook>'
    ),
    "xl/_rels/workbook.xml.rels": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    ),
}


def table_rows(text: str) -> list[list[str]]:
    """The rows of a CSV-like text: the separator the text itself uses (, ; tab |), else a comma. Never
    raises (Codex): text the csv module cannot read becomes one cell per line — the table is an extra."""
    try:
        dialect: type[csv.Dialect] | csv.Dialect = csv.Sniffer().sniff(text[:20_000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    try:
        rows = [row[:MAX_COLS] for row in csv.reader(io.StringIO(text, newline=""), dialect)]
    except csv.Error:  # a field over the parser's size limit, a stray quote …
        rows = [[line] for line in text.splitlines()]
    return rows[:MAX_ROWS]


def _column(n: int) -> str:
    name = ""
    while n >= 0:
        n, rest = divmod(n, 26)
        name = chr(65 + rest) + name
        n -= 1
    return name


def _cell(ref: str, value: str) -> str:
    # a literal „_x000D_“ would show as a line break: its underscore is written as _x005F_ (Codex, ECMA-376)
    text = escape(_OOXML_ESCAPE.sub(r"_x005F_\1", _NOT_XML.sub("", value)[:MAX_CELL]))
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def text_workbook(rows: list[list[str]]) -> bytes:
    """One sheet, every cell inline text."""
    body = "".join(
        f'<row r="{r + 1}">' + "".join(_cell(f"{_column(c)}{r + 1}", v) for c, v in enumerate(row)) + "</row>"
        for r, row in enumerate(rows)
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{body}</sheetData></worksheet>"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as book:
        for name, xml in _FIXED.items():
            book.writestr(name, xml)
        book.writestr("xl/worksheets/sheet1.xml", sheet)
    return out.getvalue()
