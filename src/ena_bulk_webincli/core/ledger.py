"""The results ledger, ``results.tsv``: the cumulative record of outcomes.

The ledger is the machine-readable record of everything sent to ENA
from one output directory. It is plain tab-separated text with a
header, so it also opens cleanly in a spreadsheet program.

An object is identified by ``(object_type, alias, environment)``: the
ledger holds at most one line per object per submission service, so a
success on the TEST service never makes a PRODUCTION run skip that
object, and both services' accessions are kept side by side.

The ledger is cumulative. A run reads it, decides from it what is
already done, and writes it back with only the lines it has something
new and better to say about (:func:`merge_results`). Lines for other
services and for objects no longer in the sheet are kept. A
``SUBMITTED`` line is never replaced except by a fresh ``SUBMITTED``
for the same object and service: it is the record of a real
submission. ``SKIPPED`` results are never written; the line they were
carried forward from stays as it is.
"""

import os
import re
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path

from ena_bulk_webincli.config import Environment, Mode
from ena_bulk_webincli.core.task import Status, TaskResult

COLUMNS: tuple[str, ...] = (
    "object_type",
    "alias",
    "row",
    "status",
    "original_status",
    "environment",
    "account",
    "fingerprint",
    "accessions",
    "error",
    "notes",
    "log",
    "duration_s",
    "attempts",
)
"""Ledger columns, in file order."""

_OPTIONAL_COLUMNS: frozenset[str] = frozenset(
    {"original_status", "environment", "account", "fingerprint"}
)
"""Columns that older ledgers lack; they read back as None."""

MESSAGE_SEPARATOR: str = " | "
"""Joins several error or note messages within one cell."""

_SKIP_NOTE: str = (
    "Already {status} on the {environment} service in an earlier run; "
    "not run again."
)
"""Template of the human-readable note on a carried-forward result."""

_WHITESPACE_RE: re.Pattern[str] = re.compile(r"[\t\r\n]+")
"""Characters that would break the line-and-tab structure of a TSV."""


class LedgerError(Exception):
    """Raised when a ledger file exists but cannot be understood."""


type LedgerKey = tuple[str, str, Environment | None]
"""Identity of a ledger line: object type, alias and service."""


def ledger_key(result: TaskResult) -> LedgerKey:
    """Return the ledger identity of a result.

    Args:
        result: Any result.

    Returns:
        ``(object_type, alias, environment)``.
    """
    return (result.object_type, result.alias, result.environment)


def effective_status(result: TaskResult) -> Status | None:
    """Return the status that decides whether a result is done.

    Args:
        result: Any result.

    Returns:
        ``original_status`` for a ``SKIPPED`` result (possibly None),
        otherwise the result's own status.
    """
    if result.status is Status.SKIPPED:
        return result.original_status
    return result.status


def is_submitted(result: TaskResult) -> bool:
    """Whether a result records a real submission.

    Args:
        result: Any result.

    Returns:
        True for ``SUBMITTED``, or ``SKIPPED`` carried forward from it.
    """
    return effective_status(result) is Status.SUBMITTED


def is_done(
    result: TaskResult,
    mode: Mode,
    environment: Environment,
    fingerprint: str | None = None,
    *,
    rerun: bool = False,
) -> bool:
    """Whether an earlier result means the object need not run again.

    The earlier result must come from the same submission service. A
    submitted object is done for both modes: it is never sent again.
    For ``Mode.VALIDATE`` a validated object is also done, unless
    ``rerun`` is set or the object changed since: its fingerprint must
    be known and equal to ``fingerprint``. A ``SKIPPED`` result counts
    as its ``original_status``.

    Args:
        result: The earlier result, usually from :func:`read_ledger`.
        mode: What the new run will do.
        environment: The service the new run will use.
        fingerprint: The object's fingerprint now, if known.
        rerun: Validate again even objects validated before.

    Returns:
        True if the object should be skipped. Always False when the
        result's environment is unknown (``None``).
    """
    if result.environment is None or result.environment != environment:
        return False
    status = effective_status(result)
    if status is Status.SUBMITTED:
        return True
    return (
        mode is Mode.VALIDATE
        and status is Status.VALIDATED
        and not rerun
        and fingerprint is not None
        and result.fingerprint == fingerprint
    )


def carry_forward(previous: TaskResult) -> TaskResult:
    """Make the ``SKIPPED`` result for an object done in an earlier run.

    Accessions, row, log path, environment, fingerprint and earlier
    notes are kept, and ``original_status`` records the earlier
    success. One human-readable note saying so is put first; carrying
    forward again does not repeat it. Duration and attempts are zero
    because nothing ran this time.

    Args:
        previous: The earlier successful result, e.g. from
            :func:`read_ledger`. May itself be a skipped result.

    Returns:
        A new ``SKIPPED`` result.

    Raises:
        ValueError: If ``previous`` is not a success that can be
            carried forward (validated, submitted, or skipped from one
            of those).
    """
    origin = effective_status(previous)
    if origin not in (Status.VALIDATED, Status.SUBMITTED):
        raise ValueError(
            f"Cannot carry forward {previous.object_type} "
            f"{previous.alias!r} with status {previous.status}."
        )
    service = (
        "unknown"
        if previous.environment is None
        else previous.environment.value.upper()
    )
    note = _SKIP_NOTE.format(status=origin.value, environment=service)
    return TaskResult(
        object_type=previous.object_type,
        alias=previous.alias,
        status=Status.SKIPPED,
        accessions=dict(previous.accessions),
        notes=[note, *(n for n in previous.notes if n != note)],
        log_path=previous.log_path,
        duration=0.0,
        attempts=0,
        row=previous.row,
        environment=previous.environment,
        original_status=origin,
        account=previous.account,
        fingerprint=previous.fingerprint,
    )


