import dataclasses
import gzip
import os
import signal
from datetime import datetime
from pathlib import Path

import pytest

from ena_bulk_webincli.backends.webin_cli import WebinCliSettings
from ena_bulk_webincli.cli import interrupt_on_termination
from ena_bulk_webincli.config import Environment, Mode
from ena_bulk_webincli.core.ledger import read_ledger, write_ledger
from ena_bulk_webincli.core.task import Status, TaskResult
from ena_bulk_webincli.reads import workflow
from ena_bulk_webincli.reads.task import ReadTask, scrub_directory
from ena_bulk_webincli.reads.workflow import (
    OutputLayout,
    SetupError,
    archive_previous,
    default_out_dir,
    execute,
    format_bytes,
    parse_memory,
    physical_memory,
    plan_run,
    prepare,
    resource_warnings,
)

HEADER = [
    "study_accession",
    "sample_accession",
    "experiment_name",
    "sequencing_instrument",
    "library_source",
    "library_selection",
    "library_strategy",
    "uploaded file 1",
    "uploaded file 2",
]


def fastq_gz(path: Path) -> None:
    """Write a tiny gzip FASTQ file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(f"@{path.name}\nACGT\n+\nIIII\n".encode()))


def make_sheet(
    directory: Path,
    names: list[str],
    *,
    missing: tuple[str, ...] = (),
    rows: list[dict[str, str]] | None = None,
    extra_columns: tuple[str, ...] = (),
    filename: str = "reads.tsv",
) -> Path:
    """Write a sheet with one paired-FASTQ row per name, and its data.

    Names in ``missing`` get no data files. ``rows`` are extra raw rows
    (by column name) appended after the generated ones.
    """
    directory.mkdir(parents=True, exist_ok=True)
    header = HEADER + list(extra_columns)
    lines = ["\t".join(header)]
    for name in names:
        files = [f"{name}_1.fastq.gz", f"{name}_2.fastq.gz"]
        if name not in missing:
            for file in files:
                fastq_gz(directory / file)
        values = [
            "PRJEB00000",
            "ERS0000000",
            name,
            "Illumina MiSeq",
            "METAGENOMIC",
            "PCR",
            "AMPLICON",
            *files,
        ] + ["x"] * len(extra_columns)
        lines.append("\t".join(values))
    for raw in rows or []:
        lines.append("\t".join(raw.get(column, "") for column in header))
    sheet = directory / filename
    sheet.write_text("\n".join(lines) + "\n")
    return sheet


def statuses(results: list[TaskResult] | tuple[TaskResult, ...]) -> dict:
    return {r.alias: r.status for r in results}


def settings_for(
    webin_settings: WebinCliSettings, environment: Environment
) -> WebinCliSettings:
    return dataclasses.replace(webin_settings, environment=environment)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(workflow, "RETRY_BACKOFF", 0.0)


# ---------------------------------------------------------------------------
# prepare
# ---------------------------------------------------------------------------


def test_prepare_writes_manifests_for_good_rows(tmp_path):
    """Good rows get manifests; failing rows keep their problems."""
    sheet = make_sheet(
        tmp_path / "data",
        ["a", "b c", "gone"],
        missing=("gone",),
        rows=[{"experiment_name": "nofiles", "study_accession": "P"}],
    )
    prepared = prepare(sheet, out=tmp_path / "out")
    assert prepared.sheet == sheet.resolve()
    assert prepared.data_dir == sheet.parent.resolve()
    assert prepared.layout.root == (tmp_path / "out").resolve()
    rows = {row.alias: row for row in prepared.rows}
    assert [row.number for row in prepared.rows] == [2, 3, 4, 5]
    assert rows["a"].ok
    assert rows["a"].manifest == prepared.layout.manifests / "a.txt"
    assert "NAME\ta\n" in rows["a"].manifest.read_text()
    assert rows["b c"].manifest.name == "b_c.txt"
    assert rows["a"].files == ("a_1.fastq.gz", "a_2.fastq.gz")
    assert not rows["gone"].ok
    assert rows["gone"].manifest is None
    assert "not found" in rows["gone"].problems[0]
    assert rows["nofiles"].read is None
    assert rows["nofiles"].files == ()
    assert any("missing" in p for p in rows["nofiles"].problems)
    assert not prepared.ok
    assert not (prepared.layout.manifests / "gone.txt").exists()


def test_prepare_unparsable_row_without_name_uses_row_number(tmp_path):
    """A row with no usable name is called 'row <n>'."""
    sheet = make_sheet(tmp_path, ["a"], rows=[{"study_accession": "PRJEB1"}])
    prepared = prepare(sheet, out=tmp_path / "out")
    assert prepared.rows[1].name is None
    assert prepared.rows[1].alias == "row 3"
    failure = prepared.rows[1].failure(Environment.TEST)
    assert failure.status is Status.PREFLIGHT_FAILED
    assert failure.alias == "row 3"
    assert failure.row == 3
    assert failure.environment is Environment.TEST
    assert failure.errors == list(prepared.rows[1].problems)
    assert failure.attempts == 0


def test_prepare_default_dirs(tmp_path, monkeypatch):
    """Data dir defaults to the sheet's folder, out to ./webin-runs."""
    sheet = make_sheet(tmp_path / "data", ["a"], filename="my sheet.tsv")
    monkeypatch.chdir(tmp_path)
    prepared = prepare(sheet)
    assert prepared.layout.root == tmp_path.resolve() / "webin-runs" / (
        "my sheet"
    )
    assert default_out_dir(sheet) == Path.cwd() / "webin-runs" / "my sheet"
    assert prepared.rows[0].manifest.is_file()


