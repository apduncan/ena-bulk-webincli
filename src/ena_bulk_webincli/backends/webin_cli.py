"""Run ENA's Webin-CLI jar for one manifest and interpret the outcome.

This module knows how to find Java and the pinned Webin-CLI jar, how
to download that jar, how to run it safely (argument list, no shell,
password only in the child's environment) and how to turn its exit
code, receipt and report files into a :class:`TaskResult`.

Webin-CLI 11.0.0 facts relied on here:

* Exit codes: 0 success, 1 internal error, 2 user error, 3 validation
  error.
* ``-passwordEnv=VAR`` names an environment variable that holds the
  password, so the password never has to appear on the command line.
* Output goes to ``<outputDir>/<context>/<name>/<validate|submit>/``
  where ``<name>`` is the manifest ``NAME`` with every character
  outside ``[a-zA-Z0-9-_.]`` replaced by ``_``. A log called
  ``webin-cli.report`` is written in ``<outputDir>`` itself, so every
  task needs its own output directory.
"""

import contextlib
import hashlib
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from ena_bulk_webincli.config import (
    PASSWORD_ENV,
    Credentials,
    Environment,
    Mode,
)
from ena_bulk_webincli.core.task import Status, TaskResult

WEBIN_CLI_VERSION: str = "11.0.0"
"""The Webin-CLI release this tool is tested against."""

WEBIN_CLI_SHA256: str = (
    "2202cd76cda299c05ee831811c210c574f2fe7f53b28a2824ff2c3532aea48b8"
)
"""SHA-256 of ``webin-cli-<WEBIN_CLI_VERSION>.jar`` from GitHub."""

JAR_ENV: str = "WEBIN_CLI_JAR"
"""Environment variable that may point at a Webin-CLI jar."""

MIN_JAVA: int = 17
"""Oldest Java major version Webin-CLI 11 runs on."""

_RELEASE_PREFIX = "https://github.com/enasequence/webin-cli/releases/download/"
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_JAVA_MEM_RE = re.compile(r"^\d+[kKmMgGtT]?$")
_CONTEXT = "reads"
_CACHE_NAME = "ena-bulk-webincli"
_CHUNK = 1024 * 1024
_DOWNLOAD_TIMEOUT = 60.0
_PROBE_TIMEOUT = 60.0
_POLL_INTERVAL = 0.05
_KILL_GRACE = 5.0
_READER_JOIN = 5.0
_MAX_ERRORS = 20
_TAIL_LINES = 5
_REDACTED = "********"

_JAVA_VERSION_RE = re.compile(r'version\s+"(\d+)(?:\.(\d+))?[^"]*"')
_ACCESSION_RE = re.compile(
    r"The following (\w+) accession was assigned to the submission:\s*"
    r"([A-Za-z0-9_\-]+)"
)
_NOTHING_TO_SUBMIT = "Nothing to submit"
_TIMESTAMP_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[T ])?\d{2}:\d{2}:\d{2}"
    r"(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s+"
)
_LEVEL_RE = re.compile(r"^(?:ERROR|INFO|WARN(?:ING)?|DEBUG)\s*:\s*")
_ERROR_RE = re.compile(r"\bERROR\s*:\s*(.+)")
_UNSAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9\-_.]")
_EXIT_MEANINGS = {
    1: "Webin-CLI internal error (exit code 1); usually temporary, "
    "worth retrying",
    2: "Webin-CLI user error (exit code 2), e.g. wrong credentials, "
    "options or manifest",
    3: "Webin-CLI validation error (exit code 3)",
}


class WebinCliError(Exception):
    """A setup problem that stops Webin-CLI from being run at all.

    For example Java is missing or too old, the jar cannot be found,
    or a downloaded jar has the wrong checksum. The message always says
    what the user should do about it.
    """


# ---------------------------------------------------------------------------
# Locating and downloading the jar
# ---------------------------------------------------------------------------


