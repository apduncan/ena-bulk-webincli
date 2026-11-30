"""Read submission rows: from spreadsheet cells to manifest values.

One spreadsheet row describes one read submission (an experiment and
its run). This module maps the sheet's columns onto Webin-CLI manifest
fields and checks each row on its own. Checks that need the whole sheet
or the file system live in :mod:`ena_bulk_webincli.reads.preflight`.

Columns are matched ignoring case and surrounding whitespace, and
spaces and underscores are interchangeable. Three spellings are
accepted:

* the friendly names of the original tool, e.g. ``experiment_name``;
* raw manifest field names, e.g. ``NAME`` or ``INSTRUMENT``;
* data file columns: ``uploaded file 1`` to ``uploaded file 10`` (the
  kind is taken from the file extension), or ``fastq``, ``fastq_1`` to
  ``fastq_10``, ``bam`` and ``cram``.

Controlled vocabularies (instrument, source, selection, strategy, ...)
are deliberately not checked here: they change with Webin-CLI releases
and Webin-CLI validates them itself.
"""

import difflib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from ena_bulk_webincli import __version__

SUBMISSION_TOOL: str = "ena-bulk-webincli"
"""Default ``SUBMISSION_TOOL`` written to every manifest."""

MAX_FASTQ: int = 10
"""Most FASTQ files Webin-CLI accepts in one read submission."""


class FileKind(StrEnum):
    """Kind of read data file, named as the manifest field."""

    FASTQ = "FASTQ"
    BAM = "BAM"
    CRAM = "CRAM"


@dataclass(frozen=True)
class ReadFile:
    """One data file of a read submission.

    Attributes:
        kind: Kind of file, which is also its manifest field.
        path: Path exactly as written in the sheet, relative to the data
            directory unless absolute.
    """

    kind: FileKind
    path: str


@dataclass(frozen=True)
class ReadRow:
    """One validated read submission from the sheet.

    Attributes:
        row: 1-based row number in the source sheet.
        name: Manifest ``NAME``; unique per submission.
        study: Reference to the study. Today an accession; later
            possibly an alias resolved just before writing manifests.
        sample: Reference to the sample, like ``study``.
        fields: The other manifest fields keyed by upper-case field
            name (``INSTRUMENT``, ``LIBRARY_SOURCE``, ...) in the order
            they are written to the manifest.
        files: Data files in sheet column order.
    """

    row: int
    name: str
    study: str
    sample: str
    fields: dict[str, str]
    files: tuple[ReadFile, ...]


class RowError(Exception):
    """A sheet row cannot become a read submission.

    Attributes:
        row: 1-based row number in the source sheet.
        problems: Every problem found in the row, in the user's terms.
    """

    def __init__(self, row: int, problems: list[str]) -> None:
        """Create the error.

        Args:
            row: 1-based row number in the source sheet.
            problems: Every problem found in the row.
        """
        self.row = row
        self.problems = list(problems)
        super().__init__(f"row {row}: " + "; ".join(self.problems))


# Manifest field -> friendly column name, in template column order.
_FIELD_COLUMNS: dict[str, str] = {
    "STUDY": "study_accession",
    "SAMPLE": "sample_accession",
    "NAME": "experiment_name",
    "PLATFORM": "sequencing_platform",
    "INSTRUMENT": "sequencing_instrument",
    "LIBRARY_NAME": "library_name",
    "LIBRARY_SOURCE": "library_source",
    "LIBRARY_SELECTION": "library_selection",
    "LIBRARY_STRATEGY": "library_strategy",
    "DESCRIPTION": "library_description",
    "LIBRARY_CONSTRUCTION_PROTOCOL": "library_construction_protocol",
    "INSERT_SIZE": "insert_size",
    "SUBMISSION_TOOL": "submission_tool",
    "SUBMISSION_TOOL_VERSION": "submission_tool_version",
}

_MANDATORY: tuple[str, ...] = (
    "NAME",
    "STUDY",
    "SAMPLE",
    "INSTRUMENT",
    "LIBRARY_SOURCE",
    "LIBRARY_SELECTION",
    "LIBRARY_STRATEGY",
)

# Fields kept in ReadRow.fields, in manifest order.
_FIELD_ORDER: tuple[str, ...] = (
    "PLATFORM",
    "INSTRUMENT",
    "LIBRARY_NAME",
    "LIBRARY_SOURCE",
    "LIBRARY_SELECTION",
    "LIBRARY_STRATEGY",
    "DESCRIPTION",
    "LIBRARY_CONSTRUCTION_PROTOCOL",
    "INSERT_SIZE",
    "SUBMISSION_TOOL",
    "SUBMISSION_TOOL_VERSION",
)

_SUFFIXES: tuple[tuple[re.Pattern[str], FileKind], ...] = (
    (re.compile(r"\.(?:fastq|fq)(?:\.(?:gz|bz2))?\Z", re.I), FileKind.FASTQ),
    (re.compile(r"\.bam\Z", re.I), FileKind.BAM),
    (re.compile(r"\.cram\Z", re.I), FileKind.CRAM),
)

