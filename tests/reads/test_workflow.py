import dataclasses
import errno
import gzip
import os
import signal
import threading
from datetime import datetime
from pathlib import Path

import pytest

from ena_bulk_webincli.backends.webin_cli import WebinCliSettings
from ena_bulk_webincli.cli import interrupt_on_termination
from ena_bulk_webincli.config import Credentials, Environment, Mode
from ena_bulk_webincli.core.ledger import read_ledger, write_ledger
from ena_bulk_webincli.core.task import Status, TaskResult
from ena_bulk_webincli.reads import workflow
from ena_bulk_webincli.reads.workflow import (
    OutputLayout,
    SetupError,
    archive_previous,
    check_account,
    check_credentials,
    default_out_dir,
    describe_change,
    execute,
    fingerprint_parts,
    format_bytes,
    lock_output,
    output_dir,
    parse_memory,
    physical_memory,
    plan_run,
    prepare,
    resource_warnings,
    row_fingerprint,
    write_accession_table,
)

TEST = Environment.TEST
PROD = Environment.PRODUCTION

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


def fastq_gz(path: Path, text: str | None = None) -> None:
    """Write a tiny gzip FASTQ file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = text or f"@{path.name}\nACGT\n+\nIIII\n"
    path.write_bytes(gzip.compress(body.encode(), mtime=0))


def make_sheet(
    directory: Path,
    names: list[str],
    *,
    missing: tuple[str, ...] = (),
    rows: list[dict[str, str]] | None = None,
    extra_columns: tuple[str, ...] = (),
    filename: str = "reads.tsv",
    instrument: str = "Illumina MiSeq",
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
                if not (directory / file).exists():
                    fastq_gz(directory / file)
        values = [
            "PRJEB00000",
            "ERS0000000",
            name,
            instrument,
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


def statuses(results) -> dict:
    return {r.alias: r.status for r in results}


def ledger_of(out: Path) -> dict:
    return read_ledger(out / "results.tsv")


def planned(sheet, out, mode=Mode.SUBMIT, environment=TEST, **kw):
    return plan_run(prepare(sheet, out=out), mode, environment, **kw)


def run_once(sheet, out, settings, mode=Mode.SUBMIT, **kw):
    plan = planned(sheet, out, mode, settings.environment)
    return execute(plan, settings, **kw)


def for_env(settings: WebinCliSettings, environment) -> WebinCliSettings:
    return dataclasses.replace(settings, environment=environment)


def record(alias, status, environment=TEST, **kw):
    kw.setdefault(
        "accessions", {"run": "ERR1"} if status is Status.SUBMITTED else {}
    )
    return TaskResult(
        object_type="reads",
        alias=alias,
        status=status,
        environment=environment,
        **kw,
    )


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(workflow, "RETRY_BACKOFF", 0.0)


# ---------------------------------------------------------------------------
# prepare
# ---------------------------------------------------------------------------


def test_prepare_writes_manifests_for_good_rows(tmp_path):
    """Good rows get manifests and fingerprints; failures keep problems."""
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
    assert fingerprint_parts(rows["a"].fingerprint) is not None
    assert rows["b c"].manifest.name == "b_c.txt"
    assert rows["a"].files == ("a_1.fastq.gz", "a_2.fastq.gz")
    assert not rows["gone"].ok
    assert rows["gone"].manifest is None
    assert rows["gone"].fingerprint is None
    assert "not found" in rows["gone"].problems[0]
    unparsable = rows["row 5"]
    assert unparsable.name is None
    assert unparsable.raw_name == "nofiles"
    assert unparsable.read is None
    assert any("missing" in p for p in unparsable.problems)
    assert not prepared.ok
    assert not (prepared.layout.manifests / "gone.txt").exists()


def test_prepare_unparsable_row_is_named_by_row_number(tmp_path):
    """A row that cannot be parsed is 'row <n>', never its raw name."""
    sheet = make_sheet(
        tmp_path,
        ["a"],
        rows=[
            {"experiment_name": "a", "study_accession": "PRJEB1"},
            {"study_accession": "PRJEB1"},
        ],
    )
    prepared = prepare(sheet, out=tmp_path / "out")
    named, nameless = prepared.rows[1], prepared.rows[2]
    assert named.alias == "row 3"
    failure = named.failure(TEST)
    assert failure.status is Status.PREFLIGHT_FAILED
    assert failure.alias == "row 3"
    assert failure.row == 3
    assert failure.environment is TEST
    assert failure.errors == list(named.problems)
    assert failure.notes == ["experiment_name in the sheet: 'a'"]
    assert failure.attempts == 0
    assert nameless.alias == "row 4"
    assert nameless.failure(None).notes == []


def test_default_out_dir_is_next_to_the_sheet(tmp_path, monkeypatch):
    """The default output folder does not depend on the current folder."""
    sheet = make_sheet(tmp_path / "data", ["a"], filename="my sheet.tsv")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    expected = (tmp_path / "data" / "webin-runs" / "my sheet").resolve()
    assert default_out_dir(Path("../data/my sheet.tsv")) == expected
    assert output_dir(sheet) == expected
    assert output_dir(sheet, Path("rel")) == elsewhere.resolve() / "rel"
    prepared = prepare(sheet)
    assert prepared.layout.root == expected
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


@pytest.mark.parametrize(
    "where",
    [
        "results.tsv",
        "report.md",
        "history/20260101-000000/results.tsv",
        "manifests/reads.tsv",
        "webin/test/a/reads.tsv",
        "logs/reads.tsv",
    ],
)
def test_prepare_refuses_sheet_among_own_outputs(tmp_path, where):
    """The sheet may not be one of the tool's own output files."""
    out = tmp_path / "out"
    source = make_sheet(tmp_path, ["a"])
    sheet = out / where
    sheet.parent.mkdir(parents=True, exist_ok=True)
    sheet.write_text(source.read_text())
    with pytest.raises(SetupError, match="own output files"):
        prepare(sheet, data_dir=tmp_path, out=out)