def test_prepare_explicit_data_dir(tmp_path):
    """--data-dir is where relative file paths are looked up."""
    sheet = make_sheet(tmp_path / "data", ["a"])
    sheet = sheet.replace(tmp_path / "reads.tsv")
    assert not prepare(sheet, out=tmp_path / "o1").ok
    assert prepare(sheet, data_dir=tmp_path / "data", out=tmp_path / "o2").ok


def test_prepare_missing_data_dir(tmp_path):
    """A data dir that does not exist is a setup error."""
    sheet = make_sheet(tmp_path, ["a"])
    with pytest.raises(SetupError, match="--data-dir"):
        prepare(sheet, data_dir=tmp_path / "nope")


def test_prepare_unreadable_sheet(tmp_path):
    """A sheet that cannot be read is a setup error."""
    sheet = tmp_path / "reads.xls"
    sheet.write_bytes(b"junk")
    with pytest.raises(SetupError, match="xlsx"):
        prepare(sheet)


def test_prepare_unknown_columns_reported_once(tmp_path):
    """Unknown columns stop the run and are listed once each."""
    sheet = make_sheet(
        tmp_path, ["a", "b", "c"], extra_columns=("colour", "uploaded file1")
    )
    with pytest.raises(SetupError) as info:
        prepare(sheet, out=tmp_path / "out")
    message = str(info.value)
    assert message.count("unknown column 'colour'") == 1
    assert "did you mean 'uploaded file 1'?" in message
    assert not (tmp_path / "out").exists()


def test_prepare_unwritable_out(tmp_path):
    """An output directory that cannot be created is a setup error."""
    sheet = make_sheet(tmp_path, ["a"])
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(SetupError, match="--out"):
        prepare(sheet, out=blocker / "out")


