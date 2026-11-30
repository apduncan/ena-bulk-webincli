"""The reads workflow, from sheet to reports, without any user interface.

A run goes through three steps, each a plain function so that the
command line, tests and future front ends can share them:

1. :func:`prepare` reads the sheet, checks every row offline and writes
   a manifest for each row that passed. Problems with the sheet as a
   whole (unreadable, unknown columns, inside the output directory)
   raise :class:`SetupError`; problems with single rows are recorded on
   those rows and never stop the others.
2. :func:`plan_run` reads the cumulative record ``results.tsv`` and
   decides what happens to each row: rows that failed the local checks
   get a ``PREFLIGHT_FAILED`` result, rows already done on this service
   are carried forward as ``SKIPPED`` and the rest are to be run. A
   submitted row is never sent again; a validated row is validated
   again only if it changed since (or with ``rerun``).
3. :func:`execute` runs the remaining rows through Webin-CLI with the
   engine and merges the outcomes into ``results.tsv``; ``report.md``
   describes this run. The ledger is rewritten after every finished
   row, so a hard kill loses nothing already done, and both files are
   written even when the run is interrupted or fails unexpectedly. The
   previous ``results.tsv`` and ``report.md`` are first copied to
   ``history/``.

Hold :func:`lock_output` around these steps so that two runs never
share an output directory at the same time.

Output layout under the output directory, by default
``<sheet's folder>/webin-runs/<sheet name>/``::

    manifests/<safe name>.txt
    webin/<service>/<safe name>/     Webin-CLI -outputDir, one per row
    logs/<service>/<safe name>.log   full Webin-CLI output
    results.tsv                      cumulative record, both services
    report.md                        this run
    history/<timestamp>/             copies of earlier results/reports
    .lock

Webin-CLI output and logs are kept apart per service (``test`` or
``production``) because Webin-CLI remembers what it has submitted in its
output directory: a TEST submission must never make a PRODUCTION one
look already done.
"""

import contextlib
import csv
import dataclasses
import errno
import fcntl
import filecmp
import hashlib
import io
import os
import re
import shutil
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ena_bulk_webincli import __version__
from ena_bulk_webincli.backends.webin_cli import (
    WebinCliSettings,
    WebinCliTask,
)
from ena_bulk_webincli.config import Credentials, Environment, Mode
from ena_bulk_webincli.core.engine import run_tasks
from ena_bulk_webincli.core.ledger import (
    LedgerError,
    LedgerKey,
    atomic_write_text,
    carry_forward,
    is_done,
    is_submitted,
    merge_results,
    read_ledger,
    write_ledger,
)
from ena_bulk_webincli.core.report import (
    RunInfo,
    Summary,
    summarise,
    write_report,
)
from ena_bulk_webincli.core.table import TableError, read_table
from ena_bulk_webincli.core.task import Status, Task, TaskResult
from ena_bulk_webincli.reads.manifest import (
    render_manifest,
    safe_name,
    write_manifest,
)
from ena_bulk_webincli.reads.model import (
    ReadRow,
    parse_rows,
    unknown_columns,
)
from ena_bulk_webincli.reads.preflight import check_rows, resolve_file

OBJECT_TYPE: str = "reads"
"""Object type of read submissions in results and reports."""

RETRY_BACKOFF: float = 5.0
"""Seconds before the first retry of a row; the n-th waits n times
this."""

MANY_JOBS: int = 16
"""Above this many parallel jobs the user is warned."""

RESULTS_NAME: str = "results.tsv"
"""File name of the ledger in the output directory."""

REPORT_NAME: str = "report.md"
"""File name of the report in the output directory."""

ACCESSION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("experiment_accession", "experiment"),
    ("run_accession", "run"),
)
"""Columns added by :func:`write_accession_table`: header, kind."""

_MEMORY_RE = re.compile(r"(\d+)([kKmMgGtT]?)")
_MEMORY_UNITS: dict[str, int] = {
    "": 1,
    "k": 1024,
    "m": 1024**2,
    "g": 1024**3,
    "t": 1024**4,
}
_NAME_KEYS: frozenset[str] = frozenset({"experiment_name", "name"})
_ARCHIVE_RE = re.compile(r"(\d{8}-\d{6})(?:-(\d+))?")
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{32}:[0-9a-f]{32}")
_SAMPLE_BYTES = 1024 * 1024
"""Bytes read from each end of a data file for its fingerprint."""
_PREPARE_THREADS: int = 8
"""Rows written and fingerprinted at once by :func:`prepare`.

Reading the ends of the data files is waiting on the file system, not
computing, and on a network drive each read takes long enough for the
waits to be worth overlapping.
"""
_ROW_ALIAS_RE = re.compile(r"row \d+")
"""Alias of a row that could not be parsed."""
_ERROR_STOP_NOTE: str = (
    "Not finished because the run stopped on an unexpected error."
)


class SetupError(Exception):
    """A problem that stops the whole run before anything is sent.

    The message always says what the user should do about it.
    """


# ---------------------------------------------------------------------------
# Output layout, lock and history
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutputLayout:
    """Where a run writes its files.

    Attributes:
        root: The output directory (``--out``).
    """

    root: Path

    @property
    def manifests(self) -> Path:
        """Directory of the generated manifests."""
        return self.root / "manifests"

    @property
    def results(self) -> Path:
        """The ledger, ``results.tsv``."""
        return self.root / RESULTS_NAME

    @property
    def report(self) -> Path:
        """The human-readable report, ``report.md``."""
        return self.root / REPORT_NAME

    @property
    def history(self) -> Path:
        """Directory that earlier reports are copied into."""
        return self.root / "history"

    @property
    def lock(self) -> Path:
        """File locked while a run uses this directory."""
        return self.root / ".lock"

    @property
    def generated(self) -> tuple[Path, ...]:
        """Directories whose contents this tool writes."""
        return (
            self.history,
            self.manifests,
            self.root / "webin",
            self.root / "logs",
        )

    def webin_dir(self, environment: Environment, name: str) -> Path:
        """Return the Webin-CLI output directory of a row.

        Args:
            environment: The submission service.
            name: The manifest ``NAME``.

        Returns:
            ``webin/<service>/<safe name>``, used by this row only.
        """
        return self.root / "webin" / environment.value / safe_name(name)

    def log(self, environment: Environment, name: str) -> Path:
        """Return the log file of a row.

        Args:
            environment: The submission service.
            name: The manifest ``NAME``.

        Returns:
            ``logs/<service>/<safe name>.log``.
        """
        return (
            self.root / "logs" / environment.value / f"{safe_name(name)}.log"
        )