def test_prepare_accepts_sheet_in_out_root(tmp_path):
    """A sheet kept directly in the output folder is fine."""
    out = tmp_path / "out"
    sheet = make_sheet(out, ["a"])
    assert prepare(sheet, out=out).ok


def test_prepare_reports_progress(tmp_path):
    """Progress counts the rows that passed, starting from zero."""
    sheet = make_sheet(
        tmp_path / "data", ["a", "b", "gone"], missing=("gone",)
    )
    calls = []
    prepare(
        sheet,
        out=tmp_path / "out",
        on_progress=lambda done, total: calls.append((done, total)),
    )
    assert calls == [(0, 2), (1, 2), (2, 2)]


def test_prepare_reports_progress_without_good_rows(tmp_path):
    """A sheet with no good row still reports that there is nothing."""
    sheet = make_sheet(tmp_path / "data", ["gone"], missing=("gone",))
    calls = []
    prepare(
        sheet,
        out=tmp_path / "out",
        on_progress=lambda done, total: calls.append((done, total)),
    )
    assert calls == [(0, 0)]


def test_prepare_fingerprints_rows_at_once(tmp_path, monkeypatch):
    """Several rows are fingerprinted at the same time."""
    names = [f"s{n}" for n in range(6)]
    sheet = make_sheet(tmp_path / "data", names)
    monkeypatch.setattr(workflow, "_PREPARE_THREADS", 3)
    together = threading.Barrier(3)
    real = workflow.row_fingerprint

    def slow(read, data_dir):
        # Passes only if three rows are in here together.
        together.wait(timeout=10)
        return real(read, data_dir)

    monkeypatch.setattr(workflow, "row_fingerprint", slow)
    prepared = prepare(sheet, out=tmp_path / "out")
    assert [row.name for row in prepared.rows] == names
    assert all(row.ok and row.fingerprint for row in prepared.rows)


def test_prepare_gives_each_row_its_own_fingerprint(tmp_path):
    """Rows done out of order still get their own manifest and digest."""
    names = [f"s{n}" for n in range(12)]
    sheet = make_sheet(tmp_path / "data", names)
    prepared = prepare(sheet, out=tmp_path / "out")
    for row in prepared.rows:
        assert row.manifest.name == f"{row.name}.txt"
        assert row.fingerprint == row_fingerprint(row.read, prepared.data_dir)
    assert len({row.fingerprint for row in prepared.rows}) == len(names)


def test_prepare_stops_on_a_manifest_that_cannot_be_written(
    tmp_path, monkeypatch
):
    """A write error in a worker is raised as a setup error."""
    sheet = make_sheet(tmp_path / "data", ["a", "b"])

    def fail(read, directory):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(workflow, "write_manifest", fail)
    with pytest.raises(SetupError, match="No space left"):
        prepare(sheet, out=tmp_path / "out")