def test_prepare_manifest_write_error(tmp_path):
    """A manifest that cannot be written is a setup error."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    (out / "manifests" / "a.txt").mkdir(parents=True)
    with pytest.raises(SetupError, match="manifest"):
        prepare(sheet, out=out)


# ---------------------------------------------------------------------------
# plan_run
# ---------------------------------------------------------------------------


def done(alias, status, environment, row=2):
    return TaskResult(
        object_type="reads",
        alias=alias,
        status=status,
        accessions={"run": "ERR1"} if status is Status.SUBMITTED else {},
        environment=environment,
        row=row,
    )


def test_plan_without_resume(tmp_path):
    """Failed rows are decided; the rest are to run."""
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("b",))
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.VALIDATE, Environment.TEST)
    assert [row.name for row in plan.to_run] == ["a"]
    assert plan.decided[3].status is Status.PREFLIGHT_FAILED
    assert plan.count(Status.PREFLIGHT_FAILED) == 1
    assert plan.count(Status.SKIPPED) == 0


def test_plan_resume_rules(tmp_path):
    """Only rows done on the same service with a unique name are skipped."""
    sheet = make_sheet(
        tmp_path,
        ["a", "b", "c", "dup", "dup", "gone"],
        missing=("gone",),
    )
    prepared = prepare(sheet, out=tmp_path / "out")
    write_ledger(
        prepared.layout.results,
        [
            done("a", Status.SUBMITTED, Environment.TEST, row=9),
            done("b", Status.SUBMITTED, Environment.PRODUCTION),
            done("c", Status.FAILED, Environment.TEST),
            done("dup", Status.SUBMITTED, Environment.TEST),
            done("gone", Status.SUBMITTED, Environment.TEST),
        ],
    )
    plan = plan_run(prepared, Mode.SUBMIT, Environment.TEST, resume=True)
    assert [row.name for row in plan.to_run] == ["b", "c"]
    skipped = plan.decided[2]
    assert skipped.status is Status.SKIPPED
    assert skipped.row == 2
    assert skipped.original_status is Status.SUBMITTED
    assert skipped.accessions == {"run": "ERR1"}
    assert plan.decided[5].status is Status.PREFLIGHT_FAILED
    assert plan.decided[6].status is Status.PREFLIGHT_FAILED
    # done earlier, data files gone since: still skipped
    assert plan.decided[7].status is Status.SKIPPED


def test_plan_resume_validated_does_not_count_for_submit(tmp_path):
    """A validated row is done for validate, not for submit."""
    sheet = make_sheet(tmp_path, ["a"])
    prepared = prepare(sheet, out=tmp_path / "out")
    write_ledger(
        prepared.layout.results,
        [done("a", Status.VALIDATED, Environment.TEST)],
    )
    assert plan_run(
        prepared, Mode.VALIDATE, Environment.TEST, resume=True
    ).decided
    assert plan_run(
        prepared, Mode.SUBMIT, Environment.TEST, resume=True
    ).to_run


def test_plan_resume_bad_ledger(tmp_path):
    """An unreadable ledger is a setup error with advice."""
    sheet = make_sheet(tmp_path, ["a"])
    prepared = prepare(sheet, out=tmp_path / "out")
    prepared.layout.results.write_text("not\ta\tledger\n")
    with pytest.raises(SetupError, match="--resume"):
        plan_run(prepared, Mode.SUBMIT, Environment.TEST, resume=True)


def test_plan_resume_without_ledger(tmp_path):
    """Resuming without an earlier ledger runs everything."""
    sheet = make_sheet(tmp_path, ["a"])
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.SUBMIT, Environment.TEST, resume=True)
    assert len(plan.to_run) == 1


# ---------------------------------------------------------------------------
# execute
# ---------------------------------------------------------------------------


def test_execute_runs_rows_and_writes_reports(
    fake_webin, webin_settings, tmp_path
):
    """Rows run with their own dirs; ledger and report are written."""
    fake_webin.set_scenarios(
        {"bad": "validation_error", "flaky": "flaky", "*": "ok"}
    )
    sheet = make_sheet(
        tmp_path / "d", ["a", "bad", "flaky", "nofile"], missing=("nofile",)
    )
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.VALIDATE, Environment.TEST)
    seen_ledgers = []
    started = []

    def on_result(result):
        seen_ledgers.append(read_ledger(prepared.layout.results))

    outcome = execute(
        plan,
        webin_settings,
        jobs=2,
        retries=1,
        backend_version="11.0.0",
        on_start=lambda task: started.append(task.alias),
        on_result=on_result,
    )
    assert statuses(outcome.results) == {
        "a": Status.VALIDATED,
        "bad": Status.FAILED,
        "flaky": Status.VALIDATED,
        "nofile": Status.PREFLIGHT_FAILED,
    }
    assert [r.row for r in outcome.results] == [2, 3, 4, 5]
    assert all(r.environment is Environment.TEST for r in outcome.results)
    assert sorted(started) == ["a", "bad", "flaky"]
    # the ledger grows as rows finish
    assert [len(ledger) for ledger in seen_ledgers] == [2, 3, 4]
    ledger = read_ledger(outcome.ledger)
    assert ledger[("reads", "flaky")].attempts == 2
    assert ledger[("reads", "a")].environment is Environment.TEST
    report = outcome.report.read_text()
    assert "11.0.0" in report
    assert "Invalid quality score" in report
    assert outcome.archived is None
    assert not outcome.summary.ok
    assert outcome.info.command == "validate"
    calls = fake_webin.invocations()
    dirs = {
        next(a for a in c["argv"] if a.startswith("-outputDir="))
        for c in calls
    }
    assert dirs == {
        f"-outputDir={prepared.layout.webin_dir(Environment.TEST, n)}"
        for n in ("a", "bad", "flaky")
    }
    logs = prepared.layout.root / "logs" / "test"
    assert sorted(p.name for p in logs.iterdir()) == [
        "a.log",
        "bad.log",
        "flaky.log",
    ]


def test_execute_nothing_to_run_needs_no_settings(tmp_path):
    """With every row failing local checks nothing is sent."""
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("a", "b"))
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.SUBMIT, Environment.PRODUCTION)
    outcome = execute(plan, None)
    assert statuses(outcome.results) == {
        "a": Status.PREFLIGHT_FAILED,
        "b": Status.PREFLIGHT_FAILED,
    }
    assert outcome.report.is_file()
    assert "Failed local checks" in outcome.report.read_text()
    assert outcome.info.environment is Environment.PRODUCTION


def test_execute_rejects_missing_or_mismatched_settings(
    webin_settings, tmp_path
):
    """Settings are required to run rows, and must match the service."""
    sheet = make_sheet(tmp_path, ["a"])
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.SUBMIT, Environment.PRODUCTION)
    with pytest.raises(ValueError, match="required"):
        execute(plan, None)
    with pytest.raises(ValueError, match="different service"):
        execute(plan, webin_settings)


def test_execute_archives_earlier_reports(
    fake_webin, webin_settings, tmp_path
):
    """Earlier results.tsv and report.md are moved, not overwritten."""
    sheet = make_sheet(tmp_path, ["a"])
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.VALIDATE, Environment.TEST)
    first = execute(plan, webin_settings)
    old_report = first.report.read_text()
    archived = []
    second = execute(plan, webin_settings, on_archive=archived.append)
    assert second.archived == archived[0]
    assert archived[0].parent == prepared.layout.history
    assert (archived[0] / "report.md").read_text() == old_report
    assert (archived[0] / "results.tsv").is_file()
    assert second.report.is_file()


def test_archive_previous_unique_dirs(tmp_path):
    """Two archives in the same second get distinct directories."""
    layout = OutputLayout(tmp_path)
    when = datetime(2026, 1, 2, 3, 4, 5)
    assert archive_previous(layout, when) is None
    layout.report.write_text("one")
    first = archive_previous(layout, when)
    layout.results.write_text("two")
    second = archive_previous(layout, when)
    assert first.name == "20260102-030405"
    assert second.name == "20260102-030405-2"
    assert (first / "report.md").read_text() == "one"
    assert (second / "results.tsv").read_text() == "two"
    assert not layout.report.exists()


def test_execute_unexpected_error_writes_reports(
    fake_webin, webin_settings, tmp_path
):
    """An exception mid-run still leaves the ledger and report behind."""
    fake_webin.set_scenarios({"slow": {"outcome": "ok", "sleep": 30}})
    sheet = make_sheet(tmp_path, ["a", "slow"])
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.SUBMIT, Environment.TEST)

    def boom(result):
        raise RuntimeError("display broke")

    with pytest.raises(RuntimeError, match="display broke"):
        execute(plan, webin_settings, jobs=2, on_result=boom)
    ledger = read_ledger(prepared.layout.results)
    assert ledger[("reads", "a")].status is Status.SUBMITTED
    assert ledger[("reads", "slow")].status is Status.CANCELLED
    assert "interrupted" in prepared.layout.report.read_text()


def test_execute_keyboard_interrupt_cancels(
    fake_webin, webin_settings, tmp_path
):
    """Ctrl-C mid-run cancels the rest and still writes both files."""
    fake_webin.set_scenarios({"a": "ok", "*": {"outcome": "ok", "sleep": 30}})
    sheet = make_sheet(tmp_path, ["a", "b", "c"])
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.SUBMIT, Environment.TEST)
    raised = []

    def interrupt(result):
        if not raised:
            raised.append(result.alias)
            raise KeyboardInterrupt

    outcome = execute(plan, webin_settings, jobs=1, on_result=interrupt)
    assert outcome.info.interrupted
    assert statuses(outcome.results) == {
        "a": Status.SUBMITTED,
        "b": Status.CANCELLED,
        "c": Status.CANCELLED,
    }
    ledger = read_ledger(outcome.ledger)
    assert ledger[("reads", "c")].status is Status.CANCELLED
    assert "interrupted" in outcome.report.read_text()


def test_execute_keeps_results_when_callback_breaks_while_draining(
    fake_webin, webin_settings, tmp_path
):
    """Results reach the ledger even if the callback dies after Ctrl-C."""
    fake_webin.set_scenarios({"a": "ok", "*": {"outcome": "ok", "sleep": 30}})
    sheet = make_sheet(tmp_path, ["a", "b", "c"])
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.VALIDATE, Environment.TEST)
    calls = []

    def callback(result):
        calls.append(result.alias)
        if len(calls) == 1:
            raise KeyboardInterrupt
        raise RuntimeError("display broke while draining")

    outcome = execute(plan, webin_settings, jobs=1, on_result=callback)
    assert outcome.info.interrupted
    assert statuses(outcome.results) == {
        "a": Status.VALIDATED,
        "b": Status.CANCELLED,
        "c": Status.CANCELLED,
    }
    assert all(r.environment is Environment.TEST for r in outcome.results)
    assert len(read_ledger(outcome.ledger)) == 3


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_termination_signal_cancels_jvms_and_writes_ledger(
    fake_webin, webin_settings, tmp_path, signum
):
    """SIGTERM/SIGHUP stop running Webin-CLIs and the ledger is kept."""
    fake_webin.set_scenarios({"a": "ok", "hang": "hang"})
    sheet = make_sheet(tmp_path, ["a", "hang"])
    prepared = prepare(sheet, out=tmp_path / "out")
    plan = plan_run(prepared, Mode.SUBMIT, Environment.TEST)

    def on_start(task: ReadTask):
        if task.alias == "hang":
            fake_webin.wait_started(task.output_dir)
            os.kill(os.getpid(), signum)

    before = signal.getsignal(signum)
    with interrupt_on_termination() as signals:
        outcome = execute(plan, webin_settings, jobs=1, on_start=on_start)
    assert signal.getsignal(signum) is before
    assert signals.received == signum
    assert outcome.info.interrupted
    assert statuses(outcome.results)["hang"] is Status.CANCELLED
    [call] = [c for c in fake_webin.invocations() if c["name"] == "hang"]
    assert call["killed"] is True
    ledger = read_ledger(prepared.layout.results)
    assert ledger[("reads", "a")].status is Status.SUBMITTED
    assert ledger[("reads", "hang")].status is Status.CANCELLED


def test_interrupt_on_termination_outside_main_thread():
    """In a worker thread no handlers are installed."""
    import threading

    seen = []

    def work():
        before = signal.getsignal(signal.SIGTERM)
        with interrupt_on_termination() as log:
            seen.append(signal.getsignal(signal.SIGTERM) is before)
            seen.append(log.exit())

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert seen == [True, (130, "Ctrl-C")]


def test_execute_skipped_rows_are_not_run(
    fake_webin, webin_settings, tmp_path
):
    """Resumed rows are carried forward and not launched again."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    prepared = prepare(sheet, out=tmp_path / "out")
    write_ledger(
        prepared.layout.results,
        [done("a", Status.VALIDATED, Environment.TEST)],
    )
    plan = plan_run(prepared, Mode.VALIDATE, Environment.TEST, resume=True)
    outcome = execute(plan, webin_settings)
    assert statuses(outcome.results) == {
        "a": Status.SKIPPED,
        "b": Status.VALIDATED,
    }
    assert [c["name"] for c in fake_webin.invocations()] == ["b"]
    assert outcome.archived is not None
    assert outcome.summary.ok