def default_out_dir(sheet: Path) -> Path:
    """Return the default output directory for a sheet.

    It sits next to the sheet, so it does not depend on the current
    directory and two sheets in different folders never share one.

    Args:
        sheet: The input sheet.

    Returns:
        ``<sheet's folder>/webin-runs/<sheet stem>``, absolute.
    """
    sheet = sheet.resolve()
    return sheet.parent / "webin-runs" / sheet.stem


def output_dir(sheet: Path, out: Path | None = None) -> Path:
    """Return the absolute output directory of a run.

    Args:
        sheet: The input sheet.
        out: The ``--out`` option, if given.

    Returns:
        ``out`` resolved, or :func:`default_out_dir`.
    """
    return default_out_dir(sheet) if out is None else out.resolve()


@dataclass(frozen=True)
class OutputLock:
    """A held lock on an output directory.

    Attributes:
        fd: The locked file descriptor; pass it to Webin-CLI processes
            (``WebinCliSettings.pass_fds``) so that the lock stays held
            while any of them is still running. None if the file system
            does not support locking.
        warning: Why the directory could not be locked, if it could
            not; the run carries on without the lock.
    """

    fd: int | None
    warning: str | None = None

    @property
    def pass_fds(self) -> tuple[int, ...]:
        """File descriptors to hand down to Webin-CLI processes."""
        return () if self.fd is None else (self.fd,)


_HELD_ERRNOS = frozenset({errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES})
"""``flock`` errors meaning someone else holds the lock."""


