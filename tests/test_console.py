import dataclasses
import getpass
import io
from datetime import datetime
from pathlib import Path

import pytest
from rich.console import Console

from ena_bulk_webincli import console
from ena_bulk_webincli.config import Environment, Mode
from ena_bulk_webincli.console import (
    DownloadDisplay,
    RunSetup,
    Ui,
    result_line,
)
from ena_bulk_webincli.core.report import RunInfo, summarise
from ena_bulk_webincli.core.task import Status, TaskResult
from ena_bulk_webincli.reads.workflow import (
    AccessionTable,
    RunOutcome,
    plan_run,
    prepare,
)
from ena_bulk_webincli.synth import SynthResult, SynthSample
from tests.reads.test_workflow import make_sheet


def make_console(terminal=False):
    return Console(
        file=io.StringIO(),
        width=160,
        force_terminal=terminal,
        color_system="standard" if terminal else None,
        highlight=False,
    )


def text_of(con):
    return con.file.getvalue()


@pytest.fixture
def ui():
    return Ui(out=make_console(), err=make_console())


def result(alias="a", status=Status.VALIDATED, **kw):
    return TaskResult(object_type="reads", alias=alias, status=status, **kw)


def outcome(results, *, interrupted=False, command="validate", jobs=2):
    info = RunInfo(
        command=command,
        environment=Environment.TEST,
        sheet=Path("/data/reads.tsv"),
        started=datetime(2026, 1, 1),
        wall_time=2.0,
        jobs=jobs,
        tool_version="0.1.0",
        backend_version="11.0.0",
        interrupted=interrupted,
    )
    return RunOutcome(
        info=info,
        results=tuple(results),
        summary=summarise(results, 2.0),
        ledger=Path("/out/results.tsv"),
        report=Path("/out/report.md"),
        archived=None,
    )


def test_result_line_success_and_failure():
    """Lines show status, row, name, time, accessions and first error."""
    ok = result_line(
        result(
            "s1",
            Status.SUBMITTED,
            row=4,
            duration=3.25,
            accessions={"run": "ERR1", "experiment": "ERX1"},
        )
    ).plain
    assert ok.startswith("SUBMITTED")
    assert "row   4" in ok
    assert "s1" in ok and "3.2s" in ok
    assert "experiment ERX1, run ERR1" in ok
    bad = result_line(
        result(
            "s2",
            Status.FAILED,
            row=5,
            errors=["first\nproblem", "second"],
            attempts=2,
        )
    ).plain
    assert "first problem" in bad
    assert "second" not in bad
    assert "(2 attempts)" in bad
    cancelled = result_line(
        result("s3", Status.CANCELLED, notes=["Not started"], attempts=0)
    ).plain
    assert "row   -" in cancelled
    assert "Not started" in cancelled
    assert "0.0s" not in cancelled


def test_result_line_does_not_interpret_markup():
    """Names from the sheet are shown literally."""
    line = result_line(result("[bold]x[/]", Status.FAILED, errors=["[red]"]))
    assert "[bold]x[/]" in line.plain
    assert "[red]" in line.plain


def test_messages_go_to_stderr(ui):
    """Errors, warnings and notes are written to the error console."""
    ui.error("bad [thing]")
    ui.warning("careful")
    ui.note("fyi")
    err = text_of(ui.err)
    assert "Error: bad [thing]" in err
    assert "Warning: careful" in err
    assert "fyi" in err
    assert text_of(ui.out) == ""


def test_summary_lists_counts_failures_and_paths(ui):
    """The summary has counts, timing, a failures panel and paths."""
    results = [result(f"ok{i}", row=i, duration=1.0) for i in range(3)]
    results += [
        result(
            f"bad{i}",
            Status.FAILED,
            row=10 + i,
            errors=[f"e{n}" for n in range(5)],
            duration=1.0,
        )
        for i in range(console.MAX_FAILURES + 2)
    ]
    ui.summary(outcome(results), stopped_by=None)
    out = text_of(ui.out)
    assert "ENA TEST validate: 3 of 15 rows valid" in out
    assert "Failed" in out and "12" in out
    assert "Took 2.0s with 2 jobs, about 7.5x faster than running one" in out
    assert "Rows not done (12)" in out
    assert "e2" in out and "e3" not in out
    assert "2 more in report.md" in out
    assert "and 2 more rows" in out
    assert "/out/report.md" in out
    assert "/out/results.tsv" in out
    assert "run the same command again" in out


