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

from ena_bulk_webincli.config import (
    PASSWORD_ENV,
    USERNAME_ENV,
    Credentials,
    Environment,
    Mode,
)
from ena_bulk_webincli.core.report import format_duration
from ena_bulk_webincli.core.task import Status, TaskResult
from ena_bulk_webincli.reads.task import ReadTask
from ena_bulk_webincli.reads.workflow import (
    Prepared,
    RunOutcome,
    RunPlan,
    format_bytes,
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


def _first(messages: Sequence[str]) -> str:
    """Return the first message, or an empty string.

    Args:
        messages: Messages, most useful first.

    Returns:
        The first one on a single line.
    """
    return " ".join(messages[0].split()) if messages else ""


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
        (result.alias, "bold"),
    )
    if result.attempts:
        line.append(f"  {format_duration(result.duration)}", style="dim")
    if result.attempts > 1:
        line.append(f" ({result.attempts} attempts)", style="dim")
    if result.accessions:
        accessions = ", ".join(
            f"{kind} {acc}" for kind, acc in sorted(result.accessions.items())
        )
        line.append(f"  {accessions}")
    if not result.status.ok:
        message = _first(result.errors) or _first(result.notes)
        if message:
            line.append(f"  {message}", style=STYLES[result.status])
    return line


class RunDisplay:
    """Live progress of a validate or submit run.

    Use as a context manager. Rows decided before running (failed
    local checks, skipped) are listed on entry. Then :meth:`started`
    and :meth:`finished` are wired to the workflow's callbacks.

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
        """List the decided rows and start the progress bar.

        Returns:
            This display.
        """
        for number in sorted(self.plan.decided):
            self.print(result_line(self.plan.decided[number]))
        total = len(self.plan.to_run)
        if total and self.console.is_terminal:
            self._progress = Progress(
                SpinnerColumn(),
                TextColumn("{task.description}"),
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
        if self.console.is_terminal:
            self.console.print(line, no_wrap=True, overflow="ellipsis")
        else:
            self.console.print(line, soft_wrap=True)

    def _describe(self) -> str:
        """Describe what is running.

        Returns:
            E.g. ``"running sample_1, sample_2"``.
        """
        if not self.running:
            return "waiting"
        shown = ", ".join(self.running[:3])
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

    def started(self, task: ReadTask) -> None:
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
            Text.assemble(("Error: ", "bold red"), message), soft_wrap=True
        )

    def warning(self, message: str) -> None:
        """Show a warning; the command carries on.

        Args:
            message: Plain text.
        """
        self.err.print(
            Text.assemble(("Warning: ", "bold yellow"), message),
            soft_wrap=True,
        )

    def note(self, message: str) -> None:
        """Show an informational message.

        Args:
            message: Plain text.
        """
        self.err.print(Text(message), soft_wrap=True)

    def archived(self, directory: Path) -> None:
        """Say that earlier reports were moved aside.

        Args:
            directory: Where they were moved.
        """
        self.note(
            f"Earlier results.tsv/report.md moved to {directory} "
            "(kept, not overwritten)."
        )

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

    def check_report(self, prepared: Prepared) -> None:
        """Show the outcome of ``check`` for every row.

        Args:
            prepared: The checked sheet.
        """
        table = Table(title=f"Local checks of {prepared.sheet.name}")
        table.add_column("Row", justify="right")
        table.add_column("Name")
        table.add_column("Files")
        table.add_column("Result")
        for row in prepared.rows:
            result = (
                Text("OK", style="green")
                if row.ok
                else Text("\n".join(row.problems), style="red")
            )
            table.add_row(
                str(row.number),
                Text(row.name or "-"),
                Text("\n".join(row.files) or "-"),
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
                Text(f"Manifests written to {prepared.layout.manifests}"),
                soft_wrap=True,
            )
        if passed < total:
            self.out.print(
                "Fix the rows above in the sheet, then run check again. "
                "Nothing was sent to ENA.",
                soft_wrap=True,
            )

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
        rows = len(plan.prepared.rows)
        details = Table.grid(padding=(0, 2))
        details.add_column(style="bold")
        details.add_column(overflow="fold")
        service = _service(plan.environment)
        details.add_row(
            "Command",
            Text(
                f"{plan.mode.value} on {service}",
                style="bold red" if production else "bold",
            ),
        )
        details.add_row("Sheet", Text(str(plan.prepared.sheet)))
        details.add_row("Data", Text(str(plan.prepared.data_dir)))
        details.add_row("Output", Text(str(plan.prepared.layout.root)))
        breakdown = [f"{len(plan.to_run)} to run"]
        for status in (Status.PREFLIGHT_FAILED, Status.SKIPPED):
            if plan.count(status):
                breakdown.append(f"{plan.count(status)} {LABELS[status]}")
        details.add_row("Rows", f"{rows} ({', '.join(breakdown).lower()})")
        details.add_row(
            "Jobs", f"{setup.jobs} at once, Java heap {setup.java_mem} each"
        )
        if setup.jar is None:
            webin = "not needed"
        else:
            webin = setup.webin_cli_version or "unknown"
        details.add_row(
            "Versions",
            f"bulk-webincli {setup.tool_version}, Webin-CLI {webin}",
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
        counts.add_column("Outcome")
        counts.add_column("Rows", justify="right")
        for status, label in LABELS.items():
            if summary.counts[status]:
                counts.add_row(
                    Text(label, style=STYLES[status]),
                    str(summary.counts[status]),
                )
        counts.add_row(Text("Total", style="bold"), str(summary.total))
        self.out.print(counts)
        speedup = (
            "n/a" if summary.speedup is None else f"{summary.speedup:.1f}x"
        )
        self.out.print(
            f"Wall time {format_duration(summary.wall_time)}, summed row "
            f"time {format_duration(summary.task_time)}, speed-up "
            f"{speedup} with {info.jobs} jobs."
        )
        self._failures(outcome.results)
        self.out.print(Text(f"Report:  {outcome.report}"), soft_wrap=True)
        self.out.print(Text(f"Results: {outcome.ledger}"), soft_wrap=True)
        hint = _hint(outcome)
        if hint:
            self.out.print(Text(hint, style="bold"), soft_wrap=True)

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
                    (result.alias, "bold"),
                    "  ",
                    (LABELS[result.status], STYLES[result.status]),
                )
            )
            messages = result.errors or result.notes
            for message in messages[:MAX_ERRORS]:
                parts.append(Text(f"  - {' '.join(message.split())}"))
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
        table.add_column("Sample")
        table.add_column("Files")
        table.add_column("Reads", justify="right")
        table.add_column("Size", justify="right")
        for sample in result.samples:
            table.add_row(
                Text(sample.name),
                Text("\n".join(path.name for path in sample.files)),
                f"{sample.reads:,}",
                "\n".join(format_bytes(size) for size in sample.bytes),
            )
        self.out.print(table)
        self.out.print(Text(f"Sheet: {result.sheet}"), soft_wrap=True)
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
            Text(f"Webin-CLI {version} is ready: {path}"), soft_wrap=True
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
            self.console.print(Text(f"Generated {sample.name}"))


def _hint(outcome: RunOutcome) -> str | None:
    """Suggest the next command after a run.

    Args:
        outcome: What the run did.

    Returns:
        One sentence, or None when there is nothing to add.
    """
    statuses = {result.status for result in outcome.results}
    if outcome.info.interrupted or Status.CANCELLED in statuses:
        return "Run the same command with --resume to carry on."
    if Status.FAILED in statuses or Status.PREFLIGHT_FAILED in statuses:
        return (
            "Fix the rows above, then run the same command with --resume "
            "to send only the rows not done yet."
        )
    return None
