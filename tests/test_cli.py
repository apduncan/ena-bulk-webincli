import contextlib
import errno
import functools
import getpass
import gzip
import hashlib
import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ena_bulk_webincli import __version__, cli, console
from ena_bulk_webincli.backends import webin_cli
from ena_bulk_webincli.backends.ena_portal import ArchivedFile, ArchivedRun
from ena_bulk_webincli.config import Environment
from ena_bulk_webincli.core.ledger import read_ledger
from ena_bulk_webincli.core.task import Status
from ena_bulk_webincli.reads import workflow
from tests.reads.test_workflow import make_sheet


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def env(fake_webin, monkeypatch):
    """Point the CLI at the fake java and jar, with credentials set."""
    bin_dir = str(Path(fake_webin.java).parent)
    monkeypatch.setenv("PATH", bin_dir + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("WEBIN_CLI_JAR", str(fake_webin.jar))
    monkeypatch.setenv("WEBIN_USERNAME", fake_webin.username)
    monkeypatch.setenv("WEBIN_PASSWORD", fake_webin.password)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(workflow, "RETRY_BACKOFF", 0.0)
    return fake_webin


def run(runner, *args):
    result = runner.invoke(cli.app, [str(a) for a in args])
    # rich itself emits no escapes here (not a terminal), so any ESC
    # would have come unfiltered from the sheet or from Webin-CLI.
    assert "\x1b" not in result.output, "control characters in output"
    return result


def runs(fake):
    """Webin-CLI validate/submit calls, without the -version probes."""
    return [c for c in fake.invocations() if "-version" not in c["argv"]]


def ledger_statuses(out, environment=Environment.TEST):
    return {
        alias: result.status
        for (_, alias, env), result in read_ledger(out / "results.tsv").items()
        if env is environment
    }


def ledger_record(out, alias, environment=Environment.TEST):
    return read_ledger(out / "results.tsv")[("reads", alias, environment)]


def output_dir_of(call):
    return next(
        a.split("=", 1)[1] for a in call["argv"] if a.startswith("-outputDir=")
    )


# ---------------------------------------------------------------------------
# Help and version
# ---------------------------------------------------------------------------


def test_cli_version(runner):
    """--version prints the tool and Webin-CLI versions."""
    result = run(runner, "--version")
    assert result.exit_code == 0
    assert __version__ in result.stdout
    assert "11.0.0" in result.stdout


def test_cli_no_args_shows_help(runner):
    """Running without arguments shows the commands."""
    result = run(runner)
    assert "check" in result.output
    assert "fetch-jar" in result.output


@pytest.mark.parametrize(
    "command",
    ["check", "validate", "submit", "accessions", "fetch-jar", "synth"],
)
def test_cli_help_has_example(runner, command):
    """Every command's help ends with an example."""
    result = run(runner, command, "--help")
    assert result.exit_code == 0
    assert f"Example: bulk-webincli {command}" in result.stdout
    assert "password" not in result.stdout.lower().replace(
        "webin_password", ""
    )


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def test_cli_check_all_ok(runner, env, tmp_path):
    """check writes manifests, needs nothing else and exits 0."""
    for name in ("WEBIN_USERNAME", "WEBIN_PASSWORD", "WEBIN_CLI_JAR"):
        os.environ.pop(name)
    sheet = make_sheet(tmp_path / "data", ["s1", "s2"])
    out = tmp_path / "data" / "webin-runs" / "reads"
    result = run(runner, "check", sheet)
    assert result.exit_code == 0, result.output
    assert "2 of 2 rows passed" in result.stdout
    assert "Reading the data files of 2 rows" in result.stderr
    assert "s1_1.fastq.gz" in result.stdout
    assert (out / "manifests" / "s1.txt").is_file()
    assert not (out / "results.tsv").exists()
    assert runs(env) == []


def test_cli_check_problems_exit_1(runner, env, tmp_path):
    """Rows with problems are listed and the exit code is 1."""
    sheet = make_sheet(
        tmp_path,
        ["good", "gone"],
        missing=("gone",),
        rows=[{"experiment_name": "half"}],
    )
    result = run(runner, "check", sheet, "--out", tmp_path / "out")
    assert result.exit_code == 1
    assert "1 of 3 rows passed" in result.stdout
    assert "not found" in result.stdout
    assert "missing study_accession" in result.stdout
    assert "Nothing was sent" in result.stdout


def test_cli_check_unknown_column_once(runner, env, tmp_path):
    """An unknown column is reported once, not per row, with exit 2."""
    sheet = make_sheet(tmp_path, ["a", "b", "c"], extra_columns=("colour",))
    result = run(runner, "check", sheet)
    assert result.exit_code == 2
    assert result.stderr.count("unknown column 'colour'") == 1
    assert result.stdout == ""


def test_cli_check_missing_sheet(runner, tmp_path):
    """A sheet that does not exist is a usage error."""
    result = run(runner, "check", tmp_path / "nope.tsv")
    assert result.exit_code == 2


def test_cli_check_bad_sheet_format(runner, tmp_path):
    """An unreadable sheet gives exit 2 with the reason."""
    sheet = tmp_path / "reads.xls"
    sheet.write_bytes(b"junk")
    result = run(runner, "check", sheet)
    assert result.exit_code == 2
    assert ".xlsx" in result.stderr


# ---------------------------------------------------------------------------
# validate / submit end to end
# ---------------------------------------------------------------------------


def test_cli_validate_happy_path(runner, env, tmp_path):
    """validate defaults to production and exits 0 when all pass."""
    sheet = make_sheet(tmp_path / "data", ["s1", "s2", "s3"])
    out = tmp_path / "out"
    result = run(runner, "validate", sheet, "--out", out, "-j", 2)
    assert result.exit_code == 0, result.output
    assert "Reading the data files of 3 rows" in result.stderr
    assert ledger_statuses(out, Environment.PRODUCTION) == dict.fromkeys(
        ["s1", "s2", "s3"], Status.VALIDATED
    )
    assert ledger_statuses(out, Environment.TEST) == {}
    calls = runs(env)
    assert len(calls) == 3
    assert not any("-test" in c["argv"] for c in calls)
    assert all("-validate" in c["argv"] for c in calls)
    assert {output_dir_of(c) for c in calls} == {
        str(out / "webin" / "production" / n) for n in ("s1", "s2", "s3")
    }
    assert "3 of 3 rows valid" in result.stdout
    assert str(out / "report.md") in result.stdout
    assert "validate on ENA PRODUCTION" in result.stderr
    assert "SUBMITTING" not in result.stderr
    assert "unless --test is given" in result.stderr
    assert "Webin-CLI 11.0.0" in result.stderr
    assert "VALIDATED" in result.stderr
    assert (out / "report.md").is_file()


def test_cli_submit_test_happy_path(runner, env, tmp_path):
    """submit --test records accessions in results.tsv and report.md."""
    env.set_scenarios(
        {
            "s1": {
                "outcome": "ok",
                "accessions": {"experiment": "ERX1", "run": "ERR1"},
            },
            "s2": {
                "outcome": "ok",
                "accessions": {"experiment": "ERX2", "run": "ERR2"},
            },
        }
    )
    sheet = make_sheet(tmp_path, ["s1", "s2"])
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--test", "--out", out)
    assert result.exit_code == 0, result.output
    assert ledger_record(out, "s1").accessions == {
        "experiment": "ERX1",
        "run": "ERR1",
    }
    assert ledger_record(out, "s2").status is Status.SUBMITTED
    report = (out / "report.md").read_text()
    assert "ERR1" in report and "ERX2" in report
    assert "TEST" in report
    assert all("-test" in c["argv"] for c in runs(env))
    assert all("-submit" in c["argv"] for c in runs(env))
    assert "ERR2" in result.stderr
    assert "TEST service" in result.stderr


def test_cli_submit_production_banner(runner, env, tmp_path):
    """A production submission is announced unmistakably."""
    sheet = make_sheet(tmp_path, ["s1"])
    result = run(
        runner, "submit", sheet, "--production", "--out", tmp_path / "o"
    )
    assert result.exit_code == 0, result.output
    assert "SUBMITTING TO THE ENA PRODUCTION SERVICE" in result.stderr
    assert not any("-test" in c["argv"] for c in runs(env))


EXISTS_MESSAGE = (
    'In experiment, alias: "webin-reads-old". The object being added '
    'already exists in the submission account with accession: "ERX7". '
    "The submission has failed because of a system error."
)


def existing_run(directory, name, **changes):
    """The public run ENA would list for a row made by ``make_sheet``."""
    files = tuple(
        ArchivedFile(
            f"{name}_{n}.fastq.gz",
            hashlib.md5(
                (directory / f"{name}_{n}.fastq.gz").read_bytes()
            ).hexdigest(),
        )
        for n in (1, 2)
    )
    values = {
        "run": "ERR9",
        "experiment": "ERX7",
        "studies": frozenset({"PRJEB00000"}),
        "samples": frozenset({"ERS0000000"}),
        "files": files,
        **changes,
    }
    return ArchivedRun(**values)


def test_cli_submit_row_already_in_ena_is_flagged_everywhere(
    runner, env, tmp_path, monkeypatch
):
    """An identical existing run is SUBMITTED and flagged four times."""
    env.set_scenarios(
        {"old": {"outcome": "system_error", "message": EXISTS_MESSAGE}}
    )
    sheet = make_sheet(tmp_path, ["new", "old"])
    asked = []

    def lookup(accession):
        asked.append(accession)
        return [existing_run(tmp_path, "old")]

    monkeypatch.setattr(cli, "experiment_runs", lookup)
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--production", "--out", out)
    assert result.exit_code == 0, result.output
    assert asked == ["ERX7"]
    record = ledger_record(out, "old", Environment.PRODUCTION)
    assert record.status is Status.SUBMITTED
    assert record.accessions == {"experiment": "ERX7", "run": "ERR9"}
    assert record.attempts == 1
    assert "NOT SUBMITTED BY THIS RUN" in " ".join(record.notes)
    # During the run, in the summary count, and in the attention panel.
    assert "Attention: NOT SUBMITTED BY THIS RUN" in result.stderr
    assert "1 submitted row was NOT sent by this run" in result.stdout
    assert "Needs your attention (1)" in result.stdout
    report = (out / "report.md").read_text()
    assert "(sheet row 3).** NOT SUBMITTED BY THIS RUN" in report
    assert "**1 submitted row was NOT sent by this run" in report
    # The next run skips it instead of uploading again.
    before = len(runs(env))
    again = run(runner, "submit", sheet, "--production", "--out", out)
    assert again.exit_code == 0, again.output
    assert len(runs(env)) == before
    assert asked == ["ERX7"]


def test_cli_submit_row_with_other_files_in_ena_fails(
    runner, env, tmp_path, monkeypatch
):
    """Different files in ENA leave the row failed, without a retry."""
    env.set_scenarios(
        {"old": {"outcome": "system_error", "message": EXISTS_MESSAGE}}
    )
    sheet = make_sheet(tmp_path, ["old"])
    other = existing_run(tmp_path, "old", files=(ArchivedFile("x", "f" * 32),))
    monkeypatch.setattr(cli, "experiment_runs", lambda accession: [other])
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--production", "--out", out)
    assert result.exit_code == 1, result.output
    record = ledger_record(out, "old", Environment.PRODUCTION)
    assert record.status is Status.FAILED
    assert record.attempts == 1
    assert "DIFFERENT" in record.errors[0]
    assert "NOT sent by this run" not in result.stdout


def test_cli_submit_test_service_never_asks_ena(
    runner, env, tmp_path, monkeypatch
):
    """On the TEST service an existing experiment is never looked up."""
    env.set_scenarios(
        {"old": {"outcome": "system_error", "message": EXISTS_MESSAGE}}
    )
    sheet = make_sheet(tmp_path, ["old"])

    def lookup(accession):
        raise AssertionError("ENA must not be asked")

    monkeypatch.setattr(cli, "experiment_runs", lookup)
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--test", "--out", out)
    assert result.exit_code == 1, result.output
    assert ledger_record(out, "old").status is Status.FAILED


def test_cli_accessions_after_a_complete_submit(
    runner, env, tmp_path, monkeypatch
):
    """submit suggests the table; accessions writes it and exits 0."""
    sheet = make_sheet(tmp_path, ["s1", "s2"])
    out = tmp_path / "out"
    done = run(runner, "submit", sheet, "--test", "--out", out)
    assert done.exit_code == 0, done.output
    flat = " ".join(done.stdout.split())
    assert "run: bulk-webincli accessions --test" in flat
    assert "bulk-webincli accessions --test SHEET" in (
        (out / "report.md").read_text()
    )
    # Needs no credentials, Java or jar.
    for name in ("WEBIN_USERNAME", "WEBIN_PASSWORD", "WEBIN_CLI_JAR"):
        monkeypatch.delenv(name)
    before = len(env.invocations())
    result = run(runner, "accessions", sheet, "--test", "--out", out)
    assert result.exit_code == 0, result.output
    assert "2 of 2 rows have ENA TEST accessions." in result.stdout
    table = tmp_path / "reads_with_accessions.tsv"
    assert f"Table: {table}" in " ".join(result.stdout.split())
    rows = [line.split("\t") for line in table.read_text().splitlines()]
    assert rows[0][-2:] == ["experiment_accession", "run_accession"]
    for row, name in zip(rows[1:], ["s1", "s2"], strict=True):
        record = ledger_record(out, name)
        assert row[-2:] == [
            record.accessions["experiment"],
            record.accessions["run"],
        ]
    assert len(env.invocations()) == before
    again = run(runner, "accessions", sheet, "--test", "--out", out)
    assert again.exit_code == 2
    assert "--force" in again.stderr
    forced = run(runner, "accessions", sheet, "--test", "-o", out, "--force")
    assert forced.exit_code == 0, forced.output


def test_cli_accessions_defaults_to_production(runner, env, tmp_path):
    """TEST submissions are not listed unless --test is given."""
    sheet = make_sheet(tmp_path, ["s1"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    result = run(runner, "accessions", sheet, "--out", out)
    assert result.exit_code == 1, result.output
    assert "0 of 1 rows have ENA PRODUCTION accessions." in result.stdout
    assert "row 2 (s1)" in result.stdout
    line = (tmp_path / "reads_with_accessions.tsv").read_text().splitlines()[1]
    assert line.endswith("\t\t")


def test_cli_accessions_without_record_is_a_usage_error(runner, env, tmp_path):
    """Before any submit there is nothing to list."""
    sheet = make_sheet(tmp_path, ["s1"])
    result = run(runner, "accessions", sheet)
    assert result.exit_code == 2
    assert "No record of submissions" in result.stderr
    assert not (tmp_path / "reads_with_accessions.tsv").exists()


def test_cli_no_accessions_hint_while_rows_are_unfinished(
    runner, env, tmp_path
):
    """The table is suggested only when every row is submitted."""
    env.set_scenarios({"bad": "validation_error"})
    sheet = make_sheet(tmp_path, ["good", "bad"])
    out = tmp_path / "out"
    failed = run(runner, "submit", sheet, "--test", "-o", out)
    assert failed.exit_code == 1
    assert "bulk-webincli accessions" not in failed.stdout
    assert "bulk-webincli accessions" not in (out / "report.md").read_text()
    valid = run(
        runner, "validate", make_sheet(tmp_path / "v", ["a"]), "--test"
    )
    assert valid.exit_code == 0
    assert "bulk-webincli accessions" not in valid.stdout


def test_cli_mixed_outcomes(runner, env, tmp_path):
    """Mixed outcomes give exit 1 and a report explaining each one."""
    env.set_scenarios(
        {
            "good": "ok",
            "invalid": {
                "outcome": "validation_error",
                "errors": ["Bad base in read 7"],
            },
            "server": {"outcome": "system_error", "message": "Server down"},
            "flaky": "flaky",
        }
    )
    sheet = make_sheet(
        tmp_path,
        ["good", "invalid", "server", "flaky", "nofile"],
        missing=("nofile",),
    )
    out = tmp_path / "out"
    result = run(runner, "validate", sheet, "--test", "--out", out)
    assert result.exit_code == 1
    assert ledger_statuses(out) == {
        "good": Status.VALIDATED,
        "invalid": Status.FAILED,
        "server": Status.FAILED,
        "flaky": Status.VALIDATED,
        "nofile": Status.PREFLIGHT_FAILED,
    }
    assert ledger_record(out, "server").attempts == 2
    assert ledger_record(out, "invalid").attempts == 1
    names = [c["name"] for c in runs(env)]
    assert sorted(names) == [
        "flaky",
        "flaky",
        "good",
        "invalid",
        "server",
        "server",
    ]
    report = (out / "report.md").read_text()
    assert "Bad base in read 7" in report
    assert "Server down" in report
    assert "Failed local checks" in report
    assert "not found" in report
    assert "Rows not done (3)" in result.stdout
    assert "Bad base in read 7" in result.stdout
    assert "run the same command again" in result.stdout


def test_cli_all_rows_fail_locally(runner, env, tmp_path, monkeypatch):
    """With every row failing local checks nothing is sent or asked."""
    monkeypatch.delenv("WEBIN_PASSWORD")
    monkeypatch.delenv("WEBIN_CLI_JAR")
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("a", "b"))
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--production", "--out", out)
    assert result.exit_code == 1
    assert runs(env) == []
    assert set(ledger_statuses(out, Environment.PRODUCTION).values()) == {
        Status.PREFLIGHT_FAILED
    }
    assert (out / "report.md").is_file()
    assert "not needed" in result.stderr


@pytest.mark.parametrize("flags", [[], ["--test", "--production"]])
def test_cli_submit_requires_one_service(runner, env, tmp_path, flags):
    """submit without exactly one of --test/--production is refused."""
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "submit", sheet, *flags, "-o", tmp_path / "out")
    assert result.exit_code == 2
    assert "--production" in result.stderr
    assert runs(env) == []
    assert not (tmp_path / "out").exists()


def test_cli_missing_credentials_not_a_tty(runner, env, tmp_path, monkeypatch):
    """Without credentials and no terminal, exit 2 naming the variables."""
    monkeypatch.delenv("WEBIN_PASSWORD")
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "validate", sheet, "-o", tmp_path / "out")
    assert result.exit_code == 2
    assert "WEBIN_USERNAME" in result.stderr
    assert "WEBIN_PASSWORD" in result.stderr
    assert runs(env) == []