def _jar_name(version: str = WEBIN_CLI_VERSION) -> str:
    """Return the release asset file name for a Webin-CLI version.

    Args:
        version: Webin-CLI release, e.g. ``"11.0.0"``.

    Returns:
        The jar file name, e.g. ``"webin-cli-11.0.0.jar"``.
    """
    return f"webin-cli-{version}.jar"


def jar_url(version: str = WEBIN_CLI_VERSION) -> str:
    """Return the GitHub release download URL of a Webin-CLI jar.

    Args:
        version: Webin-CLI release in ``X.Y.Z`` form.

    Returns:
        The ``https://github.com/...`` URL of the jar.

    Raises:
        ValueError: If ``version`` is not of the form ``X.Y.Z``.
    """
    if not _VERSION_RE.match(version):
        raise ValueError(f"Not a Webin-CLI version: {version!r}")
    return f"{_RELEASE_PREFIX}{version}/{_jar_name(version)}"


def cache_dir() -> Path:
    """Return the per-user directory where ``fetch-jar`` stores the jar.

    Returns:
        ``$XDG_CACHE_HOME/ena-bulk-webincli`` if ``XDG_CACHE_HOME`` is
        set to an absolute path, else ``~/.cache/ena-bulk-webincli``.
    """
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / _CACHE_NAME
    return Path.home() / ".cache" / _CACHE_NAME


def resolve_jar(explicit: Path | None = None) -> Path:
    """Find the Webin-CLI jar to use.

    The first of these that is given wins: ``explicit`` (``--jar``),
    the ``WEBIN_CLI_JAR`` environment variable, then the jar in
    :func:`cache_dir` put there by ``bulk-webincli fetch-jar``. A path
    given explicitly or through the environment must exist; it is never
    silently skipped.

    Args:
        explicit: Path given on the command line, if any.

    Returns:
        Path of an existing jar file.

    Raises:
        WebinCliError: If the chosen jar does not exist, or none is
            available at all.
    """
    if explicit is not None:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise WebinCliError(
                f"Webin-CLI jar not found at {path} (given with --jar). "
                "Check the path, or leave out --jar and run "
                "`bulk-webincli fetch-jar`."
            )
        return path
    from_env = os.environ.get(JAR_ENV, "").strip()
    if from_env:
        path = Path(from_env).expanduser()
        if not path.is_file():
            raise WebinCliError(
                f"Webin-CLI jar not found at {path} (set by {JAR_ENV}). "
                f"Fix or unset {JAR_ENV}, or run "
                "`bulk-webincli fetch-jar`."
            )
        return path
    cached = cache_dir() / _jar_name()
    if cached.is_file():
        return cached
    raise WebinCliError(
        f"Webin-CLI {WEBIN_CLI_VERSION} is not installed. Run "
        f"`bulk-webincli fetch-jar` to download it to {cached}, or "
        f"point --jar or {JAR_ENV} at a copy."
    )


