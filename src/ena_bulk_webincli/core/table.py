"""Read a spreadsheet of objects into rows.

Supported formats are tab-separated text (``.tsv``, ``.txt``),
comma-separated text (``.csv``) and Excel workbooks (``.xlsx``). Each
data row becomes a :class:`Row` holding the non-empty cells keyed by
column header, plus the row number the user would see in a spreadsheet
program, so that messages can point at the right line.
"""

import csv
import datetime as dt
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

_DELIMITERS: dict[str, str] = {".tsv": "\t", ".txt": "\t", ".csv": ","}
"""Delimiter for each supported text format, keyed by file suffix."""

_XLSX: str = ".xlsx"
"""Suffix of the supported Excel format."""


class TableError(Exception):
    """Raised when a sheet cannot be read or is not a usable table."""


@dataclass(frozen=True)
class Row:
    """One data row of a sheet.

    Attributes:
        number: 1-based row number as shown by a spreadsheet program.
            The header is normally row 1, so the first data row is 2.
        values: Non-empty cells, keyed by column header. Keys and
            values have surrounding whitespace removed.
    """

    number: int
    values: dict[str, str]


@dataclass(frozen=True)
class Table:
    """A sheet read by :func:`read_table`.

    Attributes:
        headers: Column names in sheet order, stripped, without the
            ignored empty cells at the end of the header row.
        rows: The data rows, in file order.
    """

    headers: tuple[str, ...]
    rows: tuple[Row, ...]


def read_table(path: Path) -> Table:
    """Read a sheet into rows.

    The first row containing any non-empty cell is the header. Empty
    cells are left out of each row's ``values`` and rows without any
    values are skipped. Empty cells at the end of the header or of a
    data row are ignored.

    Args:
        path: The sheet to read. The format is chosen from the suffix:
            ``.tsv``/``.txt`` (tab-separated), ``.csv`` or ``.xlsx``.

    Returns:
        The header names and the data rows.

    Raises:
        TableError: If the file is missing or unreadable, its format is
            not supported, or it has no usable header or no data rows.
    """
    if not path.is_file():
        raise TableError(f"{path}: file not found.")
    suffix = path.suffix.lower()
    if suffix == ".xls":
        raise TableError(
            f"{path}: old Excel .xls files are not supported. Open it in "
            "Excel or LibreOffice and save it as .xlsx (or as tab-"
            "separated .tsv), then use that file."
        )
    if suffix in _DELIMITERS:
        records = _read_text(path, _DELIMITERS[suffix])
    elif suffix == _XLSX:
        records = _read_xlsx(path)
    else:
        supported = ", ".join([*_DELIMITERS, _XLSX])
        raise TableError(
            f"{path}: unsupported file type {path.suffix!r}. "
            f"Use one of: {supported}."
        )
    return _build_table(path, records)


def _read_text(path: Path, delimiter: str) -> list[list[str]]:
    """Read a delimited text file into raw records.

    Args:
        path: The file to read, encoded as UTF-8 with or without a
            byte-order mark.
        delimiter: The field separator.

    Returns:
        One list of cell strings per line (empty for blank lines).

    Raises:
        TableError: If the file is not valid UTF-8 or not valid
            delimited text.
    """
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.reader(handle, delimiter=delimiter))
    except UnicodeDecodeError as exc:
        raise TableError(
            f"{path}: the file is not UTF-8 text ({exc.reason} at byte "
            f"{exc.start}). Save it again choosing UTF-8 encoding."
        ) from exc
    except csv.Error as exc:
        raise TableError(f"{path}: cannot parse the file: {exc}") from exc


def _read_xlsx(path: Path) -> list[list[str]]:
    """Read the first worksheet of an Excel workbook into raw records.

    Formulas are read as their cached values.

    Args:
        path: The ``.xlsx`` workbook.

    Returns:
        One list of cell strings per worksheet row.

    Raises:
        TableError: If the workbook cannot be opened.
    """
    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except (
        InvalidFileException,
        zipfile.BadZipFile,
        KeyError,
        ValueError,
        OSError,
    ) as exc:
        raise TableError(
            f"{path}: cannot open the Excel workbook: {exc}"
        ) from exc
    try:
        sheet = workbook.worksheets[0]
        return [
            [_cell_text(value) for value in row]
            for row in sheet.iter_rows(values_only=True)
        ]
    finally:
        workbook.close()


def _cell_text(value: object) -> str:
    """Convert an Excel cell value to text.

    Args:
        value: The cell value as returned by openpyxl.

    Returns:
        The text a user would expect: ``""`` for empty cells, whole
        numbers without a trailing ``.0``, dates in ISO format.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, dt.datetime):
        if value.time() == dt.time():
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, dt.date | dt.time):
        return value.isoformat()
    return str(value)


def _trimmed(cells: Iterable[str]) -> list[str]:
    """Strip every cell and drop empty cells from the end.

    Args:
        cells: Raw cell strings.

    Returns:
        The stripped cells without trailing empty ones.
    """
    stripped = [cell.strip() for cell in cells]
    while stripped and not stripped[-1]:
        stripped.pop()
    return stripped


def _numbered(records: list[list[str]]) -> Iterator[tuple[int, list[str]]]:
    """Number records as a spreadsheet would and trim them.

    Args:
        records: Raw records in file order.

    Yields:
        ``(row number, trimmed cells)`` for every record.
    """
    for number, record in enumerate(records, start=1):
        yield number, _trimmed(record)


def _build_table(path: Path, records: list[list[str]]) -> Table:
    """Turn raw records into a table of rows keyed by the header.

    Args:
        path: The source file, for error messages.
        records: Raw records in file order.

    Returns:
        The table.

    Raises:
        TableError: If there is no header, the header has empty or
            duplicate names, a row has more cells than the header, or
            there are no data rows.
    """
    numbered = _numbered(records)
    header: list[str] | None = None
    for number, cells in numbered:
        if cells:
            header = _check_header(path, number, cells)
            break
    if header is None:
        raise TableError(f"{path}: the file is empty (no header row).")
    rows: list[Row] = []
    for number, cells in numbered:
        if len(cells) > len(header):
            raise TableError(
                f"{path}: row {number} has {len(cells)} cells but the "
                f"header has only {len(header)} columns. Check for "
                "values outside the named columns or stray separators."
            )
        values = {
            name: cell
            for name, cell in zip(header, cells, strict=False)
            if cell
        }
        if values:
            rows.append(Row(number=number, values=values))
    if not rows:
        raise TableError(f"{path}: the file has a header but no data rows.")
    return Table(headers=tuple(header), rows=tuple(rows))


def _check_header(path: Path, number: int, cells: list[str]) -> list[str]:
    """Check that header names are present and unique.

    Args:
        path: The source file, for error messages.
        number: Row number of the header.
        cells: Trimmed header cells.

    Returns:
        The header names.

    Raises:
        TableError: If a name is empty or repeated.
    """
    for column, name in enumerate(cells, start=1):
        if not name:
            raise TableError(
                f"{path}: column {column} of the header (row {number}) "
                "has no name. Give every column a heading."
            )
    seen: set[str] = set()
    for name in cells:
        if name in seen:
            raise TableError(
                f"{path}: column {name!r} appears more than once in the "
                f"header (row {number}). Column names must be unique."
            )
        seen.add(name)
    return cells