def test_cli_prompts_for_credentials_on_tty(
    runner, env, tmp_path, monkeypatch
):
    """On a terminal the user is asked; the password is not echoed."""
    monkeypatch.delenv("WEBIN_USERNAME")
    monkeypatch.delenv("WEBIN_PASSWORD")
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    asked = []

    def fake_getpass(prompt, stream=None):
        asked.append(prompt)
        return env.password

    monkeypatch.setattr(getpass, "getpass", fake_getpass)
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    result = runner.invoke(
        cli.app,
        ["validate", str(sheet), "--test", "-o", str(out)],
        input=env.username + "\n",
    )
    assert result.exit_code == 0, result.output
    assert asked == ["Webin password: "]
    assert "Webin username" in result.stderr
    [call] = runs(env)
    assert f"-userName={env.username}" in call["argv"]
    assert call["password_env_matches"] is True
    assert env.password not in result.output


def test_cli_prompt_with_empty_password(runner, env, tmp_path, monkeypatch):
    """An empty password at the prompt is a setup error."""
    monkeypatch.delenv("WEBIN_PASSWORD")
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(getpass, "getpass", lambda prompt, stream=None: "")
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "validate", sheet, "-o", tmp_path / "out")
    assert result.exit_code == 2
    assert "both required" in result.stderr
    assert runs(env) == []


