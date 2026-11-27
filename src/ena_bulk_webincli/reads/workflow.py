"""The reads workflow, from sheet to reports, without any user interface.

A run goes through three steps, each a plain function so that the
command line, tests and future front ends can share them:

1. :func:`prepare` reads the sheet, checks every row offline and writes
   a manifest for each row that passed. Problems with the sheet as a
   whole (unreadable, unknown columns) raise :class:`SetupError`;
   problems with single rows are recorded on those rows and never stop
   the others.
2. :func:`plan_run` decides what happens to each row: rows that failed
   the local checks get a ``PREFLIGHT_FAILED`` result, rows already done
   in an earlier run (``--resume``) are carried forward as ``SKIPPED``
   and the rest are to be run.
3. :func:`execute` runs the remaining rows through Webin-CLI with the
   engine and writes ``results.tsv`` and ``report.md``. The ledger is
   rewritten after every finished row, so a hard kill loses nothing
   already done, and both files are written even when the run is
   interrupted or fails unexpectedly. Earlier reports in the output
   directory are moved to ``history/`` first, never overwritten.

Output layout under the output directory::

    manifests/<safe name>.txt
    webin/<service>/<safe name>/     Webin-CLI -outputDir, one per row
    logs/<service>/<safe name>.log   full Webin-CLI output
    results.tsv  report.md
    history/<timestamp>/             reports of earlier runs

Webin-CLI output and logs are kept apart per service (``test`` or
``production``) because Webin-CLI remembers what it has submitted in its
output directory: a TEST submission must never make a PRODUCTION one
look already done.
"""

