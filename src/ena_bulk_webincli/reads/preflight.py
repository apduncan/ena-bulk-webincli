"""Offline checks across the whole sheet, run before anything is sent.

Each row has already been checked on its own by
:func:`ena_bulk_webincli.reads.model.parse_row`. This module checks what
needs the whole sheet or the file system: unique names, and data files
that exist, are readable, look like what their names say and are used
only once.
"""

import bz2
import gzip
import re
import stat
import zlib
from collections.abc import Sequence
from pathlib import Path

from ena_bulk_webincli.reads.manifest import safe_name
from ena_bulk_webincli.reads.model import FileKind, ReadFile, ReadRow

# Leading bytes ("magic numbers") of compressed and binary formats.
_GZIP = ("gzip", b"\x1f\x8b")
_BZIP2 = ("bzip2", b"BZh")
_BAM = ("BAM (BGZF/gzip)", b"\x1f\x8b")
_CRAM = ("CRAM", b"CRAM")

_SMALL_FILE: int = 64 * 1024
"""FASTQ files up to this many bytes are read to see if they hold reads.

A compressed file with nothing in it is a few dozen bytes, so larger
files are not worth decompressing here.
"""

_ONLY_DOTS = re.compile(r"[._]*")
"""Safe names made only of these cannot name a folder of their own."""


def resolve_file(path: str, data_dir: Path) -> Path:
    """Find a data file named in the sheet.

    Args:
        path: Path as written in the sheet.
        data_dir: Directory that relative paths are relative to.

    Returns:
        The absolute path with symbolic links and ``..`` resolved.
        Absolute paths in the sheet are used as they are.
    """
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = data_dir / candidate
    return candidate.resolve()


def _add(problems: dict[int, list[str]], row: int, message: str) -> None:
    """Record a problem once.

    Args:
        problems: Problems keyed by row number.
        row: Row the problem belongs to.
        message: The problem; ignored if already recorded for the row.
    """
    messages = problems.setdefault(row, [])
    if message not in messages:
        messages.append(message)


def _check_names(
    rows: Sequence[ReadRow], problems: dict[int, list[str]]
) -> None:
    """Check that names are unique, also once written to disk.

    Webin-CLI writes each submission into a directory named after the
    safe form of its NAME, and so does this tool for manifests and logs.
    Two names that differ only in characters replaced by ``_``, or only
    in case (which matters on case-insensitive file systems such as
    those of macOS and Windows), would overwrite each other.

    Args:
        rows: All rows of the sheet.
        problems: Problems keyed by row number, added to.
    """
    by_name: dict[str, list[ReadRow]] = {}
    by_disk: dict[str, list[ReadRow]] = {}
    for row in rows:
        by_name.setdefault(row.name, []).append(row)
        by_disk.setdefault(safe_name(row.name).lower(), []).append(row)
    for row in rows:
        unusable = _unusable_name(row.name)
        if unusable is not None:
            _add(problems, row.row, unusable)
        same = [o.row for o in by_name[row.name] if o is not row]
        if same:
            others = ", ".join(str(number) for number in same)
            _add(
                problems,
                row.row,
                f"experiment_name {row.name!r} is also used in row(s)"
                f" {others}; every experiment_name must be unique",
            )
        mine = safe_name(row.name)
        for other in by_disk[mine.lower()]:
            if other.name == row.name:
                continue
            theirs = safe_name(other.name)
            if mine == theirs:
                why = f"both are saved as {mine!r}"
            else:
                why = (
                    f"they are saved as {mine!r} and {theirs!r}, which"
                    " clash on case-insensitive file systems"
                )
            _add(
                problems,
                row.row,
                f"experiment_name {row.name!r} clashes with {other.name!r}"
                f" in row {other.row}: {why}; rename one of them",
            )


def _unusable_name(name: str) -> str | None:
    """Refuse a name that cannot name its own folder.

    Webin-CLI and this tool name per-row folders and files after the
    safe form of the name. A safe form that is empty or only dots and
    underscores (``""``, ``"."``, ``".."``, ``"_"``...) would escape
    that folder or share it with other rows.

    Args:
        name: The experiment name.

    Returns:
        A problem message, or None if the name is usable.
    """
    safe = safe_name(name)
    if _ONLY_DOTS.fullmatch(safe) is None:
        return None
    return (
        f"experiment_name {name!r} cannot be used: it would be saved as "
        f"{safe!r}, which is not a usable folder name; include letters "
        "or digits"
    )