def test_cli_old_java(runner, env, tmp_path, monkeypatch):
    """Java older than 17 stops the run with exit 2."""
    monkeypatch.setenv("FAKE_JAVA_VERSION", "1.8.0_292")
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "validate", sheet, "-o", tmp_path / "out")
    assert result.exit_code == 2
    assert "Java 17" in result.stderr
    assert runs(env) == []


def test_cli_missing_jar(runner, env, tmp_path, monkeypatch):
    """Without a jar the user is told to run fetch-jar."""
    monkeypatch.delenv("WEBIN_CLI_JAR")
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "validate", sheet, "-o", tmp_path / "out")
    assert result.exit_code == 2
    assert "bulk-webincli fetch-jar" in result.stderr


def test_cli_explicit_jar(runner, env, tmp_path, monkeypatch):
    """--jar picks the jar passed to Java."""
    monkeypatch.delenv("WEBIN_CLI_JAR")
    sheet = make_sheet(tmp_path, ["a"])
    result = run(
        runner, "validate", sheet, "--jar", env.jar, "-o", tmp_path / "out"
    )
    assert result.exit_code == 0, result.output
    assert runs(env)[0]["jar"] == str(env.jar)


@pytest.mark.parametrize(
    "args",
    [
        ["--java-mem", "lots"],
        ["--jobs", "0"],
        ["--retries", "1"],
        ["--timeout", "0"],
        ["--timeout", "soon"],
        ["--resume"],
    ],
)
def test_cli_bad_options(runner, env, tmp_path, args):
    """Invalid option values are usage errors before anything runs."""
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "validate", sheet, *args)
    assert result.exit_code == 2
    assert runs(env) == []