def test_row_fingerprint_ignores_location_and_times(tmp_path):
    """Moving, copying or touching the project keeps the fingerprint."""
    sheet = make_sheet(tmp_path / "p", ["a"])
    first = prepare(sheet, out=tmp_path / "o1").rows[0].fingerprint
    data = tmp_path / "p" / "a_1.fastq.gz"
    info = data.stat()
    os.utime(data, ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
    assert prepare(sheet, out=tmp_path / "o1").rows[0].fingerprint == first
    moved = (tmp_path / "p").rename(tmp_path / "elsewhere")
    again = prepare(moved / "reads.tsv", out=tmp_path / "o2").rows[0]
    assert again.fingerprint == first


def test_row_fingerprint_parts_say_what_changed(tmp_path):
    """The manifest and the data have separate parts."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    first = prepare(sheet, out=out).rows[0].fingerprint
    fastq_gz(tmp_path / "a_1.fastq.gz", "@x\nACGTACGT\n+\nIIIIIIII\n")
    data_changed = prepare(sheet, out=out).rows[0].fingerprint
    assert describe_change(first, data_changed) == "a data file differs"
    make_sheet(tmp_path, ["a"], instrument="Illumina NovaSeq 6000")
    both = prepare(sheet, out=out).rows[0].fingerprint
    assert describe_change(data_changed, both) == "the sheet row differs"
    assert describe_change(first, both) == (
        "the sheet row differs and a data file differs"
    )
    assert describe_change(first, first) is None
    old_format = "f" * 64
    assert fingerprint_parts(old_format) is None
    assert describe_change(old_format, first) is None
    assert describe_change(None, first) is None
    assert describe_change(first, None) is None


def test_row_fingerprint_reads_only_the_ends_of_big_files(
    tmp_path, monkeypatch
):
    """Only the first and last MiB of a large file are read."""
    monkeypatch.setattr(workflow, "_SAMPLE_BYTES", 16)
    sheet = make_sheet(tmp_path, ["a"])
    big = tmp_path / "a_1.fastq.gz"
    body = bytearray(b"\x1f\x8b" + bytes(range(256)) * 4)
    big.write_bytes(bytes(body))
    out = tmp_path / "out"
    first = prepare(sheet, out=out).rows[0].fingerprint
    body[500] ^= 0xFF
    big.write_bytes(bytes(body))
    assert prepare(sheet, out=out).rows[0].fingerprint == first
    body[-1] ^= 0xFF
    big.write_bytes(bytes(body))
    last = prepare(sheet, out=out).rows[0].fingerprint
    assert describe_change(first, last) == "a data file differs"
    body[3] ^= 0xFF
    big.write_bytes(bytes(body))
    assert prepare(sheet, out=out).rows[0].fingerprint != last
    big.write_bytes(bytes(body) + b"x")
    assert prepare(sheet, out=out).rows[0].fingerprint != last
    small = bytes(body[:20])
    big.write_bytes(small)
    small_print = prepare(sheet, out=out).rows[0].fingerprint
    big.write_bytes(small[:-1] + b"y")
    assert prepare(sheet, out=out).rows[0].fingerprint != small_print
    read = prepare(sheet, out=out).rows[0].read
    big.unlink()
    assert row_fingerprint(read, tmp_path) != small_print


# ---------------------------------------------------------------------------
# plan_run
# ---------------------------------------------------------------------------


def write_records(out: Path, *records: TaskResult) -> None:
    write_ledger(out / "results.tsv", records)


def test_plan_without_ledger(tmp_path):
    """Failed rows are decided; the rest are to run."""
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("b",))
    plan = planned(sheet, tmp_path / "out", Mode.VALIDATE)
    assert [row.name for row in plan.to_run] == ["a"]
    assert plan.decided[3].status is Status.PREFLIGHT_FAILED
    assert plan.count(Status.PREFLIGHT_FAILED) == 1
    assert plan.count(Status.SKIPPED) == 0
    assert plan.records == {}


def test_plan_submitted_rows_are_never_sent_again(tmp_path):
    """A submitted row is skipped in both modes, flagged if changed."""
    sheet = make_sheet(tmp_path, ["same", "changed", "other", "val"])
    out = tmp_path / "out"
    rows = {r.alias: r for r in prepare(sheet, out=out).rows}
    write_records(
        out,
        record("same", Status.SUBMITTED, fingerprint=rows["same"].fingerprint),
        record(
            "changed",
            Status.SUBMITTED,
            fingerprint="0" * 32 + ":" + rows["changed"].fingerprint[33:],
            row=9,
        ),
        record("other", Status.SUBMITTED, PROD),
        record("val", Status.VALIDATED, fingerprint=rows["val"].fingerprint),
    )
    for mode in Mode:
        plan = planned(sheet, out, mode)
        assert plan.decided[2].status is Status.SKIPPED
        assert plan.decided[2].warnings == []
        changed = plan.decided[3]
        assert changed.status is Status.SKIPPED
        assert changed.row == 3
        assert changed.accessions == {"run": "ERR1"}
        [warning] = changed.warnings
        assert "changed since it was submitted to ENA TEST as run ERR1" in (
            warning
        )
        assert "(the sheet row differs)" in warning
        assert "NOT sent again" in warning
        assert "new experiment_name" in warning
        assert [r.name for r in plan.to_run][0] == "other"
    assert [r.name for r in planned(sheet, out).to_run] == ["other", "val"]
    validate = planned(sheet, out, Mode.VALIDATE)
    assert [r.name for r in validate.to_run] == ["other"]
    rerun = planned(sheet, out, Mode.VALIDATE, rerun=True)
    assert [r.name for r in rerun.to_run] == ["other", "val"]
    assert rerun.decided[2].status is Status.SKIPPED


def test_plan_validated_row_changed_or_unknown_is_validated_again(tmp_path):
    """A validation counts only for the same fingerprint."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    out = tmp_path / "out"
    write_records(
        out,
        record("a", Status.VALIDATED, fingerprint="stale"),
        record("b", Status.VALIDATED),
    )
    plan = planned(sheet, out, Mode.VALIDATE)
    assert [r.name for r in plan.to_run] == ["a", "b"]


def test_plan_old_submission_without_fingerprint_is_not_flagged(tmp_path):
    """A record from before fingerprints is skipped without a warning."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    write_records(out, record("a", Status.SUBMITTED))
    plan = planned(sheet, out)
    assert plan.decided[2].status is Status.SKIPPED
    assert plan.decided[2].warnings == []


def test_plan_failed_row_keeps_and_mentions_submission(tmp_path):
    """A submitted row now failing local checks says its record is kept."""
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("a", "b"))
    out = tmp_path / "out"
    write_records(out, record("a", Status.SUBMITTED))
    plan = planned(sheet, out)
    failed = plan.decided[2]
    assert failed.status is Status.PREFLIGHT_FAILED
    assert "Already submitted to ENA TEST" in failed.notes[-1]
    assert "as run ERR1" in failed.notes[-1]
    assert "record is kept in results.tsv" in failed.notes[-1]
    assert plan.decided[3].notes == []


def test_plan_unparsable_row_never_matches_a_record(tmp_path):
    """An unreadable row sharing a submitted row's name is separate."""
    sheet = make_sheet(
        tmp_path, ["a"], rows=[{"experiment_name": "a", "library_source": "X"}]
    )
    out = tmp_path / "out"
    write_records(out, record("a", Status.SUBMITTED))
    plan = planned(sheet, out)
    assert plan.decided[2].status is Status.SKIPPED
    assert plan.decided[3].alias == "row 3"
    assert plan.decided[3].status is Status.PREFLIGHT_FAILED
    assert not any("Already submitted" in n for n in plan.decided[3].notes)


def test_plan_bad_ledger(tmp_path):
    """An unreadable ledger is a setup error and is never overwritten."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    out.mkdir()
    (out / "results.tsv").write_text("not\ta\tledger\n")
    with pytest.raises(SetupError, match="never overwritten"):
        planned(sheet, out)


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
    out = tmp_path / "out"
    plan = planned(sheet, out, Mode.VALIDATE)
    seen_ledgers = []
    started = []
    ready = []

    def on_result(result):
        seen_ledgers.append(read_ledger(plan.prepared.layout.results))

    outcome = execute(
        plan,
        webin_settings,
        jobs=2,
        retries=1,
        backend_version="11.0.0",
        on_ready=ready.append,
        on_start=lambda task: started.append(task.alias),
        on_result=on_result,
    )
    assert ready == [None]
    assert statuses(outcome.results) == {
        "a": Status.VALIDATED,
        "bad": Status.FAILED,
        "flaky": Status.VALIDATED,
        "nofile": Status.PREFLIGHT_FAILED,
    }
    assert [r.row for r in outcome.results] == [2, 3, 4, 5]
    assert all(r.environment is TEST for r in outcome.results)
    assert sorted(started) == ["a", "bad", "flaky"]
    assert [len(ledger) for ledger in seen_ledgers] == [2, 3, 4]
    ledger = ledger_of(out)
    rows = {r.alias: r for r in plan.prepared.rows}
    assert ledger[("reads", "flaky", TEST)].attempts == 2
    assert ledger[("reads", "a", TEST)].fingerprint == rows["a"].fingerprint
    assert ledger[("reads", "nofile", TEST)].fingerprint is None
    report = outcome.report.read_text()
    assert "11.0.0" in report
    assert "Invalid quality score" in report
    assert outcome.archived is None
    assert outcome.ledger_error is outcome.report_error is None
    assert not outcome.summary.ok
    calls = fake_webin.invocations()
    dirs = {
        next(a for a in c["argv"] if a.startswith("-outputDir="))
        for c in calls
    }
    assert dirs == {
        f"-outputDir={plan.prepared.layout.webin_dir(TEST, n)}"
        for n in ("a", "bad", "flaky")
    }
    logs = plan.prepared.layout.root / "logs" / "test"
    assert sorted(p.name for p in logs.iterdir()) == [
        "a.log",
        "bad.log",
        "flaky.log",
    ]


def test_execute_ledger_is_cumulative(fake_webin, webin_settings, tmp_path):
    """Other services' lines and rows not in the sheet are kept as is."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    write_records(
        out,
        record("gone", Status.SUBMITTED, accessions={"run": "ERR7"}, row=2),
        record("a", Status.SUBMITTED, PROD, accessions={"run": "ERR8"}),
    )
    before = (out / "results.tsv").read_text().splitlines()
    outcome = run_once(sheet, out, webin_settings)
    after = (out / "results.tsv").read_text().splitlines()
    assert after[: len(before)] == before
    assert len(after) == len(before) + 1
    ledger = ledger_of(out)
    assert ledger[("reads", "a", TEST)].status is Status.SUBMITTED
    assert ledger[("reads", "a", PROD)].accessions == {"run": "ERR8"}
    assert statuses(outcome.results) == {"a": Status.SUBMITTED}
    assert "gone" not in outcome.report.read_text()