# ---------------------------------------------------------------------------
# ReadTask and scrubbing
# ---------------------------------------------------------------------------


def test_read_task_scrubs_password_and_stamps_result(
    fake_webin, webin_settings, tmp_path
):
    """A password echoed into Webin-CLI's own files is removed."""
    fake_webin.set_scenarios({"leak": "leak_password"})
    manifest = fake_webin.write_manifest(tmp_path / "m", "leak")
    task = ReadTask(
        settings_for(webin_settings, Environment.PRODUCTION),
        Mode.VALIDATE,
        alias="leak",
        row=7,
        manifest=manifest,
        input_dir=tmp_path,
        output_dir=tmp_path / "webin",
        log_path=tmp_path / "leak.log",
    )
    result = task.run()
    task.cancel()
    assert result.row == 7
    assert result.environment is Environment.PRODUCTION
    assert result.status is Status.FAILED
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert fake_webin.password.encode() not in path.read_bytes()
    report = (tmp_path / "webin" / "webin-cli.report").read_text()
    assert "********" in report


def test_scrub_directory_edge_cases(tmp_path):
    """Missing dirs and empty secrets are ignored; links not followed."""
    assert scrub_directory(tmp_path / "missing", "pw") == []
    target = tmp_path / "outside.txt"
    target.write_text("pw here")
    inside = tmp_path / "dir"
    inside.mkdir()
    (inside / "link.txt").symlink_to(target)
    (inside / "binary.bin").write_bytes(b"\xff\xfepw\x00")
    assert scrub_directory(inside, "") == []
    changed = scrub_directory(inside, "pw")
    assert changed == [inside / "binary.bin"]
    assert (inside / "binary.bin").read_bytes() == b"\xff\xfe********\x00"
    assert target.read_text() == "pw here"