_INSERT_SIZE = re.compile(r"(\d+)(?:\.0*)?")

_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


@dataclass(frozen=True)
class _Column:
    """What a recognised sheet column feeds.

    Attributes:
        slot: Manifest field name for metadata columns, or the
            normalised column name for data file columns.
        is_file: Whether the column holds a data file path.
        kind: Explicit file kind, or None to infer it from the
            extension (also None for metadata columns).
    """

    slot: str
    is_file: bool = False
    kind: FileKind | None = None


def _normalise(column: str) -> str:
    """Normalise a column name for matching.

    Args:
        column: Column name as written in the sheet.

    Returns:
        Lower-case name, surrounding whitespace removed, with runs of
        spaces and underscores replaced by one underscore.
    """
    return re.sub(r"[\s_]+", "_", column.strip().lower())


def _build_columns() -> tuple[dict[str, _Column], list[str]]:
    """Build the column lookup table and the display list.

    Returns:
        A mapping from normalised column name to its meaning, and the
        accepted column names for display in template order.
    """
    columns: dict[str, _Column] = {}
    display: list[str] = []

    def add(name: str, column: _Column) -> None:
        """Register one accepted spelling.

        Args:
            name: Column name as shown to users.
            column: What the column feeds.
        """
        key = _normalise(name)
        if key not in columns:
            columns[key] = column
            display.append(name)

    for field, friendly in _FIELD_COLUMNS.items():
        add(friendly, _Column(field))
    for number in range(1, MAX_FASTQ + 1):
        name = f"uploaded file {number}"
        add(name, _Column(_normalise(name), is_file=True))
    add("fastq", _Column("fastq", is_file=True, kind=FileKind.FASTQ))
    for number in range(1, MAX_FASTQ + 1):
        name = f"fastq_{number}"
        add(name, _Column(name, is_file=True, kind=FileKind.FASTQ))
    add("bam", _Column("bam", is_file=True, kind=FileKind.BAM))
    add("cram", _Column("cram", is_file=True, kind=FileKind.CRAM))
    for field in _FIELD_COLUMNS:
        add(field, _Column(field))
    return columns, display


_COLUMNS, _DISPLAY = _build_columns()
_DISPLAY_BY_KEY: dict[str, str] = {_normalise(n): n for n in _DISPLAY}


def known_columns() -> list[str]:
    """List the accepted sheet column names.

    Friendly names come first in template order, then the data file
    columns, then raw manifest field names that have no friendly
    equivalent listed already. Matching ignores case, surrounding
    whitespace and the difference between spaces and underscores.

    Returns:
        Accepted column names, in template order.
    """
    return list(_DISPLAY)


def _label(field: str) -> str:
    """Describe a manifest field in the user's terms.

    Args:
        field: Upper-case manifest field name.

    Returns:
        E.g. ``"experiment_name (NAME)"``.
    """
    return f"{_FIELD_COLUMNS[field]} ({field})"


def infer_kind(path: str) -> FileKind | None:
    """Work out a data file's kind from its extension.

    Args:
        path: File path as written in the sheet.

    Returns:
        The kind, or None if the extension is not recognised. FASTQ
        files may be gzip- or bzip2-compressed (``.fastq.gz``,
        ``.fq.bz2``, ...).
    """
    for pattern, kind in _SUFFIXES:
        if pattern.search(path):
            return kind
    return None


def _unknown_column(header: str) -> str:
    """Describe an unrecognised column, suggesting a likely fix.

    Args:
        header: Column name as written in the sheet.

    Returns:
        A problem message.
    """
    message = f"unknown column {header!r}"
    close = difflib.get_close_matches(
        _normalise(header), list(_DISPLAY_BY_KEY), n=1
    )
    if close:
        message += f" (did you mean {_DISPLAY_BY_KEY[close[0]]!r}?)"
    return message


def unknown_columns(headers: Iterable[str]) -> list[str]:
    """Describe every sheet column that is not recognised.

    Use this once on a sheet's header row to report column problems a
    single time, rather than once per row as :func:`parse_row` does.

    Args:
        headers: Column names as written in the sheet. Blank names are
            ignored here.

    Returns:
        One problem message per unrecognised column, in the given
        order, each with a suggestion when a known column is close.
    """
    return [
        _unknown_column(header)
        for header in headers
        if header.strip() and _normalise(header) not in _COLUMNS
    ]


def _insert_size(value: str) -> str | None:
    """Normalise an insert size.

    Args:
        value: Cell value, e.g. ``"20"`` or ``"20.0"`` from a
            spreadsheet that stores numbers as floats.

    Returns:
        The size as a plain positive integer string, or None if the
        value is not a positive whole number.
    """
    match = _INSERT_SIZE.fullmatch(value)
    if match is None or int(match[1]) <= 0:
        return None
    return str(int(match[1]))