def test_execute_never_downgrades_a_submission(
    fake_webin, webin_settings, tmp_path
):
    """A submitted row stays submitted in the ledger whatever happens."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    out = tmp_path / "out"
    run_once(sheet, out, webin_settings)
    submitted = (out / "results.tsv").read_text()
    for name in ("a", "b"):
        for mate in (1, 2):
            (tmp_path / f"{name}_{mate}.fastq.gz").unlink()
    outcome = run_once(sheet, out, webin_settings)
    assert set(statuses(outcome.results).values()) == {Status.PREFLIGHT_FAILED}
    assert (out / "results.tsv").read_text() == submitted
    validate = run_once(sheet, out, webin_settings, Mode.VALIDATE)
    assert set(statuses(validate.results).values()) == {
        Status.PREFLIGHT_FAILED
    }
    assert (out / "results.tsv").read_text() == submitted


def test_execute_validated_record_is_replaced(
    fake_webin, webin_settings, tmp_path
):
    """A validation record gives way to any newer outcome."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    run_once(sheet, out, webin_settings, Mode.VALIDATE)
    fake_webin.set_scenarios({"a": "validation_error"})
    plan = plan_run(prepare(sheet, out=out), Mode.VALIDATE, TEST, rerun=True)
    execute(plan, webin_settings)
    assert ledger_of(out)[("reads", "a", TEST)].status is Status.FAILED


def test_execute_nothing_to_run_needs_no_settings(tmp_path):
    """With every row failing local checks nothing is sent."""
    sheet = make_sheet(tmp_path, ["a", "b"], missing=("a", "b"))
    plan = planned(sheet, tmp_path / "out", Mode.SUBMIT, PROD)
    outcome = execute(plan, None)
    assert statuses(outcome.results) == {
        "a": Status.PREFLIGHT_FAILED,
        "b": Status.PREFLIGHT_FAILED,
    }
    assert outcome.report.is_file()
    assert "Failed local checks" in outcome.report.read_text()
    assert outcome.info.environment is PROD


def test_execute_rejects_missing_or_mismatched_settings(
    webin_settings, tmp_path
):
    """Settings are required to run rows, and must match the service."""
    sheet = make_sheet(tmp_path, ["a"])
    plan = planned(sheet, tmp_path / "out", Mode.SUBMIT, PROD)
    with pytest.raises(ValueError, match="required"):
        execute(plan, None)
    with pytest.raises(ValueError, match="different service"):
        execute(plan, webin_settings)


def test_execute_rejects_unencodable_password_before_writing(
    fake_webin, webin_settings, tmp_path
):
    """A password that is not valid text stops the run, writing nothing."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    run_once(sheet, out, webin_settings, Mode.VALIDATE)
    ledger = (out / "results.tsv").read_bytes()
    bad = dataclasses.replace(
        webin_settings,
        credentials=Credentials(username="Webin-1", password="pw\udcff"),
    )
    with pytest.raises(SetupError, match="password"):
        run_once(sheet, out, bad, Mode.VALIDATE)
    assert (out / "results.tsv").read_bytes() == ledger
    assert not (out / "history").exists()
    assert len(fake_webin.invocations()) == 1


def test_check_credentials():
    """User name and password must be encodable as UTF-8."""
    check_credentials(Credentials("Webin-1", "pässwörd"))
    with pytest.raises(SetupError, match="user name"):
        check_credentials(Credentials("Webin-\udc80", "pw"))


def test_execute_copies_history(fake_webin, webin_settings, tmp_path):
    """Earlier results are copied to history; originals stay in place."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    out = tmp_path / "out"
    fake_webin.set_scenarios({"b": "validation_error"})
    first = run_once(sheet, out, webin_settings, Mode.VALIDATE)
    old_report = first.report.read_text()
    old_ledger = first.ledger.read_text()
    ready = []
    second = run_once(
        sheet, out, webin_settings, Mode.VALIDATE, on_ready=ready.append
    )
    assert second.archived == ready[0]
    assert ready[0].parent == out / "history"
    assert (ready[0] / "report.md").read_text() == old_report
    assert (ready[0] / "results.tsv").read_text() == old_ledger
    assert second.report.is_file()