def test_cli_passes_backend_options(runner, env, tmp_path):
    """Java memory, center name and ascp reach Webin-CLI."""
    sheet = make_sheet(tmp_path, ["a"])
    result = run(
        runner,
        "validate",
        sheet,
        "-o",
        tmp_path / "out",
        "--java-mem",
        "512m",
        "--center-name",
        "My Centre",
        "--ascp",
    )
    assert result.exit_code == 0, result.output
    [call] = runs(env)
    assert "-Xmx512m" in call["jvm_options"]
    assert "-centerName=My Centre" in call["argv"]
    assert "-ascp" in call["argv"]


def test_cli_resource_warnings(runner, env, tmp_path, monkeypatch):
    """Many jobs and too much memory are warned about, not refused."""
    monkeypatch.setattr(workflow, "physical_memory", lambda: 1024**3)
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "validate", sheet, "-j", 17, "-o", tmp_path / "out")
    assert result.exit_code == 0, result.output
    assert "--jobs 17 is a lot" in result.stderr
    assert "more than this machine's" in result.stderr


def test_cli_interrupt_writes_reports_and_exits_130(
    runner, env, tmp_path, monkeypatch
):
    """Ctrl-C mid-run cancels the rest, writes reports, exits 130."""
    env.set_scenarios({"a": "ok", "*": {"outcome": "ok", "sleep": 30}})
    original = console.RunDisplay.finished
    calls = []

    def finished(self, result):
        original(self, result)
        if not calls:
            calls.append(result)
            raise KeyboardInterrupt

    monkeypatch.setattr(console.RunDisplay, "finished", finished)
    sheet = make_sheet(tmp_path, ["a", "b", "c"])
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--test", "-j", 1, "-o", out)
    assert result.exit_code == 130
    assert ledger_statuses(out) == {
        "a": Status.SUBMITTED,
        "b": Status.CANCELLED,
        "c": Status.CANCELLED,
    }
    assert "interrupted" in (out / "report.md").read_text()
    assert "interrupted by Ctrl-C" in result.stdout
    # cancelled submits leave ENA's state unknown: check those first
    assert result.stdout.index("Webin portal") < result.stdout.index(
        "Then run the same command again to carry on"
    )


def test_cli_no_time_limit_by_default(runner, env, tmp_path, monkeypatch):
    """Without --timeout Webin-CLI is given no time limit."""
    seen = []
    real = cli.WebinCliSettings

    def settings(**kwargs):
        seen.append(kwargs["timeout"])
        return real(**kwargs)

    monkeypatch.setattr(cli, "WebinCliSettings", settings)
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "submit", sheet, "--test", "-o", tmp_path / "o")
    assert result.exit_code == 0, result.output
    assert seen == [None]
    assert "--timeout" not in result.stderr


@pytest.mark.slow
def test_cli_submit_timeout_stops_row_with_unknown_state(
    runner, env, tmp_path
):
    """A submit over the limit is stopped once, flagged and not retried."""
    env.set_scenarios({"hang": "hang"})
    sheet = make_sheet(tmp_path, ["hang", "fine"])
    out = tmp_path / "out"
    result = run(
        runner, "submit", sheet, "--test", "-o", out, "--timeout", "0.1"
    )
    assert result.exit_code == 1, result.output
    assert "--timeout 0.1: a row still running after 0.1 minutes" in (
        " ".join(result.stderr.split())
    )
    assert ledger_statuses(out) == {
        "hang": Status.FAILED,
        "fine": Status.SUBMITTED,
    }
    record = ledger_record(out, "hang")
    assert record.attempts == 1
    assert "within the time limit of 6 s" in record.errors[0]
    assert "whether ENA received the submission is unknown" in record.errors[0]
    assert "Submission state unknown" in result.stdout
    hung = [c for c in runs(env) if "hang" in " ".join(c["argv"])]
    assert len(hung) == 1 and hung[0]["killed"] is True


def test_cli_validate_timeout_gives_no_submit_warning(runner, env, tmp_path):
    """The unknown-state warning is about submit only."""
    sheet = make_sheet(tmp_path, ["a"])
    result = run(
        runner,
        "validate",
        sheet,
        "--test",
        "-o",
        tmp_path / "o",
        "--timeout",
        "5",
    )
    assert result.exit_code == 0, result.output
    assert "--timeout" not in result.stderr


def test_cli_sigterm_exits_143(runner, env, tmp_path, monkeypatch):
    """SIGTERM is handled like Ctrl-C and exits 143."""
    env.set_scenarios({"hang": "hang"})
    original = console.RunDisplay.started

    def started(self, task):
        original(self, task)
        env.wait_started(task.output_dir)
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(console.RunDisplay, "started", started)
    before = signal.getsignal(signal.SIGTERM)
    sheet = make_sheet(tmp_path, ["hang"])
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--test", "-o", out)
    assert result.exit_code == 143
    assert signal.getsignal(signal.SIGTERM) is before
    assert ledger_statuses(out) == {"hang": Status.CANCELLED}
    assert runs(env)[0]["killed"] is True
    assert "SIGTERM" in result.stdout


def test_cli_interrupt_before_run(runner, env, tmp_path, monkeypatch):
    """Ctrl-C during setup exits 130 without a traceback."""

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_backend", interrupted)
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "validate", sheet, "-o", tmp_path / "out")
    assert result.exit_code == 130
    assert "Interrupted by Ctrl-C" in result.stderr


def test_cli_unexpected_error_still_writes_reports(
    runner, env, tmp_path, monkeypatch
):
    """An unexpected error exits 1 after writing what is known."""

    def broken(self, result):
        raise RuntimeError("boom")

    monkeypatch.setattr(console.RunDisplay, "finished", broken)
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    result = runner.invoke(
        cli.app, ["validate", str(sheet), "--test", "-o", str(out)]
    )
    assert result.exit_code == 1
    assert isinstance(result.exception, RuntimeError)
    assert (out / "results.tsv").is_file()
    assert (out / "report.md").is_file()


# ---------------------------------------------------------------------------
# Concurrency and password safety
# ---------------------------------------------------------------------------


def peak_overlap(calls):
    events = sorted(
        [(c["start"], 1) for c in calls] + [(c["end"], -1) for c in calls]
    )
    peak = level = 0
    for _, step in events:
        level += step
        peak = max(peak, level)
    return peak


def test_cli_rows_run_in_parallel(runner, env, tmp_path):
    """With --jobs 4 rows overlap and wall time is well under the sum."""
    env.set_scenarios({"*": {"outcome": "ok", "sleep": 0.3}})
    names = [f"s{i}" for i in range(8)]
    sheet = make_sheet(tmp_path, names)
    out = tmp_path / "out"
    result = run(runner, "validate", sheet, "-j", 4, "-o", out)
    assert result.exit_code == 0, result.output
    calls = runs(env)
    assert len(calls) == 8
    assert peak_overlap(calls) >= 3
    wall = max(c["end"] for c in calls) - min(c["start"] for c in calls)
    summed = sum(c["end"] - c["start"] for c in calls)
    assert wall < summed * 0.6
    assert len({output_dir_of(c) for c in calls}) == 8
    assert "faster than running one at a time" in result.stdout


@pytest.mark.slow
def test_cli_rows_run_one_at_a_time_with_one_job(runner, env, tmp_path):
    """With --jobs 1 no two rows overlap."""
    env.set_scenarios({"*": {"outcome": "ok", "sleep": 0.3}})
    sheet = make_sheet(tmp_path, [f"s{i}" for i in range(8)])
    result = run(runner, "validate", sheet, "-j", 1, "-o", tmp_path / "o")
    assert result.exit_code == 0, result.output
    calls = runs(env)
    assert len(calls) == 8
    assert peak_overlap(calls) == 1


