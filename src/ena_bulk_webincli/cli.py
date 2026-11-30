"""The ``bulk-webincli`` command line.

This module only parses arguments, checks the setup and wires the
pieces together: the work is done by
:mod:`ena_bulk_webincli.reads.workflow` and everything shown is drawn
by :mod:`ena_bulk_webincli.console`.

Exit codes: 0 every row succeeded; 1 some row did not, or the results
could not be saved; 2 usage or setup error (nothing was sent); 130, 143
or 129 when interrupted by Ctrl-C, SIGTERM or SIGHUP (after writing the
reports).
"""

import contextlib
import os
import signal
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Annotated

import typer

from ena_bulk_webincli import __version__
from ena_bulk_webincli.backends.ena_portal import experiment_runs
from ena_bulk_webincli.backends.webin_cli import (
    WEBIN_CLI_VERSION,
    WebinCliError,
    WebinCliSettings,
    check_java,
    fetch_jar,
    jar_version,
    resolve_jar,
)
from ena_bulk_webincli.config import (
    PASSWORD_ENV,
    USERNAME_ENV,
    Credentials,
    CredentialsError,
    Environment,
    Mode,
)
from ena_bulk_webincli.console import RunSetup, Ui
from ena_bulk_webincli.reads import workflow
from ena_bulk_webincli.reads.workflow import SetupError
from ena_bulk_webincli.synth import SynthConfig, generate, placeholders_used

JAVA: str = "java"
"""Java executable, found on ``PATH``."""

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
_SIGNAL_EXITS: dict[int, tuple[int, str]] = {
    signal.SIGINT: (130, "Ctrl-C"),
    signal.SIGTERM: (143, "SIGTERM"),
}
if hasattr(signal, "SIGHUP"):  # pragma: no branch - not on Windows
    _SIGNAL_EXITS[signal.SIGHUP] = (129, "SIGHUP")

ADVANCED = "Advanced"
"""Help panel for options most users never need."""

SETUP_PANEL = "Setup and testing"
"""Help panel for commands that are not part of a submission."""

app = typer.Typer(
    name="bulk-webincli",
    help=(
        "Validate and submit many read sets to ENA with Webin-CLI, one "
        "spreadsheet row per read set.\n\n"
        "Typical use: [bold]check[/] the sheet, [bold]validate[/] it, "
        "[bold]submit --test[/], then [bold]submit --production[/]. Run "
        "a command again at any time: rows already done are skipped, "
        "and results.tsv keeps every accession. "
        f"Credentials come from {USERNAME_ENV} and {PASSWORD_ENV}, or "
        "are asked for."
    ),
    no_args_is_help=True,
    rich_markup_mode="rich",
    add_completion=False,
    pretty_exceptions_show_locals=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)


# ---------------------------------------------------------------------------
# Options shared by several commands
# ---------------------------------------------------------------------------


def _java_mem(value: str) -> str:
    """Check ``--java-mem`` up front.

    Args:
        value: The option value.

    Returns:
        The value unchanged.

    Raises:
        typer.BadParameter: If it is not a size like ``1g``.
    """
    try:
        workflow.parse_memory(value)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    return value


Sheet = Annotated[
    Path,
    typer.Argument(
        help="Spreadsheet of reads: .tsv, .txt, .csv or .xlsx.",
        exists=True,
        dir_okay=False,
        readable=True,
        show_default=False,
    ),
]
DataDir = Annotated[
    Path | None,
    typer.Option(
        "--data-dir",
        help="Folder that the data file paths in the sheet are relative to.",
        show_default="the sheet's folder",
        exists=True,
        file_okay=False,
    ),
]
Out = Annotated[
    Path | None,
    typer.Option(
        "--out",
        "-o",
        help="Folder for manifests, logs, results.tsv and report.md.",
        show_default="webin-runs/<sheet name> next to the sheet",
        file_okay=False,
    ),
]
Jobs = Annotated[
    int,
    typer.Option(
        "--jobs", "-j", min=1, help="Rows run at the same time (1 or more)."
    ),
]
JavaMem = Annotated[
    str,
    typer.Option(
        "--java-mem",
        help="Maximum Java heap per row, e.g. 512m or 2g.",
        callback=_java_mem,
        rich_help_panel=ADVANCED,
    ),
]
CenterName = Annotated[
    str | None,
    typer.Option(
        "--center-name",
        help="Center name; for broker accounts only.",
        rich_help_panel=ADVANCED,
    ),
]
Ascp = Annotated[
    bool,
    typer.Option(
        "--ascp",
        help="Upload with Aspera (ascp must be installed).",
        rich_help_panel=ADVANCED,
    ),
]
Jar = Annotated[
    Path | None,
    typer.Option(
        "--jar",
        help="Webin-CLI jar to use instead of the one from fetch-jar.",
        show_default=False,
        dir_okay=False,
        rich_help_panel=ADVANCED,
    ),
]


