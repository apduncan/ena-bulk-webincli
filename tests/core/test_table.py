import csv
import datetime as dt
from pathlib import Path

import openpyxl
import pytest

from ena_bulk_webincli.core import table
from ena_bulk_webincli.core.table import Row, Table, TableError, read_table


def _write(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_bytes(text.encode(encoding))
    return path


def _xlsx(path: Path, rows: list[list[object]]) -> Path:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return path


def test_read_table_tsv_rows_and_numbers(tmp_path):
    """A TSV gives one Row per data line with spreadsheet numbering."""
    path = _write(tmp_path / "s.tsv", "a\tb\n1\t2\n3\t4\n")
    assert read_table(path).rows == (
        Row(number=2, values={"a": "1", "b": "2"}),
        Row(number=3, values={"a": "3", "b": "4"}),
    )


def test_read_table_headers_in_sheet_order(tmp_path):
    """Headers are returned stripped, in order, without trailing blanks."""
    path = _write(tmp_path / "s.tsv", " b \ta\tc\t\t\n1\n")
    table = read_table(path)
    assert isinstance(table, Table)
    assert table.headers == ("b", "a", "c")
    assert table.rows == (Row(number=2, values={"b": "1"}),)


def test_read_table_txt_is_tab_separated(tmp_path):
    """A .txt file is read as tab-separated."""
    path = _write(tmp_path / "s.txt", "a,x\tb\n1,y\t2\n")
    assert read_table(path).rows[0].values == {"a,x": "1,y", "b": "2"}


def test_read_table_csv_with_quotes(tmp_path):
    """A CSV is comma-separated and honours quoting."""
    path = _write(tmp_path / "s.CSV", 'a,b\n"x, y",2\n')
    assert read_table(path).rows[0].values == {"a": "x, y", "b": "2"}


def test_read_table_strips_and_omits_empty_cells(tmp_path):
    """Headers and cells are stripped; empty cells are left out."""
    path = _write(tmp_path / "s.tsv", " a \t b \tc\n  1 \t\t  \n")
    assert read_table(path).rows == (Row(number=2, values={"a": "1"}),)


def test_read_table_skips_blank_rows_keeping_numbers(tmp_path):
    """Blank rows are skipped but still count towards row numbers."""
    path = _write(tmp_path / "s.tsv", "\na\tb\n1\t2\n\n\t \n3\t4\n")
    rows = read_table(path).rows
    assert [row.number for row in rows] == [3, 6]


def test_read_table_handles_bom_and_crlf(tmp_path):
    """A UTF-8 byte-order mark and Windows line endings are handled."""
    path = _write(tmp_path / "s.tsv", "﻿name\tx\r\nα\t1\r\n")
    assert read_table(path).rows == (
        Row(number=2, values={"name": "α", "x": "1"}),
    )


def test_read_table_trailing_empty_cells_ignored(tmp_path):
    """Trailing empty header and row cells do not cause errors."""
    path = _write(tmp_path / "s.tsv", "a\tb\t\t\n1\t2\t\t\t\n")
    assert read_table(path).rows[0].values == {"a": "1", "b": "2"}


def test_read_table_short_rows_allowed(tmp_path):
    """A row with fewer cells than the header is fine."""
    path = _write(tmp_path / "s.tsv", "a\tb\tc\n1\n")
    assert read_table(path).rows[0].values == {"a": "1"}


def test_read_table_missing_file(tmp_path):
    """A missing file raises TableError naming the file."""
    with pytest.raises(TableError, match="nope.tsv: file not found"):
        read_table(tmp_path / "nope.tsv")


def test_read_table_directory_is_missing_file(tmp_path):
    """A directory is not accepted as a sheet."""
    folder = tmp_path / "dir.tsv"
    folder.mkdir()
    with pytest.raises(TableError, match="file not found"):
        read_table(folder)


def test_read_table_xls_suggests_xlsx(tmp_path):
    """An old .xls file gets advice to save it as .xlsx."""
    path = _write(tmp_path / "old.xls", "junk")
    with pytest.raises(TableError, match=r"old\.xls.*save it as \.xlsx"):
        read_table(path)


def test_read_table_unsupported_extension(tmp_path):
    """Unknown extensions are rejected with the supported list."""
    path = _write(tmp_path / "s.json", "{}")
    with pytest.raises(TableError, match=r"unsupported.*\.tsv.*\.xlsx"):
        read_table(path)


@pytest.mark.parametrize("text", ["", "\n\n", "\t\t\n  \n"])
def test_read_table_no_header(tmp_path, text):
    """A file without any non-empty row has no header."""
    path = _write(tmp_path / "s.tsv", text)
    with pytest.raises(TableError, match="s.tsv: the file is empty"):
        read_table(path)


def test_read_table_duplicate_header(tmp_path):
    """Duplicate header names are rejected."""
    path = _write(tmp_path / "s.tsv", "a\tb\t a\n1\t2\t3\n")
    with pytest.raises(TableError, match="'a' appears more than once"):
        read_table(path)


def test_read_table_empty_header_name(tmp_path):
    """An empty header name between named columns is rejected."""
    path = _write(tmp_path / "s.tsv", "a\t\tc\n1\t2\t3\n")
    with pytest.raises(TableError, match="column 2 of the header"):
        read_table(path)


def test_read_table_row_too_long(tmp_path):
    """A row with more non-empty cells than headers is rejected."""
    path = _write(tmp_path / "s.tsv", "a\tb\n1\t2\n1\t2\t3\n")
    with pytest.raises(TableError, match="row 3 has 3 cells.*only 2"):
        read_table(path)


def test_read_table_header_only(tmp_path):
    """A header without data rows is rejected."""
    path = _write(tmp_path / "s.tsv", "a\tb\n\n")
    with pytest.raises(TableError, match="no data rows"):
        read_table(path)


def test_read_table_not_utf8(tmp_path):
    """Non-UTF-8 text gives advice to save as UTF-8."""
    path = _write(tmp_path / "s.tsv", "a\né\n", encoding="latin-1")
    with pytest.raises(TableError, match="not UTF-8.*UTF-8 encoding"):
        read_table(path)


def test_read_table_csv_error(tmp_path):
    """A csv module parsing error becomes a TableError."""
    path = _write(tmp_path / "s.csv", "a\n" + "x" * 50 + "\n")
    old = csv.field_size_limit(10)
    try:
        with pytest.raises(TableError, match="s.csv: cannot parse"):
            read_table(path)
    finally:
        csv.field_size_limit(old)


def test_read_table_xlsx_values(tmp_path):
    """xlsx cells convert to the text a user expects."""
    path = _xlsx(
        tmp_path / "s.xlsx",
        [
            ["name", "int", "float", "whole", "flag", "day", "when", "t"],
            [
                " s1 ",
                250,
                2.5,
                3.0,
                True,
                dt.datetime(2024, 1, 2),
                dt.datetime(2024, 1, 2, 3, 4, 5),
                dt.time(1, 2),
            ],
            [None, None, None],
            ["s2", None, None, None, False],
        ],
    )
    assert read_table(path).rows == (
        Row(
            number=2,
            values={
                "name": "s1",
                "int": "250",
                "float": "2.5",
                "whole": "3",
                "flag": "TRUE",
                "day": "2024-01-02",
                "when": "2024-01-02 03:04:05",
                "t": "01:02:00",
            },
        ),
        Row(number=4, values={"name": "s2", "flag": "FALSE"}),
    )


def test_read_table_xlsx_date_cell(tmp_path):
    """A pure date value is written in ISO format."""
    path = tmp_path / "d.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(["d"])
    sheet["A2"] = dt.date(2023, 5, 6)
    workbook.save(path)
    assert read_table(path).rows[0].values == {"d": "2023-05-06"}


def test_read_table_xlsx_uses_first_worksheet(tmp_path):
    """The first worksheet is read, not the active one."""
    path = tmp_path / "s.xlsx"
    workbook = openpyxl.Workbook()
    first = workbook.active
    first.append(["a"])
    first.append(["first"])
    second = workbook.create_sheet("other")
    second.append(["a"])
    second.append(["second"])
    workbook.active = 1
    workbook.save(path)
    assert read_table(path).rows[0].values == {"a": "first"}


def test_read_table_xlsx_formula_cached_value(tmp_path):
    """Formulas without a cached value read as empty, not as text."""
    path = _xlsx(tmp_path / "s.xlsx", [["a", "b"], ["x", "=1+1"]])
    assert read_table(path).rows[0].values == {"a": "x"}


def test_read_table_xlsx_errors_propagate_as_table_error(tmp_path):
    """Header problems in an xlsx are reported like for text files."""
    path = _xlsx(tmp_path / "s.xlsx", [["a", "a"], [1, 2]])
    with pytest.raises(TableError, match="more than once"):
        read_table(path)


def test_read_table_corrupt_xlsx(tmp_path):
    """A file that is not a real workbook raises TableError."""
    path = _write(tmp_path / "bad.xlsx", "not a zip")
    with pytest.raises(TableError, match="bad.xlsx: cannot open"):
        read_table(path)


@pytest.mark.parametrize(
    ("value", "text"),
    [(4.0, "4"), (4.5, "4.5"), (-0.0, "0"), (7, "7"), ("x", "x")],
)
def test_cell_text_numbers(value, text):
    """Integral floats lose their .0; other values keep their text."""
    assert table._cell_text(value) == text