def test_summary_flags_submitted_rows_not_sent_by_this_run(ui):
    """Rows found already in ENA are counted and listed at the end."""
    results = [
        result("fresh", Status.SUBMITTED, row=2),
        result(
            "old",
            Status.SUBMITTED,
            row=3,
            warnings=["NOT SUBMITTED BY THIS RUN: already in ENA."],
        ),
    ]
    ui.summary(outcome(results, command="submit"), stopped_by=None)
    text = text_of(ui.out)
    assert "1 submitted row was NOT sent by this run" in text
    assert "Needs your attention (1)" in text
    assert "NOT SUBMITTED BY THIS RUN: already in ENA." in text


def test_accession_report_lists_rows_without_accessions(ui, tmp_path):
    """Missing rows are named, at most ten of them."""
    missing = tuple((n, f"name{n}") for n in range(2, 14))
    table = AccessionTable(
        path=tmp_path / "t.tsv",
        environment=Environment.PRODUCTION,
        total=20,
        missing=missing,
    )
    ui.accession_report(table)
    text = " ".join(text_of(ui.out).split())
    assert "8 of 20 rows have ENA PRODUCTION accessions." in text
    assert "row 2 (name2)" in text and "row 11 (name11)" in text
    assert "row 12" not in text
    assert "and 2 more" in text
    assert f"Table: {tmp_path / 't.tsv'}" in text


def test_summary_suggests_accessions_only_for_a_complete_submit(ui):
    """Skipped and submitted rows together count as complete."""
    results = [
        result("new", Status.SUBMITTED, row=2),
        result("old", Status.SKIPPED, row=3),
    ]
    ui.summary(outcome(results, command="submit"), stopped_by=None)
    text = " ".join(text_of(ui.out).split())
    assert "bulk-webincli accessions --test /data/reads.tsv" in text
    for other in (
        outcome(results, command="validate"),
        outcome(results, command="submit", interrupted=True),
        outcome([*results, result("bad", Status.FAILED)], command="submit"),
        outcome([], command="submit"),
    ):
        quiet = Ui(out=make_console(), err=make_console())
        quiet.summary(other, stopped_by=None)
        assert "bulk-webincli accessions" not in text_of(quiet.out)


def test_summary_all_ok_has_no_failure_panel(ui):
    """A clean run shows no failures panel and no hint."""
    ui.summary(outcome([result(row=2, duration=0.0)], command="submit"), None)
    out = text_of(ui.out)
    assert "1 of 1 rows submitted" in out
    assert "Rows not done" not in out
    assert "Took 2.0s with 2 jobs." in out
    assert "faster" not in out
    assert "already done" not in out


def test_summary_interrupted(ui):
    """An interrupted run says so and how to carry on."""
    results = [
        result("a", row=2),
        result("b", Status.CANCELLED, row=3, notes=["Not started."]),
    ]
    ui.summary(outcome(results, interrupted=True), stopped_by="SIGTERM")
    out = text_of(ui.out)
    assert "interrupted by SIGTERM" in out
    assert "Not started." in out
    assert "Run the same command again to carry on" in out
    assert "--resume" not in out


def test_summary_failure_without_messages(ui):
    """A failed row without messages is still listed."""
    ui.summary(outcome([result("x", Status.PREFLIGHT_FAILED, row=2)]), None)
    out = text_of(ui.out)
    assert "Failed local checks" in out
    assert "Fix the rows above" in out


def setup_for(tmp_path, mode, environment, jar=Path("/jar")):
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("b",))
    plan = plan_run(prepare(sheet, out=tmp_path / "out"), mode, environment)
    return RunSetup(
        plan=plan,
        jobs=3,
        java_mem="2g",
        tool_version="0.1.0",
        webin_cli_version="11.0.0",
        jar=jar,
    )


def test_header_production_submit_is_unmistakable(ui, tmp_path):
    """A production submission gets a red banner."""
    ui.header(setup_for(tmp_path, Mode.SUBMIT, Environment.PRODUCTION))
    err = text_of(ui.err)
    assert "SUBMITTING TO THE ENA PRODUCTION SERVICE" in err
    assert "real and permanent" in err
    assert "submit on ENA PRODUCTION" in err
    assert "2 (1 to run, 1 failed local checks)" in err
    assert "3 at once, Java heap 2g each" in err
    assert "bulk-webincli 0.1.0, Webin-CLI 11.0.0" in err