def test_archive_previous_copies_once_and_never_overwrites(tmp_path):
    """Unchanged files are not copied again; copies get new folders."""
    layout = OutputLayout(tmp_path)
    when = datetime(2026, 1, 2, 3, 4, 5)
    assert archive_previous(layout, when) is None
    layout.report.write_text("one")
    first = archive_previous(layout, when)
    assert first.name == "20260102-030405"
    assert layout.report.read_text() == "one"
    assert archive_previous(layout, when) is None
    layout.results.write_text("two")
    second = archive_previous(layout, when)
    assert second.name == "20260102-030405-2"
    assert (first / "report.md").read_text() == "one"
    assert sorted(p.name for p in first.iterdir()) == ["report.md"]
    assert (second / "results.tsv").read_text() == "two"
    assert archive_previous(layout, when) is None
    layout.report.write_text("three")
    for number in range(3, 11):
        layout.report.write_text(f"v{number}")
        assert archive_previous(layout, when).name == (
            f"20260102-030405-{number}"
        )
    # -10 is newer than -9 although it sorts first as text
    assert archive_previous(layout, when) is None
    (layout.history / "not-a-stamp").mkdir()
    assert archive_previous(layout, when) is None


def test_archive_previous_failure_is_a_setup_error(tmp_path):
    """If history cannot be written, nothing else happens."""
    layout = OutputLayout(tmp_path)
    layout.results.write_text("x")
    layout.history.write_text("in the way")
    with pytest.raises(SetupError, match="Nothing was changed"):
        archive_previous(layout, datetime(2026, 1, 1))


def test_execute_unexpected_error_writes_reports(
    fake_webin, webin_settings, tmp_path
):
    """An exception mid-run still leaves the ledger and report behind."""
    fake_webin.set_scenarios({"slow": {"outcome": "ok", "sleep": 30}})
    sheet = make_sheet(tmp_path, ["a", "slow"])
    plan = planned(sheet, tmp_path / "out")

    def boom(result):
        raise RuntimeError("display broke")

    with pytest.raises(RuntimeError, match="display broke"):
        execute(plan, webin_settings, jobs=2, on_result=boom)
    ledger = ledger_of(tmp_path / "out")
    assert ledger[("reads", "a", TEST)].status is Status.SUBMITTED
    assert ledger[("reads", "slow", TEST)].status is Status.CANCELLED
    assert "interrupted" in plan.prepared.layout.report.read_text()