def _collect(
    values: Mapping[str, str], problems: list[str]
) -> dict[str, tuple[str, _Column, str]]:
    """Map the row's non-blank cells onto manifest slots.

    Args:
        values: Cell values keyed by column name.
        problems: List to append problems to.

    Returns:
        Slot -> (column name as written, column meaning, value), in
        sheet column order.
    """
    slots: dict[str, tuple[str, _Column, str]] = {}
    for header, raw in values.items():
        value = "" if raw is None else str(raw).strip()
        name = "" if header is None else str(header).strip()
        if not name:
            if value:
                problems.append(f"value {value!r} is in a column with no name")
            continue
        column = _COLUMNS.get(_normalise(name))
        if column is None:
            problems.append(_unknown_column(name))
            continue
        if not value:
            continue
        if _BAD_CHARS.search(value):
            problems.append(
                f"{name} contains a control character (such as a tab or"
                " line break), which would corrupt"
                " the manifest"
            )
            continue
        previous = slots.get(column.slot)
        if previous is None:
            slots[column.slot] = (name, column, value)
        elif previous[2] != value:
            problems.append(
                f"columns {previous[0]!r} and {name!r} both give"
                f" {column.slot} but disagree ({previous[2]!r} vs"
                f" {value!r}); keep only one"
            )
    return slots


def _files(
    slots: dict[str, tuple[str, _Column, str]], problems: list[str]
) -> tuple[ReadFile, ...]:
    """Build the data files of a row and check their combination.

    Args:
        slots: Collected cells, see :func:`_collect`.
        problems: List to append problems to.

    Returns:
        The data files in sheet column order.
    """
    files: list[ReadFile] = []
    bad_files = False
    for name, column, value in slots.values():
        if not column.is_file:
            continue
        inferred = infer_kind(value)
        kind = column.kind or inferred
        if kind is None:
            bad_files = True
            problems.append(
                f"{name}: cannot tell the file type of {value!r}; expected"
                " .fastq or .fq (optionally followed by .gz or .bz2), .bam"
                " or .cram"
            )
            continue
        if inferred is not None and inferred != kind:
            bad_files = True
            problems.append(
                f"{name}: {value!r} looks like a {inferred} file, not {kind}"
            )
            continue
        files.append(ReadFile(kind, value))

    counts = {kind: 0 for kind in FileKind}
    for file in files:
        counts[file.kind] += 1
    used = [kind for kind in FileKind if counts[kind]]
    rule = "give 1 to 10 FASTQ files, or exactly 1 BAM, or exactly 1 CRAM"
    if not files and not bad_files:
        problems.append(
            "no data file: fill in 'uploaded file 1' (and 'uploaded file"
            " 2' for paired FASTQ), or a fastq, bam or cram column"
        )
    elif len(used) > 1:
        mixed = " and ".join(str(kind) for kind in used)
        problems.append(f"mixes {mixed} files; {rule}")
    elif counts[FileKind.FASTQ] > MAX_FASTQ:
        problems.append(f"{counts[FileKind.FASTQ]} FASTQ files; {rule}")
    else:
        for kind in (FileKind.BAM, FileKind.CRAM):
            if counts[kind] > 1:
                problems.append(f"{counts[kind]} {kind} files; {rule}")
    return tuple(files)


def parse_row(values: Mapping[str, str], row: int) -> ReadRow:
    """Turn one sheet row into a read submission.

    Args:
        values: Cell values keyed by column name, in sheet column order.
            Blank cells are ignored.
        row: 1-based row number in the source sheet, for messages.

    Returns:
        The validated row.

    Raises:
        RowError: Listing every problem found in the row.
    """
    problems: list[str] = []
    slots = _collect(values, problems)
    found = {slot: value for slot, (_, _, value) in slots.items()}

    for field in _MANDATORY:
        if field not in found:
            problems.append(f"missing {_label(field)}")

    if "INSERT_SIZE" in found:
        size = _insert_size(found["INSERT_SIZE"])
        if size is None:
            problems.append(
                f"{_label('INSERT_SIZE')} must be a positive whole number,"
                f" not {found['INSERT_SIZE']!r}"
            )
        else:
            found["INSERT_SIZE"] = size
    found.setdefault("SUBMISSION_TOOL", SUBMISSION_TOOL)
    found.setdefault("SUBMISSION_TOOL_VERSION", __version__)

    files = _files(slots, problems)
    if problems:
        raise RowError(row, problems)
    return ReadRow(
        row=row,
        name=found["NAME"],
        study=found["STUDY"],
        sample=found["SAMPLE"],
        fields={f: found[f] for f in _FIELD_ORDER if f in found},
        files=files,
    )


def parse_rows(
    rows: Iterable[tuple[int, Mapping[str, str]]],
) -> tuple[list[ReadRow], dict[int, list[str]]]:
    """Parse many sheet rows, collecting problems instead of stopping.

    Args:
        rows: ``(row number, cell values)`` pairs.

    Returns:
        The rows without problems, and the problems of the others keyed
        by row number.
    """
    good: list[ReadRow] = []
    bad: dict[int, list[str]] = {}
    for number, values in rows:
        try:
            good.append(parse_row(values, number))
        except RowError as error:
            bad[error.row] = error.problems
    return good, bad