Timeout = Annotated[
    float | None,
    typer.Option(
        "--timeout",
        metavar="MINUTES",
        min=0.1,
        help=(
            "Stop a row when its Webin-CLI has run this many minutes, "
            "upload included. Off unless given. For unattended runs "
            "only: a row stopped during submit may or may not have "
            "reached ENA, is never sent again automatically, and must "
            "be checked in the Webin portal; too short a limit also "
            "stops large uploads that were working."
        ),
        show_default=False,
        rich_help_panel=ADVANCED,
    ),
]
NewRecord = Annotated[
    bool,
    typer.Option(
        "--new-record",
        help=(
            "Start a new record in --out even though a folder next to it "
            "records submissions of rows with the same names."
        ),
        rich_help_panel=ADVANCED,
    ),
]


@dataclass(frozen=True)
class _RunOptions:
    """Options of ``validate`` and ``submit``, gathered for the run.

    Attributes:
        sheet: Input sheet.
        data_dir: Data folder, or None for the sheet's folder.
        out: Output folder, or None for the default.
        jobs: Parallel rows.
        java_mem: Heap per JVM.
        center_name: Optional center name.
        ascp: Use Aspera.
        jar: Explicit jar, or None.
        rerun: Validate again rows validated before.
        new_record: Submit into a new record despite a sibling record.
        timeout: Minutes after which a row is stopped; None for no
            limit.
    """

    sheet: Path
    data_dir: Path | None
    out: Path | None
    jobs: int
    java_mem: str
    center_name: str | None
    ascp: bool
    jar: Path | None
    rerun: bool = False
    new_record: bool = False
    timeout: float | None = None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _show_version(value: bool) -> None:
    """Print the version and exit, for ``--version``.

    Args:
        value: Whether ``--version`` was given.

    Raises:
        typer.Exit: Always, after printing, when ``value`` is set.
    """
    if value:
        typer.echo(
            f"bulk-webincli {__version__} "
            f"(made for Webin-CLI {WEBIN_CLI_VERSION})"
        )
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the version and exit.",
            callback=_show_version,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Validate and submit read sets to ENA in bulk."""


@app.command(
    epilog="Example: bulk-webincli check reads.tsv --data-dir fastq/",
)
def check(
    sheet: Sheet,
    data_dir: DataDir = None,
    out: Out = None,
) -> None:
    """Check the sheet offline and write manifests; sends nothing.

    Every row is checked (required columns, data files present and
    readable, unique names) and a manifest is written for each good
    row. No credentials, Java or network needed.
    """
    ui = Ui()
    try:
        with workflow.lock_output(workflow.output_dir(sheet, out)) as lock:
            if lock.warning is not None:
                ui.warning(lock.warning)
            with ui.prepare_progress() as on_progress:
                prepared = workflow.prepare(
                    sheet, data_dir=data_dir, out=out, on_progress=on_progress
                )
    except SetupError as exc:
        ui.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    ui.check_report(prepared)
    raise typer.Exit(EXIT_OK if prepared.ok else EXIT_FAILED)


@app.command(
    epilog="Example: bulk-webincli validate reads.tsv --test --jobs 8",
)
def validate(
    sheet: Sheet,
    test: Annotated[
        bool,
        typer.Option("--test", help="Validate against the ENA TEST service."),
    ] = False,
    rerun: Annotated[
        bool,
        typer.Option(
            "--rerun",
            help="Validate again rows that passed before and are unchanged.",
        ),
    ] = False,
    data_dir: DataDir = None,
    out: Out = None,
    jobs: Jobs = 4,
    java_mem: JavaMem = "1g",
    center_name: CenterName = None,
    ascp: Ascp = False,
    jar: Jar = None,
    timeout: Timeout = None,
) -> None:
    """Have ENA validate every row with Webin-CLI; submits nothing.

    Uses the PRODUCTION service unless --test is given (studies and
    samples are registered separately on each service). Rows already
    validated and unchanged, or already submitted, are skipped.
    """
    environment = Environment.TEST if test else Environment.PRODUCTION
    _run(
        Mode.VALIDATE,
        environment,
        _RunOptions(
            sheet,
            data_dir,
            out,
            jobs,
            java_mem,
            center_name,
            ascp,
            jar,
            rerun,
            timeout=timeout,
        ),
    )


@app.command(
    epilog="Example: bulk-webincli accessions reads.tsv",
)
def accessions(
    sheet: Sheet,
    test: Annotated[
        bool,
        typer.Option(
            "--test",
            help="List accessions from the ENA TEST service (temporary).",
        ),
    ] = False,
    out: Out = None,
    to: Annotated[
        Path | None,
        typer.Option(
            "--to",
            help="File to write (tab-separated).",
            show_default="<sheet name>_with_accessions.tsv next to the sheet",
            dir_okay=False,
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Replace the file if it exists."),
    ] = False,
) -> None:
    """Write the sheet again with experiment and run accessions added.

    Run it once every row is submitted. The accessions of rows
    submitted to the PRODUCTION service (or TEST with --test) are read
    from results.tsv in --out and added as two columns to a copy of
    the sheet; the sheet and the record are not changed. Sends
    nothing and needs no credentials.
    """
    ui = Ui()
    environment = Environment.TEST if test else Environment.PRODUCTION
    try:
        table = workflow.write_accession_table(
            sheet, environment, out=out, to=to, force=force
        )
    except SetupError as exc:
        ui.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    ui.accession_report(table)
    raise typer.Exit(EXIT_FAILED if table.missing else EXIT_OK)


@app.command(
    epilog="Example: bulk-webincli submit reads.tsv --test",
)
def submit(
    sheet: Sheet,
    test: Annotated[
        bool,
        typer.Option(
            "--test",
            help="Submit to the ENA TEST service (discarded within a day).",
        ),
    ] = False,
    production: Annotated[
        bool,
        typer.Option(
            "--production",
            help="Submit to the real ENA service; accessions are permanent.",
        ),
    ] = False,
    data_dir: DataDir = None,
    out: Out = None,
    jobs: Jobs = 4,
    java_mem: JavaMem = "1g",
    center_name: CenterName = None,
    ascp: Ascp = False,
    jar: Jar = None,
    new_record: NewRecord = False,
    timeout: Timeout = None,
) -> None:
    """Submit every row to ENA with Webin-CLI.

    Exactly one of --test or --production is required. A row recorded
    in --out as submitted to that service is never sent again, even if
    it changed; to deposit changed data give the row a new
    experiment_name. The record lives in --out (results.tsv): with a
    new record, nothing here stops a second submission of data already
    in ENA, so keep using the same --out.
    """
    if test == production:
        raise typer.BadParameter(
            "choose where to submit: give exactly one of --test or "
            "--production.",
            param_hint="'--test' / '--production'",
        )
    environment = Environment.TEST if test else Environment.PRODUCTION
    _run(
        Mode.SUBMIT,
        environment,
        _RunOptions(
            sheet,
            data_dir,
            out,
            jobs,
            java_mem,
            center_name,
            ascp,
            jar,
            new_record=new_record,
            timeout=timeout,
        ),
    )


@app.command(
    "fetch-jar",
    epilog="Example: bulk-webincli fetch-jar",
    rich_help_panel=SETUP_PANEL,
)
def fetch_jar_command(
    force: Annotated[
        bool,
        typer.Option("--force", help="Download again even if present."),
    ] = False,
) -> None:
    """Download the pinned Webin-CLI jar from GitHub into the cache.

    The jar's checksum is verified. Not needed in the Docker image or
    when --jar or WEBIN_CLI_JAR points at a jar.
    """
    ui = Ui()
    display = ui.download_display()
    try:
        path = fetch_jar(on_progress=display.update, force=force)
    except WebinCliError as exc:
        ui.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    except KeyboardInterrupt:
        raise typer.Exit(_SIGNAL_EXITS[signal.SIGINT][0]) from None
    finally:
        display.close()
    ui.jar_ready(path, WEBIN_CLI_VERSION)


@app.command(
    epilog=(
        "Example: bulk-webincli synth bench/ --samples 4 --size-mb 90 "
        "--study PRJEB12345 --sample ERS1234567"
    ),
    rich_help_panel=SETUP_PANEL,
)
def synth(
    out_dir: Annotated[
        Path,
        typer.Argument(
            help="Folder for the FASTQ files and reads.tsv.",
            file_okay=False,
            show_default=False,
        ),
    ],
    samples: Annotated[
        int, typer.Option("--samples", help="Number of samples (rows).")
    ] = 8,
    size_mb: Annotated[
        float,
        typer.Option(
            "--size-mb",
            help="Compressed size of each file in MB (1,000,000 bytes).",
        ),
    ] = 90.0,
    paired: Annotated[
        bool,
        typer.Option("--paired/--single", help="Paired or single-end reads."),
    ] = True,
    read_length: Annotated[
        int, typer.Option("--read-length", help="Read length in bases.")
    ] = 250,
    study: Annotated[
        str | None,
        typer.Option(
            "--study",
            help="Study accession on the ENA TEST service.",
            show_default="placeholder",
        ),
    ] = None,
    sample: Annotated[
        str | None,
        typer.Option(
            "--sample",
            help="Sample accession on the ENA TEST service.",
            show_default="placeholder",
        ),
    ] = None,
    seed: Annotated[
        int, typer.Option("--seed", help="Random seed; same seed, same files.")
    ] = 1,
    prefix: Annotated[
        str, typer.Option("--prefix", help="Start of sample and file names.")
    ] = "synth",
    jobs: Annotated[
        int | None,
        typer.Option(
            "--jobs",
            "-j",
            help="Worker processes.",
            show_default="one per CPU",
        ),
    ] = None,
) -> None:
    """Generate synthetic amplicon reads and a matching sheet.

    For trying the tool out and measuring how --jobs speeds up
    validation. Never submit these to production.
    """
    ui = Ui()
    accessions = {
        key: value
        for key, value in (("study", study), ("sample", sample))
        if value is not None
    }
    try:
        config = SynthConfig(
            samples=samples,
            size_mb=size_mb,
            paired=paired,
            read_length=read_length,
            seed=seed,
            prefix=prefix,
            jobs=jobs,
            **accessions,
        )
    except ValueError as exc:
        ui.error(f"Invalid option: {exc}.")
        raise typer.Exit(EXIT_USAGE) from None
    try:
        with ui.synth_progress(samples) as advance:
            result = generate(out_dir, config, on_sample=advance)
    except FileExistsError as exc:
        ui.error(f"{exc}. Choose another folder or remove them first.")
        raise typer.Exit(EXIT_USAGE) from None
    except KeyboardInterrupt:
        raise typer.Exit(_SIGNAL_EXITS[signal.SIGINT][0]) from None
    ui.synth_report(result, placeholders_used(config))


# ---------------------------------------------------------------------------
# validate / submit
# ---------------------------------------------------------------------------


def _stdin_is_tty() -> bool:
    """Whether the user can be prompted on the terminal.

    Returns:
        True if standard input is an interactive terminal.
    """
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _credentials(ui: Ui) -> Credentials:
    """Get the Webin account from the environment or the user.

    Args:
        ui: Where to prompt.

    Returns:
        Complete credentials.

    Raises:
        typer.Exit: With code 2 if they are missing and cannot be
            asked for, or the user entered nothing.
    """
    try:
        credentials = Credentials.from_env()
    except CredentialsError as exc:
        if not _stdin_is_tty():
            ui.error(
                f"{exc}. Set {USERNAME_ENV} and {PASSWORD_ENV} to your "
                "Webin account (e.g. Webin-12345) and password, or run "
                "the command in a terminal to be asked for them."
            )
            raise typer.Exit(EXIT_USAGE) from None
        credentials = None
    else:
        _check_credentials(ui, credentials)
        return credentials
    entered = ui.prompt_credentials(os.environ.get(USERNAME_ENV, "").strip())
    if not entered.username or not entered.password:
        ui.error("A Webin username and password are both required.")
        raise typer.Exit(EXIT_USAGE)
    _check_credentials(ui, entered)
    return entered


def _check_credentials(ui: Ui, credentials: Credentials) -> None:
    """Refuse credentials that cannot be passed on to Webin-CLI.

    Args:
        ui: Where to report the problem.
        credentials: The credentials.

    Raises:
        typer.Exit: With code 2 if they cannot be used.
    """
    try:
        workflow.check_credentials(credentials)
    except SetupError as exc:
        ui.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from None


def _backend(
    ui: Ui,
    options: _RunOptions,
    environment: Environment,
    pass_fds: tuple[int, ...] = (),
) -> tuple[WebinCliSettings, str | None]:
    """Check Java, the jar and the credentials.

    Args:
        ui: Where to report problems and prompt.
        options: The run options.
        environment: The service to use.
        pass_fds: File descriptors Webin-CLI must inherit (the output
            directory's lock).

    Returns:
        Webin-CLI settings and the jar's version (if it reported one).

    Raises:
        typer.Exit: With code 2 on any setup problem.
    """
    try:
        check_java(JAVA)
        jar = resolve_jar(options.jar)
    except WebinCliError as exc:
        ui.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    credentials = _credentials(ui)
    settings = WebinCliSettings(
        jar=jar,
        credentials=credentials,
        environment=environment,
        java=JAVA,
        java_mem=options.java_mem,
        center_name=options.center_name,
        ascp=options.ascp,
        pass_fds=pass_fds,
        lookup_runs=experiment_runs,
        timeout=None if options.timeout is None else options.timeout * 60,
    )
    return settings, jar_version(jar, JAVA)


@dataclass
class SignalLog:
    """Which termination signal interrupted the run, if any.

    Attributes:
        received: The first SIGTERM or SIGHUP caught, else None (also
            for Ctrl-C, which is left to its usual handling).
    """

    received: int | None = None

    def exit(self) -> tuple[int, str]:
        """Return the exit code and name for the interruption.

        Returns:
            ``(code, name)``: 143 for SIGTERM, 129 for SIGHUP, else
            130 for Ctrl-C.
        """
        return _SIGNAL_EXITS[self.received or signal.SIGINT]


@contextlib.contextmanager
def interrupt_on_termination() -> Iterator[SignalLog]:
    """Handle SIGTERM and SIGHUP exactly as Ctrl-C while the block runs.

    Batch systems stop jobs with SIGTERM and a lost terminal sends
    SIGHUP. Webin-CLI runs in its own process group, so without this
    it would keep running unrecorded after the tool died. These signals
    are passed to whatever handles SIGINT at that moment: while rows
    run, the engine's own handler (which cancels every running
    Webin-CLI and lets the reports be written, however often it is
    called); otherwise Python's default, which raises
    ``KeyboardInterrupt``. SIGINT itself is left alone. The previous
    handlers are restored afterwards. Outside the main thread nothing is
    changed.

    Yields:
        A record of the signal received.
    """
    log = SignalLog()
    if threading.current_thread() is not threading.main_thread():
        yield log
        return

    def handler(signum: int, frame: FrameType | None) -> None:
        """Record the signal and treat it as Ctrl-C.

        Args:
            signum: The signal number.
            frame: The interrupted frame.

        Raises:
            KeyboardInterrupt: If no SIGINT handler can be called.
        """
        if log.received is None:
            log.received = signum
        current = signal.getsignal(signal.SIGINT)
        if not callable(current):
            raise KeyboardInterrupt
        current(signal.SIGINT, frame)

    previous = {
        signum: signal.signal(signum, handler)
        for signum in _SIGNAL_EXITS
        if signum != signal.SIGINT
    }
    try:
        yield log
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


def _run(mode: Mode, environment: Environment, options: _RunOptions) -> None:
    """Run ``validate`` or ``submit`` and exit with the right code.

    The output directory is locked for the whole run, and SIGTERM and
    SIGHUP are handled like Ctrl-C.

    Args:
        mode: Validate or submit.
        environment: The service.
        options: The command's options.

    Raises:
        typer.Exit: Always, with the exit code.
    """
    ui = Ui()
    for warning in workflow.resource_warnings(options.jobs, options.java_mem):
        ui.warning(warning)
    if options.timeout is not None and mode is Mode.SUBMIT:
        ui.warning(
            f"--timeout {options.timeout:g}: a row still running after "
            f"{options.timeout:g} minutes (upload included) is stopped. "
            "Whether ENA received a row stopped this way is unknown; it "
            "is not sent again automatically, so check it in the Webin "
            "portal."
        )
    with interrupt_on_termination() as signals:
        try:
            root = workflow.output_dir(options.sheet, options.out)
            with workflow.lock_output(root) as lock:
                if lock.warning is not None:
                    ui.warning(lock.warning)
                code = _run_steps(
                    ui, mode, environment, options, signals, lock
                )
        except SetupError as exc:
            ui.error(str(exc))
            code = EXIT_USAGE
        except KeyboardInterrupt:
            code, name = signals.exit()
            ui.error(f"Interrupted by {name}.")
    raise typer.Exit(code)


def _run_steps(
    ui: Ui,
    mode: Mode,
    environment: Environment,
    options: _RunOptions,
    signals: SignalLog,
    lock: workflow.OutputLock,
) -> int:
    """Do the work of :func:`_run`, holding the output lock.

    Args:
        ui: The console.
        mode: Validate or submit.
        environment: The service.
        options: The command's options.
        signals: Record of termination signals.
        lock: The output directory's lock.

    Returns:
        The exit code.

    Raises:
        SetupError: On a problem found before anything was written.
    """
    with ui.prepare_progress() as on_progress:
        prepared = workflow.prepare(
            options.sheet,
            data_dir=options.data_dir,
            out=options.out,
            on_progress=on_progress,
        )
    plan = workflow.plan_run(
        prepared,
        mode,
        environment,
        rerun=options.rerun,
        new_record=options.new_record,
    )
    settings: WebinCliSettings | None = None
    version: str | None = None
    if plan.to_run:
        try:
            settings, version = _backend(
                ui, options, environment, lock.pass_fds
            )
        except typer.Exit as exc:
            return exc.exit_code
        workflow.check_account(plan, settings.credentials.username)
    ui.header(
        RunSetup(
            plan=plan,
            jobs=options.jobs,
            java_mem=options.java_mem,
            tool_version=__version__,
            webin_cli_version=version,
            jar=None if settings is None else settings.jar,
        )
    )
    with ui.run_display(plan) as display:
        outcome = workflow.execute(
            plan,
            settings,
            jobs=options.jobs,
            backend_version=version,
            on_ready=display.ready,
            on_start=display.started,
            on_result=display.finished,
            on_warning=ui.warning,
            on_abort=lambda aborted: _write_errors(ui, aborted),
        )
    stopped_by = signals.exit()[1] if outcome.info.interrupted else None
    ui.summary(outcome, stopped_by=stopped_by)
    code = EXIT_OK if outcome.summary.ok else EXIT_FAILED
    if _write_errors(ui, outcome):
        code = EXIT_FAILED
    if outcome.info.interrupted:
        code = signals.exit()[0]
    return code


def _write_errors(ui: Ui, outcome: workflow.RunOutcome) -> bool:
    """Report files that could not be written.

    If the ledger is missing, every accession of this run is printed so
    that it is not lost.

    Args:
        ui: The console.
        outcome: What the run did.

    Returns:
        Whether anything could not be written.
    """
    if outcome.report_error is not None:
        ui.error(f"Could not write {outcome.report}: {outcome.report_error}")
    if outcome.ledger_error is not None:
        ui.error(
            f"Could not write {outcome.ledger}: {outcome.ledger_error}. "
            "The accessions obtained in this run are printed below; keep "
            "them."
        )
        ui.accessions(outcome)
    return outcome.report_error is not None or outcome.ledger_error is not None