import contextlib
import dataclasses
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ena_bulk_webincli import __version__
from ena_bulk_webincli.backends.webin_cli import WebinCliSettings
from ena_bulk_webincli.config import Environment, Mode
from ena_bulk_webincli.core.engine import run_tasks
from ena_bulk_webincli.core.ledger import (
    LedgerError,
    carry_forward,
    is_done,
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
from ena_bulk_webincli.reads.manifest import safe_name, write_manifest
from ena_bulk_webincli.reads.model import (
    ReadRow,
    parse_rows,
    unknown_columns,
)
from ena_bulk_webincli.reads.preflight import check_rows
from ena_bulk_webincli.reads.task import OBJECT_TYPE, ReadTask

RETRY_BACKOFF: float = 5.0
"""Seconds before the first retry of a row; the n-th waits n times
this."""

MANY_JOBS: int = 16
"""Above this many parallel jobs the user is warned."""

RESULTS_NAME: str = "results.tsv"
"""File name of the ledger in the output directory."""

REPORT_NAME: str = "report.md"
"""File name of the report in the output directory."""

_MEMORY_RE = re.compile(r"(\d+)([kKmMgGtT]?)")
_MEMORY_UNITS: dict[str, int] = {
    "": 1,
    "k": 1024,
    "m": 1024**2,
    "g": 1024**3,
    "t": 1024**4,
}
_NAME_KEYS: frozenset[str] = frozenset({"experiment_name", "name"})
_ERROR_STOP_NOTE: str = (
    "Not finished because the run stopped on an unexpected error."
)


class SetupError(Exception):
    """A problem that stops the whole run before anything is sent.

    The message always says what the user should do about it.
    """


# ---------------------------------------------------------------------------
# Output layout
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
        """Directory that earlier reports are moved into."""
        return self.root / "history"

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

    Args:
        sheet: The input sheet.

    Returns:
        ``./webin-runs/<sheet stem>`` under the current directory.
    """
    return Path.cwd() / "webin-runs" / sheet.stem


def archive_previous(layout: OutputLayout, when: datetime) -> Path | None:
    """Move an earlier run's reports out of the way.

    ``results.tsv`` and ``report.md`` may hold the only local record of
    real accessions, so they are never overwritten: they are moved into
    ``history/<timestamp>/`` instead.

    Args:
        layout: The output layout.
        when: Time used to name the history directory.

    Returns:
        The directory the files were moved to, or None if there was
        nothing to move.
    """
    existing = [p for p in (layout.results, layout.report) if p.exists()]
    if not existing:
        return None
    stamp = when.strftime("%Y%m%d-%H%M%S")
    target = layout.history / stamp
    number = 1
    while target.exists():
        number += 1
        target = layout.history / f"{stamp}-{number}"
    target.mkdir(parents=True)
    for path in existing:
        path.replace(target / path.name)
    return target


# ---------------------------------------------------------------------------
# Step 1: read and check the sheet
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckedRow:
    """One sheet row after the offline checks.

    Attributes:
        number: 1-based row number in the sheet.
        name: The manifest ``NAME``, if it could be found.
        files: Data file paths as written in the sheet (empty if the
            row could not be parsed).
        problems: Everything wrong with the row; empty if it passed.
        read: The parsed row, if parsing succeeded.
        manifest: The written manifest, only for rows that passed.
    """

    number: int
    name: str | None
    files: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()
    read: ReadRow | None = None
    manifest: Path | None = None

    @property
    def ok(self) -> bool:
        """Whether the row passed every local check."""
        return not self.problems

    @property
    def alias(self) -> str:
        """The name used in results: the NAME, or ``row <n>``."""
        return self.name or f"row {self.number}"

    def failure(self, environment: Environment | None) -> TaskResult:
        """Make the ``PREFLIGHT_FAILED`` result of a failed row.

        Args:
            environment: The service of the run, if any.

        Returns:
            A result listing the row's problems.
        """
        return TaskResult(
            object_type=OBJECT_TYPE,
            alias=self.alias,
            status=Status.PREFLIGHT_FAILED,
            errors=list(self.problems),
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
    sheet: Path, *, data_dir: Path | None = None, out: Path | None = None
) -> Prepared:
    """Read the sheet, check it offline and write the manifests.

    No network access and no Webin-CLI. Manifests are written only for
    rows that pass every check.

    Args:
        sheet: The input sheet.
        data_dir: Directory data file paths are relative to; defaults
            to the sheet's directory.
        out: Output directory; defaults to :func:`default_out_dir`.

    Returns:
        The checked rows and where things are.

    Raises:
        SetupError: If the data directory is missing, the sheet cannot
            be read, it has unknown columns, or the output directory
            cannot be written.
    """
    sheet = sheet.resolve()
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
    root = default_out_dir(sheet) if out is None else out
    layout = OutputLayout(root.resolve())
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
    rows: list[CheckedRow] = []
    for raw in table.rows:
        read = parsed.get(raw.number)
        if read is None:
            rows.append(
                CheckedRow(
                    number=raw.number,
                    name=_raw_name(raw.values),
                    problems=tuple(bad.get(raw.number, ())),
                )
            )
            continue
        row_problems = tuple(problems.get(raw.number, ()))
        manifest = None
        if not row_problems:
            manifest = _write(read, layout)
        rows.append(
            CheckedRow(
                number=raw.number,
                name=read.name,
                files=tuple(file.path for file in read.files),
                problems=row_problems,
                read=read,
                manifest=manifest,
            )
        )
    return Prepared(
        sheet=sheet, data_dir=data_dir, layout=layout, rows=tuple(rows)
    )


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
        present and usable on one line.
    """
    for header, value in values.items():
        key = re.sub(r"[\s_]+", "_", header.strip().lower())
        text = value.strip()
        if key in _NAME_KEYS and text and not re.search(r"[\t\r\n]", text):
            return text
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
        decided: Results already known before running, keyed by row
            number: ``PREFLIGHT_FAILED`` and ``SKIPPED`` rows.
        to_run: Rows to send to Webin-CLI, in sheet order.
    """

    prepared: Prepared
    mode: Mode
    environment: Environment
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


def plan_run(
    prepared: Prepared,
    mode: Mode,
    environment: Environment,
    *,
    resume: bool = False,
) -> RunPlan:
    """Decide which rows to run.

    With ``resume``, a row whose name was already done on the same
    service in the earlier ``results.tsv`` is skipped even if its data
    files have gone since, as long as its name is unique in the sheet.

    Args:
        prepared: The checked sheet.
        mode: Validate or submit.
        environment: The submission service.
        resume: Skip rows done in the earlier run in the same output
            directory.

    Returns:
        The plan.

    Raises:
        SetupError: If ``resume`` is set and the earlier ledger cannot
            be read.
    """
    previous: dict[tuple[str, str], TaskResult] = {}
    if resume:
        try:
            previous = read_ledger(prepared.layout.results)
        except LedgerError as exc:
            raise SetupError(
                f"{exc} Cannot resume; move the file away or run without "
                "--resume."
            ) from exc
    clashes = _name_counts(prepared.rows)
    decided: dict[int, TaskResult] = {}
    to_run: list[CheckedRow] = []
    for row in prepared.rows:
        earlier = (
            previous.get((OBJECT_TYPE, row.name))
            if row.read is not None and row.name is not None
            else None
        )
        if (
            earlier is not None
            and row.name is not None
            and clashes[safe_name(row.name).lower()] == 1
            and is_done(earlier, mode, environment)
        ):
            decided[row.number] = dataclasses.replace(
                carry_forward(earlier), row=row.number
            )
        elif not row.ok:
            decided[row.number] = row.failure(environment)
        else:
            to_run.append(row)
    return RunPlan(
        prepared=prepared,
        mode=mode,
        environment=environment,
        decided=decided,
        to_run=tuple(to_run),
    )


def _name_counts(rows: tuple[CheckedRow, ...]) -> dict[str, int]:
    """Count parsed rows per name as saved on disk.

    Args:
        rows: The checked rows.

    Returns:
        Number of rows per lower-case safe name.
    """
    counts: dict[str, int] = {}
    for row in rows:
        if row.read is not None and row.name is not None:
            key = safe_name(row.name).lower()
            counts[key] = counts.get(key, 0) + 1
    return counts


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
        archived: Where earlier reports were moved, if anywhere.
    """

    info: RunInfo
    results: tuple[TaskResult, ...]
    summary: Summary
    ledger: Path
    report: Path
    archived: Path | None


def execute(
    plan: RunPlan,
    settings: WebinCliSettings | None,
    *,
    jobs: int = 4,
    retries: int = 1,
    backend_version: str | None = None,
    tool_version: str = __version__,
    on_archive: Callable[[Path], None] | None = None,
    on_start: Callable[[ReadTask], None] | None = None,
    on_result: Callable[[TaskResult], None] | None = None,
) -> RunOutcome:
    """Run the planned rows and write the ledger and report.

    Callbacks run on the calling thread. If ``on_result`` raises, the
    run is cancelled as described in
    :func:`~ena_bulk_webincli.core.engine.run_tasks`.

    Args:
        plan: The plan from :func:`plan_run`.
        settings: Webin-CLI settings for ``plan.environment``; may be
            None only when there is nothing to run.
        jobs: Maximum number of rows run at once.
        retries: Extra attempts for a row that failed in a way worth
            retrying.
        backend_version: Webin-CLI version, for the report.
        tool_version: This tool's version, for the report.
        on_archive: Called with the history directory if earlier
            reports were moved there.
        on_start: Called with each task as it starts.
        on_result: Called with each row's final result.

    Returns:
        The results and where they were written.

    Raises:
        ValueError: If ``settings`` is missing or for another service.
    """
    if plan.to_run and settings is None:
        raise ValueError("settings are required when rows are to be run.")
    if settings is not None and settings.environment != plan.environment:
        raise ValueError("settings are for a different service.")
    layout = plan.prepared.layout
    started = datetime.now().astimezone()
    clock = time.monotonic()
    archived = archive_previous(layout, started)
    if archived is not None and on_archive is not None:
        on_archive(archived)
    known: dict[int, TaskResult] = dict(plan.decided)
    order = [row.number for row in plan.prepared.rows]
    numbers = {row.name: row.number for row in plan.to_run}

    def snapshot() -> list[TaskResult]:
        """Return the known results in sheet order."""
        return [known[number] for number in order if number in known]

    def record(result: TaskResult) -> TaskResult:
        """Stamp a result with its service and row and remember it."""
        row = result.row if result.row is not None else numbers[result.alias]
        stamped = dataclasses.replace(
            result, environment=plan.environment, row=row
        )
        known[row] = stamped
        return stamped

    def handle(result: TaskResult) -> None:
        """Record a finished row, save the ledger, tell the caller."""
        stamped = record(result)
        with contextlib.suppress(OSError):
            write_ledger(layout.results, snapshot())
        if on_result is not None:
            on_result(stamped)

    def started_task(task: Task) -> None:
        """Pass a started task on to the caller."""
        if on_start is not None and isinstance(task, ReadTask):
            on_start(task)

    write_ledger(layout.results, snapshot())
    tasks = (
        [_task(plan, settings, row) for row in plan.to_run]
        if settings is not None
        else []
    )
    try:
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
        info = _info(
            plan, started, time.monotonic() - clock, jobs, tool_version
        )
        info = dataclasses.replace(
            info, backend_version=backend_version, interrupted=True
        )
        with contextlib.suppress(Exception):
            write_ledger(layout.results, snapshot())
            write_report(layout.report, info, snapshot())
        raise
    for result in run.results:
        if result.row is None or result.row not in known:
            record(result)
    info = dataclasses.replace(
        _info(plan, started, run.wall_time, jobs, tool_version),
        backend_version=backend_version,
        interrupted=run.interrupted,
    )
    results = snapshot()
    write_ledger(layout.results, results)
    write_report(layout.report, info, results)
    return RunOutcome(
        info=info,
        results=tuple(results),
        summary=summarise(results, info.wall_time),
        ledger=layout.results,
        report=layout.report,
        archived=archived,
    )


def _task(
    plan: RunPlan, settings: WebinCliSettings, row: CheckedRow
) -> ReadTask:
    """Build the task for one row.

    Args:
        plan: The run plan.
        settings: Webin-CLI settings.
        row: A row that passed the local checks.

    Returns:
        The task, with its own Webin-CLI output directory and log.
    """
    if row.name is None or row.manifest is None:  # pragma: no cover
        raise ValueError(f"row {row.number} is not ready to run.")
    layout = plan.prepared.layout
    return ReadTask(
        settings,
        plan.mode,
        alias=row.name,
        row=row.number,
        manifest=row.manifest,
        input_dir=plan.prepared.data_dir,
        output_dir=layout.webin_dir(plan.environment, row.name),
        log_path=layout.log(plan.environment, row.name),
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