def supersedes(new: TaskResult, old: TaskResult | None) -> bool:
    """Whether a new result should replace a ledger line.

    Args:
        new: A result of the current run, with the same key as ``old``.
        old: The line already in the ledger, if any.

    Returns:
        False for ``SKIPPED`` results (nothing new happened) and for
        anything but a fresh ``SUBMITTED`` when ``old`` records a
        submission; True otherwise.
    """
    if new.status is Status.SKIPPED:
        return False
    if old is None:
        return True
    return not is_submitted(old) or new.status is Status.SUBMITTED


def merge_results(
    records: Mapping[LedgerKey, TaskResult], results: Iterable[TaskResult]
) -> dict[LedgerKey, TaskResult]:
    """Fold a run's results into the earlier records.

    Earlier lines keep their position; new objects are added at the end
    in the order given. See :func:`supersedes` for which lines change.

    Args:
        records: The ledger as read by :func:`read_ledger`.
        results: Results of the current run.

    Returns:
        The new ledger contents, keyed like ``records``.
    """
    merged = dict(records)
    for result in results:
        key = ledger_key(result)
        if supersedes(result, merged.get(key)):
            merged[key] = result
    return merged


def write_ledger(path: Path, results: Iterable[TaskResult]) -> None:
    """Write results to a ledger file, replacing it atomically.

    The file is first written next to ``path`` and then moved into
    place, so a crash never leaves a half-written ledger. Missing
    parent directories are created.

    Args:
        path: Where to write, normally ``<out>/results.tsv``.
        results: The results, one line each, in the order given.
    """
    lines = ["\t".join(COLUMNS)]
    lines.extend("\t".join(_to_cells(result)) for result in results)
    atomic_write_text(path, "\n".join(lines) + "\n")


