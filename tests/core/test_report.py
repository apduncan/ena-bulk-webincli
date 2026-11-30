from datetime import datetime
from pathlib import Path

import pytest

from ena_bulk_webincli.config import Environment
from ena_bulk_webincli.core.ledger import carry_forward
from ena_bulk_webincli.core.report import (
    RunInfo,
    format_duration,
    not_sent_now,
    not_sent_sentence,
    render_report,
    summarise,
    write_report,
)
from ena_bulk_webincli.core.task import Status, TaskResult


def _info(**overrides) -> RunInfo:
    values = {
        "command": "submit",
        "environment": Environment.TEST,
        "sheet": Path("/data/my sheet.tsv"),
        "started": datetime(2026, 11, 27, 9, 30, 15),
        "wall_time": 65.0,
        "jobs": 4,
        "tool_version": "0.1.0",
        "backend_version": "11.0.0",
    }
    values.update(overrides)
    return RunInfo(**values)


def _r(alias: str, status: Status, **kw) -> TaskResult:
    kw.setdefault("object_type", "reads")
    return TaskResult(alias=alias, status=status, **kw)


def _mixed() -> list[TaskResult]:
    return [
        _r(
            "s1",
            Status.SUBMITTED,
            accessions={"experiment": "ERX1", "run": "ERR1"},
            duration=30.0,
            row=2,
        ),
        _r(
            "s2",
            Status.FAILED,
            errors=["Invalid | value\nin FASTQ", "second problem"],
            log_path=Path("logs/s2.log"),
            duration=20.0,
            attempts=2,
            retryable=True,
            row=3,
        ),
        _r(
            "s3",
            Status.PREFLIGHT_FAILED,
            errors=["File not found: a.fq.gz"],
            row=4,
        ),
        carry_forward(
            _r(
                "s4",
                Status.SUBMITTED,
                accessions={"run": "ERR4"},
                row=5,
                environment=Environment.TEST,
            )
        ),
        _r("s5", Status.CANCELLED, row=6),
        _r(
            "s0",
            Status.SUBMITTED,
            accessions={"run": "ERR0"},
            duration=10.0,
            notes=["ENA: a | b"],
            row=None,
        ),
    ]


def test_summarise_counts_and_speedup():
    """Counts, summed time and speed-up are computed."""
    summary = summarise(_mixed(), wall_time=30.0)
    assert summary.total == 6
    assert summary.counts[Status.SUBMITTED] == 2
    assert summary.counts[Status.VALIDATED] == 0
    assert set(summary.counts) == set(Status)
    assert summary.task_time == 60.0
    assert summary.speedup == pytest.approx(2.0)
    assert summary.ok is False


@pytest.mark.parametrize(
    ("durations", "wall", "speedup"),
    [([0.0, 0.0], 10.0, None), ([5.0], 0.0, None), ([5.0], 0.0001, None)],
)
def test_summarise_speedup_none(durations, wall, speedup):
    """Speed-up is None when nothing ran or the wall time is ~0."""
    results = [
        _r(f"a{i}", Status.VALIDATED, duration=d)
        for i, d in enumerate(durations)
    ]
    assert summarise(results, wall).speedup is speedup


def test_summarise_ok_and_empty():
    """All-success runs and empty runs are ok."""
    assert summarise([], 0.0).ok is True
    assert summarise([_r("a", Status.VALIDATED)], 1.0).ok is True
    assert summarise([_r("a", Status.SKIPPED)], 1.0).ok is True


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0.0, "0.0s"),
        (-1.0, "0.0s"),
        (0.44, "0.4s"),
        (3.25, "3.2s"),
        (59.94, "59.9s"),
        (59.96, "1m 00s"),
        (65.0, "1m 05s"),
        (3599.4, "59m 59s"),
        (3600.0, "1h 00m 00s"),
        (7389.0, "2h 03m 09s"),
    ],
)
def test_format_duration(seconds, text):
    """Durations are formatted for people."""
    assert format_duration(seconds) == text