def test_execute_failure_before_first_write_keeps_record(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """A failure between planning and the first write loses no record."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    out = tmp_path / "out"
    write_records(
        out,
        record("a", Status.SUBMITTED, accessions={"run": "ERR5"}),
        record("x", Status.SUBMITTED, PROD, accessions={"run": "ERR6"}),
    )

    def broken(*args, **kwargs):
        raise RuntimeError("cannot build task")

    monkeypatch.setattr(workflow, "WebinCliTask", broken)
    with pytest.raises(RuntimeError, match="cannot build task"):
        run_once(sheet, out, webin_settings)
    ledger = ledger_of(out)
    assert ledger[("reads", "a", TEST)].accessions == {"run": "ERR5"}
    assert ledger[("reads", "x", PROD)].accessions == {"run": "ERR6"}
    assert ledger[("reads", "b", TEST)].status is Status.CANCELLED
    assert fake_webin.invocations() == []
    assert (out / "report.md").is_file()


def test_execute_keyboard_interrupt_cancels(
    fake_webin, webin_settings, tmp_path
):
    """Ctrl-C mid-run cancels the rest and still writes both files."""
    fake_webin.set_scenarios({"a": "ok", "*": {"outcome": "ok", "sleep": 30}})
    sheet = make_sheet(tmp_path, ["a", "b", "c"])
    raised = []

    def interrupt(result):
        if not raised:
            raised.append(result.alias)
            raise KeyboardInterrupt

    outcome = run_once(
        sheet, tmp_path / "out", webin_settings, jobs=1, on_result=interrupt
    )
    assert outcome.info.interrupted
    assert statuses(outcome.results) == {
        "a": Status.SUBMITTED,
        "b": Status.CANCELLED,
        "c": Status.CANCELLED,
    }
    ledger = read_ledger(outcome.ledger)
    assert ledger[("reads", "c", TEST)].status is Status.CANCELLED
    assert "interrupted" in outcome.report.read_text()


def test_execute_keeps_results_when_callback_breaks_while_draining(
    fake_webin, webin_settings, tmp_path
):
    """Results reach the ledger even if the callback dies after Ctrl-C."""
    fake_webin.set_scenarios({"a": "ok", "*": {"outcome": "ok", "sleep": 30}})
    sheet = make_sheet(tmp_path, ["a", "b", "c"])
    calls = []

    def callback(result):
        calls.append(result.alias)
        if len(calls) == 1:
            raise KeyboardInterrupt
        raise RuntimeError("display broke while draining")

    outcome = run_once(
        sheet,
        tmp_path / "out",
        webin_settings,
        Mode.VALIDATE,
        jobs=1,
        on_result=callback,
    )
    assert outcome.info.interrupted
    assert statuses(outcome.results) == {
        "a": Status.VALIDATED,
        "b": Status.CANCELLED,
        "c": Status.CANCELLED,
    }
    assert all(r.environment is TEST for r in outcome.results)
    assert len(read_ledger(outcome.ledger)) == 3


def test_execute_final_writes_survive_repeated_ctrl_c(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """Ctrl-C while the files are written does not stop the writing."""
    sheet = make_sheet(tmp_path, ["a"])
    real = workflow.write_report
    presses = []

    def interrupted_once(*args):
        if len(presses) < 2:
            presses.append(1)
            raise KeyboardInterrupt
        real(*args)

    monkeypatch.setattr(workflow, "write_report", interrupted_once)
    outcome = run_once(sheet, tmp_path / "out", webin_settings)
    assert len(presses) == 2
    assert outcome.report.is_file()
    assert statuses(outcome.results) == {"a": Status.SUBMITTED}


def test_execute_write_failures_are_reported(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """Ledger failures warn once; ledger and report fail independently."""
    sheet = make_sheet(tmp_path, ["a", "b", "c"])
    real_ledger = workflow.write_ledger
    writes = []

    def no_ledger(path, results):
        writes.append(path)
        if len(writes) == 1:
            real_ledger(path, results)
        else:
            raise OSError("disk full")

    monkeypatch.setattr(workflow, "write_ledger", no_ledger)
    warnings = []
    outcome = run_once(
        sheet, tmp_path / "out", webin_settings, on_warning=warnings.append
    )
    assert len(warnings) == 1
    assert "disk full" in warnings[0]
    assert outcome.ledger_error == "disk full"
    assert outcome.report_error is None
    assert outcome.report.is_file()
    assert len(fake_webin.invocations()) == 3

    def no_report(path, info, results):
        raise OSError("read-only")

    monkeypatch.setattr(workflow, "write_ledger", real_ledger)
    monkeypatch.setattr(workflow, "write_report", no_report)
    fake_webin.set_scenarios({"*": "ok"})
    other = run_once(
        make_sheet(tmp_path / "2", ["d"]), tmp_path / "o2", webin_settings
    )
    assert other.report_error == "read-only"
    assert other.ledger_error is None
    assert ledger_of(tmp_path / "o2")[("reads", "d", TEST)].status is (
        Status.SUBMITTED
    )


def test_execute_unwritable_ledger_sends_nothing(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """If the ledger cannot be written at the start, nothing is sent."""
    sheet = make_sheet(tmp_path, ["a"])

    def no_ledger(path, results):
        raise OSError("disk full")

    monkeypatch.setattr(workflow, "write_ledger", no_ledger)
    with pytest.raises(SetupError, match="Nothing was sent"):
        run_once(sheet, tmp_path / "out", webin_settings)
    assert fake_webin.invocations() == []


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_termination_signal_cancels_jvms_and_writes_ledger(
    fake_webin, webin_settings, tmp_path, signum
):
    """SIGTERM/SIGHUP stop running Webin-CLIs and the ledger is kept."""
    fake_webin.set_scenarios({"a": "ok", "hang": "hang"})
    sheet = make_sheet(tmp_path, ["a", "hang"])

    def on_start(task):
        if task.alias == "hang":
            fake_webin.wait_started(task.output_dir)
            os.kill(os.getpid(), signum)

    before = signal.getsignal(signum)
    with interrupt_on_termination() as signals:
        outcome = run_once(
            sheet, tmp_path / "out", webin_settings, jobs=1, on_start=on_start
        )
    assert signal.getsignal(signum) is before
    assert signals.received == signum
    assert outcome.info.interrupted
    assert statuses(outcome.results)["hang"] is Status.CANCELLED
    [call] = [c for c in fake_webin.invocations() if c["name"] == "hang"]
    assert call["killed"] is True
    ledger = ledger_of(tmp_path / "out")
    assert ledger[("reads", "a", TEST)].status is Status.SUBMITTED
    assert ledger[("reads", "hang", TEST)].status is Status.CANCELLED


def test_interrupt_on_termination_outside_main_thread():
    """In a worker thread no handlers are installed."""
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


# ---------------------------------------------------------------------------
# Lock
# ---------------------------------------------------------------------------


def test_lock_output_is_exclusive(tmp_path):
    """A second lock on the same folder fails until the first is gone."""
    out = tmp_path / "new" / "out"
    with lock_output(out):
        assert (out / ".lock").is_file()
        with (
            pytest.raises(SetupError, match="Another bulk-webincli run"),
            lock_output(out),
        ):
            pass  # pragma: no cover
        with lock_output(tmp_path / "other"):
            pass
    with lock_output(out):
        pass


def test_lock_output_unusable_folder(tmp_path):
    """A folder that cannot be created is a setup error."""
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with (
        pytest.raises(SetupError, match="--out"),
        lock_output(blocker / "out"),
    ):
        pass  # pragma: no cover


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


# ---------------------------------------------------------------------------
# Protecting the record at its edges
# ---------------------------------------------------------------------------


def test_plan_refuses_submission_without_service(tmp_path):
    """A submitted line with no service stops the run, named."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    write_records(
        out,
        record("b", Status.VALIDATED, None),
        record("a", Status.SUBMITTED, None, accessions={"run": "ERR3"}),
    )
    for mode in Mode:
        with pytest.raises(SetupError) as info:
            planned(sheet, out, mode)
        message = str(info.value)
        assert "'a' as run ERR3" in message
        assert "'b'" not in message
        assert "`test` or `production`" in message


def test_plan_validated_line_without_service_is_harmless(tmp_path):
    """Only submissions without a service are refused."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    write_records(out, record("a", Status.VALIDATED, None))
    assert len(planned(sheet, out).to_run) == 1


def test_plan_refuses_conflicting_submissions(tmp_path):
    """Two different submissions of one row stop the run."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    write_records(
        out,
        record("a", Status.SUBMITTED, accessions={"run": "ERR1"}),
        record("a", Status.SUBMITTED, accessions={"run": "ERR2"}),
    )
    with pytest.raises(SetupError, match="submitted twice"):
        planned(sheet, out)