def _sha256(path: Path) -> str:
    """Return the hex SHA-256 digest of a file.

    Args:
        path: File to hash.

    Returns:
        Lower-case hex digest.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _content_length(response: Any) -> int | None:
    """Return the size announced by an HTTP response, if any.

    Args:
        response: Object returned by the URL opener.

    Returns:
        The ``Content-Length`` as an int, or None if unknown.
    """
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        return int(headers.get("Content-Length"))
    except (TypeError, ValueError):
        return None


def fetch_jar(
    dest_dir: Path | None = None,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    on_progress: Callable[[int, int | None], None] | None = None,
    force: bool = False,
) -> Path:
    """Download the pinned Webin-CLI jar from its GitHub release.

    The jar is streamed to a temporary file next to the destination,
    its SHA-256 is checked against :data:`WEBIN_CLI_SHA256`, and only
    then is it renamed into place, so a failed or interrupted download
    never leaves a broken jar behind. An existing jar with the right
    checksum is reused unless ``force`` is set; one with a wrong
    checksum is replaced.

    Args:
        dest_dir: Directory to store the jar in; defaults to
            :func:`cache_dir`.
        opener: Function called as ``opener(url, timeout=...)``
            returning a readable response (context manager). Tests
            inject a fake here.
        on_progress: Called as ``on_progress(done, total)`` after each
            chunk; ``total`` is None when the size is unknown.
        force: Download again even if a good jar is already present.

    Returns:
        Path of the verified jar.

    Raises:
        WebinCliError: If the download fails or the checksum is wrong.
    """
    directory = cache_dir() if dest_dir is None else Path(dest_dir)
    dest = directory / _jar_name()
    if dest.is_file() and not force:
        if _sha256(dest) == WEBIN_CLI_SHA256:
            return dest
        dest.unlink()
    url = jar_url()
    if not url.startswith(_RELEASE_PREFIX):  # pragma: no cover - constant
        raise WebinCliError(f"Refusing to download from {url}")
    directory.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        prefix=f".{_jar_name()}.", suffix=".part", dir=directory
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(handle, "wb") as out:
            digest = _download(url, out, opener, on_progress)
        if digest != WEBIN_CLI_SHA256:
            raise WebinCliError(
                f"The file downloaded from {url} has SHA-256 {digest}, "
                f"expected {WEBIN_CLI_SHA256}. It was deleted. Try "
                "`bulk-webincli fetch-jar` again; if this persists, "
                "download the jar by hand and set "
                f"{JAR_ENV}."
            )
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _download(
    url: str,
    out: IO[bytes],
    opener: Callable[..., Any],
    on_progress: Callable[[int, int | None], None] | None,
) -> str:
    """Stream ``url`` into ``out`` and return the SHA-256 of the bytes.

    Args:
        url: URL to fetch.
        out: Binary file to write to.
        opener: URL opener, see :func:`fetch_jar`.
        on_progress: Optional progress callback.

    Returns:
        Hex SHA-256 digest of the downloaded bytes.

    Raises:
        WebinCliError: On any network or HTTP error.
    """
    digest = hashlib.sha256()
    try:
        with opener(url, timeout=_DOWNLOAD_TIMEOUT) as response:
            final = getattr(response, "geturl", lambda: url)()
            if not str(final).startswith("https://"):
                raise WebinCliError(
                    f"Download of {url} was redirected to a non-HTTPS "
                    f"address ({final}); refusing it."
                )
            total = _content_length(response)
            done = 0
            for chunk in iter(lambda: response.read(_CHUNK), b""):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if on_progress is not None:
                    on_progress(done, total)
    except OSError as exc:
        raise WebinCliError(
            f"Could not download Webin-CLI from {url}: {exc}. Check "
            "your internet connection, or download the jar by hand "
            f"and set {JAR_ENV}."
        ) from exc
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Java
# ---------------------------------------------------------------------------


def _parse_java_version(text: str) -> int | None:
    """Extract the Java major version from ``java -version`` output.

    Args:
        text: Output of ``java -version``.

    Returns:
        The major version (``8`` for ``"1.8.0_292"``, ``17`` for
        ``"17.0.9"``), or None if no version string was found.
    """
    match = _JAVA_VERSION_RE.search(text)
    if match is None:
        return None
    major = int(match.group(1))
    if major == 1 and match.group(2) is not None:
        return int(match.group(2))
    return major


def java_version(java: str = "java") -> int:
    """Return the major version of a Java runtime.

    Args:
        java: Java executable name or path.

    Returns:
        The major version, e.g. ``17``.

    Raises:
        WebinCliError: If Java cannot be run or its version is not
            recognised.
    """
    try:
        proc = subprocess.run(
            [java, "-version"],
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WebinCliError(
            f"Could not run Java ({java}): {exc}. Install Java "
            f"{MIN_JAVA} or newer (e.g. OpenJDK {MIN_JAVA}) and make sure "
            "`java` is on your PATH, or use the Docker image."
        ) from exc
    version = _parse_java_version(proc.stderr + "\n" + proc.stdout)
    if version is None:
        raise WebinCliError(
            f"Could not tell which Java version `{java} -version` is. "
            f"Install Java {MIN_JAVA} or newer."
        )
    return version


def check_java(java: str = "java") -> int:
    """Make sure Java is installed and new enough for Webin-CLI.

    Args:
        java: Java executable name or path.

    Returns:
        The Java major version.

    Raises:
        WebinCliError: If Java is missing or older than
            :data:`MIN_JAVA`.
    """
    version = java_version(java)
    if version < MIN_JAVA:
        raise WebinCliError(
            f"Webin-CLI {WEBIN_CLI_VERSION} needs Java {MIN_JAVA} or "
            f"newer, but `{java}` is Java {version}. Install a newer "
            "Java (e.g. OpenJDK 17) or use the Docker image."
        )
    return version


def _is_noise(line: str) -> bool:
    """Whether a line is JVM/logback start-up noise or blank.

    Args:
        line: One line of output.

    Returns:
        True for blank lines and logback status lines (``" |-"``).
    """
    return not line.strip() or " |-" in line


def jar_version(jar: Path, java: str = "java") -> str | None:
    """Ask a Webin-CLI jar for its version (an offline call).

    Args:
        jar: Path of the jar.
        java: Java executable name or path.

    Returns:
        The last meaningful output line, e.g. ``"11.0.0"``, or None if
        the jar could not be run.
    """
    try:
        proc = subprocess.run(
            [java, "-jar", str(jar), "-version"],
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    lines = [
        line.strip()
        for line in (proc.stdout + "\n" + proc.stderr).splitlines()
        if not _is_noise(line)
    ]
    return lines[-1] if lines else None


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WebinCliSettings:
    """Everything needed to run Webin-CLI that is the same for all rows.

    Attributes:
        jar: Path of the Webin-CLI jar.
        credentials: Webin account. The password is only ever passed
            to Webin-CLI through its environment.
        environment: ENA test or production service.
        java: Java executable name or path.
        java_mem: Maximum heap per JVM (``-Xmx``), e.g. ``"1g"``; None
            leaves the JVM default.
        center_name: Optional ``-centerName`` for broker accounts.
        ascp: Use Aspera for uploads (``-ascp``).
        timeout: Seconds after which a run is stopped and counted as a
            retryable failure; None means no limit.
    """

    jar: Path
    credentials: Credentials
    environment: Environment
    java: str = "java"
    java_mem: str | None = "1g"
    center_name: str | None = None
    ascp: bool = False
    timeout: float | None = None


def build_argv(
    settings: WebinCliSettings,
    mode: Mode,
    *,
    manifest: Path,
    input_dir: Path,
    output_dir: Path,
) -> list[str]:
    """Build the Webin-CLI command line for one manifest.

    The password is not part of the result: Webin-CLI is told with
    ``-passwordEnv`` to read it from the ``WEBIN_PASSWORD`` environment
    variable of the child process.

    Args:
        settings: Shared run settings.
        mode: Validate or submit.
        manifest: Manifest file.
        input_dir: Directory the manifest's file paths are relative to.
        output_dir: Webin-CLI output directory for this manifest only.

    Returns:
        The argument list, ready for :class:`subprocess.Popen`.

    Raises:
        WebinCliError: If ``settings.java_mem`` is not a size such as
            ``512m`` or ``2g``.
    """
    argv = [settings.java]
    if settings.java_mem:
        if not _JAVA_MEM_RE.match(settings.java_mem):
            raise WebinCliError(
                f"Invalid Java memory size {settings.java_mem!r}; use a "
                "number with an optional k/m/g suffix, e.g. 1g or 512m."
            )
        argv.append(f"-Xmx{settings.java_mem}")
    argv += [
        "-jar",
        str(settings.jar),
        f"-context={_CONTEXT}",
        f"-manifest={manifest}",
        f"-inputDir={input_dir}",
        f"-outputDir={output_dir}",
        f"-userName={settings.credentials.username}",
        f"-passwordEnv={PASSWORD_ENV}",
        "-submit" if mode is Mode.SUBMIT else "-validate",
    ]
    if settings.environment is Environment.TEST:
        argv.append("-test")
    if settings.ascp:
        argv.append("-ascp")
    if settings.center_name:
        argv.append(f"-centerName={settings.center_name}")
    return argv


# ---------------------------------------------------------------------------
# Output parsing
# ---------------------------------------------------------------------------


def _safe_name(name: str) -> str:
    """Return the directory name Webin-CLI uses for a manifest NAME.

    Args:
        name: The manifest ``NAME``.

    Returns:
        ``name`` with each character outside ``[a-zA-Z0-9-_.]``
        replaced by ``_``, as Webin-CLI does.
    """
    return _UNSAFE_NAME_RE.sub("_", name)


def parse_receipt(
    path: Path,
) -> tuple[dict[str, str], list[str], list[str]]:
    """Read accessions and messages from an ENA ``receipt.xml``.

    Args:
        path: The receipt file.

    Returns:
        ``(accessions, infos, errors)``. Accessions are keyed by the
        lower-case element name (``"experiment"``, ``"run"``,
        ``"submission"``...); a repeated kind gets ``_2``, ``_3``...
        suffixes. A missing or unreadable receipt gives empty results;
        this function never raises.
    """
    accessions: dict[str, str] = {}
    infos: list[str] = []
    errors: list[str] = []
    try:
        # Webin-CLI's own local output; the stdlib parser does not
        # resolve external entities.
        root = ET.parse(path).getroot()  # noqa: S314
    except (OSError, ET.ParseError):
        return accessions, infos, errors
    for element in root:
        accession = (element.get("accession") or "").strip()
        if not accession:
            continue
        kind = element.tag.lower()
        key, n = kind, 1
        while key in accessions:
            n += 1
            key = f"{kind}_{n}"
        accessions[key] = accession
    for messages in root.iter("MESSAGES"):
        for message in messages:
            text = " ".join((message.text or "").split())
            if not text:
                continue
            if message.tag == "ERROR":
                errors.append(text)
            elif message.tag == "INFO":
                infos.append(text)
    return accessions, infos, errors


def _clean(line: str) -> str:
    """Strip timestamp and log level prefixes from an output line.

    Args:
        line: Raw line.

    Returns:
        The message part of the line.
    """
    text = _TIMESTAMP_RE.sub("", line.strip(), count=1)
    return _LEVEL_RE.sub("", text, count=1).strip()


def _error_lines(lines: Iterable[str]) -> list[str]:
    """Extract the messages of ``ERROR:`` lines, skipping noise.

    Args:
        lines: Output or report lines.

    Returns:
        The error messages without prefixes, in order.
    """
    found = []
    for line in lines:
        if _is_noise(line):
            continue
        match = _ERROR_RE.search(line)
        if match and match.group(1).strip():
            found.append(match.group(1).strip())
    return found


def _read_lines(path: Path) -> list[str]:
    """Read a text file's lines, tolerating errors.

    Args:
        path: File to read.

    Returns:
        Its lines, or an empty list if it cannot be read.
    """
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _dedupe_and_cap(messages: Iterable[str]) -> list[str]:
    """Remove repeated messages and cap the list length.

    Args:
        messages: Messages, most useful first.

    Returns:
        At most :data:`_MAX_ERRORS` distinct messages, followed by a
        ``"... and N more"`` line if some were dropped.
    """
    unique = list(dict.fromkeys(m for m in messages if m))
    if len(unique) <= _MAX_ERRORS:
        return unique
    extra = len(unique) - _MAX_ERRORS
    return [*unique[:_MAX_ERRORS], f"... and {extra} more (see the log)"]


def _exit_meaning(code: int) -> str:
    """Describe a Webin-CLI exit code.

    Args:
        code: Process return code (negative for a signal).

    Returns:
        A short human-readable explanation.
    """
    if code < 0:
        return f"Webin-CLI was terminated by signal {-code}"
    return _EXIT_MEANINGS.get(
        code, f"Webin-CLI exited with unexpected code {code}"
    )


# ---------------------------------------------------------------------------
# Running one manifest
# ---------------------------------------------------------------------------


def _signal_group(proc: subprocess.Popen[str], sig: int) -> None:
    """Send a signal to a child's whole process group.

    Args:
        proc: A child started in its own session.
        sig: Signal number.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