def test_cli_password_never_written_or_shown(runner, env, tmp_path):
    """The password is in nothing this tool writes or prints, nor argv.

    Webin-CLI's own folder (webin/) is excluded: only the fake's
    artificial leak scenario writes the password there.
    """
    env.set_scenarios(
        {
            "ok": "ok",
            "invalid": "validation_error",
            "leak": "leak_password",
            "server": "system_error",
        }
    )
    sheet = make_sheet(
        tmp_path / "data",
        ["ok", "invalid", "leak", "server", "gone"],
        missing=("gone",),
    )
    out = tmp_path / "out"
    outputs = []
    for args in (
        ["validate", sheet, "--test"],
        ["submit", sheet, "--test"],
        ["submit", sheet, "--test"],
        ["submit", sheet, "--production"],
    ):
        result = run(runner, *args, "-o", out)
        assert result.exit_code == 1
        outputs.append(result.stdout + result.stderr)
    secret = env.password
    assert all(secret not in text for text in outputs)
    files = [
        p
        for p in out.rglob("*")
        if p.is_file() and not p.is_relative_to(out / "webin")
    ]
    kinds = {p.relative_to(out).parts[0] for p in files}
    assert {"logs", "manifests", "history", "results.tsv", "report.md"} <= (
        kinds
    )
    assert len(files) > 15
    for path in files:
        assert secret.encode() not in path.read_bytes(), path
    assert not any(c["password_in_argv"] for c in env.invocations())
    calls = runs(env)
    assert calls
    assert all(c["password_env_matches"] for c in calls)
    leak_logs = list(out.glob("logs/*/leak.log"))
    assert len(leak_logs) == 2


# ---------------------------------------------------------------------------
# synth
# ---------------------------------------------------------------------------


def test_cli_synth_writes_files_and_warns_about_placeholders(
    runner, tmp_path, monkeypatch
):
    """synth reports its files and the placeholder accessions."""
    monkeypatch.setenv("COLUMNS", "200")
    out = tmp_path / "synth"
    args = [
        "synth",
        out,
        "--samples",
        2,
        "--size-mb",
        0.01,
        "--read-length",
        60,
        "--jobs",
        1,
    ]
    result = run(runner, *args)
    assert result.exit_code == 0, result.output
    assert "synth_001" in result.stdout
    assert " kB" in result.stdout
    assert "KiB" not in result.stdout
    assert str(out / "reads.tsv") in result.stdout
    assert "placeholder" in result.stderr
    assert "only works with" in result.stderr
    assert "Generated synth_002" in result.stderr
    check = run(runner, "check", out / "reads.tsv", "-o", tmp_path / "c")
    assert check.exit_code == 0, check.output
    again = run(runner, *args)
    assert again.exit_code == 2
    assert "refusing to overwrite" in again.stderr


def test_cli_synth_with_accessions_has_no_warning(runner, tmp_path):
    """Real accessions remove the placeholder warning."""
    result = run(
        runner,
        "synth",
        tmp_path / "s",
        "--samples",
        1,
        "--size-mb",
        0.01,
        "--single",
        "--study",
        "PRJEB1",
        "--sample",
        "ERS1",
        "--jobs",
        1,
        "--prefix",
        "bench",
    )
    assert result.exit_code == 0, result.output
    assert "placeholder" not in result.output
    assert "PRJEB1" in (tmp_path / "s" / "reads.tsv").read_text()
    files = sorted(p.name for p in (tmp_path / "s").glob("*.fastq.gz"))
    assert len(files) == 1
    assert files[0].startswith("bench_")


def test_cli_synth_invalid_config(runner, tmp_path):
    """Invalid synth options exit 2 with the reason."""
    result = run(runner, "synth", tmp_path / "s", "--samples", 0)
    assert result.exit_code == 2
    assert "samples" in result.stderr


def test_cli_synth_interrupted(runner, tmp_path, monkeypatch):
    """Ctrl-C while generating exits 130."""

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "generate", interrupted)
    result = run(runner, "synth", tmp_path / "s", "--jobs", 1)
    assert result.exit_code == 130


# ---------------------------------------------------------------------------
# fetch-jar
# ---------------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}

    def geturl(self):
        return "https://github.com/fake"


def test_cli_fetch_jar(runner, tmp_path, monkeypatch):
    """fetch-jar downloads, verifies and prints the jar path."""
    data = b"PK fake jar" * 1000
    urls = []

    def opener(url, timeout):
        urls.append(url)
        return FakeResponse(data)

    monkeypatch.setattr(
        webin_cli, "WEBIN_CLI_SHA256", hashlib.sha256(data).hexdigest()
    )
    monkeypatch.setattr(
        cli, "fetch_jar", functools.partial(webin_cli.fetch_jar, opener=opener)
    )
    result = run(runner, "fetch-jar")
    assert result.exit_code == 0, result.output
    jar = webin_cli.cache_dir() / "webin-cli-11.0.0.jar"
    assert jar.read_bytes() == data
    assert str(jar) in result.stdout
    assert urls and urls[0].startswith("https://github.com/")
    again = run(runner, "fetch-jar")
    assert again.exit_code == 0
    assert len(urls) == 1
    forced = run(runner, "fetch-jar", "--force")
    assert forced.exit_code == 0
    assert len(urls) == 2


def test_cli_fetch_jar_failure(runner, monkeypatch):
    """A failed download exits 2 with advice."""

    def opener(url, timeout):
        raise OSError("network unreachable")

    monkeypatch.setattr(
        cli, "fetch_jar", functools.partial(webin_cli.fetch_jar, opener=opener)
    )
    result = run(runner, "fetch-jar")
    assert result.exit_code == 2
    assert "network unreachable" in result.stderr


def test_cli_fetch_jar_interrupted(runner, monkeypatch):
    """Ctrl-C during the download exits 130."""

    def interrupted(**kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "fetch_jar", interrupted)
    assert run(runner, "fetch-jar").exit_code == 130


def test_cli_stdin_is_tty_without_stdin(monkeypatch):
    """A missing or closed stdin counts as not a terminal."""
    monkeypatch.setattr("sys.stdin", None)
    assert cli._stdin_is_tty() is False


def test_cli_bad_ledger_is_never_overwritten(runner, env, tmp_path):
    """An unreadable earlier ledger stops the run with exit 2."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    out.mkdir()
    (out / "results.tsv").write_text("garbage\n")
    result = run(runner, "validate", sheet, "-o", out)
    assert result.exit_code == 2
    assert "never overwritten" in result.stderr
    assert (out / "results.tsv").read_text() == "garbage\n"
    assert runs(env) == []


# ---------------------------------------------------------------------------
# The cumulative record: carrying on where the last run stopped
# ---------------------------------------------------------------------------


def test_cli_submit_validate_submit_sends_nothing_twice(runner, env, tmp_path):
    """(i) submit, validate, submit on TEST: one submission, all recorded."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    out = tmp_path / "out"
    first = run(runner, "submit", sheet, "--test", "-o", out)
    assert first.exit_code == 0, first.output
    assert len(runs(env)) == 2
    validate = run(runner, "validate", sheet, "--test", "-o", out)
    assert validate.exit_code == 0, validate.output
    again = run(runner, "submit", sheet, "--test", "-o", out)
    assert again.exit_code == 0, again.output
    assert len(runs(env)) == 2
    assert ledger_statuses(out) == {
        "a": Status.SUBMITTED,
        "b": Status.SUBMITTED,
    }
    assert ledger_record(out, "a").accessions["run"] == "ERR0000001"
    report = (out / "report.md").read_text()
    assert "### Skipped (2)" in report
    assert report.count("ERR0000001") == 2
    assert "SKIPPED" in again.stderr
    assert "ERR0000001" in again.stderr


