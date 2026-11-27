"""The unit of work run by the engine, and the result it produces.

A task is one object sent to ENA: today a read submission, later a
study or sample registration. The engine, ledger and reports only use
the types in this module, so they work for any object type.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from ena_bulk_webincli.config import Environment


class Status(StrEnum):
    """Outcome of one task."""

    VALIDATED = "VALIDATED"
    """Validation by the submission service passed; nothing was sent."""
    SUBMITTED = "SUBMITTED"
    """The object was submitted and accessions were assigned."""
    FAILED = "FAILED"
    """The backend ran and reported an error."""
    PREFLIGHT_FAILED = "PREFLIGHT_FAILED"
    """Local checks failed, so the backend was never called."""
    SKIPPED = "SKIPPED"
    """Already done in an earlier run, so not run again."""
    CANCELLED = "CANCELLED"
    """The run was interrupted before this task finished."""

    @property
    def ok(self) -> bool:
        """Whether this status counts as a success."""
        return self in (Status.VALIDATED, Status.SUBMITTED, Status.SKIPPED)


@dataclass
class TaskResult:
    """What happened to one task.

    Attributes:
        object_type: Kind of object, e.g. ``"reads"``.
        alias: Unique name of the object within its type. For reads
            this is the manifest ``NAME``.
        status: Outcome of the task.
        accessions: Accessions assigned by ENA, keyed by lower-case
            object kind, e.g. ``{"experiment": "ERX1", "run": "ERR1"}``.
        errors: Human-readable error messages, most useful first. Never
            contains credentials.
        notes: Informational messages worth showing to the user even
            on success, e.g. messages from the submission service.
        log_path: File holding the full backend output, if any.
        duration: Wall-clock seconds spent on the task, summed over
            attempts.
        attempts: How many times the backend was run.
        retryable: Whether a failure was a system or network error
            (worth retrying) rather than a problem with the input.
        row: 1-based row number in the source sheet, if known.
        environment: Submission service the outcome belongs to. A
            success on the test service says nothing about production,
            so resuming must compare this.
        account: Submission account the outcome belongs to, e.g.
            ``Webin-12345``. Never a password.
        original_status: For a ``SKIPPED`` result, the successful
            status carried forward from the earlier run; otherwise
            None.
        fingerprint: Digest of everything the backend was given for
            this object (for reads: manifest text and data file
            identities), so a later run can tell whether the object
            changed since this outcome. None if unknown.
        warnings: Messages the user must not miss even though the
            status is a success, e.g. that an object changed since it
            was submitted and was not sent again. Shown in reports and
            on the console; not stored in the ledger.
    """

    object_type: str
    alias: str
    status: Status
    accessions: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    log_path: Path | None = None
    duration: float = 0.0
    attempts: int = 1
    retryable: bool = False
    row: int | None = None
    environment: Environment | None = None
    original_status: Status | None = None
    account: str | None = None
    fingerprint: str | None = None
    warnings: list[str] = field(default_factory=list)


@runtime_checkable
class Task(Protocol):
    """Something the engine can run.

    Implementations must be safe to run in a worker thread alongside
    other tasks, and must not share mutable files with them.
    """

    object_type: str
    alias: str

    def run(self) -> TaskResult:
        """Do the work and report what happened.

        Must not raise for expected failures: return a result with
        status ``FAILED`` instead. Blocks until finished.
        """
        ...

    def cancel(self) -> None:
        """Stop a running task as soon as possible.

        Called from another thread. ``run`` should then return a result
        with status ``CANCELLED``. Must be safe to call when the task is
        not running.
        """
        ...
