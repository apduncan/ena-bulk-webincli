"""Everything the command line shows, rendered with rich.

Two consoles are used. Live output (header, progress, one line per
finished row, warnings, prompts and errors) goes to standard error;
the final summary (tables, failures, where the reports are) goes to
standard output, so ``bulk-webincli validate sheet.tsv > summary.txt``
keeps just the outcome.

When the output is not a terminal (a log file, a pipe, a batch job)
rich writes plain text without colours or cursor movement, and no
progress bar is drawn: the per-row lines alone show progress. Values
from the sheet are always rendered as plain text, never as rich markup.
"""

import getpass
import re
import shlex
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from rich.console import Console, Group
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
    TransferSpeedColumn,
)
from rich.prompt import Prompt
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from ena_bulk_webincli.backends.webin_cli import WebinCliTask
from ena_bulk_webincli.config import (
    PASSWORD_ENV,
    USERNAME_ENV,
    Credentials,
    Environment,
    Mode,
)
from ena_bulk_webincli.core.report import (
    format_duration,
    not_sent_now,
    not_sent_sentence,
)
from ena_bulk_webincli.core.task import Status, TaskResult
from ena_bulk_webincli.reads.workflow import (
    AccessionTable,
    Prepared,
    RunOutcome,
    RunPlan,
)
from ena_bulk_webincli.synth import SynthResult, SynthSample

STYLES: dict[Status, str] = {
    Status.SUBMITTED: "bold green",
    Status.VALIDATED: "green",
    Status.SKIPPED: "cyan",
    Status.FAILED: "bold red",
    Status.PREFLIGHT_FAILED: "red",
    Status.CANCELLED: "yellow",
}
"""Colour of each status."""

LABELS: dict[Status, str] = {
    Status.SUBMITTED: "Submitted",
    Status.VALIDATED: "Validated",
    Status.FAILED: "Failed",
    Status.PREFLIGHT_FAILED: "Failed local checks",
    Status.SKIPPED: "Skipped (done earlier)",
    Status.CANCELLED: "Cancelled",
}
"""Plain-language status names, in display order."""

MAX_FAILURES: int = 10
"""Most failed rows listed in the console; the report has all."""

MAX_ERRORS: int = 3
"""Most messages shown per failed row in the console."""

_STATUS_WIDTH = max(len(status.value) for status in Status)
_MISSING_SHOWN: int = 10
"""Rows without accessions named by :meth:`Ui.accession_report`."""
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CONTROL_NOT_NEWLINE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def clean(text: object, *, newlines: bool = False) -> str:
    """Make outside text safe to print on a terminal.

    Every string that comes from the sheet, the file system or
    Webin-CLI goes through here before it is shown, so that escape
    sequences or other control characters in it can never move the
    cursor, recolour the terminal or hide text.

    Args:
        text: Any value; converted with ``str``.
        newlines: Keep line breaks instead of replacing them.

    Returns:
        The text with each control character replaced by a space.
    """
    pattern = _CONTROL_NOT_NEWLINE if newlines else _CONTROL
    return pattern.sub(" ", str(text))


def _plain(text: object, style: str = "") -> Text:
    """Make a rich Text from outside text, never as markup.

    Args:
        text: Any value.
        style: Style of the whole text.

    Returns:
        The cleaned text.
    """
    return Text(clean(text), style=style)


def _first(messages: Sequence[str]) -> str:
    """Return the first message, or an empty string.

    Args:
        messages: Messages, most useful first.

    Returns:
        The first one on a single line, cleaned.
    """
    return " ".join(clean(messages[0]).split()) if messages else ""


def _service(environment: Environment) -> str:
    """Name a service for display.

    Args:
        environment: The service.

    Returns:
        E.g. ``"ENA TEST"``.
    """
    return f"ENA {environment.value.upper()}"