def read_ledger(path: Path) -> dict[LedgerKey, TaskResult]:
    """Read a ledger written by :func:`write_ledger`.

    Columns are found by header name, so their order and any extra
    columns do not matter. ``retryable`` and ``warnings`` are not
    stored and read back empty. Ledgers from older versions without
    the ``original_status``, ``environment`` or ``fingerprint`` columns
    read back with those fields None. If an object appears twice, the
    later line wins unless only the earlier one records a submission:
    a submission record is never lost.

    Args:
        path: The ledger file.

    Returns:
        Results keyed by :func:`ledger_key`, in file order; empty if
        the file does not exist.

    Raises:
        LedgerError: If the file cannot be read or is malformed.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerError(f"{path}: cannot read the ledger: {exc}") from exc
    lines = [
        (number, line.rstrip("\r"))
        for number, line in enumerate(text.split("\n"), start=1)
        if line.strip()
    ]
    if not lines:
        raise LedgerError(f"{path}: the ledger is empty (no header).")
    header = lines[0][1].split("\t")
    missing = [
        name
        for name in COLUMNS
        if name not in header and name not in _OPTIONAL_COLUMNS
    ]
    if missing:
        raise LedgerError(
            f"{path}: not a results ledger; missing column(s): "
            + ", ".join(missing)
        )
    results: dict[LedgerKey, TaskResult] = {}
    for number, line in lines[1:]:
        cells = line.split("\t")
        if len(cells) != len(header):
            raise LedgerError(
                f"{path}, line {number}: expected {len(header)} "
                f"tab-separated cells, found {len(cells)}."
            )
        record = dict(zip(header, cells, strict=True))
        try:
            result = _from_record(record)
        except ValueError as exc:
            raise LedgerError(f"{path}, line {number}: {exc}") from exc
        key = ledger_key(result)
        earlier = results.get(key)
        if (
            earlier is not None
            and is_submitted(earlier)
            and is_submitted(result)
            and earlier.accessions != result.accessions
        ):
            raise LedgerError(
                f"{path}, line {number}: {result.object_type} "
                f"{result.alias!r} is recorded as submitted twice with "
                f"different accessions ({_accession_text(earlier)} and "
                f"{_accession_text(result)}). Check which is right in the "
                "Webin portal and delete the other line."
            )
        if (
            earlier is None
            or not is_submitted(earlier)
            or is_submitted(result)
        ):
            results[key] = result
    return results


def _accession_text(result: TaskResult) -> str:
    """Describe a result's accessions for a message.

    Args:
        result: Any result.

    Returns:
        E.g. ``"run=ERR1, experiment=ERX1"``, or ``"none"``.
    """
    return (
        ", ".join(f"{k}={v}" for k, v in sorted(result.accessions.items()))
        or "none"
    )


def atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text to a file atomically.

    The text goes to a temporary file in the same directory, which
    then replaces ``path``. Parent directories are created if needed.

    Args:
        path: The destination file.
        text: The full new contents.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        # A plain open honours the user's umask, unlike tempfile.
        with temp.open("x", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _flatten(text: str) -> str:
    """Replace tabs and line breaks with single spaces.

    Args:
        text: Any text.

    Returns:
        The text on one line, safe to put in a TSV cell.
    """
    return _WHITESPACE_RE.sub(" ", text).strip()


def _join_messages(messages: Iterable[str]) -> str:
    """Join messages into one ledger cell.

    Args:
        messages: The messages, in order.

    Returns:
        The flattened messages joined by :data:`MESSAGE_SEPARATOR`.
    """
    flat = (_flatten(message) for message in messages)
    return MESSAGE_SEPARATOR.join(message for message in flat if message)


def _split_messages(cell: str) -> list[str]:
    """Split a ledger cell back into messages.

    Args:
        cell: A cell written by :func:`_join_messages`.

    Returns:
        The messages; empty for an empty cell.
    """
    return [part for part in cell.split(MESSAGE_SEPARATOR) if part]


def _to_cells(result: TaskResult) -> list[str]:
    """Format one result as ledger cells, in :data:`COLUMNS` order.

    Args:
        result: The result to format.

    Returns:
        The cell strings.
    """
    accessions = ";".join(
        f"{_flatten(kind)}={_flatten(accession)}"
        for kind, accession in sorted(result.accessions.items())
    )
    return [
        _flatten(result.object_type),
        _flatten(result.alias),
        "" if result.row is None else str(result.row),
        result.status.value,
        "" if result.original_status is None else result.original_status,
        "" if result.environment is None else result.environment.value,
        "" if result.account is None else _flatten(result.account),
        "" if result.fingerprint is None else _flatten(result.fingerprint),
        accessions,
        _join_messages(result.errors),
        _join_messages(result.notes),
        "" if result.log_path is None else _flatten(str(result.log_path)),
        f"{result.duration:.3f}",
        str(result.attempts),
    ]


def _from_record(record: dict[str, str]) -> TaskResult:
    """Parse one ledger line into a result.

    Args:
        record: Cells keyed by column name.

    Returns:
        The result.

    Raises:
        ValueError: If a cell does not hold a valid value.
    """
    object_type = record["object_type"].strip()
    alias = record["alias"].strip()
    if not object_type or not alias:
        raise ValueError("object_type and alias must not be empty.")
    try:
        status = Status(record["status"])
    except ValueError:
        raise ValueError(f"unknown status {record['status']!r}.") from None
    return TaskResult(
        object_type=object_type,
        alias=alias,
        status=status,
        original_status=_parse_enum(
            record.get("original_status", ""), "original_status", Status
        ),
        environment=_parse_enum(
            record.get("environment", ""), "environment", Environment
        ),
        account=record.get("account", "").strip() or None,
        fingerprint=record.get("fingerprint", "").strip() or None,
        accessions=_parse_accessions(record["accessions"]),
        errors=_split_messages(record["error"]),
        notes=_split_messages(record["notes"]),
        log_path=Path(record["log"]) if record["log"] else None,
        duration=_parse_number(record["duration_s"], "duration_s", float),
        attempts=_parse_number(record["attempts"], "attempts", int),
        row=(
            _parse_number(record["row"], "row", int) if record["row"] else None
        ),
    )


def _parse_number[N: (int, float)](cell: str, column: str, kind: type[N]) -> N:
    """Parse a numeric cell.

    Args:
        cell: The cell text.
        column: Column name, for the error message.
        kind: ``int`` or ``float``.

    Returns:
        The parsed number.

    Raises:
        ValueError: If the cell is not a number of that kind.
    """
    try:
        return kind(cell)
    except ValueError:
        raise ValueError(f"invalid {column} {cell!r}.") from None


def _parse_enum[E: (Status, Environment)](
    cell: str, column: str, kind: type[E]
) -> E | None:
    """Parse an optional enumerated cell.

    Args:
        cell: The cell text; empty means None.
        column: Column name, for the error message.
        kind: The enumeration.

    Returns:
        The member, or None for an empty cell.

    Raises:
        ValueError: If the cell is not a member's value.
    """
    if not cell:
        return None
    try:
        return kind(cell)
    except ValueError:
        raise ValueError(f"invalid {column} {cell!r}.") from None


def _parse_accessions(cell: str) -> dict[str, str]:
    """Parse an accessions cell, ``kind=ACC;kind=ACC``.

    Args:
        cell: The cell text, possibly empty.

    Returns:
        Accessions keyed by kind.

    Raises:
        ValueError: If a part is not ``kind=accession``.
    """
    accessions: dict[str, str] = {}
    for part in cell.split(";"):
        if not part:
            continue
        kind, sep, accession = part.partition("=")
        if not sep or not kind or not accession:
            raise ValueError(f"invalid accession entry {part!r}.")
        accessions[kind] = accession
    return accessions