class WebinCliTask:
    """Validate or submit one manifest with Webin-CLI.

    Implements the :class:`~ena_bulk_webincli.core.task.Task` protocol.
    Each task must have its own ``output_dir`` and ``log_path``.

    Attributes:
        object_type: Kind of object, e.g. ``"reads"``.
        alias: The manifest ``NAME``.
    """

    def __init__(
        self,
        settings: WebinCliSettings,
        mode: Mode,
        *,
        alias: str,
        manifest: Path,
        input_dir: Path,
        output_dir: Path,
        log_path: Path,
        row: int | None = None,
        object_type: str = "reads",
    ) -> None:
        """Prepare a task; nothing runs until :meth:`run`.

        Args:
            settings: Shared run settings.
            mode: Validate or submit.
            alias: The manifest ``NAME``; it decides where Webin-CLI
                writes its reports and receipt.
            manifest: Manifest file.
            input_dir: Directory the manifest's file paths are relative
                to.
            output_dir: Webin-CLI output directory used by this task
                only (Webin-CLI writes a shared log in its root).
            log_path: File to receive the full output.
            row: 1-based sheet row, copied into the result.
            object_type: Copied into the result.
        """
        self.settings = settings
        self.mode = mode
        self.alias = alias
        self.manifest = Path(manifest)
        self.input_dir = Path(input_dir)
        self.output_dir = Path(output_dir)
        self.log_path = Path(log_path)
        self.row = row
        self.object_type = object_type
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._proc: subprocess.Popen[str] | None = None

    # -- public API --------------------------------------------------------

    def cancel(self) -> None:
        """Ask the task to stop; safe from any thread, at any time.

        A task that has not started yet will not start. A running
        Webin-CLI process group is sent SIGTERM, then SIGKILL after a
        grace period, by the thread executing :meth:`run`.
        """
        with self._lock:
            self._cancel.set()

    def run(self) -> TaskResult:
        """Run Webin-CLI and report what happened.

        Returns:
            The outcome; never raises for expected failures.
        """
        start = time.monotonic()
        if self._cancel.is_set():
            return self._result(
                Status.CANCELLED,
                start,
                errors=["Cancelled before Webin-CLI was started."],
                attempts=0,
                log=False,
            )
        try:
            return self._execute(start)
        except (OSError, WebinCliError) as exc:
            # e.g. an unwritable output directory or a bad --java-mem
            return self._result(
                Status.FAILED,
                start,
                errors=[f"Could not run Webin-CLI: {exc}"],
                log=self.log_path.is_file(),
            )

    # -- helpers -----------------------------------------------------------

    def _redact(self, text: str) -> str:
        """Replace the password with a placeholder.

        Args:
            text: Any text that may be logged or shown.

        Returns:
            ``text`` without the password in it.
        """
        password = self.settings.credentials.password
        if password and password in text:
            return text.replace(password, _REDACTED)
        return text

    def _result(
        self,
        status: Status,
        start: float,
        *,
        accessions: dict[str, str] | None = None,
        errors: list[str] | None = None,
        notes: list[str] | None = None,
        retryable: bool = False,
        attempts: int = 1,
        log: bool = True,
    ) -> TaskResult:
        """Build the task result, redacting every message.

        Args:
            status: Outcome.
            start: ``time.monotonic()`` when the run began.
            accessions: Assigned accessions.
            errors: Error messages.
            notes: Informational messages.
            retryable: Whether a retry may help.
            attempts: Number of Webin-CLI launches (0 or 1).
            log: Whether the log file was written.

        Returns:
            The result.
        """
        return TaskResult(
            object_type=self.object_type,
            alias=self.alias,
            status=status,
            accessions=dict(accessions or {}),
            errors=[self._redact(m) for m in errors or []],
            notes=[self._redact(m) for m in notes or []],
            log_path=self.log_path if log else None,
            duration=time.monotonic() - start,
            attempts=attempts,
            retryable=retryable,
            row=self.row,
        )

    def _write(self, log: IO[str], text: str) -> None:
        """Write redacted text to the log and flush it.

        Args:
            log: Open log file.
            text: Text to write.
        """
        log.write(self._redact(text))
        log.flush()

    def _execute(self, start: float) -> TaskResult:
        """Launch Webin-CLI, wait for it and interpret the outcome.

        Args:
            start: ``time.monotonic()`` when the run began.

        Returns:
            The outcome.
        """
        argv = build_argv(
            self.settings,
            self.mode,
            manifest=self.manifest,
            input_dir=self.input_dir,
            output_dir=self.output_dir,
        )
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env[PASSWORD_ENV] = self.settings.credentials.password
        lines: list[str] = []
        with self.log_path.open("w", encoding="utf-8") as log:
            self._write(
                log,
                f"# bulk-webincli: Webin-CLI {self.mode} of "
                f"{self.alias!r}\n"
                f"# started: {datetime.now().astimezone().isoformat()}\n"
                f"# command: {shlex.join(argv)}\n\n",
            )
            with self._lock:
                if self._cancel.is_set():
                    self._write(log, "# cancelled before start\n")
                    return self._result(
                        Status.CANCELLED,
                        start,
                        errors=["Cancelled before Webin-CLI was started."],
                        attempts=0,
                    )
                try:
                    proc = subprocess.Popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        env=env,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        start_new_session=True,
                    )
                except OSError as exc:
                    message = (
                        f"Could not start Java ({self.settings.java}): "
                        f"{exc.strerror or exc}. Install Java {MIN_JAVA} "
                        "or newer, or check the java path."
                    )
                    self._write(log, f"# {message}\n")
                    return self._result(Status.FAILED, start, errors=[message])
                self._proc = proc
            reader = threading.Thread(
                target=self._pump,
                args=(proc, log, lines),
                name=f"webin-cli-output-{self.alias}",
                daemon=True,
            )
            reader.start()
            stopped = self._wait(proc, start)
            reader.join(_READER_JOIN)
            code = proc.returncode
            self._write(
                log,
                f"\n# finished: {datetime.now().astimezone().isoformat()}"
                f" exit code {code}"
                f"{f' ({stopped})' if stopped else ''}\n",
            )
        return self._interpret(code, stopped, list(lines), start)

    def _pump(
        self,
        proc: subprocess.Popen[str],
        log: IO[str],
        lines: list[str],
    ) -> None:
        """Copy the child's output to the log and keep it in memory.

        Args:
            proc: The running child.
            log: Open log file.
            lines: List to append redacted output lines to.
        """
        if proc.stdout is None:  # pragma: no cover - always a pipe
            return
        try:
            for raw in proc.stdout:
                clean = self._redact(raw)
                lines.append(clean.rstrip("\r\n"))
                log.write(clean)
                log.flush()
        except (OSError, ValueError):  # pragma: no cover - log closed
            # A leftover grandchild kept the pipe open after the run
            # was finished and the log closed; nothing more to record.
            return

    def _wait(self, proc: subprocess.Popen[str], start: float) -> str | None:
        """Wait for the child, stopping it on cancel or timeout.

        Args:
            proc: The running child.
            start: ``time.monotonic()`` when the run began.

        Returns:
            ``"cancelled"`` or ``"timeout"`` if the child had to be
            stopped, else None.
        """
        timeout = self.settings.timeout
        deadline = None if timeout is None else start + timeout
        while proc.poll() is None:
            if self._cancel.wait(_POLL_INTERVAL):
                self._stop(proc)
                return "cancelled"
            if deadline is not None and time.monotonic() >= deadline:
                self._stop(proc)
                return "timeout"
        return None

    @staticmethod
    def _stop(proc: subprocess.Popen[str]) -> None:
        """Terminate the child's process group, killing it if needed.

        Args:
            proc: The running child.
        """
        _signal_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=_KILL_GRACE)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            proc.wait()

    def _run_dir(self) -> Path:
        """Return Webin-CLI's directory for this manifest.

        Returns:
            ``<output_dir>/reads/<safe name>``.
        """
        return self.output_dir / _CONTEXT / _safe_name(self.alias)

    def _receipt(self) -> Path | None:
        """Find the submit receipt written by Webin-CLI, if any.

        Returns:
            The expected ``submit/receipt.xml`` if present, else any
            receipt under the output directory, else None.
        """
        expected = self._run_dir() / "submit" / "receipt.xml"
        if expected.is_file():
            return expected
        found = sorted(self.output_dir.glob("*/*/submit/receipt.xml"))
        return found[0] if found else None

    def _report_errors(self) -> list[str]:
        """Collect ERROR lines from Webin-CLI's report files.

        Returns:
            Errors from the validation reports, then from
            ``webin-cli.report``.
        """
        reports = sorted(self._run_dir().glob("validate/**/*.report"))
        if not reports:
            reports = sorted(self.output_dir.glob("*/*/validate/**/*.report"))
        reports.append(self.output_dir / "webin-cli.report")
        errors = []
        for report in reports:
            errors += _error_lines(
                self._redact(x) for x in _read_lines(report)
            )
        return errors

    def _interpret(
        self,
        code: int,
        stopped: str | None,
        lines: list[str],
        start: float,
    ) -> TaskResult:
        """Turn the exit code and output files into a result.

        Args:
            code: Return code of the child.
            stopped: Why the child was stopped by us, if it was.
            lines: Redacted output lines.
            start: ``time.monotonic()`` when the run began.

        Returns:
            The outcome.
        """
        accessions: dict[str, str] = {}
        receipt_errors: list[str] = []
        notes: list[str] = []
        # Only a submit writes a receipt; ignore stale ones otherwise.
        receipt = self._receipt() if self.mode is Mode.SUBMIT else None
        if receipt is not None:
            accessions, infos, receipt_errors = parse_receipt(receipt)
            notes += infos
        if stopped == "cancelled" or (self._cancel.is_set() and code != 0):
            return self._result(
                Status.CANCELLED,
                start,
                errors=["Cancelled while Webin-CLI was running."],
                notes=notes,
            )
        if code == 0:
            return self._success(accessions, notes, lines, start)
        if stopped == "timeout":
            errors = [
                f"Webin-CLI did not finish within "
                f"{self.settings.timeout:g} s and was stopped."
            ]
        else:
            errors = [
                *self._report_errors(),
                *receipt_errors,
                *_error_lines(lines),
            ]
            if not errors:
                tail = [_clean(x) for x in lines if not _is_noise(x)]
                errors = [_exit_meaning(code), *tail[-_TAIL_LINES:]]
        return self._result(
            Status.FAILED,
            start,
            errors=_dedupe_and_cap(errors),
            notes=notes,
            retryable=stopped == "timeout" or code not in (2, 3),
        )

    def _success(
        self,
        accessions: dict[str, str],
        notes: list[str],
        lines: list[str],
        start: float,
    ) -> TaskResult:
        """Build the result of a run that exited with code 0.

        Args:
            accessions: Accessions read from the receipt.
            notes: Notes collected so far.
            lines: Redacted output lines.
            start: ``time.monotonic()`` when the run began.

        Returns:
            A VALIDATED or SUBMITTED result.
        """
        if self.mode is Mode.VALIDATE:
            return self._result(Status.VALIDATED, start, notes=notes)
        for line in lines:
            match = _ACCESSION_RE.search(line)
            if match:
                accessions.setdefault(match.group(1).lower(), match.group(2))
            if _NOTHING_TO_SUBMIT in line:
                notes.append(_clean(line))
        if not accessions:
            notes.append(
                "Webin-CLI reported success but no accession was found "
                "in its receipt or output; check the log."
            )
        return self._result(
            Status.SUBMITTED,
            start,
            accessions=accessions,
            notes=list(dict.fromkeys(notes)),
        )