def test_check_account(tmp_path):
    """Lines of another account for this service are refused."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    write_records(
        out,
        record("a", Status.SUBMITTED, account="Webin-1"),
        record("b", Status.SUBMITTED, PROD, account="Webin-2"),
        record("c", Status.FAILED),
    )
    plan = planned(sheet, out)
    check_account(plan, "Webin-1")
    with pytest.raises(SetupError, match="belongs to Webin account Webin-1"):
        check_account(plan, "Webin-2")
    check_account(planned(sheet, out, environment=PROD), "Webin-2")


def test_execute_stamps_and_checks_account(
    fake_webin, webin_settings, tmp_path
):
    """Results record the account; another account is refused."""
    sheet = make_sheet(tmp_path, ["a", "gone"], missing=("gone",))
    out = tmp_path / "out"
    run_once(sheet, out, webin_settings)
    ledger = ledger_of(out)
    assert ledger[("reads", "a", TEST)].account == fake_webin.username
    assert ledger[("reads", "gone", TEST)].account == fake_webin.username
    other = dataclasses.replace(
        webin_settings, credentials=Credentials("Webin-99", "pw")
    )
    before = (out / "results.tsv").read_bytes()
    with pytest.raises(SetupError, match="Webin-99"):
        run_once(sheet, out, other)
    assert (out / "results.tsv").read_bytes() == before


def test_plan_record_state(tmp_path):
    """The plan says whether a record exists and how much it holds."""
    sheet = make_sheet(tmp_path, ["a"])
    out = tmp_path / "out"
    fresh = planned(sheet, out)
    assert not fresh.record_exists
    assert fresh.submitted_before == 0
    write_records(
        out,
        record("x", Status.SUBMITTED),
        record("y", Status.SUBMITTED),
        record("z", Status.SUBMITTED, PROD),
        record("w", Status.VALIDATED),
    )
    plan = planned(sheet, out)
    assert plan.record_exists
    assert plan.submitted_before == 2


def test_plan_refuses_new_record_beside_an_old_one(tmp_path):
    """A submit into a new record is stopped by a sibling's submissions."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    runs_dir = tmp_path / "webin-runs"
    old = runs_dir / "old-name"
    write_records(
        old,
        record("b", Status.SUBMITTED),
        record("zz", Status.SUBMITTED),
    )
    write_records(runs_dir / "unrelated", record("q", Status.SUBMITTED))
    (runs_dir / "broken").mkdir()
    (runs_dir / "broken" / "results.tsv").write_text("junk\n")
    (runs_dir / "file.txt").write_text("not a folder")
    out = runs_dir / "reads"
    with pytest.raises(SetupError) as info:
        planned(sheet, out)
    message = str(info.value)
    assert str(old.resolve()) in message
    assert "'b'" in message
    assert f"--out {old.resolve()}" in message
    assert "--new-record" in message
    assert planned(sheet, out, new_record=True).to_run
    assert planned(sheet, out, Mode.VALIDATE).to_run
    assert planned(sheet, out, environment=PROD).to_run
    write_records(out)
    assert planned(sheet, out).record_exists


def test_plan_sibling_message_lists_at_most_five_names(tmp_path):
    """Long lists of names are shortened."""
    names = [f"s{i}" for i in range(8)]
    sheet = make_sheet(tmp_path, names)
    write_records(
        tmp_path / "runs" / "old",
        *(record(n, Status.SUBMITTED) for n in names),
    )
    with pytest.raises(SetupError, match="and 3 more"):
        planned(sheet, tmp_path / "runs" / "new")


def test_plan_sibling_check_tolerates_unlistable_parent(tmp_path, monkeypatch):
    """If the parent folder cannot be listed, the check is skipped."""
    sheet = make_sheet(tmp_path, ["a"])
    prepared = prepare(sheet, out=tmp_path / "out")
    real = Path.iterdir

    def broken(self):
        if self == prepared.layout.root.parent:
            raise PermissionError("no")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", broken)
    assert plan_run(prepared, Mode.SUBMIT, TEST).to_run


def test_execute_does_not_record_sheet_positions(
    fake_webin, webin_settings, tmp_path
):
    """Unreadable rows are reported but never kept in results.tsv."""
    sheet = make_sheet(tmp_path, ["a"], rows=[{"experiment_name": "x"}])
    out = tmp_path / "out"
    write_records(
        out,
        record("row 7", Status.PREFLIGHT_FAILED),
        record("kept", Status.FAILED),
    )
    outcome = run_once(sheet, out, webin_settings)
    assert statuses(outcome.results) == {
        "a": Status.SUBMITTED,
        "row 3": Status.PREFLIGHT_FAILED,
    }
    assert "row 3" in outcome.report.read_text()
    assert set(ledger_of(out)) == {
        ("reads", "a", TEST),
        ("reads", "kept", TEST),
    }


