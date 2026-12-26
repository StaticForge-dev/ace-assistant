"""A job's table as .xlsx (21.11.): valid OOXML, every cell inline text, nothing Excel would evaluate."""

from __future__ import annotations

import io
import zipfile
from xml.etree import ElementTree

from ace_desktop.xlsx import _column, table_rows, text_workbook

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def test_separator_is_read_from_the_text() -> None:
    assert table_rows("a;b\n1;2\n") == [["a", "b"], ["1", "2"]]
    assert table_rows("a,b\n1,2\n") == [["a", "b"], ["1", "2"]]
    assert table_rows("nur ein Wort\n") == [["nur ein Wort"]]
    assert table_rows("a,b\r1,2\r") == [["a", "b"], ["1", "2"]]  # old Mac line ends (Codex)
    huge = "kopf\n" + "x" * 200_000 + "\n"  # one field over the csv module's limit: never an error
    assert [len(r[0]) for r in table_rows(huge)] == [4, 200_000]


def test_every_cell_is_inline_text_and_the_xml_is_valid() -> None:
    rows = [["=1+1", "@SUM(A1)", 'a < b & "c"'], ["\x00\x0bkaputt", "x" * 40_000]]
    with zipfile.ZipFile(io.BytesIO(text_workbook(rows))) as book:
        assert sorted(book.namelist()) == sorted(
            [
                "[Content_Types].xml",
                "_rels/.rels",
                "xl/workbook.xml",
                "xl/_rels/workbook.xml.rels",
                "xl/worksheets/sheet1.xml",
            ]
        )  # fmt: skip — no macros, no external links, no other parts
        root = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
    cells = root.iter(f"{NS}c")
    values = []
    for cell in cells:
        assert cell.get("t") == "inlineStr" and cell.find(f"{NS}f") is None
        values.append(cell.find(f"{NS}is/{NS}t").text or "")  # type: ignore[union-attr]
    assert values[:3] == ["=1+1", "@SUM(A1)", 'a < b & "c"'] and values[3] == "kaputt"
    assert len(values[4]) == 32_767  # Excel's cell limit


def test_literal_ooxml_escapes_stay_literal() -> None:
    with zipfile.ZipFile(io.BytesIO(text_workbook([["a_x000D_b"]]))) as book:
        sheet = book.read("xl/worksheets/sheet1.xml").decode()
    assert "a_x005F_x000D_b" in sheet  # Excel shows „a_x000D_b“, not a line break


def test_column_names() -> None:
    assert [_column(n) for n in (0, 25, 26, 27, 701, 702)] == ["A", "Z", "AA", "AB", "ZZ", "AAA"]