def test_cli_submit_twice_sends_once(runner, env, tmp_path):
    """(ii) A second identical submit sends nothing and exits 0."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    ledger = (out / "results.tsv").read_text()
    second = run(runner, "submit", sheet, "--test", "-o", out)
    assert second.exit_code == 0, second.output
    assert len(runs(env)) == 1
    assert (out / "results.tsv").read_text() == ledger
    assert "Webin-CLI not needed" in second.stderr


def test_cli_test_production_test_keeps_both_services(runner, env, tmp_path):
    """(iii) Both services' accessions are kept; nothing is re-sent."""
    env.set_scenarios({"*": {"outcome": "ok", "accessions": {"run": "ERR_T"}}})
    sheet = make_sheet(tmp_path, ["a", "b"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    test_dirs = {output_dir_of(c) for c in runs(env)}
    env.set_scenarios({"*": {"outcome": "ok", "accessions": {"run": "ERR_P"}}})
    production = run(runner, "submit", sheet, "--production", "-o", out)
    assert production.exit_code == 0, production.output
    assert len(runs(env)) == 4
    production_dirs = {output_dir_of(c) for c in runs(env)[2:]}
    assert not production_dirs & test_dirs
    assert all("/webin/production/" in d for d in production_dirs)
    assert all("/webin/test/" in d for d in test_dirs)
    third = run(runner, "submit", sheet, "--test", "-o", out)
    assert third.exit_code == 0, third.output
    assert len(runs(env)) == 4
    assert ledger_record(out, "a").accessions == {"run": "ERR_T"}
    assert ledger_record(out, "a", Environment.PRODUCTION).accessions == {
        "run": "ERR_P"
    }
    assert len(read_ledger(out / "results.tsv")) == 4
    assert (out / "logs" / "test" / "a.log").is_file()
    assert (out / "logs" / "production" / "a.log").is_file()


def test_cli_same_sheet_name_in_two_folders(runner, env, tmp_path):
    """(iv) Two reads.tsv in different folders never share a record."""
    one = make_sheet(tmp_path / "one", ["a"])
    two = make_sheet(tmp_path / "two", ["a"])
    assert run(runner, "submit", one, "--test").exit_code == 0
    result = run(runner, "submit", two, "--test")
    assert result.exit_code == 0, result.output
    assert len(runs(env)) == 2
    for folder in ("one", "two"):
        out = tmp_path / folder / "webin-runs" / "reads"
        assert ledger_statuses(out) == {"a": Status.SUBMITTED}


def touch_later(path):
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))


def rewrite_data(path, text="@x\nACGTACGT\n+\nIIIIIIII\n"):
    path.write_bytes(gzip.compress(text.encode(), mtime=0))


def test_cli_edited_rows(runner, env, tmp_path):
    """(v) Edited validated rows are validated again; submitted are not."""
    sheet = make_sheet(tmp_path, ["val", "sub", "same"])
    out = tmp_path / "out"
    assert run(runner, "validate", sheet, "--test", "-o", out).exit_code == 0
    assert run(runner, "validate", sheet, "--test", "-o", out).exit_code == 0
    assert len(runs(env)) == 3
    touch_later(tmp_path / "val_1.fastq.gz")
    touched = run(runner, "validate", sheet, "--test", "-o", out)
    assert touched.exit_code == 0
    assert len(runs(env)) == 3
    rewrite_data(tmp_path / "val_1.fastq.gz")
    result = run(runner, "validate", sheet, "--test", "-o", out)
    assert result.exit_code == 0
    assert [c["name"] for c in runs(env)[3:]] == ["val"]
    rerun = run(runner, "validate", sheet, "--test", "-o", out, "--rerun")
    assert rerun.exit_code == 0
    assert len(runs(env)) == 7
    sub_sheet = make_sheet(tmp_path / "s", ["sub"])
    sub_out = tmp_path / "sub-out"
    assert (
        run(runner, "submit", sub_sheet, "--test", "-o", sub_out).exit_code
        == 0
    )
    touch_later(tmp_path / "s" / "sub_2.fastq.gz")
    quiet = run(runner, "submit", sub_sheet, "--test", "-o", sub_out)
    assert quiet.exit_code == 0
    assert "attention" not in quiet.output.lower()
    rewrite_data(tmp_path / "s" / "sub_2.fastq.gz")
    flagged = run(runner, "submit", sub_sheet, "--test", "-o", sub_out)
    assert flagged.exit_code == 0, flagged.output
    assert len(runs(env)) == 8
    assert "Needs your attention (1)" in flagged.stdout
    assert "a data file differs" in flagged.stdout
    assert "Read the rows under 'Needs your attention' first." in (
        flagged.stdout
    )
    assert "NOT sent again" in flagged.stdout
    assert "NOT sent again" in flagged.stderr
    report = (sub_out / "report.md").read_text()
    assert "> **Attention: `sub` (sheet row 2).**" in report
    assert "new experiment_name" in report
    validate = run(runner, "validate", sub_sheet, "--test", "-o", sub_out)
    assert validate.exit_code == 0
    assert len(runs(env)) == 8


def test_cli_unparsable_row_sharing_a_submitted_name(runner, env, tmp_path):
    """(vi) An unreadable row named like a submitted one is separate."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    make_sheet(tmp_path, ["a"], rows=[{"experiment_name": "a"}])
    result = run(runner, "submit", sheet, "--test", "-o", out)
    assert result.exit_code == 1
    assert ledger_statuses(out) == {"a": Status.SUBMITTED}
    assert ledger_record(out, "a").accessions["run"] == "ERR0000001"
    report = (out / "report.md").read_text()
    assert "`row 3` (sheet row 3)" in report
    assert "experiment_name in the sheet: 'a'" in report
    assert len(runs(env)) == 1


def test_cli_failure_before_first_write_keeps_record(
    runner, env, tmp_path, monkeypatch
):
    """(vii) A failure after planning leaves a complete record."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    make_sheet(tmp_path, ["a", "b", "c"])

    def broken(*args, **kwargs):
        raise RuntimeError("cannot build task")

    monkeypatch.setattr(workflow, "WebinCliTask", broken)
    result = runner.invoke(
        cli.app, ["submit", str(sheet), "--test", "-o", str(out)]
    )
    assert result.exit_code == 1
    assert isinstance(result.exception, RuntimeError)
    assert ledger_statuses(out) == {
        "a": Status.SUBMITTED,
        "b": Status.SUBMITTED,
        "c": Status.CANCELLED,
    }
    assert len(runs(env)) == 2