def _signature(file: ReadFile) -> tuple[str, bytes] | None:
    """Pick the leading bytes a data file must start with.

    Args:
        file: The data file.

    Returns:
        A format name and its magic bytes, or None if the format has
        no cheap signature check (e.g. uncompressed FASTQ).
    """
    lower = file.path.lower()
    if file.kind is FileKind.BAM:
        return _BAM
    if file.kind is FileKind.CRAM:
        return _CRAM
    if lower.endswith(".gz"):
        return _GZIP
    if lower.endswith(".bz2"):
        return _BZIP2
    return None


def _check_file(file: ReadFile, path: Path, data_dir: Path) -> str | None:
    """Check that one data file is usable, reading only a few bytes.

    Args:
        file: The data file as given in the sheet.
        path: The resolved path, see :func:`resolve_file`.
        data_dir: Directory relative paths were resolved against.

    Returns:
        A problem message, or None if the file looks fine.
    """
    label = f"{file.kind} file {file.path!r}"
    if Path(file.path).is_absolute():
        where = ""
    else:
        where = f" (looked for {path} in data directory {data_dir.resolve()})"
    try:
        info = path.stat()
    except FileNotFoundError:
        return f"{label} not found{where}"
    except OSError as error:
        return f"{label} cannot be accessed{where}: {error.strerror}"
    if not stat.S_ISREG(info.st_mode):
        return f"{label} is not a regular file{where}"
    if info.st_size == 0:
        return f"{label} is empty{where}"
    signature = _signature(file)
    try:
        with path.open("rb") as handle:
            head = handle.read(4)
    except OSError as error:
        return f"{label} cannot be read{where}: {error.strerror}"
    if signature is not None and not head.startswith(signature[1]):
        return (
            f"{label} is not a {signature[0]} file: it does not start with"
            f" the {signature[0]} signature{where}; check that it was"
            " compressed or converted correctly and not just renamed"
        )
    small = file.kind is FileKind.FASTQ and info.st_size <= _SMALL_FILE
    if small and _has_no_reads(path, signature):
        packed = f"an empty {signature[0]} file" if signature else "blank"
        return (
            f"{label} contains no reads (it is {packed}); ENA does not"
            " accept it, so remove the row, or find out why the file is"
            " empty"
        )
    return None


def _has_no_reads(path: Path, signature: tuple[str, bytes] | None) -> bool:
    """Tell whether a small FASTQ file certainly holds nothing.

    Args:
        path: The file; small enough to read whole.
        signature: Its compression, as given by :func:`_signature`.

    Returns:
        True if the file was read (and decompressed) without error and
        held only white space. False if it has content or could not be
        read: a damaged file is left for Webin-CLI to report.
    """
    try:
        data = path.read_bytes()
        if signature == _GZIP:
            data = gzip.decompress(data)
        elif signature == _BZIP2:
            data = bz2.decompress(data)
    except (OSError, EOFError, ValueError, zlib.error):
        return False
    return not data.strip()


def _check_files(
    rows: Sequence[ReadRow],
    data_dir: Path,
    problems: dict[int, list[str]],
) -> None:
    """Check every data file, and that none is used twice.

    Args:
        rows: All rows of the sheet.
        data_dir: Directory relative paths are relative to.
        problems: Problems keyed by row number, added to.
    """
    uses: dict[Path, list[tuple[int, int, str]]] = {}
    for row in rows:
        for index, file in enumerate(row.files):
            path = resolve_file(file.path, data_dir)
            uses.setdefault(path, []).append((row.row, index, file.path))
            problem = _check_file(file, path, data_dir)
            if problem is not None:
                _add(problems, row.row, problem)
    for occurrences in uses.values():
        for number, index, written in occurrences:
            for other, other_index, other_written in occurrences:
                if (other, other_index) == (number, index):
                    continue
                alias = (
                    ""
                    if other_written == written
                    else f" as {other_written!r}"
                )
                where = (
                    "elsewhere in this row"
                    if other == number
                    else f"in row {other}"
                )
                _add(
                    problems,
                    number,
                    f"data file {written!r} is also used {where}{alias};"
                    " each data file can be submitted only once",
                )


def check_rows(
    rows: Sequence[ReadRow], data_dir: Path
) -> dict[int, list[str]]:
    """Check the whole sheet before anything is sent.

    Args:
        rows: Rows that passed
            :func:`~ena_bulk_webincli.reads.model.parse_row`.
        data_dir: Directory that relative data file paths are relative
            to.

    Returns:
        Problems keyed by row number, in row order. Rows without
        problems are absent.
    """
    problems: dict[int, list[str]] = {}
    _check_names(rows, problems)
    _check_files(rows, data_dir, problems)
    return {number: problems[number] for number in sorted(problems)}