def test_header_test_submit_and_validate(tmp_path):
    """Test submissions and validations have no production banner."""
    ui = Ui(out=make_console(), err=make_console())
    ui.header(setup_for(tmp_path / "1", Mode.SUBMIT, Environment.TEST))
    assert "ENA TEST service" in text_of(ui.err)
    assert "PRODUCTION" not in text_of(ui.err)
    ui = Ui(out=make_console(), err=make_console())
    ui.header(
        setup_for(tmp_path / "2", Mode.VALIDATE, Environment.TEST, jar=None)
    )
    err = text_of(ui.err)
    assert "validate on ENA TEST" in err
    assert "Validation only, against the ENA TEST service" in err
    assert "unless --test" not in err
    assert "Webin-CLI not needed" in err


def test_run_display_plain_output(tmp_path):
    """Without a terminal, only plain lines are printed."""
    err = make_console()
    setup = setup_for(tmp_path, Mode.VALIDATE, Environment.TEST)

    class Task:
        alias = "a"

    with Ui(err=err, out=make_console()).run_display(setup.plan) as display:
        assert text_of(err) == ""
        display.ready(Path("/out/history/20260101-000000"))
        display.started(Task())
        assert display.running == ["a"]
        display.finished(result("a", row=2, duration=1.0))
        assert display.running == []
    text = text_of(err)
    assert text.index("copied to /out/history/20260101-000000") < (
        text.index("PREFLIGHT_FAILED")
    )
    assert text.index("PREFLIGHT_FAILED") < text.index("VALIDATED")
    assert "\x1b" not in text


def test_run_display_terminal_progress(tmp_path):
    """On a terminal a progress bar is drawn and cleaned up."""
    err = make_console(terminal=True)
    sheet = make_sheet(tmp_path, ["a", "b", "c", "d", "e"])
    plan = plan_run(
        prepare(sheet, out=tmp_path / "out"), Mode.VALIDATE, Environment.TEST
    )

    class Task:
        def __init__(self, alias):
            self.alias = alias

    display = console.RunDisplay(err, plan)
    assert display._describe() == "waiting"
    with display:
        display.ready(None)
        for name in "abcde":
            display.started(Task(name))
        assert display._describe() == "running a, b, c +2"
        display.finished(result("z", row=9))
        for name in "abcde":
            display.finished(result(name, row=2))
    assert "VALIDATED" in text_of(err)


def test_check_report(ui, tmp_path):
    """check shows each row's files and problems."""
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("b",))
    ui.check_report(prepare(sheet, out=tmp_path / "out"))
    out = text_of(ui.out)
    assert "a_1.fastq.gz" in out
    assert "OK" in out
    assert "not found" in out
    assert "1 of 2 rows passed" in out
    assert "Manifests written to" in out
    assert "Nothing was sent" in out


def test_check_report_all_failed(ui, tmp_path):
    """With no good row no manifest folder is mentioned."""
    sheet = make_sheet(tmp_path, ["a"], missing=("a",))
    ui.check_report(prepare(sheet, out=tmp_path / "out"))
    assert "Manifests written" not in text_of(ui.out)


def test_prompt_credentials(ui, monkeypatch):
    """Username is asked unless known; the password is read hidden."""
    monkeypatch.setattr("builtins.input", lambda *a: " Webin-1 ")
    monkeypatch.setattr(getpass, "getpass", lambda p, stream=None: "pw")
    creds = ui.prompt_credentials(None)
    assert creds.username == "Webin-1"
    assert creds.password == "pw"
    creds = ui.prompt_credentials("Webin-2")
    assert creds.username == "Webin-2"
    assert "pw" not in text_of(ui.err)


def synth_result(tmp_path):
    sample = SynthSample(
        name="synth_1",
        files=(tmp_path / "synth_1_1.fastq.gz", tmp_path / "synth_1_2.fq.gz"),
        reads=12345,
        bytes=(90_000_000, 12_345),
    )
    return SynthResult(sheet=tmp_path / "reads.tsv", samples=(sample,))


def test_synth_report(ui, tmp_path):
    """synth lists files, read counts and sizes, and warns if needed."""
    ui.synth_report(synth_result(tmp_path), placeholders=True)
    out = text_of(ui.out)
    assert "synth_1_1.fastq.gz" in out
    assert "12,345" in out
    assert "90.0 MB" in out
    assert "12.3 kB" in out
    assert "MiB" not in out
    assert str(tmp_path / "reads.tsv") in out
    assert "placeholder" in text_of(ui.err)
    quiet = Ui(out=make_console(), err=make_console())
    quiet.synth_report(synth_result(tmp_path), placeholders=False)
    assert text_of(quiet.err) == ""