@contextlib.contextmanager
def lock_output(root: Path) -> Iterator[OutputLock]:
    """Hold an exclusive lock on an output directory.

    The directory is created if needed. The lock is an advisory
    ``flock`` on ``<root>/.lock``. It is released when the block ends,
    or when the last process holding the descriptor exits: Webin-CLI
    processes given :attr:`OutputLock.pass_fds` keep it held after a
    hard kill of this tool, so a new run cannot start while they still
    submit. On file systems without locking (some NFS or Lustre
    mounts) the run carries on with a warning.

    Args:
        root: The output directory.

    Yields:
        The lock.

    Raises:
        SetupError: If the directory cannot be created, or another run
            (or Webin-CLI left over from one) holds the lock.
    """
    layout = OutputLayout(root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        handle = os.open(layout.lock, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        raise SetupError(
            f"Cannot use the output directory {root}: "
            f"{exc.strerror or exc}. Choose another one with --out."
        ) from exc
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in _HELD_ERRNOS:
                raise SetupError(
                    f"Another bulk-webincli run is using {root}, or "
                    "Webin-CLI processes left over from an interrupted "
                    "run are still working there (look for them with "
                    "`pgrep -af webin-cli`). Wait for them to finish (two "
                    "runs must never share an output directory), or "
                    "choose another --out."
                ) from None
            yield OutputLock(
                fd=None,
                warning=(
                    f"Could not lock {layout.lock} ({exc.strerror or exc}): "
                    "this file system does not support locking. Make sure "
                    f"only one run at a time uses {root}."
                ),
            )
            return
        try:
            yield OutputLock(fd=handle)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)


def archive_previous(layout: OutputLayout, when: datetime) -> Path | None:
    """Copy the current results and report into ``history/``.

    ``results.tsv`` and ``report.md`` may hold the only local record of
    real accessions, so a copy is kept before a run changes them. The
    originals stay in place. Nothing in ``history/`` is ever
    overwritten; if both files are unchanged since the latest copy,
    no new copy is made.

    Args:
        layout: The output layout.
        when: Time used to name the history directory.

    Returns:
        The new history directory, or None if there was nothing new to
        copy.

    Raises:
        SetupError: If the copy cannot be made.
    """
    existing = [p for p in (layout.results, layout.report) if p.is_file()]
    if not existing:
        return None
    latest = _latest_archive(layout.history)
    if latest is not None and _same_files(existing, latest):
        return None
    stamp = when.strftime("%Y%m%d-%H%M%S")
    number = 1
    try:
        layout.history.mkdir(parents=True, exist_ok=True)
        while True:
            target = layout.history / (
                stamp if number == 1 else f"{stamp}-{number}"
            )
            try:
                target.mkdir()
                break
            except FileExistsError:
                number += 1
        for path in existing:
            shutil.copy2(path, target / path.name)
    except OSError as exc:
        raise SetupError(
            f"Cannot copy the earlier results into {layout.history}: "
            f"{exc.strerror or exc}. Nothing was changed."
        ) from exc
    return target


def _latest_archive(history: Path) -> Path | None:
    """Find the most recent history directory.

    Args:
        history: The ``history/`` directory.

    Returns:
        The latest ``<stamp>[-<n>]`` directory, or None.
    """
    if not history.is_dir():
        return None
    found: list[tuple[str, int, Path]] = []
    for path in history.iterdir():
        match = _ARCHIVE_RE.fullmatch(path.name)
        if match and path.is_dir():
            found.append((match[1], int(match[2] or 1), path))
    return max(found)[2] if found else None


def _same_files(files: list[Path], archive: Path) -> bool:
    """Whether an archive holds exactly these files, unchanged.

    Args:
        files: The current files.
        archive: A history directory.

    Returns:
        True if the archive has the same file names with the same
        contents.
    """
    names = {path.name for path in archive.iterdir() if path.is_file()}
    if names != {path.name for path in files}:
        return False
    return all(
        filecmp.cmp(path, archive / path.name, shallow=False) for path in files
    )


# ---------------------------------------------------------------------------
# Step 1: read and check the sheet
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckedRow:
    """One sheet row after the offline checks.

    Attributes:
        number: 1-based row number in the sheet.
        name: The manifest ``NAME`` of a parsed row; None if the row
            could not be parsed.
        raw_name: The experiment name as written, for a row that could
            not be parsed; shown in messages only.
        files: Data file paths as written in the sheet (empty if the
            row could not be parsed).
        problems: Everything wrong with the row; empty if it passed.
        read: The parsed row, if parsing succeeded.
        manifest: The written manifest, only for rows that passed.
        fingerprint: Digest of the manifest and the data files (see
            :func:`row_fingerprint`), only for rows that passed.
    """

    number: int
    name: str | None
    raw_name: str | None = None
    files: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()
    read: ReadRow | None = None
    manifest: Path | None = None
    fingerprint: str | None = None

    @property
    def ok(self) -> bool:
        """Whether the row passed every local check."""
        return not self.problems

    @property
    def alias(self) -> str:
        """The name used in results.

        The NAME of a parsed row, else ``row <n>``, so an unreadable
        row can never be mistaken for a real one.
        """
        return self.name if self.name is not None else f"row {self.number}"

    def failure(self, environment: Environment | None) -> TaskResult:
        """Make the ``PREFLIGHT_FAILED`` result of a failed row.

        Args:
            environment: The service of the run, if any.

        Returns:
            A result listing the row's problems.
        """
        notes = []
        if self.name is None and self.raw_name is not None:
            notes.append(f"experiment_name in the sheet: {self.raw_name!r}")
        return TaskResult(
            object_type=OBJECT_TYPE,
            alias=self.alias,
            status=Status.PREFLIGHT_FAILED,
            errors=list(self.problems),
            notes=notes,
            attempts=0,
            row=self.number,
            environment=environment,
        )


@dataclass(frozen=True)
class Prepared:
    """A sheet read and checked by :func:`prepare`.

    Attributes:
        sheet: The input sheet.
        data_dir: Directory data file paths are relative to.
        layout: Where outputs go.
        rows: Every data row, in sheet order.
    """

    sheet: Path
    data_dir: Path
    layout: OutputLayout
    rows: tuple[CheckedRow, ...]

    @property
    def ok(self) -> bool:
        """Whether every row passed the local checks."""
        return all(row.ok for row in self.rows)


def prepare(
    sheet: Path,
    *,
    data_dir: Path | None = None,
    out: Path | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Prepared:
    """Read the sheet, check it offline and write the manifests.

    No network access and no Webin-CLI. Manifests are written only for
    rows that pass every check.

    Args:
        sheet: The input sheet.
        data_dir: Directory data file paths are relative to; defaults
            to the sheet's directory.
        out: Output directory; defaults to :func:`default_out_dir`.
        on_progress: Called from this thread as ``on_progress(done,
            total)``, first with ``done`` 0 once the number of rows
            that passed the checks is known, then after each of them
            has its manifest and fingerprint.

    Returns:
        The checked rows and where things are.

    Raises:
        SetupError: If the data directory is missing, the sheet is one
            of this tool's own outputs, cannot be read or has unknown
            columns, or the output directory cannot be written.
    """
    sheet = sheet.resolve()
    layout = OutputLayout(output_dir(sheet, out))
    _check_sheet_location(sheet, layout)
    data_dir = (sheet.parent if data_dir is None else data_dir).resolve()
    if not data_dir.is_dir():
        raise SetupError(
            f"Data directory {data_dir} does not exist. Pass --data-dir "
            "with the folder your data files are in."
        )
    try:
        table = read_table(sheet)
    except TableError as exc:
        raise SetupError(str(exc)) from exc
    unknown = unknown_columns(table.headers)
    if unknown:
        raise SetupError(
            f"{sheet}: the sheet has columns this tool does not "
            "recognise:\n"
            + "".join(f"  - {problem}\n" for problem in unknown)
            + "Rename or remove them. Column names are matched ignoring "
            "case, and spaces and underscores are interchangeable."
        )
    try:
        layout.manifests.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SetupError(
            f"Cannot create the output directory {layout.root}: "
            f"{exc.strerror or exc}. Choose another one with --out."
        ) from exc
    good, bad = parse_rows((row.number, row.values) for row in table.rows)
    parsed = {read.row: read for read in good}
    problems = check_rows(good, data_dir)
    written = _write_all(
        [read for read in good if not problems.get(read.row)],
        layout,
        data_dir,
        on_progress,
    )
    rows: list[CheckedRow] = []
    for raw in table.rows:
        read = parsed.get(raw.number)
        if read is None:
            rows.append(
                CheckedRow(
                    number=raw.number,
                    name=None,
                    raw_name=_raw_name(raw.values),
                    problems=tuple(bad.get(raw.number, ())),
                )
            )
            continue
        row_problems = tuple(problems.get(raw.number, ()))
        manifest, fingerprint = written.get(raw.number, (None, None))
        rows.append(
            CheckedRow(
                number=raw.number,
                name=read.name,
                files=tuple(file.path for file in read.files),
                problems=row_problems,
                read=read,
                manifest=manifest,
                fingerprint=fingerprint,
            )
        )
    return Prepared(
        sheet=sheet, data_dir=data_dir, layout=layout, rows=tuple(rows)
    )


def _write_all(
    reads: Sequence[ReadRow],
    layout: OutputLayout,
    data_dir: Path,
    on_progress: Callable[[int, int], None] | None,
) -> dict[int, tuple[Path, str]]:
    """Write the manifest and take the fingerprint of every good row.

    Several rows are done at once, since nearly all the time goes on
    opening and reading data files. Rows share no files: their names
    are unique once the checks have passed.

    Args:
        reads: The rows that passed the checks.
        layout: Where outputs go.
        data_dir: Directory relative data file paths are relative to.
        on_progress: See :func:`prepare`.

    Returns:
        Manifest path and fingerprint by row number.

    Raises:
        SetupError: If a manifest cannot be written.
    """

    def one(read: ReadRow) -> tuple[Path, str]:
        """Write and fingerprint one row."""
        return _write(read, layout), row_fingerprint(read, data_dir)

    total = len(reads)
    if on_progress is not None:
        on_progress(0, total)
    done: dict[int, tuple[Path, str]] = {}
    pool = ThreadPoolExecutor(
        max_workers=_PREPARE_THREADS, thread_name_prefix="prepare"
    )
    try:
        futures = {pool.submit(one, read): read.row for read in reads}
        for future in as_completed(futures):
            done[futures[future]] = future.result()
            if on_progress is not None:
                on_progress(len(done), total)
    finally:
        # On an error or Ctrl-C, do not start the rows still queued.
        pool.shutdown(wait=True, cancel_futures=True)
    return done


@dataclass(frozen=True)
class AccessionTable:
    """Outcome of :func:`write_accession_table`.

    Attributes:
        path: The file written.
        environment: The service whose accessions were used.
        total: Number of data rows.
        missing: Row number and name of every row that has no
            submission recorded on that service; their accession cells
            are empty.
    """

    path: Path
    environment: Environment
    total: int
    missing: tuple[tuple[int, str], ...]


def accession_table_path(sheet: Path) -> Path:
    """Default file for a sheet's accession table.

    Args:
        sheet: The input sheet.

    Returns:
        ``<sheet stem>_with_accessions.tsv`` next to the sheet.
    """
    sheet = sheet.resolve()
    return sheet.with_name(f"{sheet.stem}_with_accessions.tsv")


def write_accession_table(
    sheet: Path,
    environment: Environment,
    *,
    out: Path | None = None,
    to: Path | None = None,
    force: bool = False,
) -> AccessionTable:
    """Write the sheet as a table with its rows' accessions appended.

    Every column and row of the sheet is kept, in order, and the
    experiment and run accession recorded in ``results.tsv`` for the
    row on ``environment`` are added as two columns. Only ``SUBMITTED``
    records count; other rows get empty cells. Nothing else is read or
    changed, and no network is used.

    Args:
        sheet: The input sheet.
        environment: The service whose submissions to list.
        out: Output directory holding the record; defaults to
            :func:`default_out_dir`.
        to: File to write (tab-separated); defaults to
            :func:`accession_table_path`.
        force: Replace the file if it exists.

    Returns:
        What was written and which rows have no accessions.

    Raises:
        SetupError: If the sheet cannot be read or already has one of
            the added columns, there is no record, or the file exists
            (without ``force``), is the sheet itself or cannot be
            written.
    """
    sheet = sheet.resolve()
    layout = OutputLayout(output_dir(sheet, out))
    dest = (accession_table_path(sheet) if to is None else to).resolve()
    if dest == sheet or dest in (layout.results, layout.report):
        raise SetupError(
            f"{dest} is the sheet or the record itself; choose another "
            "file with --to."
        )
    if dest.exists() and not force:
        raise SetupError(
            f"{dest} already exists. Pass --force to replace it, or "
            "--to with another file."
        )
    try:
        table = read_table(sheet)
    except TableError as exc:
        raise SetupError(str(exc)) from exc
    added = [header for header, _ in ACCESSION_COLUMNS]
    taken = {header.strip().lower() for header in table.headers}
    clash = [header for header in added if header in taken]
    if clash:
        raise SetupError(
            f"{sheet} already has the column(s) {', '.join(clash)}; "
            "use the sheet that was submitted."
        )
    if not layout.results.is_file():
        raise SetupError(
            f"No record of submissions found at {layout.results}. Run "
            "`submit` first, or pass the --out folder that was used."
        )
    record = _read_record(layout.results)
    good, _ = parse_rows((row.number, row.values) for row in table.rows)
    names = {read.row: read.name for read in good}
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter="\t", lineterminator="\n")
    writer.writerow([*table.headers, *added])
    missing: list[tuple[int, str]] = []
    for row in table.rows:
        name = names.get(row.number) or _raw_name(row.values)
        found = record.get((OBJECT_TYPE, name or "", environment))
        if found is None or found.status is not Status.SUBMITTED:
            accessions: Mapping[str, str] = {}
            missing.append((row.number, name or f"row {row.number}"))
        else:
            accessions = found.accessions
        writer.writerow(
            [
                *(row.values.get(header, "") for header in table.headers),
                *(accessions.get(kind, "") for _, kind in ACCESSION_COLUMNS),
            ]
        )
    try:
        atomic_write_text(dest, buffer.getvalue())
    except OSError as exc:
        raise SetupError(
            f"Cannot write {dest}: {exc.strerror or exc}. Choose another "
            "file with --to."
        ) from exc
    return AccessionTable(
        path=dest,
        environment=environment,
        total=len(table.rows),
        missing=tuple(missing),
    )


def _check_sheet_location(sheet: Path, layout: OutputLayout) -> None:
    """Refuse a sheet that is one of this tool's own outputs.

    Args:
        sheet: The resolved sheet path.
        layout: The output layout.

    Raises:
        SetupError: If the sheet is ``results.tsv`` or ``report.md`` of
            the output directory, or lies inside a folder this tool
            writes to.
    """
    inside = any(sheet.is_relative_to(folder) for folder in layout.generated)
    if sheet in (layout.results, layout.report) or inside:
        raise SetupError(
            f"{sheet} is one of this tool's own output files in "
            f"{layout.root}. Use your own sheet (copy it elsewhere if "
            "needed), or choose another --out."
        )


def row_fingerprint(read: ReadRow, data_dir: Path) -> str:
    """Fingerprint what would be sent for a row.

    The fingerprint must not change when the project is moved, copied
    or mounted elsewhere, or its files merely touched, so it uses no
    absolute path and no modification time. It has two parts, so that
    messages can say what changed: ``<manifest>:<data>``, each the
    first 32 hex digits of a SHA-256.

    * manifest: the manifest text, which holds every field and the data
      file paths as written in the sheet;
    * data: for each data file in order, its size and the bytes of its
      first and last MiB (the whole file if smaller). Only up to 2 MiB
      is read per file, so this stays cheap for large files.

    Args:
        read: The parsed row.
        data_dir: Directory relative data file paths are relative to.

    Returns:
        The fingerprint.
    """
    manifest = hashlib.sha256(render_manifest(read).encode("utf-8"))
    data = hashlib.sha256()
    for file in read.files:
        data.update(_file_identity(resolve_file(file.path, data_dir)))
    return f"{manifest.hexdigest()[:32]}:{data.hexdigest()[:32]}"


def _file_identity(path: Path) -> bytes:
    """Summarise a data file cheaply.

    Args:
        path: The file.

    Returns:
        Its size, then the SHA-256 of its first and last
        :data:`_SAMPLE_BYTES` (all of it if smaller); a fixed marker if
        it cannot be read.
    """
    try:
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            digest = hashlib.sha256(handle.read(_SAMPLE_BYTES))
            if size > 2 * _SAMPLE_BYTES:
                handle.seek(size - _SAMPLE_BYTES)
                digest.update(handle.read(_SAMPLE_BYTES))
            elif size > _SAMPLE_BYTES:
                digest.update(handle.read())
    except OSError:
        return b"unreadable\0"
    return f"{size}\0".encode() + digest.digest()


def fingerprint_parts(fingerprint: str | None) -> tuple[str, str] | None:
    """Split a fingerprint made by :func:`row_fingerprint`.

    Args:
        fingerprint: A stored fingerprint, possibly from an older
            version of this tool in another format.

    Returns:
        ``(manifest part, data part)``, or None if the fingerprint is
        missing or not in the current format (so nothing can be said
        about what changed).
    """
    if fingerprint is None or _FINGERPRINT_RE.fullmatch(fingerprint) is None:
        return None
    manifest, data = fingerprint.split(":")
    return manifest, data


def describe_change(earlier: str | None, now: str | None) -> str | None:
    """Say what changed between two fingerprints of a row.

    Args:
        earlier: The fingerprint recorded with an earlier outcome.
        now: The row's fingerprint now.

    Returns:
        ``"the sheet row differs"``, ``"a data file differs"``, both
        joined with "and", or None if nothing is known to have changed
        (equal, or either fingerprint missing or in an old format).
    """
    before, after = fingerprint_parts(earlier), fingerprint_parts(now)
    if before is None or after is None:
        return None
    changes = []
    if before[0] != after[0]:
        changes.append("the sheet row differs")
    if before[1] != after[1]:
        changes.append("a data file differs")
    return " and ".join(changes) or None


def _write(read: ReadRow, layout: OutputLayout) -> Path:
    """Write one row's manifest.

    Args:
        read: The parsed row.
        layout: Where outputs go.

    Returns:
        The manifest path.

    Raises:
        SetupError: If the manifest cannot be written.
    """
    try:
        return write_manifest(read, layout.manifests)
    except OSError as exc:
        raise SetupError(
            f"Cannot write the manifest for {read.name!r} in "
            f"{layout.manifests}: {exc.strerror or exc}."
        ) from exc


def _raw_name(values: Mapping[str, str]) -> str | None:
    """Find the experiment name in a row that could not be parsed.

    Args:
        values: The row's cells keyed by column name.

    Returns:
        The value of the ``experiment_name`` or ``NAME`` column, if
        present.
    """
    for header, value in values.items():
        key = re.sub(r"[\s_]+", "_", header.strip().lower())
        if key in _NAME_KEYS and value.strip():
            return value.strip()
    return None


# ---------------------------------------------------------------------------
# Step 2: decide what to run
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunPlan:
    """What a validate or submit run will do with each row.

    Attributes:
        prepared: The checked sheet.
        mode: Validate or submit.
        environment: The submission service.
        records: The ledger as it was before this run.
        record_exists: Whether ``results.tsv`` existed before this run
            (False: this run starts a new record).
        decided: Results already known before running, keyed by row
            number: ``PREFLIGHT_FAILED`` and ``SKIPPED`` rows.
        to_run: Rows to send to Webin-CLI, in sheet order.
    """

    prepared: Prepared
    mode: Mode
    environment: Environment
    records: dict[LedgerKey, TaskResult] = field(default_factory=dict)
    record_exists: bool = False
    decided: dict[int, TaskResult] = field(default_factory=dict)
    to_run: tuple[CheckedRow, ...] = ()

    def count(self, status: Status) -> int:
        """Count the decided results with a status.

        Args:
            status: The status to count.

        Returns:
            How many rows already have that status.
        """
        return sum(1 for r in self.decided.values() if r.status is status)

    @property
    def submitted_before(self) -> int:
        """Number of objects the record shows submitted to this service."""
        return sum(
            1
            for record in self.records.values()
            if record.environment is self.environment and is_submitted(record)
        )


def plan_run(
    prepared: Prepared,
    mode: Mode,
    environment: Environment,
    *,
    rerun: bool = False,
    new_record: bool = False,
) -> RunPlan:
    """Decide which rows to run, from the record in ``results.tsv``.

    For each row the record for this service decides:

    * submitted: never sent again, whatever the mode; ``SKIPPED`` with
      its accessions, plus a warning if the row is known to have
      changed since;
    * validated (validate only): ``SKIPPED`` if the row's fingerprint
      is unchanged and ``rerun`` is not set, else validated again;
    * anything else, or no record: run.

    Rows failing the local checks are ``PREFLIGHT_FAILED``; if they were
    submitted earlier, a note says that record is kept.

    Args:
        prepared: The checked sheet.
        mode: Validate or submit.
        environment: The submission service.
        rerun: Validate again rows validated before (never applies to
            submitted rows).
        new_record: For a submit without an existing record, go ahead
            even if a sibling output folder records submissions of rows
            with the same names.

    Returns:
        The plan.

    Raises:
        SetupError: If the existing ledger cannot be read, records a
            submission without saying to which service, or (submit
            only, new record) a sibling folder's record already has
            rows of this sheet submitted to this service.
    """
    exists = prepared.layout.results.is_file()
    records = _read_record(prepared.layout.results)
    _check_services(prepared.layout.results, records)
    if mode is Mode.SUBMIT and not exists and not new_record:
        _check_siblings(prepared, environment)
    service = environment.value.upper()
    decided: dict[int, TaskResult] = {}
    to_run: list[CheckedRow] = []
    for row in prepared.rows:
        record = (
            records.get((OBJECT_TYPE, row.name, environment))
            if row.name is not None
            else None
        )
        if not row.ok:
            failure = row.failure(environment)
            if record is not None and is_submitted(record):
                failure.notes.append(
                    f"Already submitted to ENA {service} in an earlier run"
                    f"{_as(record)}; that record is kept in results.tsv."
                )
            decided[row.number] = failure
        elif record is not None and is_done(
            record, mode, environment, row.fingerprint, rerun=rerun
        ):
            skipped = dataclasses.replace(
                carry_forward(record),
                row=row.number,
            )
            change = describe_change(record.fingerprint, row.fingerprint)
            if is_submitted(record) and change is not None:
                skipped.warnings.append(
                    f"This row has changed since it was submitted to ENA "
                    f"{service}{_as(record)} ({change}) and was NOT sent "
                    "again. If you meant to deposit different data, give "
                    "the row a new experiment_name; if not, nothing needs "
                    "doing."
                )
            decided[row.number] = skipped
        else:
            to_run.append(row)
    return RunPlan(
        prepared=prepared,
        mode=mode,
        environment=environment,
        records=records,
        record_exists=exists,
        decided=decided,
        to_run=tuple(to_run),
    )


def _read_record(path: Path) -> dict[LedgerKey, TaskResult]:
    """Read a run's ledger, explaining what to do if it is broken.

    Args:
        path: The ledger.

    Returns:
        Its records; empty if it does not exist.

    Raises:
        SetupError: If it cannot be read.
    """
    try:
        return read_ledger(path)
    except LedgerError as exc:
        raise SetupError(
            f"{exc} This file is the record of earlier runs, so it is "
            "never overwritten: fix it, or move it away to start a new "
            "record (or choose another --out)."
        ) from exc


def _check_services(
    path: Path, records: Mapping[LedgerKey, TaskResult]
) -> None:
    """Refuse a record that has submissions of unknown service.

    Without the service such a line could never stop a re-submission,
    so the run must not go ahead until it is fixed.

    Args:
        path: The ledger, for the message.
        records: Its records.

    Raises:
        SetupError: Naming every such line.
    """
    unknown = [
        record
        for record in records.values()
        if record.environment is None and is_submitted(record)
    ]
    if unknown:
        lines = "".join(
            f"  - {record.alias!r}{_as(record)}\n" for record in unknown
        )
        raise SetupError(
            f"{path} records submissions without saying to which "
            f"service (the environment column is empty):\n{lines}Fill "
            "in `test` or `production` for these lines, or move the "
            "file away to start a new record."
        )


def _check_siblings(prepared: Prepared, environment: Environment) -> None:
    """Refuse to start a new record when another folder has one.

    Looks at the output folders next to this one (for example the
    record of the same sheet under its old name).

    Args:
        prepared: The checked sheet.
        environment: The submission service.

    Raises:
        SetupError: If a sibling folder records submissions to this
            service of rows with names in this sheet.
    """
    root = prepared.layout.root
    names = {row.name for row in prepared.rows if row.name is not None}
    try:
        siblings = sorted(p for p in root.parent.iterdir() if p != root)
    except OSError:
        return
    for sibling in siblings:
        ledger = sibling / RESULTS_NAME
        if not ledger.is_file():
            continue
        try:
            records = read_ledger(ledger)
        except LedgerError:
            continue
        found = sorted(
            record.alias
            for record in records.values()
            if record.environment is environment
            and is_submitted(record)
            and record.alias in names
        )
        if found:
            shown = ", ".join(repr(name) for name in found[:5])
            if len(found) > 5:
                shown += f" and {len(found) - 5} more"
            raise SetupError(
                f"{sibling} records submissions to ENA "
                f"{environment.value.upper()} of rows in this sheet "
                f"({shown}), but {root} has no record yet. To continue "
                f"that record, pass --out {sibling}. To start a new "
                "record anyway (which may submit the same data again), "
                "pass --new-record."
            )


def _as(record: TaskResult) -> str:
    """Describe a record's accessions for a message.

    Args:
        record: A ledger record.

    Returns:
        E.g. ``" as run ERR1, experiment ERX1"``, or ``""``.
    """
    if not record.accessions:
        return ""
    return " as " + ", ".join(
        f"{kind} {accession}"
        for kind, accession in sorted(record.accessions.items())
    )


# ---------------------------------------------------------------------------
# Step 3: run and report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunOutcome:
    """What :func:`execute` did.

    Attributes:
        info: Facts about the run, as written in the report.
        results: One result per sheet row, in sheet order.
        summary: Totals for the run.
        ledger: Path of ``results.tsv``.
        report: Path of ``report.md``.
        archived: Where the previous results were copied, if anywhere.
        ledger_error: Why ``results.tsv`` could not be written, if so.
        report_error: Why ``report.md`` could not be written, if so.
    """

    info: RunInfo
    results: tuple[TaskResult, ...]
    summary: Summary
    ledger: Path
    report: Path
    archived: Path | None
    ledger_error: str | None = None
    report_error: str | None = None


def check_credentials(credentials: Credentials) -> None:
    """Make sure credentials can be handed to Webin-CLI.

    Args:
        credentials: The Webin account.

    Raises:
        SetupError: If the user name or password cannot be encoded as
            UTF-8 (e.g. an environment variable set with bytes that are
            not text in this locale).
    """
    for label, value in (
        ("user name", credentials.username),
        ("password", credentials.password),
    ):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise SetupError(
                f"The Webin {label} contains bytes that are not valid "
                "text; set it again as plain UTF-8 text."
            ) from None


def execute(
    plan: RunPlan,
    settings: WebinCliSettings | None,
    *,
    jobs: int = 4,
    retries: int = 1,
    backend_version: str | None = None,
    tool_version: str = __version__,
    on_ready: Callable[[Path | None], None] | None = None,
    on_start: Callable[[WebinCliTask], None] | None = None,
    on_result: Callable[[TaskResult], None] | None = None,
    on_warning: Callable[[str], None] | None = None,
    on_abort: Callable[[RunOutcome], None] | None = None,
) -> RunOutcome:
    """Run the planned rows, then update the ledger and write the report.

    The previous ``results.tsv`` and ``report.md`` are copied to
    ``history/`` before anything is written. From then on every write
    of the ledger is complete and atomic, so it is always either the
    previous one or a complete new one. Callbacks run on the calling
    thread; if ``on_result`` raises, the run is cancelled as described
    in :func:`~ena_bulk_webincli.core.engine.run_tasks`, the files are
    written and the exception is re-raised. Further Ctrl-C presses
    while the files are written do not stop the writing.

    Args:
        plan: The plan from :func:`plan_run`.
        settings: Webin-CLI settings for ``plan.environment`` (its
            ``timeout`` limits each row); may be None only when there
            is nothing to run.
        jobs: Maximum number of rows run at once.
        retries: Extra attempts for a row that failed in a way worth
            retrying.
        backend_version: Webin-CLI version, for the report.
        tool_version: This tool's version, for the report.
        on_ready: Called once before any row starts, with the history
            directory the previous results were copied to (or None).
        on_start: Called with each task as it starts.
        on_result: Called with each row's final result.
        on_warning: Called (once) if the ledger cannot be updated
            during the run.
        on_abort: Called with what was written (and any write errors)
            when the run stops on an exception, just before it is
            re-raised.

    Returns:
        The results and where they were written. Check
        ``ledger_error`` and ``report_error``.

    Raises:
        ValueError: If ``settings`` is missing or for another service.
        SetupError: If the credentials cannot be passed on or belong to
            another account than the record, the previous results
            cannot be copied to history, or the ledger cannot be
            written before the first row starts; nothing has been sent
            then.
    """
    if plan.to_run and settings is None:
        raise ValueError("settings are required when rows are to be run.")
    account = None
    if settings is not None:
        if settings.environment != plan.environment:
            raise ValueError("settings are for a different service.")
        check_credentials(settings.credentials)
        account = settings.credentials.username
        check_account(plan, account)
    layout = plan.prepared.layout
    started = datetime.now().astimezone()
    clock = time.monotonic()
    archived = archive_previous(layout, started)
    known: dict[int, TaskResult] = {
        number: (
            dataclasses.replace(result, account=account)
            if result.status is Status.PREFLIGHT_FAILED
            else result
        )
        for number, result in plan.decided.items()
    }
    rows = {row.number: row for row in plan.prepared.rows}
    numbers = {row.name: row.number for row in plan.to_run}
    warned: list[str] = []

    def snapshot() -> list[TaskResult]:
        """Return this run's known results in sheet order."""
        return [known[number] for number in rows if number in known]

    def save() -> None:
        """Merge this run's results into the record and write it.

        Results of rows that could not be parsed describe a position in
        the sheet, not an object, so they are only reported, never
        recorded; old such lines are dropped.
        """
        named = [r for r in snapshot() if rows[r.row].name is not None]
        merged = merge_results(plan.records, named)
        write_ledger(
            layout.results,
            [r for r in merged.values() if not _is_position(r)],
        )

    def record(result: TaskResult) -> TaskResult:
        """Stamp a result with service, row and fingerprint."""
        number = result.row if result.row in rows else numbers[result.alias]
        stamped = dataclasses.replace(
            result,
            environment=plan.environment,
            row=number,
            account=result.account or account,
            fingerprint=rows[number].fingerprint,
        )
        known[number] = stamped
        return stamped

    def handle(result: TaskResult) -> None:
        """Record a finished row, save the ledger, tell the caller."""
        stamped = record(result)
        try:
            save()
        except OSError as exc:
            if not warned:
                warned.append(str(exc))
                if on_warning is not None:
                    on_warning(
                        f"Could not update {layout.results}: {exc}. "
                        "Carrying on; it will be written at the end."
                    )
        if on_result is not None:
            on_result(stamped)

    def started_task(task: Task) -> None:
        """Pass a started task on to the caller."""
        if on_start is not None and isinstance(task, WebinCliTask):
            on_start(task)

    def finish(wall_time: float, interrupted: bool) -> RunOutcome:
        """Write ledger and report independently; describe the run."""
        info = dataclasses.replace(
            _info(plan, started, wall_time, jobs, tool_version),
            backend_version=backend_version,
            interrupted=interrupted,
        )
        results = snapshot()
        ledger_error = _attempt(save)
        report_error = _attempt(
            lambda: write_report(layout.report, info, results)
        )
        return RunOutcome(
            info=info,
            results=tuple(results),
            summary=summarise(results, info.wall_time),
            ledger=layout.results,
            report=layout.report,
            archived=archived,
            ledger_error=ledger_error,
            report_error=report_error,
        )

    if on_ready is not None:
        on_ready(archived)
    try:
        tasks = [_task(plan, settings, row) for row in plan.to_run]
        try:
            save()
        except OSError as exc:
            raise SetupError(
                f"Cannot write {layout.results}: {exc}. Nothing was sent."
            ) from exc
        run = run_tasks(
            tasks,
            jobs=jobs,
            retries=retries,
            backoff=RETRY_BACKOFF,
            on_start=started_task,
            on_result=handle,
        )
    except BaseException:
        for row in plan.to_run:
            known.setdefault(row.number, _stopped(row, plan.environment))
        outcome = _shielded(lambda: finish(time.monotonic() - clock, True))
        if on_abort is not None:
            on_abort(outcome)
        raise
    for result in run.results:
        if result.row not in known:
            record(result)
    return _shielded(lambda: finish(run.wall_time, run.interrupted))


def check_account(plan: RunPlan, account: str) -> None:
    """Refuse to add to a record kept for another Webin account.

    Args:
        plan: The run plan, with the record for its service.
        account: The Webin user name in use.

    Raises:
        SetupError: If the record has lines for this service made with
            another account. Lines without an account (older files) are
            accepted.
    """
    others = sorted(
        {
            record.account
            for record in plan.records.values()
            if record.environment is plan.environment
            and record.account is not None
            and record.account != account
        }
    )
    if others:
        raise SetupError(
            f"The record in {plan.prepared.layout.root} for ENA "
            f"{plan.environment.value.upper()} belongs to Webin account "
            f"{', '.join(others)}, but you are using {account}. Use that "
            "account, or another --out for this one."
        )


def _is_position(result: TaskResult) -> bool:
    """Whether a result names a sheet position, not an object.

    Args:
        result: Any result.

    Returns:
        True for ``PREFLIGHT_FAILED`` results named ``row <n>``.
    """
    return result.status is Status.PREFLIGHT_FAILED and bool(
        _ROW_ALIAS_RE.fullmatch(result.alias)
    )


def _attempt(action: Callable[[], None]) -> str | None:
    """Run a write, reporting failure instead of raising.

    Args:
        action: The write.

    Returns:
        None on success, else the error message.
    """
    try:
        action()
    except OSError as exc:
        return str(exc)
    return None


def _shielded[T](action: Callable[[], T]) -> T:
    """Run an action to completion despite repeated Ctrl-C.

    The action must be safe to repeat: it is started again from the
    beginning after each ``KeyboardInterrupt``.

    Args:
        action: What to do.

    Returns:
        The action's result.
    """
    while True:
        with contextlib.suppress(KeyboardInterrupt):
            return action()


def _task(
    plan: RunPlan, settings: WebinCliSettings | None, row: CheckedRow
) -> WebinCliTask:
    """Build the task for one row.

    Args:
        plan: The run plan.
        settings: Webin-CLI settings.
        row: A row that passed the local checks.

    Returns:
        The task, with its own Webin-CLI output directory and log.

    Raises:
        ValueError: If the row or settings are not ready to run.
    """
    if (
        settings is None or row.name is None or row.manifest is None
    ):  # pragma: no cover
        raise ValueError(f"row {row.number} is not ready to run.")
    layout = plan.prepared.layout
    return WebinCliTask(
        settings,
        plan.mode,
        alias=row.name,
        manifest=row.manifest,
        input_dir=plan.prepared.data_dir,
        output_dir=layout.webin_dir(plan.environment, row.name),
        log_path=layout.log(plan.environment, row.name),
        row=row.number,
        object_type=OBJECT_TYPE,
    )


def _stopped(row: CheckedRow, environment: Environment) -> TaskResult:
    """Make the result of a row left unfinished by an unexpected error.

    Args:
        row: The row.
        environment: The run's service.

    Returns:
        A ``CANCELLED`` result.
    """
    return TaskResult(
        object_type=OBJECT_TYPE,
        alias=row.alias,
        status=Status.CANCELLED,
        notes=[_ERROR_STOP_NOTE],
        attempts=0,
        row=row.number,
        environment=environment,
        fingerprint=row.fingerprint,
    )


def _info(
    plan: RunPlan,
    started: datetime,
    wall_time: float,
    jobs: int,
    tool_version: str,
) -> RunInfo:
    """Collect the facts shown at the top of the report.

    Args:
        plan: The run plan.
        started: When the run started.
        wall_time: Seconds the run took.
        jobs: Maximum parallel rows.
        tool_version: This tool's version.

    Returns:
        The run information, without backend version or interruption.
    """
    return RunInfo(
        command=plan.mode.value,
        environment=plan.environment,
        sheet=plan.prepared.sheet,
        started=started,
        wall_time=wall_time,
        jobs=jobs,
        tool_version=tool_version,
        backend_version=None,
    )


# ---------------------------------------------------------------------------
# Resource checks
# ---------------------------------------------------------------------------


def parse_memory(text: str) -> int:
    """Parse a Java memory size such as ``512m`` or ``2g``.

    Args:
        text: A whole number with an optional ``k``, ``m``, ``g`` or
            ``t`` suffix (any case), as Java's ``-Xmx`` accepts.

    Returns:
        The size in bytes.

    Raises:
        ValueError: If the text is not such a size, or is zero.
    """
    match = _MEMORY_RE.fullmatch(text.strip())
    if match is None or int(match[1]) == 0:
        raise ValueError(
            f"{text!r} is not a memory size; use a whole number with an "
            "optional k, m or g suffix, e.g. 1g or 512m."
        )
    return int(match[1]) * _MEMORY_UNITS[match[2].lower()]


def physical_memory() -> int | None:
    """Return the machine's physical memory, if it can be found.

    Total rather than currently free memory is used: ``-Xmx`` is a
    ceiling the JVMs rarely reach, and free memory excludes the
    reclaimable file cache, so comparing against it would warn on
    almost every machine.

    Returns:
        Bytes of physical memory, or None where ``os.sysconf`` cannot
        tell.
    """
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):
        return None
    if pages <= 0 or size <= 0:
        return None
    return pages * size