def test_cli_concurrent_runs_on_one_out(runner, env, tmp_path):
    """(viii) A second run on a locked output folder exits 2."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    with workflow.lock_output(out.resolve()):
        for args in (
            ["submit", sheet, "--test", "-o", out],
            ["validate", sheet, "-o", out],
            ["check", sheet, "-o", out],
        ):
            result = run(runner, *args)
            assert result.exit_code == 2
            assert "Another bulk-webincli run is using" in result.stderr
    assert runs(env) == []
    assert not (out / "results.tsv").exists()
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0


def test_cli_subprocess_survives_two_rapid_ctrl_c(env, tmp_path):
    """(ix) Two quick SIGINTs: exit 130 with ledger and report written."""
    env.set_scenarios({"a": "ok", "*": "hang"})
    sheet = make_sheet(tmp_path, ["a", "b", "c"])
    out = tmp_path / "out"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from ena_bulk_webincli.cli import app; app()",
            "submit",
            str(sheet),
            "--test",
            "-o",
            str(out),
            "-j",
            "3",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for name in ("b", "c"):
            env.wait_started(out / "webin" / "test" / name, timeout=30)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if "\ta\t" in (out / "results.tsv").read_text():
                break
            time.sleep(0.05)
        proc.send_signal(signal.SIGINT)
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=60)
    finally:
        proc.kill()
    assert proc.returncode == 130, stderr
    assert ledger_statuses(out) == {
        "a": Status.SUBMITTED,
        "b": Status.CANCELLED,
        "c": Status.CANCELLED,
    }
    assert "interrupted" in (out / "report.md").read_text()
    killed = {c["name"] for c in runs(env) if c.get("killed")}
    assert killed == {"b", "c"}
    assert "Traceback" not in stderr
    assert "interrupted by Ctrl-C" in stdout


def test_cli_unencodable_password_exits_2(runner, env, tmp_path, monkeypatch):
    """A password that is not valid text is refused before anything."""
    monkeypatch.setenv("WEBIN_PASSWORD", "pw\udcff")
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--test", "-o", out)
    assert result.exit_code == 2
    assert "password" in result.stderr
    assert runs(env) == []
    assert not (out / "results.tsv").exists()


def test_cli_unwritable_ledger_prints_accessions(
    runner, env, tmp_path, monkeypatch
):
    """If results.tsv cannot be saved, the accessions go to stdout."""
    real = workflow.write_ledger
    writes = []

    def flaky_disk(path, results):
        writes.append(1)
        if len(writes) == 1:
            real(path, results)
        else:
            raise OSError("disk full")

    monkeypatch.setattr(workflow, "write_ledger", flaky_disk)
    env.set_scenarios({"*": {"outcome": "ok", "accessions": {"run": "ERR42"}}})
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--test", "-o", out)
    assert result.exit_code == 1
    assert "Could not write" in result.stderr
    assert "disk full" in result.stderr
    assert "row 2  a  run=ERR42" in result.stdout
    assert (out / "report.md").is_file()


def test_cli_unwritable_report_exits_1(runner, env, tmp_path, monkeypatch):
    """A report that cannot be written is an error; the ledger is kept."""

    def no_report(path, info, results):
        raise OSError("read-only")

    monkeypatch.setattr(workflow, "write_report", no_report)
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--test", "-o", out)
    assert result.exit_code == 1
    assert "read-only" in result.stderr
    assert ledger_statuses(out) == {"a": Status.SUBMITTED}


@pytest.mark.parametrize("where", ["results.tsv", "history/x/reads.tsv"])
def test_cli_sheet_inside_out_is_refused(runner, env, tmp_path, where):
    """The sheet may not be one of the tool's own outputs."""
    data = tmp_path / "data"
    source = make_sheet(data, ["a"])
    out = tmp_path / "out"
    sheet = out / where
    sheet.parent.mkdir(parents=True)
    sheet.write_text(source.read_text())
    for command in (["check"], ["validate"]):
        result = run(runner, *command, sheet, "--data-dir", data, "-o", out)
        assert result.exit_code == 2
        assert "own output files" in result.stderr


def test_cli_escape_sequences_from_webin_cli_are_neutralised(
    runner, env, tmp_path
):
    """Control characters in Webin-CLI messages never reach the output."""
    env.set_scenarios(
        {"*": {"outcome": "user_error", "message": "\x1b]0;x\x07\x1b[2Jbad"}}
    )
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "validate", sheet, "-o", tmp_path / "out")
    assert result.exit_code == 1
    assert "bad" in result.stdout


def test_cli_termination_signals_go_to_the_sigint_handler():
    """SIGTERM/SIGHUP reach whatever handles Ctrl-C; SIGINT is untouched."""
    before = signal.getsignal(signal.SIGTERM)
    with cli.interrupt_on_termination() as log:
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGTERM)
        assert log.received == signal.SIGTERM
        seen = []
        old = signal.signal(signal.SIGINT, lambda *args: seen.append(args[0]))
        try:
            signal.raise_signal(signal.SIGHUP)
            signal.raise_signal(signal.SIGTERM)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            with pytest.raises(KeyboardInterrupt):
                signal.raise_signal(signal.SIGHUP)
        finally:
            signal.signal(signal.SIGINT, old)
        assert seen == [signal.SIGINT, signal.SIGINT]
    assert log.received == signal.SIGTERM
    assert log.exit() == (143, "SIGTERM")
    assert signal.getsignal(signal.SIGTERM) is before


def test_cli_help_is_simple(runner):
    """Main help lists the main commands first; options are grouped."""
    main = run(runner, "--help").stdout
    assert main.index("check") < main.index("Setup and testing")
    assert main.index("Setup and testing") < main.index("fetch-jar")
    submit = run(runner, "submit", "--help").stdout
    for gone in ("--retries", "--resume", "--rerun"):
        assert gone not in submit
    assert submit.index("Advanced") < submit.index("--timeout")
    flat = " ".join(submit.replace("│", " ").split())
    assert "Off unless given" in flat
    assert "may or may not have reached ENA" in flat
    assert "checked in the Webin portal" in flat
    assert submit.index("--jobs") < submit.index("Advanced")
    assert submit.index("Advanced") < submit.index("--java-mem")
    assert "same --out" in submit
    assert "nothing here stops a second submission" in submit
    assert submit.index("Advanced") < submit.index("--new-record")
    validate = run(runner, "validate", "--help").stdout
    assert "--rerun" in validate
    assert "--resume" not in validate


def test_cli_history_note_comes_before_rows(runner, env, tmp_path):
    """The copy-to-history note is printed before the first row line."""
    sheet = make_sheet(tmp_path, ["a"], rows=[{"experiment_name": "x"}])
    out = tmp_path / "out"
    run(runner, "validate", sheet, "--test", "-o", out)
    result = run(runner, "validate", sheet, "--test", "-o", out)
    err = result.stderr
    assert "copied to" in err
    assert err.index("copied to") < err.index("SKIPPED")
    assert err.index("SKIPPED") < err.index("PREFLIGHT_FAILED")
    assert "unless --test" not in err


# ---------------------------------------------------------------------------
# Edges of the record
# ---------------------------------------------------------------------------