@pytest.mark.parametrize("terminal", [False, True])
def test_synth_progress(tmp_path, terminal):
    """The synth callback advances a bar or prints a line per sample."""
    err = make_console(terminal=terminal)
    ui = Ui(out=make_console(), err=err)
    with ui.synth_progress(2) as advance:
        for sample in synth_result(tmp_path).samples:
            advance(sample)
    assert ("Generated synth_1" in text_of(err)) is not terminal


@pytest.mark.parametrize("terminal", [False, True])
def test_prepare_progress(terminal):
    """Preparing shows a bar on a terminal, else one line with the count."""
    err = make_console(terminal=terminal)
    ui = Ui(out=make_console(), err=err)
    with ui.prepare_progress() as on_progress:
        for done in range(4):
            on_progress(done, 3)
    line = "Reading the data files of 3 rows ..."
    assert (text_of(err).count(line) == 1) is not terminal


def test_prepare_progress_says_nothing_without_rows():
    """No line is printed when no row passed the checks."""
    err = make_console()
    with Ui(out=make_console(), err=err).prepare_progress() as on_progress:
        on_progress(0, 0)
    assert text_of(err) == ""


def test_prepare_progress_counts_one_row():
    """A single row is not called 'rows'."""
    err = make_console()
    with Ui(out=make_console(), err=err).prepare_progress() as on_progress:
        on_progress(0, 1)
        on_progress(1, 1)
    assert text_of(err).strip() == "Reading the data files of 1 row ..."


@pytest.mark.parametrize("terminal", [False, True])
def test_download_display(terminal):
    """Download progress is drawn only on a terminal."""
    err = make_console(terminal=terminal)
    display = Ui(out=make_console(), err=err).download_display()
    assert isinstance(display, DownloadDisplay)
    display.update(10, None)
    display.update(20, 100)
    display.close()
    assert (text_of(err) != "") is terminal


def test_jar_ready(ui):
    """The jar path is printed on standard output."""
    ui.jar_ready(Path("/cache/webin-cli.jar"), "11.0.0")
    assert "Webin-CLI 11.0.0 is ready: /cache/webin-cli.jar" in text_of(ui.out)


def test_default_consoles_follow_sys_streams(capsys):
    """Default consoles write to the current stdout and stderr."""
    ui = Ui()
    ui.note("to stderr")
    ui.jar_ready(Path("/x.jar"), "1")
    captured = capsys.readouterr()
    assert "to stderr" in captured.err
    assert "/x.jar" in captured.out


def test_summary_speedup_only_when_it_means_something(ui):
    """No speed-up claim for one row, or when it was not faster."""
    one = [result("a", row=2, duration=10.0)]
    ui.summary(outcome(one, jobs=1), None)
    slow = [result(n, row=2, duration=0.5) for n in "ab"]
    ui.summary(outcome(slow), None)
    out = text_of(ui.out)
    assert "Took 2.0s with 1 job." in out
    assert "faster" not in out
    assert "1 jobs" not in out


def test_summary_attention_panel_for_warnings(ui):
    """Warnings on skipped rows are shown in their own panel."""
    skipped = result(
        "a",
        Status.SKIPPED,
        row=2,
        attempts=0,
        accessions={"run": "ERR1"},
        warnings=["changed since it was submitted"],
    )
    ui.summary(outcome([skipped]), None)
    out = text_of(ui.out)
    assert "Needs your attention (1)" in out
    assert "changed since it was submitted" in out
    assert "Rows not done" not in out
    line = result_line(skipped).plain
    assert "run ERR1" in line
    assert "Attention: changed since it was submitted" in line


def test_accessions_dump(ui):
    """Every accession of this run can be printed for safe keeping."""
    results = [
        result(
            "a",
            Status.SUBMITTED,
            row=2,
            accessions={"run": "ERR1", "experiment": "ERX1"},
        ),
        result("b", Status.SKIPPED, row=3, accessions={"run": "ERR0"}),
    ]
    ui.accessions(outcome(results, command="submit"))
    out = text_of(ui.out)
    assert "row 2  a  experiment=ERX1, run=ERR1" in out
    assert "ERR0" not in out
    empty = Ui(out=make_console(), err=make_console())
    empty.accessions(outcome([], command="submit"))
    assert "(none)" in text_of(empty.out)


def test_header_validate_production_has_no_banner(ui, tmp_path):
    """Validation against production is explained, not alarmed about."""
    ui.header(setup_for(tmp_path, Mode.VALIDATE, Environment.PRODUCTION))
    err = text_of(ui.err)
    assert "SUBMITTING" not in err
    assert "PRODUCTION service unless --test is given" in err
    assert "registered separately on each service" in err