def test_render_report_mixed_submit_test():
    """A mixed TEST submission report has every expected part."""
    text = render_report(_info(), _mixed())
    lines = text.splitlines()
    assert lines[0] == (
        "# Submission to the ENA TEST service: 3 of 6 succeeded"
    )
    assert "Nothing was really submitted" in text
    assert "- Command: `submit`" in text
    assert "- Service: ENA TEST" in text
    assert "- Sheet: `/data/my sheet.tsv`" in text
    assert "- Started: 2026-11-27 09:30:15" in text
    assert "- Parallel jobs: 4" in text
    assert "- Tool version: 0.1.0" in text
    assert "- Webin-CLI version: 11.0.0" in text
    assert "- Wall time: 1m 05s" in text
    assert "- Summed task time: 1m 00s" in text
    assert "- Speed-up from parallelism: 0.9x" in text
    assert "| Submitted | 2 |" in text
    assert "| Failed local checks | 1 |" in text
    assert "| Skipped (done in an earlier run) | 1 |" in text
    assert "| **Total** | **6** |" in text
    assert "| Validated |" not in text
    assert "## Reads" in text
    assert "### Submitted (2)" in text
    assert "| Row | Name | Experiment | Run | Time | Notes |" in text
    assert "| 2 | s1 | ERX1 | ERR1 | 30.0s |   |" in text
    # Rows without a number sort last; pipes in cells are escaped.
    assert "| - | s0 |   | ERR0 | 10.0s | ENA: a \\| b |" in text
    assert text.index("| 2 | s1") < text.index("| - | s0")
    assert "### Validated" not in text
    assert "### Failed (1)" in text
    assert "#### `s2` (sheet row 3)" in text
    assert "- Invalid | value in FASTQ" in text
    assert "- second problem" in text
    assert "Tried 2 times. Full log: `logs/s2.log`" in text
    assert "### Failed local checks (1)" in text
    assert "#### `s3` (sheet row 4)" in text
    assert "- File not found: a.fq.gz" in text
    assert "### Skipped (1)" in text
    assert "repeated here" in text
    assert "| Row | Name | Earlier outcome | Service | Run |" in text
    assert "| 5 | s4 | Submitted | TEST | ERR4 |" in text
    assert "### Cancelled (1)" in text
    assert "- `s5` (sheet row 6)" in text
    assert "## What to do next" in text
    assert "--resume" not in text
    assert "rows already done are skipped" in text
    assert "Failed local checks" in text.split("## What to do next")[1]
    assert "temporary network" in text
    assert "accessions from the TEST service are temporary" in text
    assert text.endswith("\n")
    assert "\n\n\n" not in text


def test_render_report_sections_in_order():
    """Sections appear in a fixed, readable order."""
    text = render_report(_info(), _mixed())
    order = [
        "## Run details",
        "## Summary",
        "### Submitted",
        "### Failed (",
        "### Failed local checks (",
        "### Skipped",
        "### Cancelled",
        "## What to do next",
    ]
    positions = [text.index(heading) for heading in order]
    assert positions == sorted(positions)


def test_render_report_validate_all_passed():
    """A clean validation says so and suggests submitting to TEST."""
    results = [
        _r("a", Status.VALIDATED, duration=1.5, row=2),
        _r("b", Status.VALIDATED, duration=2.0, row=3, notes=["info"]),
    ]
    info = _info(command="validate", wall_time=2.0, backend_version=None)
    text = render_report(info, results)
    assert text.startswith(
        "# Validation against the ENA TEST service: 2 of 2 passed\n"
    )
    assert "Validation only: nothing was submitted" in text
    assert "checked against the TEST service" in text
    assert "Webin-CLI version: unknown" in text
    assert "### Validated (2)" in text
    assert "| Row | Name | Time | Notes |" in text
    assert "| 3 | b | 2.0s | info |" in text
    assert "submit --test" in text
    assert "already done" not in text
    assert "Warning" not in text
    assert "Attention" not in text


def test_render_report_validate_without_notes_production():
    """Validation tables omit the notes column when there are none."""
    text = render_report(
        _info(command="validate", environment=Environment.PRODUCTION),
        [_r("a", Status.VALIDATED, row=2)],
    )
    assert "| Row | Name | Time |\n" in text
    assert "checked against the PRODUCTION service" in text


def test_render_report_submit_test_all_ok():
    """A clean TEST submission suggests submitting for real."""
    text = render_report(
        _info(),
        [_r("a", Status.SUBMITTED, accessions={"run": "ERR1"}, row=2)],
    )
    assert "1 of 1 succeeded" in text
    assert "| Row | Name | Run | Time |" in text
    assert "submit --production" in text


def test_render_report_submit_production_all_ok():
    """A clean production submission says accessions are real."""
    text = render_report(
        _info(environment=Environment.PRODUCTION),
        [_r("a", Status.SUBMITTED, accessions={"run": "ERR1"})],
    )
    assert text.startswith("# Submission to the ENA PRODUCTION service")
    assert "Accessions listed below are real and permanent" in text
    assert "Nothing was really submitted" not in text
    assert "All done" in text
    assert "temporary" not in text


def test_render_report_interrupted():
    """An interrupted run is flagged in the title, warnings and advice."""
    results = [
        _r("a", Status.SUBMITTED, accessions={"run": "ERR1"}, row=2),
        _r("b", Status.CANCELLED, row=3),
    ]
    text = render_report(_info(interrupted=True), results)
    assert text.startswith(
        "# Submission to the ENA TEST service (interrupted): 1 of 2"
    )
    assert "the run was interrupted" in text
    assert "The run did not finish" in text


def test_render_report_failure_without_messages_or_log():
    """A failure with no messages still tells the user where to look."""
    text = render_report(
        _info(command="validate"),
        [_r("a", Status.FAILED, notes=["from ENA"])],
    )
    assert "#### `a`\n" in text
    assert "- No error message was captured; see the log." in text
    assert "Notes:\n\n- from ENA" in text
    assert "Tried" not in text
    assert "temporary network" not in text