def test_cli_header_says_new_or_continued_record(runner, env, tmp_path):
    """The header says whether a record is started or continued."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    first = run(runner, "submit", sheet, "--test", "-o", out)
    assert f"Starting a new record in {out}" in first.stderr.replace(
        "\n          ", ""
    )
    make_sheet(tmp_path, ["a", "b"])
    second = run(runner, "submit", sheet, "--test", "-o", out)
    assert "Continuing the record in" in second.stderr
    assert "1 rows already submitted to ENA TEST" in second.stderr


def test_cli_renamed_sheet_does_not_silently_start_a_new_record(
    runner, env, tmp_path
):
    """A renamed sheet is stopped from re-submitting; --new-record goes."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    assert run(runner, "submit", sheet, "--test").exit_code == 0
    renamed = sheet.rename(tmp_path / "renamed.tsv")
    result = run(runner, "submit", renamed, "--test")
    assert result.exit_code == 2
    old = (tmp_path / "webin-runs" / "reads").resolve()
    assert f"--out {old}" in result.stderr.replace("\n", " ")
    assert "--new-record" in result.stderr
    assert len(runs(env)) == 2
    resumed = run(runner, "submit", renamed, "--test", "--out", old)
    assert resumed.exit_code == 0
    assert len(runs(env)) == 2
    validate = run(runner, "validate", renamed, "--test")
    assert validate.exit_code == 0
    forced = run(runner, "submit", renamed, "--test", "--new-record")
    assert forced.exit_code == 0, forced.output
    assert len(runs(env)) == 6


def test_cli_refuses_another_account(runner, env, tmp_path, monkeypatch):
    """A record kept for one Webin account is not mixed with another."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    make_sheet(tmp_path, ["a", "b"])
    monkeypatch.setenv("WEBIN_USERNAME", "Webin-99999")
    result = run(runner, "submit", sheet, "--test", "-o", out)
    assert result.exit_code == 2
    assert "belongs to Webin account Webin-00000" in result.stderr
    assert "Webin-99999" in result.stderr
    assert len(runs(env)) == 1
    other_service = run(runner, "submit", sheet, "--production", "-o", out)
    assert other_service.exit_code == 0, other_service.output


def test_cli_refuses_submission_line_without_service(runner, env, tmp_path):
    """A hand-edited submitted line without a service stops the run."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    ledger = out / "results.tsv"
    lines = ledger.read_text().splitlines()
    column = lines[0].split("\t").index("environment")
    cells = lines[1].split("\t")
    cells[column] = ""
    ledger.write_text("\n".join([lines[0], "\t".join(cells)]) + "\n")
    for command in (["submit", "--test"], ["validate"]):
        result = run(runner, command[0], sheet, *command[1:], "-o", out)
        assert result.exit_code == 2
        assert "without saying to which service" in result.stderr
    assert len(runs(env)) == 1


def test_cli_warns_when_locking_is_unsupported(
    runner, env, tmp_path, monkeypatch
):
    """Without file locking the run goes ahead with one warning."""

    def unsupported(fd, operation):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(workflow.fcntl, "flock", unsupported)
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "submit", sheet, "--test", "-o", tmp_path / "out")
    assert result.exit_code == 0, result.output
    assert result.stderr.count("does not support locking") == 1
    assert runs(env)[0]["argv"]
    check = run(runner, "check", sheet, "-o", tmp_path / "out")
    assert "does not support locking" in check.stderr


def tool_process(sheet, out, *extra):
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from ena_bulk_webincli.cli import app; app()",
            "submit",
            str(sheet),
            "--test",
            "-o",
            str(out),
            *extra,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_cli_leftover_webin_cli_keeps_the_lock(runner, env, tmp_path):
    """After a hard kill, a still-running Webin-CLI blocks a new run."""
    env.set_scenarios({"a": "hang"})
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    proc = tool_process(sheet, out)
    fake_pid = None
    try:
        fake_pid = env.wait_started(out / "webin" / "test" / "a", timeout=30)
        proc.kill()
        proc.wait(timeout=30)
        result = run(runner, "submit", sheet, "--test", "-o", out)
        assert result.exit_code == 2
        assert "left over from an interrupted run" in result.stderr
    finally:
        proc.kill()
        if fake_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(fake_pid, signal.SIGKILL)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            os.kill(fake_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    env.set_scenarios({"a": "ok"})
    after = run(runner, "submit", sheet, "--test", "-o", out)
    assert after.exit_code == 0, after.output


def test_cli_abort_still_prints_unsaved_accessions(
    runner, env, tmp_path, monkeypatch
):
    """Exception plus unwritable ledger: accessions are printed first."""
    real = workflow.write_ledger
    writes = []

    def flaky_disk(path, results):
        writes.append(1)
        if len(writes) == 1:
            real(path, results)
        else:
            raise OSError("disk full")

    def broken(self, result):
        raise RuntimeError("display broke")

    monkeypatch.setattr(workflow, "write_ledger", flaky_disk)
    monkeypatch.setattr(console.RunDisplay, "finished", broken)
    env.set_scenarios({"*": {"outcome": "ok", "accessions": {"run": "ERR77"}}})
    sheet = make_sheet(tmp_path, ["a"])
    result = runner.invoke(
        cli.app, ["submit", str(sheet), "--test", "-o", str(tmp_path / "o")]
    )
    assert result.exit_code == 1
    assert isinstance(result.exception, RuntimeError)
    assert "row 2  a  run=ERR77" in result.stdout
    assert "Could not write" in result.stderr


def test_cli_sigterm_with_webin_cli_ignoring_it(
    runner, env, tmp_path, monkeypatch
):
    """A Webin-CLI ignoring SIGTERM is killed; exit 143, ledger kept."""
    monkeypatch.setattr(webin_cli, "_KILL_GRACE", 0.5)
    env.set_scenarios({"stubborn": {"outcome": "hang", "ignore_term": True}})
    original = console.RunDisplay.started
    pids = []

    def started(self, task):
        original(self, task)
        pids.append(env.wait_started(task.output_dir))
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(console.RunDisplay, "started", started)
    sheet = make_sheet(tmp_path, ["stubborn"])
    out = tmp_path / "out"
    begin = time.monotonic()
    result = run(runner, "submit", sheet, "--test", "-o", out)
    assert time.monotonic() - begin < 20
    assert result.exit_code == 143
    assert ledger_statuses(out) == {"stubborn": Status.CANCELLED}
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


def test_cli_unknown_outcome_is_not_ok(runner, env, tmp_path):
    """A submission without evidence exits 1 and points at the portal."""
    env.set_scenarios(
        {"*": {"outcome": "ok", "receipt": False, "stdout_accessions": False}}
    )
    sheet = make_sheet(tmp_path, ["a"])
    result = run(runner, "submit", sheet, "--test", "-o", tmp_path / "out")
    assert result.exit_code == 1
    assert "Needs your attention" in result.stdout
    assert "First check the rows under 'Needs your attention'" in (
        result.stdout
    )
    assert "Fix the rows above" not in result.stdout


def test_cli_changed_but_not_resent_exits_0(runner, env, tmp_path):
    """A changed submitted row is flagged but is not an error."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    make_sheet(tmp_path, ["a"], instrument="Illumina NovaSeq 6000")
    result = run(runner, "submit", sheet, "--test", "-o", out)
    assert result.exit_code == 0
    assert "the sheet row differs" in result.stdout
    assert len(runs(env)) == 1