# ---------------------------------------------------------------------------
# Resource checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("1g", 1024**3),
        ("512m", 512 * 1024**2),
        ("2G", 2 * 1024**3),
        ("1024k", 1024**2),
        ("1t", 1024**4),
        ("1048576", 1024**2),
    ],
)
def test_parse_memory_valid(text, size):
    """Java-style sizes are parsed to bytes."""
    assert parse_memory(text) == size


@pytest.mark.parametrize("text", ["", "1.5g", "g", "0", "1gb", "-1g", "1 g"])
def test_parse_memory_invalid(text):
    """Anything Java would not accept is refused."""
    with pytest.raises(ValueError, match="memory size"):
        parse_memory(text)


def test_resource_warnings():
    """Too many jobs and too much memory are warned about."""
    assert resource_warnings(4, "1g", memory=8 * 1024**3) == []
    [many] = resource_warnings(17, "1m", memory=8 * 1024**3)
    assert "--jobs 17" in many
    [memory] = resource_warnings(8, "2g", memory=8 * 1024**3)
    assert "16.0 GiB" in memory
    assert "8.0 GiB" in memory


def test_resource_warnings_uses_physical_memory(monkeypatch):
    """Without an explicit figure the machine's memory is used."""
    monkeypatch.setattr(workflow, "physical_memory", lambda: 1024**3)
    assert len(resource_warnings(2, "1g")) == 1
    monkeypatch.setattr(workflow, "physical_memory", lambda: None)
    assert resource_warnings(64, "1t") == [
        resource_warnings(64, "1t", memory=2**62)[0]
    ]


def test_physical_memory(monkeypatch):
    """Physical memory comes from sysconf, or None if unavailable."""
    assert physical_memory() is None or physical_memory() > 0
    monkeypatch.setattr(os, "sysconf", lambda name: 4096)
    assert physical_memory() == 4096 * 4096
    monkeypatch.setattr(os, "sysconf", lambda name: -1)
    assert physical_memory() is None

    def broken(name):
        raise ValueError(name)

    monkeypatch.setattr(os, "sysconf", broken)
    assert physical_memory() is None


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1536, "1.5 KiB"),
        (5 * 1024**2, "5.0 MiB"),
        (3 * 1024**3, "3.0 GiB"),
        (2 * 1024**4, "2.0 TiB"),
    ],
)
def test_format_bytes(size, text):
    """Sizes are shown in binary units."""
    assert format_bytes(size) == text