def test_render_report_empty():
    """An empty run renders without sections and says so."""
    text = render_report(_info(wall_time=0.0), [])
    assert "0 of 0 succeeded" in text
    assert "Speed-up from parallelism: not applicable" in text
    assert "The sheet had no rows to process." in text
    assert "###" not in text


def test_render_report_groups_object_types_and_escapes():
    """Each object type gets its own section; awkward text is escaped."""
    results = [
        _r(
            "x|y\nz",
            Status.SUBMITTED,
            accessions={"sample_set": "ERS1"},
            object_type="sample",
        ),
        _r("odd`name", Status.SKIPPED, object_type="reads"),
    ]
    text = render_report(_info(), results)
    assert text.index("## Sample") < text.index("## Reads")
    assert "| Row | Name | Sample set | Time |" in text
    assert "| - | x\\|y z | ERS1 | 0.0s |" in text
    assert "| - | odd`name | unknown | unknown |" in text
    assert "repeated here" not in text


def test_write_report_atomic(tmp_path):
    """write_report writes the rendered text, creating directories."""
    path = tmp_path / "out" / "report.md"
    results = _mixed()
    write_report(path, _info(), results)
    assert path.read_text(encoding="utf-8") == render_report(_info(), results)
    assert [p.name for p in path.parent.iterdir()] == ["report.md"]


def test_render_report_escapes_angle_brackets_in_messages():
    """Messages like <file> are not swallowed as HTML tags."""
    text = render_report(
        _info(), [_r("a", Status.FAILED, errors=["bad <file> x"])]
    )
    assert "- bad \\<file> x" in text


def test_render_report_skipped_validated_on_production():
    """Skipped rows show their earlier outcome and service."""
    previous = _r(
        "v", Status.VALIDATED, row=9, environment=Environment.PRODUCTION
    )
    text = render_report(_info(command="validate"), [carry_forward(previous)])
    assert "| Row | Name | Earlier outcome | Service |\n" in text
    assert "| 9 | v | Validated | PRODUCTION |" in text


def test_render_report_quotes_warnings_prominently():
    """Warnings on any result are quoted under the title, by row."""
    results = [
        _r(
            "late",
            Status.SKIPPED,
            row=9,
            original_status=Status.SUBMITTED,
            warnings=["changed since it was submitted"],
        ),
        _r("early", Status.VALIDATED, row=2, warnings=["look <here>"]),
    ]
    text = render_report(_info(), results)
    head = text.split("## Run details")[0]
    assert head.index("`early` (sheet row 2)") < head.index("`late`")
    assert "> **Attention: `late` (sheet row 9).** changed since it was" in (
        head
    )
    assert "look \\<here>" in head


def test_render_report_next_steps_lead_with_unknown_outcomes():
    """Rows of unknown outcome are dealt with before running again."""
    results = [
        _r("a", Status.FAILED, row=2, errors=["?"], warnings=["unknown"]),
        _r("b", Status.FAILED, row=3, errors=["bad"]),
    ]
    steps = render_report(_info(), results).split("## What to do next")[1]
    assert steps.index("**First** check the rows marked **Attention**") < (
        steps.index("run the same command again")
    )


def test_render_report_next_steps_for_warnings_on_success():
    """A skipped-but-changed row is pointed at, after a clean run too."""
    results = [
        _r(
            "a",
            Status.SKIPPED,
            row=2,
            original_status=Status.SUBMITTED,
            environment=Environment.TEST,
            warnings=["changed since"],
        )
    ]
    steps = render_report(_info(), results).split("## What to do next")[1]
    lines = [line for line in steps.splitlines() if line.startswith("- ")]
    assert lines[0] == "- Read the **Attention** notes at the top first."
    assert len(lines) >= 2


def test_report_counts_submitted_rows_not_sent_by_this_run():
    """Submitted rows carrying a warning are counted out loud."""
    results = [
        _r("fresh", Status.SUBMITTED, row=2),
        _r("old1", Status.SUBMITTED, row=3, warnings=["Found in ENA."]),
        _r("old2", Status.SUBMITTED, row=4, warnings=["Found in ENA."]),
        _r("changed", Status.SKIPPED, row=5, warnings=["Changed."]),
    ]
    assert not_sent_now(results) == 2
    text = render_report(_info(), results)
    assert "**2 submitted rows were NOT sent by this run" in text
    assert text.index("## Summary") < text.index("NOT sent by this run")


def test_report_without_such_rows_says_nothing_about_them():
    """The notice appears only when there is something to flag."""
    results = [_r("fresh", Status.SUBMITTED, row=2)]
    assert not_sent_now(results) == 0
    assert "NOT sent by this run" not in render_report(_info(), results)
    assert not_sent_sentence(1).startswith("1 submitted row was NOT sent")
