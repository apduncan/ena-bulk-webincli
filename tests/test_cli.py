import functools
import getpass
import hashlib
import io
import os
import re
import signal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ena_bulk_webincli import __version__, cli, console
from ena_bulk_webincli.backends import webin_cli
from ena_bulk_webincli.config import Environment
from ena_bulk_webincli.core.ledger import read_ledger
from ena_bulk_webincli.core.task import Status
from ena_bulk_webincli.reads import workflow
from tests.reads.test_workflow import make_sheet

ANSI = re.compile(r"\x1b\[")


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
    assert not ANSI.search(result.output), "control codes in output"
    return result


def runs(fake):
    """Webin-CLI validate/submit calls, without the -version probes."""
    return [c for c in fake.invocations() if "-version" not in c["argv"]]


def ledger_statuses(out):
    return {
        alias: result.status
        for (_, alias), result in read_ledger(out / "results.tsv").items()
    }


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
    "command", ["check", "validate", "submit", "fetch-jar", "synth"]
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
    out = tmp_path / "out"
    result = run(runner, "check", sheet, "--out", out)
    assert result.exit_code == 0, result.output
    assert "2 of 2 rows passed" in result.stdout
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
    assert ledger_statuses(out) == dict.fromkeys(
        ["s1", "s2", "s3"], Status.VALIDATED
    )
    ledger = read_ledger(out / "results.tsv")
    assert {r.environment for r in ledger.values()} == {Environment.PRODUCTION}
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
    ledger = read_ledger(out / "results.tsv")
    assert ledger[("reads", "s1")].accessions == {
        "experiment": "ERX1",
        "run": "ERR1",
    }
    assert ledger[("reads", "s2")].status is Status.SUBMITTED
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
    ledger = read_ledger(out / "results.tsv")
    assert ledger[("reads", "server")].attempts == 2
    assert ledger[("reads", "invalid")].attempts == 1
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
    assert "--resume" in result.stdout


def test_cli_all_rows_fail_locally(runner, env, tmp_path, monkeypatch):
    """With every row failing local checks nothing is sent or asked."""
    monkeypatch.delenv("WEBIN_PASSWORD")
    monkeypatch.delenv("WEBIN_CLI_JAR")
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("a", "b"))
    out = tmp_path / "out"
    result = run(runner, "submit", sheet, "--production", "--out", out)
    assert result.exit_code == 1
    assert runs(env) == []
    assert set(ledger_statuses(out).values()) == {Status.PREFLIGHT_FAILED}
    assert (out / "report.md").is_file()
    assert "not needed" in result.stderr


def test_cli_resume_skips_done_rows(runner, env, tmp_path):
    """--resume reruns only unfinished rows and archives old reports."""
    env.set_scenarios({"b": "validation_error", "*": "ok"})
    sheet = make_sheet(tmp_path, ["a", "b", "c"])
    out = tmp_path / "out"
    first = run(runner, "submit", sheet, "--test", "--out", out)
    assert first.exit_code == 1
    assert len(runs(env)) == 3
    env.set_scenarios({"*": "ok"})
    second = run(runner, "submit", sheet, "--test", "--out", out, "--resume")
    assert second.exit_code == 0, second.output
    calls = runs(env)
    assert [c["name"] for c in calls[3:]] == ["b"]
    assert ledger_statuses(out) == {
        "a": Status.SKIPPED,
        "b": Status.SUBMITTED,
        "c": Status.SKIPPED,
    }
    ledger = read_ledger(out / "results.tsv")
    assert ledger[("reads", "a")].accessions["run"] == "ERR0000001"
    [archive] = list((out / "history").iterdir())
    assert (archive / "results.tsv").is_file()
    assert "moved to" in second.stderr
    assert "SKIPPED" in second.stderr


def test_cli_resume_not_across_services(runner, env, tmp_path):
    """A TEST submission never makes a PRODUCTION one look done."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    out = tmp_path / "out"
    assert run(runner, "submit", sheet, "--test", "-o", out).exit_code == 0
    test_dirs = {output_dir_of(c) for c in runs(env)}
    result = run(
        runner, "submit", sheet, "--production", "-o", out, "--resume"
    )
    assert result.exit_code == 0, result.output
    calls = runs(env)
    assert len(calls) == 4
    production_dirs = {output_dir_of(c) for c in calls[2:]}
    assert not production_dirs & test_dirs
    assert all("/webin/production/" in d for d in production_dirs)
    assert all("/webin/test/" in d for d in test_dirs)
    ledger = read_ledger(out / "results.tsv")
    assert {r.status for r in ledger.values()} == {Status.SUBMITTED}
    assert {r.environment for r in ledger.values()} == {Environment.PRODUCTION}
    assert (out / "logs" / "test" / "a.log").is_file()
    assert (out / "logs" / "production" / "a.log").is_file()


def test_cli_rerun_archives_history(runner, env, tmp_path):
    """Without --resume earlier reports are moved to history/."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    run(runner, "validate", sheet, "--test", "-o", out)
    first_report = (out / "report.md").read_text()
    result = run(runner, "validate", sheet, "--test", "-o", out)
    assert result.exit_code == 0
    [archive] = list((out / "history").iterdir())
    assert (archive / "report.md").read_text() == first_report
    assert str(archive) in result.stderr
    assert len(runs(env)) == 2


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
        ["--retries", "-1"],
        ["--timeout", "0"],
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
        "--timeout",
        "60",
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


def test_cli_timeout_marks_row_failed(runner, env, tmp_path):
    """A row exceeding --timeout fails; the others are unaffected."""
    env.set_scenarios({"slow": "hang", "*": "ok"})
    sheet = make_sheet(tmp_path, ["slow", "fast"])
    out = tmp_path / "out"
    result = run(
        runner,
        "validate",
        sheet,
        "-o",
        out,
        "--timeout",
        "1",
        "--retries",
        "0",
    )
    assert result.exit_code == 1
    assert ledger_statuses(out) == {
        "slow": Status.FAILED,
        "fast": Status.VALIDATED,
    }


# ---------------------------------------------------------------------------
# Interruption
# ---------------------------------------------------------------------------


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
    assert "--resume" in result.stdout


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
    assert "speed-up" in result.stdout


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
    """The password appears in no file under --out, no output, no argv."""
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
        ["submit", sheet, "--test", "--resume"],
        ["submit", sheet, "--production"],
    ):
        result = run(runner, *args, "-o", out)
        assert result.exit_code == 1
        outputs.append(result.stdout + result.stderr)
    secret = env.password
    assert all(secret not in text for text in outputs)
    files = [p for p in out.rglob("*") if p.is_file()]
    assert len(files) > 20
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


def test_cli_validate_bad_ledger_on_resume(runner, env, tmp_path):
    """An unreadable earlier ledger stops --resume with exit 2."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    out.mkdir()
    (out / "results.tsv").write_text("garbage\n")
    result = run(runner, "validate", sheet, "-o", out, "--resume")
    assert result.exit_code == 2
    assert "--resume" in result.stderr
    assert runs(env) == []
