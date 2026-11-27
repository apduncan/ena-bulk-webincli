"""One read submission as a task the engine can run.

:class:`ReadTask` runs Webin-CLI for one manifest through
:class:`~ena_bulk_webincli.backends.webin_cli.WebinCliTask` and adds
what a whole run needs on top of it:

* every result carries the run's submission service and sheet row,
  including results the backend did not stamp;
* after each attempt, the password is scrubbed from everything
  Webin-CLI wrote into this row's output directory. The backend already
  redacts its own log and messages, but Webin-CLI's report files are
  written by Webin-CLI itself and could echo it.
"""

import contextlib
import dataclasses
import os
from pathlib import Path

from ena_bulk_webincli.backends.webin_cli import (
    WebinCliSettings,
    WebinCliTask,
)
from ena_bulk_webincli.config import Environment, Mode
from ena_bulk_webincli.core.task import TaskResult

OBJECT_TYPE: str = "reads"
"""Object type of read submissions in results and reports."""

REDACTED: str = "********"
"""What a scrubbed password is replaced with."""


class ReadTask:
    """Validate or submit one sheet row with Webin-CLI.

    Implements the :class:`~ena_bulk_webincli.core.task.Task` protocol.

    Attributes:
        object_type: Always ``"reads"``.
        alias: The manifest ``NAME``.
        row: 1-based row number in the sheet.
        environment: The submission service; the engine copies it to
            results it makes itself (e.g. ``CANCELLED``).
        output_dir: Webin-CLI output directory used by this row only.
        log_path: File receiving the full Webin-CLI output.
    """

    def __init__(
        self,
        settings: WebinCliSettings,
        mode: Mode,
        *,
        alias: str,
        row: int,
        manifest: Path,
        input_dir: Path,
        output_dir: Path,
        log_path: Path,
    ) -> None:
        """Prepare the task; nothing runs until :meth:`run`.

        Args:
            settings: Shared Webin-CLI settings, including the service.
            mode: Validate or submit.
            alias: The manifest ``NAME``.
            row: 1-based row number in the sheet.
            manifest: The row's manifest file.
            input_dir: Directory the manifest's file paths are relative
                to.
            output_dir: Webin-CLI output directory for this row only.
            log_path: File to receive the full output.
        """
        self.object_type = OBJECT_TYPE
        self.alias = alias
        self.row = row
        self.environment: Environment = settings.environment
        self.output_dir = output_dir
        self.log_path = log_path
        self._secret = settings.credentials.password
        self._inner = WebinCliTask(
            settings,
            mode,
            alias=alias,
            manifest=manifest,
            input_dir=input_dir,
            output_dir=output_dir,
            log_path=log_path,
            row=row,
            object_type=OBJECT_TYPE,
        )

    def run(self) -> TaskResult:
        """Run Webin-CLI once and stamp the result.

        Returns:
            The backend's result with ``environment`` and ``row`` set.
        """
        try:
            result = self._inner.run()
        finally:
            scrub_directory(self.output_dir, self._secret)
        return dataclasses.replace(
            result, environment=self.environment, row=self.row
        )

    def cancel(self) -> None:
        """Ask the running Webin-CLI to stop; safe from any thread."""
        self._inner.cancel()


def scrub_directory(directory: Path, secret: str) -> list[Path]:
    """Replace a secret in every regular file under a directory.

    Symbolic links are not followed. Files that cannot be read or
    written are left alone.

    Args:
        directory: Directory to scan recursively; may be missing.
        secret: Text to remove. Nothing is done if it is empty.

    Returns:
        The files that were rewritten.
    """
    if not secret or not directory.is_dir():
        return []
    needle = secret.encode("utf-8")
    mask = REDACTED.encode("ascii")
    changed: list[Path] = []
    for root, _dirs, files in os.walk(directory):
        for name in files:
            path = Path(root) / name
            if path.is_symlink() or not path.is_file():
                continue
            with contextlib.suppress(OSError):
                data = path.read_bytes()
                if needle in data:
                    path.write_bytes(data.replace(needle, mask))
                    changed.append(path)
    return changed