def resource_warnings(
    jobs: int, java_mem: str, memory: int | None = None
) -> list[str]:
    """Warn about settings likely to overload the machine.

    Args:
        jobs: Parallel jobs requested.
        java_mem: Heap size per JVM, e.g. ``"1g"``.
        memory: Physical memory in bytes; found with
            :func:`physical_memory` if None.

    Returns:
        Zero or more warnings.

    Raises:
        ValueError: If ``java_mem`` is not a memory size.
    """
    warnings: list[str] = []
    per_job = parse_memory(java_mem)
    if jobs > MANY_JOBS:
        warnings.append(
            f"--jobs {jobs} is a lot: each job is a Java process talking "
            f"to ENA. More than {MANY_JOBS} rarely helps and may be "
            "throttled by ENA."
        )
    memory = physical_memory() if memory is None else memory
    if memory is not None and jobs * per_job > memory:
        warnings.append(
            f"{jobs} jobs x --java-mem {java_mem} = "
            f"{format_bytes(jobs * per_job)}, more than this machine's "
            f"{format_bytes(memory)} of memory. Use fewer --jobs or a "
            "smaller --java-mem if Java runs out of memory."
        )
    return warnings


def format_bytes(size: float) -> str:
    """Format a byte count for people.

    Args:
        size: Number of bytes.

    Returns:
        E.g. ``"512 B"``, ``"1.5 MiB"`` or ``"16.0 GiB"``, in binary
        units.
    """
    if size < 1024:
        return f"{size:.0f} B"
    value = size / 1024
    for unit in ("KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"