def result_line(result: TaskResult) -> Text:
    """Describe one finished row on a single line.

    Args:
        result: The row's result.

    Returns:
        Status, row, name, time and, for failures, the first error.
    """
    row = "-" if result.row is None else str(result.row)
    line = Text.assemble(
        (f"{result.status.value:<{_STATUS_WIDTH}}", STYLES[result.status]),
        f"  row {row:>3}  ",
        (clean(result.alias), "bold"),
    )
    if result.attempts:
        line.append(f"  {format_duration(result.duration)}", style="dim")
    if result.attempts > 1:
        line.append(f" ({result.attempts} attempts)", style="dim")
    if result.accessions:
        accessions = ", ".join(
            f"{kind} {acc}" for kind, acc in sorted(result.accessions.items())
        )
        line.append(f"  {clean(accessions)}")
    if not result.status.ok:
        message = _first(result.errors) or _first(result.notes)
        if message:
            line.append(f"  {message}", style=STYLES[result.status])
    for warning in result.warnings:
        line.append(f"\n  Attention: {_first([warning])}", "bold yellow")
    return line


class RunDisplay:
    """Live progress of a validate or submit run.

    Use as a context manager and wire :meth:`ready`, :meth:`started`
    and :meth:`finished` to the workflow's callbacks. :meth:`ready`
    says where earlier results were copied and lists the rows decided
    before running (failed local checks, skipped), then the progress
    bar starts.

    Args:
        console: Where to draw; normally standard error.
        plan: The run plan.
    """

    def __init__(self, console: Console, plan: RunPlan) -> None:
        """Set up the display; nothing is drawn until entered."""
        self.console = console
        self.plan = plan
        self.running: list[str] = []
        self._progress: Progress | None = None
        self._task: TaskID | None = None

    def __enter__(self) -> "RunDisplay":
        """Enter the display; nothing is shown until :meth:`ready`.

        Returns:
            This display.
        """
        return self

    def ready(self, archived: Path | None) -> None:
        """Show what is known before the first row starts.

        Args:
            archived: Where the previous results were copied, if
                anywhere.
        """
        if archived is not None:
            self.print(
                _plain(
                    f"Previous results.tsv and report.md copied to "
                    f"{archived}.",
                    "dim",
                )
            )
        for number in sorted(self.plan.decided):
            self.print(result_line(self.plan.decided[number]))
        total = len(self.plan.to_run)
        if total and self.console.is_terminal:
            self._progress = Progress(
                SpinnerColumn(),
                TextColumn("{task.description}", markup=False),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=self.console,
            )
            self._task = self._progress.add_task(self._describe(), total=total)
            self._progress.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop the progress bar, leaving the lines printed so far.

        Args:
            kind: Exception type, if any.
            value: Exception, if any.
            traceback: Traceback, if any.
        """
        if self._progress is not None:
            self._progress.stop()

    def print(self, line: Text) -> None:
        """Print a line above the progress bar.

        Args:
            line: The line.
        """
        self.console.print(line, soft_wrap=not self.console.is_terminal)

    def _describe(self) -> str:
        """Describe what is running.

        Returns:
            E.g. ``"running sample_1, sample_2"``.
        """
        if not self.running:
            return "waiting"
        shown = clean(", ".join(self.running[:3]))
        more = len(self.running) - 3
        return f"running {shown}" + (f" +{more}" if more > 0 else "")

    def _update(self, advance: int = 0) -> None:
        """Refresh the progress bar, if one is shown.

        Args:
            advance: Rows finished since the last update.
        """
        if self._progress is not None and self._task is not None:
            self._progress.update(
                self._task, advance=advance, description=self._describe()
            )

    def started(self, task: WebinCliTask) -> None:
        """Note that a row has started.

        Args:
            task: The started task.
        """
        self.running.append(task.alias)
        self._update()

    def finished(self, result: TaskResult) -> None:
        """Print a finished row and advance the bar.

        Args:
            result: The row's final result.
        """
        if result.alias in self.running:
            self.running.remove(result.alias)
        self.print(result_line(result))
        self._update(advance=1)


class DownloadDisplay:
    """Progress bar for downloading the Webin-CLI jar.

    Args:
        console: Where to draw; normally standard error.
    """

    def __init__(self, console: Console) -> None:
        """Set up the display; nothing is drawn until data arrives."""
        self.console = console
        self._progress: Progress | None = None
        self._task: TaskID | None = None

    def update(self, done: int, total: int | None) -> None:
        """Show download progress; matches ``fetch_jar``'s callback.

        Args:
            done: Bytes received so far.
            total: Expected size, if known.
        """
        if not self.console.is_terminal:
            return
        if self._progress is None:
            self._progress = Progress(
                TextColumn("Downloading Webin-CLI"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                console=self.console,
                transient=True,
            )
            self._task = self._progress.add_task("jar", total=total)
            self._progress.start()
        if self._task is not None:
            self._progress.update(self._task, completed=done, total=total)

    def close(self) -> None:
        """Remove the progress bar."""
        if self._progress is not None:
            self._progress.stop()


@dataclass(frozen=True)
class RunSetup:
    """What the header of a validate or submit run shows.

    Attributes:
        plan: The run plan.
        jobs: Parallel jobs.
        java_mem: Heap per Java process.
        tool_version: This tool's version.
        webin_cli_version: Version reported by the jar, if it ran.
        jar: The Webin-CLI jar, if needed.
    """

    plan: RunPlan
    jobs: int
    java_mem: str
    tool_version: str
    webin_cli_version: str | None
    jar: Path | None


class Ui:
    """The command line's view: every message and table goes here.

    Args:
        out: Console for the final summary; standard output if None.
        err: Console for live output and diagnostics; standard error
            if None.
    """

    def __init__(
        self, out: Console | None = None, err: Console | None = None
    ) -> None:
        """Create the consoles."""
        self.out = out or Console(highlight=False)
        self.err = err or Console(stderr=True, highlight=False)

    # -- messages ------------------------------------------------------

    def error(self, message: str) -> None:
        """Show an error that stops the command.

        Args:
            message: What went wrong and what to do; plain text.
        """
        self.err.print(
            Text.assemble(
                ("Error: ", "bold red"), clean(message, newlines=True)
            ),
            soft_wrap=True,
        )

    def warning(self, message: str) -> None:
        """Show a warning; the command carries on.

        Args:
            message: Plain text.
        """
        self.err.print(
            Text.assemble(
                ("Warning: ", "bold yellow"), clean(message, newlines=True)
            ),
            soft_wrap=True,
        )

    def note(self, message: str) -> None:
        """Show an informational message.

        Args:
            message: Plain text.
        """
        self.err.print(_plain(message), soft_wrap=True)

    # -- credentials ---------------------------------------------------

    def prompt_credentials(self, username: str | None) -> Credentials:
        """Ask for the Webin account on the terminal.

        The password is read without echo and never displayed.

        Args:
            username: User name already known (from the environment),
                if any; it is then not asked for.

        Returns:
            The credentials; fields may be empty if the user entered
            nothing.
        """
        self.note(
            f"Webin credentials are not set in {USERNAME_ENV} and "
            f"{PASSWORD_ENV}; please enter them."
        )
        if not username:
            username = Prompt.ask("Webin username", console=self.err).strip()
        password = getpass.getpass("Webin password: ", stream=sys.stderr)
        return Credentials(username=username, password=password)

    # -- check -----------------------------------------------------------

    @contextmanager
    def prepare_progress(self) -> Iterator["_Prepared"]:
        """Show progress while the sheet is checked and manifests written.

        On a terminal this is a bar that disappears when done; otherwise
        one line saying how many rows are being read, so that a slow
        drive does not look like a hang.

        Yields:
            A callback to pass as ``on_progress`` to ``prepare``.
        """
        if not self.err.is_terminal:
            yield _Prepared(None, None, self.err)
            return
        with Progress(
            SpinnerColumn(),
            TextColumn("Checking the sheet and data files"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=self.err,
            transient=True,
        ) as progress:
            yield _Prepared(
                progress, progress.add_task("prepare", total=None), self.err
            )

    def check_report(self, prepared: Prepared) -> None:
        """Show the outcome of ``check`` for every row.

        Args:
            prepared: The checked sheet.
        """
        table = Table(title=_plain(f"Local checks of {prepared.sheet.name}"))
        table.add_column("Row", justify="right", overflow="fold")
        table.add_column("Name", overflow="fold")
        table.add_column("Files", overflow="fold")
        table.add_column("Result", overflow="fold")
        for row in prepared.rows:
            result = (
                Text("OK", style="green")
                if row.ok
                else Text("\n".join(map(clean, row.problems)), style="red")
            )
            table.add_row(
                str(row.number),
                _plain(row.alias),
                Text("\n".join(map(clean, row.files)) or "-"),
                result,
            )
        self.out.print(table)
        passed = sum(1 for row in prepared.rows if row.ok)
        total = len(prepared.rows)
        style = "bold green" if passed == total else "bold red"
        self.out.print(
            Text(f"{passed} of {total} rows passed the local checks.", style)
        )
        if passed:
            self.out.print(
                _plain(f"Manifests written to {prepared.layout.manifests}"),
                soft_wrap=True,
            )
        if passed < total:
            self.out.print(
                "Fix the rows above in the sheet, then run check again. "
                "Nothing was sent to ENA.",
                soft_wrap=True,
            )

    def accession_report(self, table: AccessionTable) -> None:
        """Say what the accession table holds and where it is.

        Args:
            table: The table just written.
        """
        done = table.total - len(table.missing)
        service = _service(table.environment)
        style = "bold yellow" if table.missing else "bold green"
        self.out.print(
            Text(
                f"{done} of {table.total} rows have {service} accessions.",
                style,
            )
        )
        if table.missing:
            shown = table.missing[:_MISSING_SHOWN]
            names = ", ".join(
                f"row {row} ({clean(name)})" for row, name in shown
            )
            more = len(table.missing) - len(shown)
            if more:
                names += f" and {more} more"
            self.out.print(
                _plain(
                    f"No submission to {service} is recorded for: {names}. "
                    "Their accession cells are empty."
                ),
                soft_wrap=True,
            )
        self.out.print(_plain(f"Table: {table.path}"), soft_wrap=True)

    # -- validate / submit ---------------------------------------------

    def header(self, setup: RunSetup) -> None:
        """Show what is about to happen.

        A production submission gets an unmistakable red banner.

        Args:
            setup: The run setup.
        """
        plan = setup.plan
        production = plan.environment is Environment.PRODUCTION
        submit = plan.mode is Mode.SUBMIT
        if submit and production:
            self.err.print(
                Panel(
                    Text(
                        "SUBMITTING TO THE ENA PRODUCTION SERVICE\n"
                        "Accessions will be real and permanent.",
                        justify="center",
                        style="bold white on red",
                    ),
                    style="bold red",
                )
            )
        elif submit:
            self.err.print(
                Text(
                    "Submitting to the ENA TEST service: nothing will be "
                    "kept by ENA.",
                    style="bold cyan",
                )
            )
        elif production:
            self.err.print(
                Text(
                    "Validation only: nothing is submitted. It uses the "
                    "PRODUCTION service unless --test is given, because "
                    "studies and samples are registered separately on "
                    "each service.",
                ),
                soft_wrap=True,
            )
        else:
            self.err.print(
                Text(
                    "Validation only, against the ENA TEST service: "
                    "nothing is submitted."
                )
            )
        rows = len(plan.prepared.rows)
        details = Table.grid(padding=(0, 2))
        details.add_column(style="bold")
        details.add_column(overflow="fold")
        service = _service(plan.environment)
        details.add_row(
            "Command",
            Text(
                f"{plan.mode.value} on {service}",
                style="bold red" if submit and production else "bold",
            ),
        )
        details.add_row("Sheet", _plain(plan.prepared.sheet))
        details.add_row("Data", _plain(plan.prepared.data_dir))
        root = plan.prepared.layout.root
        if plan.record_exists:
            record = (
                f"Continuing the record in {root}: "
                f"{plan.submitted_before} rows already submitted to {service}"
            )
        else:
            record = f"Starting a new record in {root}"
        details.add_row("Record", _plain(record))
        breakdown = [f"{len(plan.to_run)} to run"]
        for status, label in (
            (Status.SKIPPED, "already done"),
            (Status.PREFLIGHT_FAILED, "failed local checks"),
        ):
            if plan.count(status):
                breakdown.append(f"{plan.count(status)} {label}")
        details.add_row(
            "Rows", Text(f"{rows} ({', '.join(breakdown).lower()})")
        )
        details.add_row(
            "Jobs",
            _plain(f"{setup.jobs} at once, Java heap {setup.java_mem} each"),
        )
        if setup.jar is None:
            webin = "not needed"
        else:
            webin = setup.webin_cli_version or "unknown"
        details.add_row(
            "Versions",
            _plain(f"bulk-webincli {setup.tool_version}, Webin-CLI {webin}"),
        )
        self.err.print(details)
        self.err.print()

    def run_display(self, plan: RunPlan) -> RunDisplay:
        """Create the live display for a run.

        Args:
            plan: The run plan.

        Returns:
            A context manager showing progress on standard error.
        """
        return RunDisplay(self.err, plan)

    def summary(self, outcome: RunOutcome, stopped_by: str | None) -> None:
        """Show the outcome of a run.

        Args:
            outcome: What the run did.
            stopped_by: Name of the signal that interrupted the run,
                e.g. ``"Ctrl-C"``, if it was interrupted.
        """
        info = outcome.info
        summary = outcome.summary
        succeeded = sum(n for s, n in summary.counts.items() if s.ok)
        verb = "submitted" if info.command == Mode.SUBMIT.value else "valid"
        title = (
            f"{_service(info.environment)} {info.command}: "
            f"{succeeded} of {summary.total} rows {verb}"
        )
        style = "green" if summary.ok and not info.interrupted else "red"
        self.out.print(Rule(Text(title, style=f"bold {style}")))
        if info.interrupted:
            how = f" by {stopped_by}" if stopped_by else ""
            self.out.print(
                Text(
                    f"The run was interrupted{how}; unfinished rows are "
                    "marked CANCELLED.",
                    style="bold yellow",
                ),
                soft_wrap=True,
            )
        counts = Table(show_header=True, box=None, padding=(0, 2))
        counts.add_column("Outcome", overflow="fold")
        counts.add_column("Rows", justify="right", overflow="fold")
        for status, label in LABELS.items():
            if summary.counts[status]:
                counts.add_row(
                    Text(label, style=STYLES[status]),
                    str(summary.counts[status]),
                )
        counts.add_row(Text("Total", style="bold"), str(summary.total))
        self.out.print(counts)
        not_sent = not_sent_now(outcome.results)
        if not_sent:
            self.out.print(
                Text(not_sent_sentence(not_sent), style="bold yellow"),
                soft_wrap=True,
            )
        self.out.print(Text(_timing(outcome)))
        self._failures(outcome.results)
        self._attention(outcome.results)
        self.out.print(_plain(f"Report:  {outcome.report}"), soft_wrap=True)
        self.out.print(_plain(f"Results: {outcome.ledger}"), soft_wrap=True)
        hint = _hint(outcome)
        if hint:
            self.out.print(Text(hint, style="bold"), soft_wrap=True)
        table_hint = _accessions_hint(outcome)
        if table_hint:
            self.out.print(_plain(table_hint), soft_wrap=True)

    def _failures(self, results: Sequence[TaskResult]) -> None:
        """List failed and cancelled rows with their first errors.

        Args:
            results: All results of the run.
        """
        failed = [r for r in results if not r.status.ok]
        if not failed:
            return
        parts: list[Text] = []
        for result in failed[:MAX_FAILURES]:
            parts.append(
                Text.assemble(
                    (f"row {result.row}  ", "bold"),
                    (clean(result.alias), "bold"),
                    "  ",
                    (LABELS[result.status], STYLES[result.status]),
                )
            )
            messages = result.errors or result.notes
            for message in messages[:MAX_ERRORS]:
                parts.append(Text(f"  - {_first([message])}"))
            if len(messages) > MAX_ERRORS:
                more = len(messages) - MAX_ERRORS
                parts.append(Text(f"  ... {more} more in report.md"))
        if len(failed) > MAX_FAILURES:
            more = len(failed) - MAX_FAILURES
            parts.append(Text(f"... and {more} more rows; see report.md"))
        self.out.print(
            Panel(
                Group(*parts),
                title=f"Rows not done ({len(failed)})",
                title_align="left",
                border_style="red",
            )
        )

    def _attention(self, results: Sequence[TaskResult]) -> None:
        """List warnings on rows that otherwise succeeded.

        Args:
            results: All results of the run.
        """
        parts = [
            Text.assemble(
                (f"row {result.row}  ", "bold"),
                (clean(result.alias), "bold"),
                f"  {_first([warning])}",
            )
            for result in results
            for warning in result.warnings
        ]
        if parts:
            self.out.print(
                Panel(
                    Group(*parts),
                    title=f"Needs your attention ({len(parts)})",
                    title_align="left",
                    border_style="yellow",
                )
            )

    def accessions(self, outcome: RunOutcome) -> None:
        """Print every accession obtained in this run, for safe keeping.

        Used when ``results.tsv`` could not be written.

        Args:
            outcome: What the run did.
        """
        submitted = [
            r for r in outcome.results if r.status is Status.SUBMITTED
        ]
        self.out.print(
            Text(
                "Accessions assigned in this run (keep this output):",
                style="bold",
            )
        )
        for result in submitted:
            accessions = ", ".join(
                f"{kind}={accession}"
                for kind, accession in sorted(result.accessions.items())
            )
            self.out.print(
                _plain(f"row {result.row}  {result.alias}  {accessions}"),
                soft_wrap=True,
            )
        if not submitted:
            self.out.print(Text("(none)"))

    # -- synth -----------------------------------------------------------

    @contextmanager
    def synth_progress(self, samples: int) -> Iterator["_Advance"]:
        """Show progress while synthetic samples are generated.

        Args:
            samples: Number of samples to generate.

        Yields:
            A callback to pass as ``on_sample``.
        """
        if not self.err.is_terminal:
            yield _Advance(None, None, self.err)
            return
        with Progress(
            SpinnerColumn(),
            TextColumn("Generating samples"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=self.err,
            transient=True,
        ) as progress:
            yield _Advance(
                progress, progress.add_task("synth", total=samples), self.err
            )

    def synth_report(self, result: SynthResult, placeholders: bool) -> None:
        """Show the generated files and the sheet.

        Args:
            result: What was generated.
            placeholders: Whether the sheet has placeholder accessions.
        """
        table = Table(title="Synthetic reads")
        table.add_column("Sample", overflow="fold")
        table.add_column("Files", overflow="fold")
        table.add_column("Reads", justify="right", overflow="fold")
        table.add_column("Size", justify="right", overflow="fold")
        for sample in result.samples:
            table.add_row(
                _plain(sample.name),
                Text("\n".join(clean(path.name) for path in sample.files)),
                f"{sample.reads:,}",
                "\n".join(_megabytes(size) for size in sample.bytes),
            )
        self.out.print(table)
        self.out.print(_plain(f"Sheet: {result.sheet}"), soft_wrap=True)
        if placeholders:
            self.warning(
                "the sheet uses placeholder study/sample accessions, so it "
                "only works with `bulk-webincli check`. To validate or "
                "submit it, generate it again with --study and --sample "
                "set to accessions registered on the ENA TEST service."
            )

    # -- fetch-jar -------------------------------------------------------

    def download_display(self) -> DownloadDisplay:
        """Create the progress display for ``fetch-jar``.

        Returns:
            A display whose ``update`` matches ``fetch_jar``'s
            ``on_progress``.
        """
        return DownloadDisplay(self.err)

    def jar_ready(self, path: Path, version: str) -> None:
        """Say where the jar is.

        Args:
            path: The jar.
            version: Its Webin-CLI version.
        """
        self.out.print(
            _plain(f"Webin-CLI {version} is ready: {path}"), soft_wrap=True
        )


class _Advance:
    """Callback advancing the synth progress bar.

    Args:
        progress: The progress display, or None when not a terminal.
        task: The progress task, or None.
        console: Where to print a line per sample without a bar.
    """

    def __init__(
        self, progress: Progress | None, task: TaskID | None, console: Console
    ) -> None:
        """Remember where to report progress."""
        self.progress = progress
        self.task = task
        self.console = console

    def __call__(self, sample: SynthSample) -> None:
        """Record one finished sample.

        Args:
            sample: The sample just written.
        """
        if self.progress is not None and self.task is not None:
            self.progress.advance(self.task)
        else:
            self.console.print(_plain(f"Generated {sample.name}"))


class _Prepared:
    """Callback showing the progress of ``prepare``.

    Args:
        progress: The progress display, or None when not a terminal.
        task: The progress task, or None.
        console: Where to print a line without a bar.
    """

    def __init__(
        self, progress: Progress | None, task: TaskID | None, console: Console
    ) -> None:
        """Remember where to report progress."""
        self.progress = progress
        self.task = task
        self.console = console

    def __call__(self, done: int, total: int) -> None:
        """Record that some rows are ready.

        Args:
            done: Rows with a manifest and fingerprint so far.
            total: Rows that passed the local checks.
        """
        if self.progress is not None and self.task is not None:
            self.progress.update(self.task, completed=done, total=total)
        elif done == 0 and total:
            rows = "1 row" if total == 1 else f"{total} rows"
            self.console.print(_plain(f"Reading the data files of {rows} ..."))


def _hint(outcome: RunOutcome) -> str | None:
    """Suggest what to do next after a run.

    Rows with warnings come first: where ENA's state is unknown, running
    the command again could submit a row twice, so the user is sent to
    the Webin portal before anything else.

    Args:
        outcome: What the run did.

    Returns:
        One or two sentences, or None when there is nothing to add.
    """
    results = outcome.results
    statuses = {result.status for result in results}
    unknown = any(r.warnings and not r.status.ok for r in results)
    parts: list[str] = []
    if unknown:
        parts.append(
            "First check the rows under 'Needs your attention' in the "
            "Webin portal: their outcome at ENA is unknown, and running "
            "the command again before that could submit them twice."
        )
    elif any(r.warnings for r in results):
        parts.append("Read the rows under 'Needs your attention' first.")
    if outcome.info.interrupted or Status.CANCELLED in statuses:
        parts.append(
            "Then run the same command again to carry on: rows already "
            "done are skipped."
            if unknown
            else "Run the same command again to carry on: rows already "
            "done are skipped."
        )
    elif unknown and not any(
        not r.status.ok and not r.warnings for r in results
    ):
        pass
    elif Status.FAILED in statuses or Status.PREFLIGHT_FAILED in statuses:
        parts.append(
            "Then fix the other rows and run the same command again: rows "
            "already done are skipped."
            if unknown
            else "Fix the rows above, then run the same command again: "
            "rows already done are skipped."
        )
    return " ".join(parts) or None


def _accessions_hint(outcome: RunOutcome) -> str | None:
    """Suggest the accession table once a submit run is complete.

    Args:
        outcome: What the run did.

    Returns:
        The suggestion, or None unless this was a finished ``submit``
        whose rows are all submitted or skipped.
    """
    info = outcome.info
    done = {Status.SUBMITTED, Status.SKIPPED}
    if (
        info.command != Mode.SUBMIT.value
        or info.interrupted
        or not outcome.results
        or any(result.status not in done for result in outcome.results)
    ):
        return None
    test = " --test" if info.environment is Environment.TEST else ""
    return (
        "Every row is submitted. For a copy of the sheet with the "
        f"accessions added, run: bulk-webincli accessions{test} "
        f"{shlex.quote(str(info.sheet))} (add the same --out if you "
        "gave one)."
    )


def _megabytes(size: int) -> str:
    """Format a file size in decimal units, as ``--size-mb`` is.

    Args:
        size: Bytes.

    Returns:
        E.g. ``"90.0 MB"`` or ``"12.3 kB"`` (1 MB = 1,000,000 bytes).
    """
    if size >= 1_000_000:
        return f"{size / 1_000_000:.1f} MB"
    return f"{size / 1000:.1f} kB"


def _timing(outcome: RunOutcome) -> str:
    """Describe how long the run took and what parallelism gained.

    The speed-up is only mentioned when at least two rows really ran
    and running them in parallel helped.

    Args:
        outcome: What the run did.

    Returns:
        One sentence.
    """
    summary = outcome.summary
    jobs = outcome.info.jobs
    text = (
        f"Took {format_duration(summary.wall_time)} with "
        f"{jobs} {'job' if jobs == 1 else 'jobs'}"
    )
    ran = sum(1 for result in outcome.results if result.attempts > 0)
    if ran >= 2 and summary.speedup is not None and summary.speedup > 1.0:
        text += (
            f", about {summary.speedup:.1f}x faster than running one at a time"
        )
    return text + "."
