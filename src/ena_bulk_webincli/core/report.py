"""The human-readable run report, ``report.md``.

The report is written for the person who filled in the sheet: it says
plainly what happened, lists accessions and failures by sheet row, and
ends with what to do next. It only uses :class:`TaskResult`, grouping
results by object type, so it works for any kind of object.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ena_bulk_webincli.config import Environment, Mode
from ena_bulk_webincli.core.ledger import atomic_write_text
from ena_bulk_webincli.core.task import Status, TaskResult

_MIN_WALL_TIME: float = 1e-3
"""Wall times below this many seconds give no meaningful speed-up."""

_LABELS: dict[Status, str] = {
    Status.SUBMITTED: "Submitted",
    Status.VALIDATED: "Validated",
    Status.FAILED: "Failed",
    Status.PREFLIGHT_FAILED: "Failed local checks",
    Status.SKIPPED: "Skipped (done in an earlier run)",
    Status.CANCELLED: "Cancelled",
}
"""Plain-language name of each status, in report order."""


@dataclass(frozen=True)
class RunInfo:
    """Facts about a run, shown at the top of the report.

    Attributes:
        command: ``"validate"`` or ``"submit"``.
        environment: The ENA service used.
        sheet: The input sheet.
        started: When the run started.
        wall_time: Seconds from start to finish.
        jobs: Maximum number of tasks run at once.
        tool_version: Version of this tool.
        backend_version: Version of the submission backend (Webin-CLI),
            if known.
        interrupted: Whether the run was stopped early (Ctrl-C).
    """

    command: str
    environment: Environment
    sheet: Path
    started: datetime
    wall_time: float
    jobs: int
    tool_version: str
    backend_version: str | None
    interrupted: bool = False


@dataclass(frozen=True)
class Summary:
    """Totals for a run.

    Attributes:
        total: Number of results.
        counts: Number of results per status; every status is present.
        task_time: Seconds of work summed over all tasks.
        wall_time: Seconds from start to finish.
        speedup: ``task_time / wall_time``: how much faster the run
            was thanks to running tasks in parallel. None if nothing
            ran or the wall time is about zero.
        ok: Whether every result is a success.
    """

    total: int
    counts: dict[Status, int]
    task_time: float
    wall_time: float
    speedup: float | None
    ok: bool


def summarise(results: Sequence[TaskResult], wall_time: float) -> Summary:
    """Total up a run's results.

    Args:
        results: All results of the run.
        wall_time: Seconds from start to finish of the run.

    Returns:
        The totals.
    """
    counts = dict.fromkeys(Status, 0)
    for result in results:
        counts[result.status] += 1
    task_time = sum(result.duration for result in results)
    speedup = (
        task_time / wall_time
        if task_time > 0 and wall_time >= _MIN_WALL_TIME
        else None
    )
    return Summary(
        total=len(results),
        counts=counts,
        task_time=task_time,
        wall_time=wall_time,
        speedup=speedup,
        ok=all(result.status.ok for result in results),
    )


def write_report(
    path: Path, info: RunInfo, results: Sequence[TaskResult]
) -> None:
    """Write ``report.md`` atomically.

    Args:
        path: Where to write; parent directories are created.
        info: Facts about the run.
        results: All results of the run.
    """
    atomic_write_text(path, render_report(info, results))


def render_report(info: RunInfo, results: Sequence[TaskResult]) -> str:
    """Render the Markdown report.

    Args:
        info: Facts about the run.
        results: All results of the run.

    Returns:
        The report text.
    """
    summary = summarise(results, info.wall_time)
    blocks = [
        f"# {_title(info, summary)}",
        *_warnings(info),
        *_attention(results),
        _details(info, summary),
        _counts(summary),
        *_not_sent(results),
    ]
    for object_type in _object_types(results):
        group = [r for r in results if r.object_type == object_type]
        blocks.append(f"## {_heading(object_type)}")
        blocks.extend(_sections(group))
    blocks.append(_next_steps(info, results))
    return "\n\n".join(blocks) + "\n"


def format_duration(seconds: float) -> str:
    """Format a duration for people.

    Args:
        seconds: The duration.

    Returns:
        E.g. ``"0.4s"``, ``"3.2s"``, ``"1m 05s"`` or ``"2h 03m 09s"``.
    """
    if seconds < 59.95:
        return f"{max(seconds, 0.0):.1f}s"
    whole = round(seconds)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"


def _title(info: RunInfo, summary: Summary) -> str:
    """Make the report title, stating the outcome.

    Args:
        info: Facts about the run.
        summary: Totals for the run.

    Returns:
        The title text, without the ``#``.
    """
    service = f"the ENA {info.environment.value.upper()} service"
    if info.command == Mode.SUBMIT.value:
        action, verb = f"Submission to {service}", "succeeded"
    else:
        action, verb = f"Validation against {service}", "passed"
    if info.interrupted:
        action += " (interrupted)"
    succeeded = sum(n for status, n in summary.counts.items() if status.ok)
    return f"{action}: {succeeded} of {summary.total} {verb}"


def _warnings(info: RunInfo) -> list[str]:
    """Make the prominent notices shown under the title.

    Args:
        info: Facts about the run.

    Returns:
        Zero or more Markdown blockquotes.
    """
    notices: list[str] = []
    if info.interrupted:
        notices.append(
            "> **Warning: the run was interrupted** before every row "
            "finished. Rows listed as *Cancelled* were not completed."
        )
    test = info.environment is Environment.TEST
    if info.command == Mode.SUBMIT.value and test:
        notices.append(
            "> **Warning: this was the ENA TEST service. Nothing was "
            "really submitted.** Test submissions are discarded by ENA "
            "and their accessions are not permanent."
        )
    elif info.command == Mode.SUBMIT.value:
        notices.append(
            "> **This was the ENA PRODUCTION service.** Accessions "
            "listed below are real and permanent."
        )
    else:
        where = "the TEST" if test else "the PRODUCTION"
        notices.append(
            "> **Validation only: nothing was submitted to ENA.** "
            f"Rows were checked against {where} service."
        )
    return notices


def _attention(results: Sequence[TaskResult]) -> list[str]:
    """Quote every result's warnings prominently under the title.

    Args:
        results: All results of the run.

    Returns:
        One Markdown blockquote per warning, in row order.
    """
    return [
        f"> **Attention: {_name_and_row(result)}.** {_prose(warning)}"
        for result in sorted(results, key=_sort_key)
        for warning in result.warnings
    ]


def _details(info: RunInfo, summary: Summary) -> str:
    """Make the run details list.

    Args:
        info: Facts about the run.
        summary: Totals for the run.

    Returns:
        A Markdown section.
    """
    speedup = (
        "not applicable"
        if summary.speedup is None
        else f"{summary.speedup:.1f}x"
    )
    lines = [
        "## Run details",
        "",
        f"- Command: `{_code(info.command)}`",
        f"- Service: ENA {info.environment.value.upper()}",
        f"- Sheet: `{_code(str(info.sheet))}`",
        f"- Started: {info.started.isoformat(sep=' ', timespec='seconds')}",
        f"- Parallel jobs: {info.jobs}",
        f"- Tool version: {info.tool_version}",
        f"- Webin-CLI version: {info.backend_version or 'unknown'}",
        f"- Wall time: {format_duration(summary.wall_time)}",
        f"- Summed task time: {format_duration(summary.task_time)}",
        f"- Speed-up from parallelism: {speedup}",
    ]
    return "\n".join(lines)


def _counts(summary: Summary) -> str:
    """Make the table of counts by status.

    Args:
        summary: Totals for the run.

    Returns:
        A Markdown section.
    """
    rows = [
        [label, str(summary.counts[status])]
        for status, label in _LABELS.items()
        if summary.counts[status]
    ]
    rows.append(["**Total**", f"**{summary.total}**"])
    return "## Summary\n\n" + _table(["Outcome", "Rows"], rows)


def not_sent_now(results: Sequence[TaskResult]) -> int:
    """Count submitted rows that this run did not itself send.

    A ``SUBMITTED`` result carrying a warning was found to be in the
    archive already (its accessions come from an earlier submission),
    which the user must not mistake for a fresh submission.

    Args:
        results: All results of the run.

    Returns:
        The number of such rows.
    """
    return sum(
        1
        for result in results
        if result.status is Status.SUBMITTED and result.warnings
    )


def not_sent_sentence(count: int) -> str:
    """Say how many submitted rows were not sent by this run.

    Args:
        count: The number, at least 1.

    Returns:
        One sentence.
    """
    rows = (
        "1 submitted row was" if count == 1 else f"{count} submitted rows were"
    )
    return (
        f"{rows} NOT sent by this run: found to be in the archive "
        "already, and recorded with the earlier accessions."
    )


def _not_sent(results: Sequence[TaskResult]) -> list[str]:
    """Make the notice about submitted rows not sent by this run.

    Args:
        results: All results of the run.

    Returns:
        One Markdown paragraph, or nothing.
    """
    count = not_sent_now(results)
    if not count:
        return []
    return [f"**{not_sent_sentence(count)}** See the attention notes above."]


def _sections(results: list[TaskResult]) -> list[str]:
    """Make the per-status sections for one object type.

    Args:
        results: Results of one object type.

    Returns:
        Markdown sections, omitting empty ones.
    """
    by_status: dict[Status, list[TaskResult]] = {s: [] for s in Status}
    for result in sorted(results, key=_sort_key):
        by_status[result.status].append(result)
    sections: list[str] = []
    builders = (
        (Status.SUBMITTED, _submitted_section),
        (Status.VALIDATED, _validated_section),
        (Status.FAILED, _failure_section),
        (Status.PREFLIGHT_FAILED, _failure_section),
        (Status.SKIPPED, _skipped_section),
        (Status.CANCELLED, _cancelled_section),
    )
    for status, build in builders:
        group = by_status[status]
        if group:
            label = _LABELS[status].split(" (")[0]
            heading = f"### {label} ({len(group)})"
            sections.append(heading + "\n\n" + build(group))
    return sections


def _submitted_section(results: list[TaskResult]) -> str:
    """Make the table of submitted objects with their accessions.

    Args:
        results: Submitted results, in display order.

    Returns:
        A Markdown table.
    """
    kinds = sorted({kind for r in results for kind in r.accessions})
    with_notes = any(r.notes for r in results)
    headers = ["Row", "Name", *(_heading(kind) for kind in kinds), "Time"]
    if with_notes:
        headers.append("Notes")
    rows = []
    for result in results:
        cells = [
            _row_text(result.row),
            result.alias,
            *(result.accessions.get(kind, "") for kind in kinds),
            format_duration(result.duration),
        ]
        if with_notes:
            cells.append("; ".join(result.notes))
        rows.append(cells)
    return _table(headers, rows)


def _validated_section(results: list[TaskResult]) -> str:
    """Make the table of objects that passed validation.

    Args:
        results: Validated results, in display order.

    Returns:
        A Markdown table.
    """
    with_notes = any(r.notes for r in results)
    headers = ["Row", "Name", "Time"]
    if with_notes:
        headers.append("Notes")
    rows = []
    for result in results:
        cells = [
            _row_text(result.row),
            result.alias,
            format_duration(result.duration),
        ]
        if with_notes:
            cells.append("; ".join(result.notes))
        rows.append(cells)
    return _table(headers, rows)


def _failure_section(results: list[TaskResult]) -> str:
    """Describe each failure with all its messages and its log.

    Args:
        results: Failed results, in display order.

    Returns:
        Markdown text with one block per failure.
    """
    blocks = []
    for result in results:
        lines = [f"#### {_name_and_row(result)}", ""]
        if result.errors:
            lines.extend(f"- {_prose(error)}" for error in result.errors)
        else:
            lines.append("- No error message was captured; see the log.")
        if result.notes:
            lines.extend(["", "Notes:", ""])
            lines.extend(f"- {_prose(note)}" for note in result.notes)
        extra = []
        if result.attempts > 1:
            extra.append(f"Tried {result.attempts} times.")
        if result.log_path is not None:
            extra.append(f"Full log: `{_code(str(result.log_path))}`")
        if extra:
            lines.extend(["", " ".join(extra)])
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _skipped_section(results: list[TaskResult]) -> str:
    """Tabulate objects skipped because an earlier run already did them.

    The earlier outcome, its service and every accession are shown, so
    that after a repeated run all accessions are in this report.

    Args:
        results: Skipped results, in display order.

    Returns:
        An explanatory sentence and a Markdown table.
    """
    kinds = sorted({kind for r in results for kind in r.accessions})
    headers = [
        "Row",
        "Name",
        "Earlier outcome",
        "Service",
        *(_heading(kind) for kind in kinds),
    ]
    rows = [
        [
            _row_text(result.row),
            result.alias,
            _earlier_outcome(result.original_status),
            (
                "unknown"
                if result.environment is None
                else result.environment.value.upper()
            ),
            *(result.accessions.get(kind, "") for kind in kinds),
        ]
        for result in results
    ]
    intro = "These rows succeeded in an earlier run and were not run again"
    if kinds:
        intro += "; their accessions are repeated here"
    return f"{intro}.\n\n{_table(headers, rows)}"


def _earlier_outcome(status: Status | None) -> str:
    """Describe the outcome a skipped result carried forward.

    Args:
        status: The result's ``original_status``.

    Returns:
        E.g. ``"Submitted"``, or ``"unknown"``.
    """
    return "unknown" if status is None else _LABELS[status]


def _cancelled_section(results: list[TaskResult]) -> str:
    """List objects not completed because the run was interrupted.

    Args:
        results: Cancelled results, in display order.

    Returns:
        A Markdown list.
    """
    return "\n".join(f"- {_name_and_row(result)}" for result in results)


def _next_steps(info: RunInfo, results: Sequence[TaskResult]) -> str:
    """Advise the user on what to do after this run.

    Args:
        info: Facts about the run.
        results: All results of the run.

    Returns:
        A Markdown section.
    """
    statuses = {result.status for result in results}
    submit = info.command == Mode.SUBMIT.value
    test = info.environment is Environment.TEST
    steps: list[str] = []
    lead: list[str] = []
    if any(r.warnings and not r.status.ok for r in results):
        lead.append(
            "**First** check the rows marked **Attention** at the top in "
            "the Webin portal: their outcome at ENA is unknown, and "
            "running the command again before that could submit them a "
            "second time."
        )
    elif any(r.warnings for r in results):
        lead.append("Read the **Attention** notes at the top first.")
    if info.interrupted or Status.CANCELLED in statuses:
        steps.append(
            "The run did not finish. Run the same command again to "
            "carry on: rows already done are skipped."
        )
    if Status.PREFLIGHT_FAILED in statuses:
        steps.append(
            "Fix the rows under **Failed local checks** in your sheet "
            "(for example missing values or data files that cannot be "
            "found). These rows were never sent to ENA."
        )
    if Status.FAILED in statuses:
        steps.append(
            "Read the messages under **Failed** (the log file has the "
            "full output), correct those rows in your sheet or files, "
            "then run the same command again: rows already done are "
            "skipped, so only the unfinished rows are sent."
        )
        if any(r.retryable for r in results if r.status is Status.FAILED):
            steps.append(
                "Some failures looked like temporary network or service "
                "problems; running the same command again later may be "
                "enough to fix them."
            )
    if not steps and not results:
        steps.append("The sheet had no rows to process.")
    elif not steps and not submit:
        steps.append(
            "Every row passed validation. When you are ready, submit "
            "to the TEST service first with `submit --test`, check the "
            "report, then submit for real with `submit --production`."
        )
    elif not steps and test:
        steps.append(
            "Everything worked on the TEST service. To submit for real, "
            "run the same sheet with `submit --production`."
        )
    elif not steps:
        steps.append(
            "All done. Keep this report and `results.tsv`: they record "
            "the accessions ENA assigned to your data."
        )
    finished = {Status.SUBMITTED, Status.SKIPPED}
    if submit and results and not info.interrupted and statuses <= finished:
        steps.append(
            "For a copy of your sheet with the experiment and run "
            "accessions added as columns, run `bulk-webincli accessions "
            + ("--test " if test else "")
            + "SHEET` (with the same `--out`, if you gave one)."
        )
    if submit and test and any(r.accessions for r in results):
        steps.append(
            "Remember that accessions from the TEST service are "
            "temporary; do not use them in publications."
        )
    steps = [*lead, *steps]
    return "## What to do next\n\n" + "\n".join(f"- {s}" for s in steps)


def _object_types(results: Iterable[TaskResult]) -> list[str]:
    """List object types in order of first appearance.

    Args:
        results: Any results.

    Returns:
        The distinct object types.
    """
    return list(dict.fromkeys(result.object_type for result in results))


def _sort_key(result: TaskResult) -> tuple[bool, int, str]:
    """Order results by sheet row, then name; rows without a number last.

    Args:
        result: A result.

    Returns:
        A sort key.
    """
    return (result.row is None, result.row or 0, result.alias)


def _heading(name: str) -> str:
    """Capitalise an identifier for display, e.g. ``"run"`` -> ``"Run"``.

    Args:
        name: An object type or accession kind.

    Returns:
        The display text, safe inside a heading or table.
    """
    text = _inline(name.replace("_", " "))
    return text[:1].upper() + text[1:]


def _name_and_row(result: TaskResult) -> str:
    """Describe an object as ``name`` and its sheet row.

    Args:
        result: A result.

    Returns:
        E.g. ``"`sample_1` (sheet row 5)"``.
    """
    text = f"`{_code(result.alias)}`"
    if result.row is not None:
        text += f" (sheet row {result.row})"
    return text


def _row_text(row: int | None) -> str:
    """Format a sheet row number for a table.

    Args:
        row: The row number, if known.

    Returns:
        The number, or a dash if unknown.
    """
    return "-" if row is None else str(row)


def _inline(text: str) -> str:
    """Put text on one line so it cannot break the Markdown structure.

    Args:
        text: Any text.

    Returns:
        The text with line breaks and tabs replaced by spaces.
    """
    return " ".join(text.split())


def _prose(text: str) -> str:
    """Make a message safe as a Markdown list item.

    Args:
        text: Any text, e.g. an error message.

    Returns:
        The text on one line, with ``<`` escaped so that viewers do
        not mistake ``<file>`` for an HTML tag.
    """
    return _inline(text).replace("<", "\\<")


def _code(text: str) -> str:
    """Make text safe inside single backticks.

    Args:
        text: Any text.

    Returns:
        The text on one line with backticks replaced by quotes.
    """
    return _inline(text).replace("`", "'")


def _cell(text: str) -> str:
    """Make text safe inside a Markdown table cell.

    Args:
        text: Any text.

    Returns:
        The text on one line with ``|`` escaped.
    """
    return _inline(text).replace("|", "\\|")


def _table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a Markdown table.

    Args:
        headers: Column headings.
        rows: Cell texts, one list per row.

    Returns:
        The table, with every cell escaped.
    """
    lines = [
        "| " + " | ".join(_cell(h) for h in headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines.extend(
        "| " + " | ".join(_cell(cell) or " " for cell in row) + " |"
        for row in rows
    )
    return "\n".join(lines)