@pytest.mark.parametrize(
    "text", ["\x1b[2J\x1b[31mred", "a\rb", "bell\x07", "c1\x9bx", "del\x7f"]
)
def test_clean_removes_control_characters(text):
    """No control character survives cleaning."""
    cleaned = console.clean(text)
    assert not any(ord(c) < 32 or 127 <= ord(c) < 160 for c in cleaned)
    assert console.clean("keep\nlines", newlines=True) == "keep\nlines"
    assert console.clean("join\nlines") == "join lines"


def test_outside_text_never_reaches_terminal_raw(tmp_path):
    """Escape sequences from Webin-CLI or the sheet are neutralised."""
    err = make_console(terminal=True)
    out = make_console(terminal=True)
    ui = Ui(out=out, err=err)
    evil = "\x1b]0;pwned\x07\x1b[2J"
    bad = result(f"name{evil}", Status.FAILED, row=2, errors=[f"boom{evil}"])
    ui.error(f"oops{evil}")
    ui.summary(outcome([bad]), None)
    setup = dataclasses.replace(
        setup_for(tmp_path, Mode.SUBMIT, Environment.TEST),
        webin_cli_version=f"[bold red]11{evil}",
    )
    ui.header(setup)
    for text in (text_of(err), text_of(out)):
        assert "\x1b]0;" not in text
        assert "\x1b[2J" not in text
        assert "\x07" not in text
    assert "[bold red]11" in text_of(err)


def narrow_ui():
    return Ui(
        out=Console(file=io.StringIO(), width=80, highlight=False),
        err=Console(file=io.StringIO(), width=80, highlight=False),
    )


def test_tables_fold_instead_of_truncating(tmp_path):
    """At 80 columns no file name, path or message is cut off."""
    names = ["soil_16S_sample_1_with_a_very_long_name_indeed"]
    data = tmp_path / ("a_rather_long_data_folder_name_" * 2)
    sheet = make_sheet(data, names, missing=tuple(names))
    ui = narrow_ui()
    ui.check_report(prepare(sheet, out=tmp_path / "out"))
    out = text_of(ui.out)
    assert "\u2026" not in out
    joined = "".join(line.strip("│┃ ") for line in out.splitlines())
    joined = joined.replace("│", "").replace(" ", "")
    assert f"{names[0]}_1.fastq.gz".replace(" ", "") in joined
    assert "notfound" in joined
    ui.synth_report(synth_result(tmp_path), placeholders=False)
    assert "\u2026" not in text_of(ui.out)


def test_header_says_whether_a_record_exists(tmp_path):
    """The header says if this run starts or continues a record."""
    ui = narrow_ui()
    setup = setup_for(tmp_path / "1", Mode.SUBMIT, Environment.TEST)
    ui.header(setup)
    assert "Starting a new record in" in text_of(ui.err)
    plan = dataclasses.replace(
        setup.plan,
        record_exists=True,
        records={
            ("reads", "x", Environment.TEST): result(
                "x", Status.SUBMITTED, environment=Environment.TEST
            ),
            ("reads", "y", Environment.PRODUCTION): result(
                "y", Status.SUBMITTED, environment=Environment.PRODUCTION
            ),
        },
    )
    ui = Ui(out=make_console(), err=make_console())
    ui.header(dataclasses.replace(setup, plan=plan))
    assert "Continuing the record in" in text_of(ui.err)
    assert "1 rows already submitted to ENA TEST" in text_of(ui.err)


def test_hint_leads_with_unknown_outcomes(ui):
    """Rows of unknown outcome come before any 'run again' advice."""
    unknown = result(
        "a",
        Status.FAILED,
        row=2,
        errors=["outcome unknown"],
        warnings=["The submission may have reached ENA."],
    )
    failed = result("b", Status.FAILED, row=3, errors=["bad"])
    ui.summary(outcome([unknown, failed], command="submit"), None)
    out = text_of(ui.out)
    assert "Needs your attention (1)" in out
    first = out.index("First check the rows under 'Needs your attention'")
    assert first < out.index("Then fix the other rows")
    cancelled = result("c", Status.CANCELLED, row=4, warnings=["unknown"])
    other = Ui(out=make_console(), err=make_console())
    other.summary(
        outcome([cancelled], command="submit", interrupted=True), "Ctrl-C"
    )
    text = text_of(other.out)
    assert text.index("Webin portal") < text.index("Then run the same")
    alone = Ui(out=make_console(), err=make_console())
    alone.summary(outcome([unknown], command="submit"), None)
    assert "Then" not in text_of(alone.out).split("Results:")[1]