def test_execute_on_abort_gets_the_written_outcome(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """On an exception the caller learns what could not be written."""
    sheet = make_sheet(tmp_path, ["a", "b"])
    real = workflow.write_ledger
    calls = []

    def flaky(path, results):
        calls.append(1)
        if len(calls) == 1:
            real(path, results)
        else:
            raise OSError("disk full")

    monkeypatch.setattr(workflow, "write_ledger", flaky)
    aborted = []

    def boom(result):
        raise RuntimeError("display broke")

    with pytest.raises(RuntimeError, match="display broke"):
        run_once(
            sheet,
            tmp_path / "out",
            webin_settings,
            jobs=1,
            on_result=boom,
            on_abort=aborted.append,
        )
    [outcome] = aborted
    assert outcome.ledger_error == "disk full"
    assert outcome.info.interrupted
    assert any(r.status is Status.SUBMITTED for r in outcome.results)


def test_lock_output_yields_the_descriptor(tmp_path):
    """The held lock's descriptor can be handed to Webin-CLI."""
    with lock_output(tmp_path / "out") as lock:
        assert lock.fd is not None
        assert lock.pass_fds == (lock.fd,)
        assert lock.warning is None
        os.fstat(lock.fd)


@pytest.mark.parametrize(
    "code", [errno.ENOLCK, errno.ENOSYS, errno.EOPNOTSUPP]
)
def test_lock_output_without_locking_support(tmp_path, monkeypatch, code):
    """File systems without locks give a warning, not a traceback."""

    def unsupported(fd, operation):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(workflow.fcntl, "flock", unsupported)
    with lock_output(tmp_path / "out") as lock:
        assert lock.fd is None
        assert lock.pass_fds == ()
        assert "does not support locking" in lock.warning
        assert "only one run at a time" in lock.warning


def test_lock_output_held_message_mentions_leftover_webin_cli(tmp_path):
    """A held lock may be leftover Webin-CLI processes; say so."""
    with (
        lock_output(tmp_path / "out"),
        pytest.raises(SetupError, match="left over from an interrupted run"),
        lock_output(tmp_path / "out"),
    ):
        pass  # pragma: no cover


# ---------------------------------------------------------------------------
# write_accession_table
# ---------------------------------------------------------------------------


def record_of(sheet: Path, out: Path, lines: list[TaskResult]) -> None:
    """Write a ledger for ``sheet`` in ``out`` holding ``lines``."""
    layout = OutputLayout(workflow.output_dir(sheet, out))
    layout.root.mkdir(parents=True, exist_ok=True)
    write_ledger(layout.results, lines)


def submitted(alias: str, number: int, environment=Environment.PRODUCTION):
    return TaskResult(
        object_type="reads",
        alias=alias,
        status=Status.SUBMITTED,
        accessions={
            "experiment": f"ERX{number}",
            "run": f"ERR{number}",
            "submission": f"ERA{number}",
        },
        environment=environment,
        account="Webin-1",
        row=number,
    )


def test_write_accession_table_appends_two_columns(tmp_path):
    """Every row keeps its cells and gains its production accessions."""
    sheet = make_sheet(tmp_path / "data", ["a", "b c"])
    out = tmp_path / "out"
    record_of(
        sheet,
        out,
        [
            submitted("a", 2),
            submitted("b c", 3),
            submitted("a", 77, Environment.TEST),
        ],
    )
    before = sheet.read_bytes()
    table = write_accession_table(sheet, Environment.PRODUCTION, out=out)
    assert table.path == tmp_path / "data" / "reads_with_accessions.tsv"
    assert (table.total, table.missing) == (2, ())
    lines = table.path.read_text().splitlines()
    original = sheet.read_text().splitlines()
    assert lines == [
        original[0] + "\texperiment_accession\trun_accession",
        original[1] + "\tERX2\tERR2",
        original[2] + "\tERX3\tERR3",
    ]
    assert sheet.read_bytes() == before


def test_write_accession_table_uses_the_asked_service(tmp_path):
    """TEST accessions are listed only when asked for."""
    sheet = make_sheet(tmp_path / "data", ["a"])
    out = tmp_path / "out"
    record_of(
        sheet, out, [submitted("a", 2), submitted("a", 77, Environment.TEST)]
    )
    table = write_accession_table(sheet, Environment.TEST, out=out)
    assert table.path.read_text().splitlines()[1].endswith("\tERX77\tERR77")


def test_write_accession_table_leaves_unsubmitted_rows_empty(tmp_path):
    """Rows failed, only validated or unknown have empty cells."""
    sheet = make_sheet(
        tmp_path / "data",
        ["done", "failed", "validated", "never"],
        rows=[{"experiment_name": "broken"}],
    )
    out = tmp_path / "out"
    failed = dataclasses.replace(
        submitted("failed", 3), status=Status.FAILED, accessions={}
    )
    validated = dataclasses.replace(
        submitted("validated", 4), status=Status.VALIDATED, accessions={}
    )
    record_of(sheet, out, [submitted("done", 2), failed, validated])
    table = write_accession_table(sheet, Environment.PRODUCTION, out=out)
    assert table.total == 5
    assert table.missing == (
        (3, "failed"),
        (4, "validated"),
        (5, "never"),
        (6, "broken"),
    )
    lines = table.path.read_text().splitlines()
    assert lines[1].endswith("\tERX2\tERR2")
    assert all(line.endswith("\t\t") for line in lines[2:])
    assert len(lines) == 6


def test_write_accession_table_reads_xlsx_and_keeps_empty_cells(tmp_path):
    """Any supported sheet works; empty cells stay in their column."""
    openpyxl = pytest.importorskip("openpyxl")
    data = tmp_path / "data"
    tsv = make_sheet(data, ["a"], extra_columns=("library_name",))
    header, row = (line.split("\t") for line in tsv.read_text().splitlines())
    row[-1] = None
    book = openpyxl.Workbook()
    book.active.append(header)
    book.active.append(row)
    sheet = data / "reads.xlsx"
    book.save(sheet)
    out = tmp_path / "out"
    record_of(sheet, out, [submitted("a", 2)])
    table = write_accession_table(sheet, Environment.PRODUCTION, out=out)
    assert table.path.name == "reads_with_accessions.tsv"
    lines = [x.split("\t") for x in table.path.read_text().splitlines()]
    assert lines[0] == [*header, "experiment_accession", "run_accession"]
    assert lines[1] == [*row[:-1], "", "ERX2", "ERR2"]


def test_write_accession_table_refuses_to_overwrite(tmp_path):
    """An existing file is kept unless --force is given."""
    sheet = make_sheet(tmp_path / "data", ["a"])
    out = tmp_path / "out"
    record_of(sheet, out, [submitted("a", 2)])
    dest = tmp_path / "mine.tsv"
    dest.write_text("keep me")
    with pytest.raises(SetupError, match="already exists"):
        write_accession_table(sheet, Environment.PRODUCTION, out=out, to=dest)
    assert dest.read_text() == "keep me"
    table = write_accession_table(
        sheet, Environment.PRODUCTION, out=out, to=dest, force=True
    )
    assert table.path == dest
    assert "ERX2" in dest.read_text()


def test_write_accession_table_never_writes_over_sheet_or_record(tmp_path):
    """The sheet and results.tsv cannot be the destination, even forced."""
    sheet = make_sheet(tmp_path / "data", ["a"])
    out = tmp_path / "out"
    record_of(sheet, out, [submitted("a", 2)])
    for dest in (sheet, out / "results.tsv", out / "report.md"):
        with pytest.raises(SetupError, match="choose another file"):
            write_accession_table(
                sheet, Environment.PRODUCTION, out=out, to=dest, force=True
            )
    assert "ERX2" not in sheet.read_text()


def test_write_accession_table_needs_a_record(tmp_path):
    """Without results.tsv the user is told to submit first."""
    sheet = make_sheet(tmp_path / "data", ["a"])
    with pytest.raises(SetupError, match="No record of submissions"):
        write_accession_table(
            sheet, Environment.PRODUCTION, out=tmp_path / "out"
        )
    assert not (tmp_path / "data" / "reads_with_accessions.tsv").exists()


def test_write_accession_table_refuses_its_own_output_as_sheet(tmp_path):
    """A sheet that already has the columns is not extended again."""
    sheet = make_sheet(tmp_path / "data", ["a"])
    out = tmp_path / "out"
    record_of(sheet, out, [submitted("a", 2)])
    table = write_accession_table(sheet, Environment.PRODUCTION, out=out)
    with pytest.raises(SetupError, match="already has the column"):
        write_accession_table(table.path, Environment.PRODUCTION, out=out)
