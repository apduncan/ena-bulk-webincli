"""Run ENA's Webin-CLI jar for one manifest and interpret the outcome.

This module knows how to find Java and the pinned Webin-CLI jar, how
to download that jar, how to run it safely (argument list, no shell,
password only in the child's environment) and how to turn its exit
code, receipt and report files into a :class:`TaskResult`.

Webin-CLI 11.0.0 facts relied on here (checked in the jar itself):

* Exit codes: 0 success, 1 internal error, 2 user error, 3 validation
  error.
* ``-passwordEnv=VAR`` names an environment variable that holds the
  password, so the password never has to appear on the command line.
* Output goes to ``<outputDir>/<context>/<name>/<validate|submit>/``.
  ``<name>`` is the manifest ``NAME`` with every character outside
  ``[a-zA-Z0-9-_.]`` replaced by ``_``, runs of ``_`` collapsed, and
  leading and trailing ``_`` removed (unless the name is all ``_``).
* ``<outputDir>/webin-cli.report`` is a log the jar appends to, and
  ``<outputDir>/submit.json`` lists checksums of bundles already
  submitted from that folder; a second submit of the same bundle
  prints "Nothing to submit..." and exits 0 without contacting ENA.
  Every task therefore needs its own output directory.
"""

import base64
import contextlib
import hashlib
import http.client
import json
import locale
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from ena_bulk_webincli.backends.ena_portal import ArchivedRun, PortalError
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
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
_JAVA_MEM_RE = re.compile(r"\d+[kKmMgGtT]?")
_CONTEXT = "reads"
_CACHE_NAME = "ena-bulk-webincli"
_CHUNK = 1024 * 1024
_DOWNLOAD_TIMEOUT = 60.0
_PROBE_TIMEOUT = 60.0
_POLL_INTERVAL = 0.05
_KILL_GRACE = 5.0
_READER_JOIN = 5.0
_MAX_LINE = 1024 * 1024
_MAX_ERRORS = 20
_MAX_STORED_ERRORS = 500
_MAX_JVM_ERRORS = 5
_TAIL_KEEP = 200
_TAIL_LINES = 5
_REDACTED = "********"
_PREVIOUS_DIR = "previous-attempts"
_SEQ_RE = re.compile(r"(\d+)-")
_SIDECAR = "receipt.bulk-webincli.json"
_TEST_RECEIPT = "test submission"

# Make the JVM write its console output as UTF-8, so that redaction of
# the password's UTF-8 bytes works and non-ASCII text survives. -D
# properties are never rejected by a JVM, so unknown ones are ignored:
# sun.std*.encoding is read by Java 17-18, std*.encoding by 19+.
# file.encoding=UTF-8 is the default from Java 18 (JEP 400) and also
# sets the charset logback uses for console output on Java 17.
_JVM_FLAGS = (
    "-Dfile.encoding=UTF-8",
    "-Dsun.stdout.encoding=UTF-8",
    "-Dsun.stderr.encoding=UTF-8",
    "-Dstdout.encoding=UTF-8",
    "-Dstderr.encoding=UTF-8",
)

_PORTALS = {
    Environment.TEST: "https://wwwdev.ebi.ac.uk/ena/submit/webin/",
    Environment.PRODUCTION: "https://www.ebi.ac.uk/ena/submit/webin/",
}

_JAVA_VERSION_RE = re.compile(r'version\s+"(\d+)(?:\.(\d+))?[^"]*"')
_SEMVER_RE = re.compile(r"\b(\d+\.\d+\.\d+)\b")
_ACCESSION_RE = re.compile(
    r"The following (\w+) accession was assigned to the submission:\s*"
    r"([A-Za-z0-9_\-]+)"
)
_COMPLETED = "The submission has been completed successfully"
_NOTHING_TO_SUBMIT = "Nothing to submit"
_TIMESTAMP_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[T ])?\d{2}:\d{2}:\d{2}"
    r"(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s+"
)
_LEVEL_RE = re.compile(r"^(?:ERROR|INFO|WARN(?:ING)?|DEBUG)\s*:\s*")
_ERROR_RE = re.compile(r"\bERROR\s*:\s*(.+)")
_JVM_ERROR_RE = re.compile(
    r"^(?:Error: |Error occurred during initialization of VM"
    r"|Could not reserve enough space|Invalid maximum heap size"
    r"|Invalid initial heap size)"
)
_SAMPLE_MISSING_RE = re.compile(
    r"Sample\.getTaxId\(\)\W+because\W+sample\W+is null"
)
"""Webin-CLI 11.0.0's failure when its sample lookup finds nothing.

``SampleService.getSample`` uses the looked-up sample without checking
that there is one, so an unknown ``SAMPLE`` ends as an internal error
(exit code 1) with this NullPointerException text.
"""
_EXISTS_RE = re.compile(
    r"already exists in the submission account with accession:\s*"
    r"\W?([A-Z]{3}\d+)"
)
"""ENA's refusal of an object whose alias is taken, with its accession."""
_EXPERIMENT_RE = re.compile(r"[EDS]RX\d+")
_STOCK_PHRASE: str = "The submission has failed because of a system error."
"""Sentence Webin-CLI adds to every refusal by ENA, whatever the cause."""
_DATA_FIELDS: frozenset[str] = frozenset({"FASTQ", "BAM", "CRAM"})
"""Manifest fields naming data files."""
_MD5_CHUNK: int = 4 * 1024 * 1024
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
    if not _VERSION_RE.fullmatch(version):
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
    silently skipped, and its version is the user's choice. The cached
    jar is checked against :data:`WEBIN_CLI_SHA256`.

    Args:
        explicit: Path given on the command line, if any.

    Returns:
        Path of an existing jar file.

    Raises:
        WebinCliError: If the chosen jar does not exist, the cached jar
            is damaged, or no jar is available at all.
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
        if _sha256(cached) != WEBIN_CLI_SHA256:
            raise WebinCliError(
                f"The cached Webin-CLI jar at {cached} is damaged (its "
                "SHA-256 checksum is wrong). Run `bulk-webincli "
                "fetch-jar` to download it again."
            )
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
    then is it renamed into place (mode 0644), so a failed or
    interrupted download never leaves a broken jar behind. An existing
    jar with the right checksum is reused unless ``force`` is set; one
    with a wrong checksum is replaced.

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
        WebinCliError: If the download or writing it fails, or the
            checksum is wrong.
    """
    directory = cache_dir() if dest_dir is None else Path(dest_dir)
    dest = directory / _jar_name()
    url = jar_url()
    try:
        if dest.is_file() and not force:
            if _sha256(dest) == WEBIN_CLI_SHA256:
                return dest
            dest.unlink()
        directory.mkdir(parents=True, exist_ok=True)
        handle, tmp_name = tempfile.mkstemp(
            prefix=f".{_jar_name()}.", suffix=".part", dir=directory
        )
    except OSError as exc:
        raise WebinCliError(
            f"Could not prepare {directory} for the Webin-CLI jar: {exc}"
        ) from exc
    tmp = Path(tmp_name)
    try:
        with os.fdopen(handle, "wb") as out:
            digest = _download(url, out, opener, on_progress)
        if digest != WEBIN_CLI_SHA256:
            raise WebinCliError(
                f"The file downloaded from {url} has SHA-256 {digest}, "
                f"expected {WEBIN_CLI_SHA256}. It was deleted. Try "
                "`bulk-webincli fetch-jar` again; if this persists, "
                f"download the jar by hand and set {JAR_ENV}."
            )
        try:
            tmp.chmod(0o644)
            tmp.replace(dest)
        except OSError as exc:
            raise WebinCliError(
                f"Could not save the Webin-CLI jar as {dest}: {exc}"
            ) from exc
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
        WebinCliError: On any network, HTTP or local write error, with
            a message saying which of these it was.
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
            while chunk := response.read(_CHUNK):
                try:
                    out.write(chunk)
                except OSError as exc:
                    raise WebinCliError(
                        f"Could not write the Webin-CLI jar to disk: {exc}"
                    ) from exc
                digest.update(chunk)
                done += len(chunk)
                if on_progress is not None:
                    on_progress(done, total)
    except (OSError, http.client.HTTPException) as exc:
        raise WebinCliError(
            f"Could not download Webin-CLI from {url}: {exc!r}. Check "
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
        The last ``X.Y.Z`` version found on a non-noise stdout line,
        e.g. ``"11.0.0"``, or None if the jar could not be run or
        printed no version.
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
    versions = [
        match.group(1)
        for line in proc.stdout.splitlines()
        if not _is_noise(line)
        for match in _SEMVER_RE.finditer(line)
    ]
    return versions[-1] if versions else None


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
        timeout: Seconds after which a run is stopped; None means no
            limit. A timed-out validation is worth retrying, a timed
            out submission is not (it may have reached ENA).
        pass_fds: File descriptors the Webin-CLI processes inherit
            (``subprocess.Popen(pass_fds=...)``), e.g. the caller's
            output-folder lock, so the lock stays held while an
            orphaned JVM is still running. All other descriptors are
            closed in the child as usual.
        lookup_runs: Function giving the public runs ENA holds for an
            experiment accession (see
            :func:`ena_bulk_webincli.backends.ena_portal.experiment_runs`),
            used to compare a row with an experiment ENA says already
            exists. None means never ask ENA, and such a row fails.
    """

    jar: Path
    credentials: Credentials
    environment: Environment
    java: str = "java"
    java_mem: str | None = "1g"
    center_name: str | None = None
    ascp: bool = False
    timeout: float | None = None
    pass_fds: tuple[int, ...] = ()
    lookup_runs: Callable[[str], Sequence[ArchivedRun]] | None = None


def build_argv(
    settings: WebinCliSettings,
    mode: Mode,
    *,
    manifest: Path,
    input_dir: Path,
    output_dir: Path,
) -> list[str]:
    """Build the Webin-CLI command line for one manifest.

    The result is ``[java, -Xmx<mem>, <UTF-8 console flags>, -jar, jar,
    -context=reads, -manifest=…, -inputDir=…, -outputDir=…,
    -userName=…, -passwordEnv=WEBIN_PASSWORD, -validate|-submit,
    (-test), (-ascp), (-centerName=…)]``. The password is not part of
    it: Webin-CLI is told with ``-passwordEnv`` to read it from the
    ``WEBIN_PASSWORD`` environment variable of the child process.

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
        if not _JAVA_MEM_RE.fullmatch(settings.java_mem):
            raise WebinCliError(
                f"Invalid Java memory size {settings.java_mem!r}; use a "
                "number with an optional k/m/g suffix, e.g. 1g or 512m."
            )
        argv.append(f"-Xmx{settings.java_mem}")
    argv += [
        *_JVM_FLAGS,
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

    Mirrors ``WebinCli.getSafeOutputDir`` in the 11.0.0 jar.

    Args:
        name: The manifest ``NAME``.

    Returns:
        ``name`` with each character outside ``[a-zA-Z0-9-_.]``
        replaced by ``_``, runs of ``_`` collapsed to one, and leading
        and trailing ``_`` removed unless nothing else is left.
    """
    safe = re.sub(r"[^a-zA-Z0-9\-_.]", "_", name)
    safe = re.sub(r"_+", "_", safe)
    safe = re.sub(r"^_+(?=[^_])", "", safe)
    return re.sub(r"(?<=[^_])_+$", "", safe)


@dataclass(frozen=True)
class _Receipt:
    """Contents of an ENA ``receipt.xml``.

    Attributes:
        accessions: Accessions keyed by lower-case element name.
        infos: ``INFO`` messages.
        errors: ``ERROR`` messages.
        success: The ``success`` attribute (None if absent).
    """

    accessions: dict[str, str] = field(default_factory=dict)
    infos: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    success: bool | None = None


def _read_receipt(path: Path) -> _Receipt | None:
    """Parse an ENA ``receipt.xml``.

    Args:
        path: The receipt file.

    Returns:
        The receipt, or None if it is missing or not valid XML.
    """
    try:
        # Webin-CLI's own local output; the stdlib parser does not
        # resolve external entities.
        root = ET.parse(path).getroot()  # noqa: S314
    except (OSError, ET.ParseError):
        return None
    accessions: dict[str, str] = {}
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
    infos: list[str] = []
    errors: list[str] = []
    for messages in root.iter("MESSAGES"):
        for message in messages:
            text = " ".join((message.text or "").split())
            if text and message.tag == "ERROR":
                errors.append(text)
            elif text and message.tag == "INFO":
                infos.append(text)
    flag = (root.get("success") or "").strip().lower()
    success = {"true": True, "false": False}.get(flag)
    return _Receipt(accessions, infos, errors, success)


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
    receipt = _read_receipt(path)
    if receipt is None:
        return {}, [], []
    return receipt.accessions, receipt.infos, receipt.errors


def _clean(line: str) -> str:
    """Strip timestamp and log level prefixes from an output line.

    Args:
        line: Raw line.

    Returns:
        The message part of the line.
    """
    text = _TIMESTAMP_RE.sub("", line.strip(), count=1)
    return _LEVEL_RE.sub("", text, count=1).strip()


def _error_message(line: str) -> str | None:
    """Return the message of an ``ERROR:`` line, if it is one.

    Args:
        line: One output or report line.

    Returns:
        The message without prefixes, or None for other lines and
        logback noise.
    """
    if _is_noise(line):
        return None
    match = _ERROR_RE.search(line)
    if match and match.group(1).strip():
        return match.group(1).strip()
    return None


def _error_lines(lines: Iterable[str]) -> list[str]:
    """Extract the messages of ``ERROR:`` lines, skipping noise.

    Args:
        lines: Output or report lines.

    Returns:
        The error messages without prefixes, in order.
    """
    return [m for m in map(_error_message, lines) if m is not None]


def _dedupe_and_cap(messages: Iterable[str], dropped: int = 0) -> list[str]:
    """Remove repeated messages and cap the list length.

    Args:
        messages: Messages, most useful first.
        dropped: Further messages already discarded upstream.

    Returns:
        At most :data:`_MAX_ERRORS` distinct messages, followed by a
        ``"... and N more"`` line if some were dropped.
    """
    unique = list(dict.fromkeys(m for m in messages if m))
    extra = max(len(unique) - _MAX_ERRORS, 0) + dropped
    if not extra:
        return unique
    return [*unique[:_MAX_ERRORS], f"... and {extra} more (see the log)"]


class _NoMatchError(Exception):
    """Why a row could not be shown to be in ENA already."""


def _describe_runs(runs: Sequence[ArchivedRun]) -> str:
    """List the files ENA holds for some runs.

    Args:
        runs: The runs.

    Returns:
        E.g. ``"run ERR1 has a.fq.gz (MD5 ...), b.fq.gz (MD5 ...)"``.
    """
    return "; ".join(
        f"run {run.run} has "
        + (
            ", ".join(f"{f.name} (MD5 {f.md5})" for f in run.files)
            or "no submitted files"
        )
        for run in runs
    )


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
# Password redaction
# ---------------------------------------------------------------------------


def _secret_texts(credentials: Credentials) -> list[str]:
    """Return text forms of the password that must never be shown.

    Args:
        credentials: The Webin account.

    Returns:
        The password, its URL-quoted forms and the base64 of the
        password and of ``user:password`` (with and without padding),
        longest first. Empty if the password is empty.
    """
    password = credentials.password
    if not password:
        return []
    forms = {
        password,
        urllib.parse.quote(password, safe=""),
        urllib.parse.quote_plus(password),
    }
    for raw in (password, f"{credentials.username}:{password}"):
        data = raw.encode("utf-8")
        for encoded in (
            base64.b64encode(data).decode("ascii"),
            base64.urlsafe_b64encode(data).decode("ascii"),
        ):
            forms.add(encoded)
            forms.add(encoded.rstrip("="))
    return sorted((f for f in forms if f), key=len, reverse=True)


def _secret_bytes(credentials: Credentials) -> list[bytes]:
    """Return byte forms of the password that must never be logged.

    Args:
        credentials: The Webin account.

    Returns:
        UTF-8 bytes of every :func:`_secret_texts` form, plus the
        password in the locale encodings and Latin-1, longest first.
    """
    forms = {text.encode("utf-8") for text in _secret_texts(credentials)}
    if credentials.password:
        encodings = {
            locale.getpreferredencoding(False),
            locale.getencoding(),
            "latin-1",
        }
        for encoding in encodings:
            with contextlib.suppress(UnicodeError, LookupError):
                forms.add(credentials.password.encode(encoding))
    return sorted((f for f in forms if f), key=len, reverse=True)


# ---------------------------------------------------------------------------
# Running one manifest
# ---------------------------------------------------------------------------


def _signal_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    """Send a signal to a child's whole process group.

    Only called while the child (the group leader) has not been
    reaped, so its pid and process group id cannot have been reused.

    Args:
        proc: A child started in its own session.
        sig: Signal number.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def _has_exited(proc: subprocess.Popen[bytes]) -> bool:
    """Whether the child has exited, without reaping it.

    Leaving the child unreaped keeps its pid and process group id
    reserved, so the group can still be signalled safely afterwards.

    Args:
        proc: The child.

    Returns:
        True once the child has exited.
    """
    if proc.returncode is not None:
        return True
    if not hasattr(os, "waitid"):  # pragma: no cover - not on Linux
        return proc.poll() is not None
    try:
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        return os.waitid(os.P_PID, proc.pid, flags) is not None
    except ChildProcessError:  # pragma: no cover - reaped elsewhere
        return True


class _Log:
    """Best-effort log file: write errors are recorded, never raised.

    Attributes:
        path: The log file.
        error: The first error met, if any.
        exists: Whether the file could be opened at all.
    """

    def __init__(self, path: Path, *, append: bool) -> None:
        """Open the log.

        Args:
            path: Log file.
            append: Append (a retry) instead of starting a new file.
        """
        self.path = path
        self.error: OSError | None = None
        self.exists = False
        self._lock = threading.Lock()
        self._handle: IO[str] | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = path.open(
                "a" if append else "w", encoding="utf-8", errors="replace"
            )
            self.exists = True
        except OSError as exc:
            self.error = exc

    def write(self, text: str) -> None:
        """Write and flush text; give up quietly after the first error.

        Args:
            text: Already redacted text.
        """
        with self._lock:
            if self._handle is None:
                return
            try:
                self._handle.write(text)
                self._handle.flush()
            except (OSError, ValueError) as exc:
                self.error = (
                    exc if isinstance(exc, OSError) else OSError(str(exc))
                )
                self._close()

    def close(self) -> None:
        """Close the file."""
        with self._lock:
            self._close()

    def _close(self) -> None:
        """Close the file; the caller holds the lock."""
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError as exc:
                self.error = self.error or exc
            self._handle = None

    def note(self) -> str | None:
        """Return a note for the result if the log is incomplete.

        Returns:
            A message naming the file and the error, or None.
        """
        if self.error is None:
            return None
        return (
            f"The log file {self.path} is incomplete: it could not be "
            f"written ({self.error})."
        )


@dataclass
class _Capture:
    """What the task remembers of Webin-CLI's output, bounded in size.

    Attributes:
        tail: The last non-noise redacted lines.
        errors: Messages of ``ERROR:`` lines (at most
            :data:`_MAX_STORED_ERRORS`).
        dropped: ``ERROR:`` lines not stored because of the cap.
        jvm_errors: Lines in which the Java launcher reports it could
            not start.
        accessions: Accessions announced on stdout (from raw lines).
        completed: The "completed successfully" message was seen.
        nothing_to_submit: The "Nothing to submit" message was seen.
    """

    tail: deque[str] = field(default_factory=lambda: deque(maxlen=_TAIL_KEEP))
    errors: list[str] = field(default_factory=list)
    dropped: int = 0
    jvm_errors: list[str] = field(default_factory=list)
    accessions: dict[str, str] = field(default_factory=dict)
    completed: bool = False
    nothing_to_submit: bool = False

    def raw(self, line: str) -> None:
        """Look for success evidence in an unredacted line.

        Done before redaction so a short password cannot corrupt an
        accession. Nothing from here is shown except accessions.

        Args:
            line: The unredacted line.
        """
        for match in _ACCESSION_RE.finditer(line):
            self.accessions.setdefault(match.group(1).lower(), match.group(2))
        if _COMPLETED in line:
            self.completed = True
        if _NOTHING_TO_SUBMIT in line:
            self.nothing_to_submit = True

    def line(self, line: str) -> None:
        """Remember a redacted line.

        Args:
            line: The redacted line, without its newline.
        """
        if _is_noise(line):
            return
        self.tail.append(line)
        message = _error_message(line)
        if message is not None:
            if len(self.errors) < _MAX_STORED_ERRORS:
                self.errors.append(message)
            else:
                self.dropped += 1
        stripped = line.strip()
        if (
            _JVM_ERROR_RE.match(stripped)
            and len(self.jvm_errors) < _MAX_JVM_ERRORS
        ):
            self.jvm_errors.append(stripped)


class WebinCliTask:
    """Validate or submit one manifest with Webin-CLI.

    Implements the :class:`~ena_bulk_webincli.core.task.Task` protocol.
    Each task must have its own ``output_dir`` and ``log_path``. The
    same task object may be run again (a retry): its log is then
    appended to, and Webin-CLI receipts and reports left by earlier
    attempts are moved to ``<output_dir>/previous-attempts/`` before
    each launch, so only this attempt's files are read.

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
                only (Webin-CLI keeps per-folder state in its root).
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
        self._launches = 0
        self._secret_texts = _secret_texts(settings.credentials)
        self._secret_bytes = _secret_bytes(settings.credentials)
        self._hold = max((len(s) for s in self._secret_bytes), default=1) - 1

    # -- public API --------------------------------------------------------

    def cancel(self) -> None:
        """Ask the task to stop; safe from any thread, at any time.

        A task that has not started yet will not start. A running
        Webin-CLI process group is sent SIGTERM, then SIGKILL after a
        grace period, by the thread executing :meth:`run`. If Webin-CLI
        finishes before it is stopped, its real result is kept.
        """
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
            # e.g. an unusable output directory or a bad --java-mem
            return self._result(
                Status.FAILED,
                start,
                errors=[f"Could not run Webin-CLI: {exc}"],
                log=self.log_path.exists(),
            )

    # -- redaction ---------------------------------------------------------

    def _redact(self, text: str) -> str:
        """Replace every text form of the password with a placeholder.

        Args:
            text: Any text that may be logged or shown.

        Returns:
            ``text`` without the password in it.
        """
        for secret in self._secret_texts:
            text = text.replace(secret, _REDACTED)
        return text

    def _redact_bytes(self, data: bytes) -> bytes:
        """Replace every byte form of the password with a placeholder.

        Args:
            data: Raw output.

        Returns:
            ``data`` without the password in it.
        """
        for secret in self._secret_bytes:
            data = data.replace(secret, _REDACTED.encode())
        return data

    # -- result ------------------------------------------------------------

    def _portal_hint(self) -> str:
        """Tell the user where to check the true state of a submission.

        Returns:
            A sentence naming the log and the Webin portal.
        """
        return (
            f"Check the log ({self.log_path}) and the Webin portal "
            f"({_PORTALS[self.settings.environment]}) before submitting "
            "this row again."
        )

    def _already_exists(
        self, accession: str, errors: list[str], notes: list[str], start: float
    ) -> TaskResult:
        """Decide a submit that ENA refused because the object exists.

        The alias of this row's experiment is taken in the account, so
        nothing was added. If the existing experiment is public on the
        PRODUCTION service and has a run with exactly this row's files
        (same MD5 checksums), study and sample, the row is in ENA
        already and is reported as ``SUBMITTED`` with those accessions
        and a warning. Anything else is ``FAILED``, never retried: the
        same submission is refused again.

        Args:
            accession: The accession ENA named.
            errors: Messages of the refused attempt.
            notes: Notes gathered so far.
            start: ``time.monotonic()`` at the start of the run.

        Returns:
            The result.
        """
        errors = _dedupe_and_cap(
            error.replace(_STOCK_PHRASE, "").strip() for error in errors
        )
        try:
            found = self._matching_run(accession)
        except _NoMatchError as exc:
            message = (
                f"Nothing was submitted: ENA already has {accession} under "
                f"this row's name in this Webin account. {exc} Look at "
                f"{accession} in the Webin portal "
                f"({_PORTALS[self.settings.environment]}); to submit this "
                "row as a new experiment, give it another experiment_name."
            )
            return self._result(
                Status.FAILED, start, errors=[message, *errors], notes=notes
            )
        run, renamed = found
        files = "1 file" if len(run.files) == 1 else f"{len(run.files)} files"
        message = (
            "NOT SUBMITTED BY THIS RUN: ENA refused this row because "
            f"experiment {accession} already exists under its name in this "
            f"Webin account. ENA's public record of it has run {run.run} "
            f"with the same {files} (identical MD5 checksums), study and "
            "sample, so the row is recorded as SUBMITTED with those "
            "earlier accessions. Nothing was added to ENA, and its other "
            "details (library, instrument, description) were not compared."
        )
        if renamed:
            message += " File names in ENA differ: " + "; ".join(renamed) + "."
        return self._result(
            Status.SUBMITTED,
            start,
            accessions={"experiment": accession, "run": run.run},
            notes=[*notes, message],
            warnings=[message],
        )

    def _matching_run(self, accession: str) -> tuple[ArchivedRun, list[str]]:
        """Find the run in ENA that holds exactly this row's files.

        Args:
            accession: Accession of the object ENA says exists.

        Returns:
            The run, and ``"<ENA name> (here <local name>)"`` for each
            file whose name differs.

        Raises:
            _NoMatchError: With the reason, if the row cannot be shown to
                be in ENA already.
        """
        lookup = self.settings.lookup_runs
        if not _EXPERIMENT_RE.fullmatch(accession):
            raise _NoMatchError(
                "It is not an experiment, so it was not compared."
            )
        if self.settings.environment is not Environment.PRODUCTION:
            raise _NoMatchError(
                "Records on the TEST service cannot be compared with this "
                "row's files."
            )
        if lookup is None:
            raise _NoMatchError("It was not compared with this row's files.")
        try:
            local = self._local_md5s()
        except OSError as exc:
            raise _NoMatchError(
                "It was not compared because a data file of this row could "
                f"not be read: {exc.strerror or exc}."
            ) from exc
        if local is None:
            raise _NoMatchError(
                "It was not compared: the run was interrupted."
            )
        try:
            runs = list(lookup(accession))
        except PortalError as exc:
            raise _NoMatchError(
                f"It could not be compared with this row's files: {exc}"
            ) from exc
        if not runs:
            raise _NoMatchError(
                "ENA's public records list no run for it (it may not be "
                "public yet, or has no run), so it could not be compared "
                "with this row's files."
            )
        wanted = sorted(md5 for _, md5 in local)
        same = [
            run for run in runs if sorted(f.md5 for f in run.files) == wanted
        ]
        if not same:
            raise _NoMatchError(
                "Its files in ENA are DIFFERENT from this row's: "
                + _describe_runs(runs)
                + "; this row has "
                + ", ".join(f"{name} (MD5 {md5})" for name, md5 in local)
                + "."
            )
        run = same[0]
        for name, held in (("STUDY", run.studies), ("SAMPLE", run.samples)):
            value = self._manifest_value(name)
            if value is None or value not in held:
                raise _NoMatchError(
                    f"Run {run.run} in ENA has the same files but a "
                    f"different {name.lower()} "
                    f"({', '.join(sorted(held)) or 'none'}; this row has "
                    f"{value or 'none'})."
                )
        names = {md5: name for name, md5 in local}
        renamed = [
            f"{file.name} (here {names[file.md5]})"
            for file in run.files
            if names[file.md5] != file.name
        ]
        return run, renamed

    def _local_md5s(self) -> list[tuple[str, str]] | None:
        """Compute the MD5 checksum of each data file in the manifest.

        Returns:
            ``(file name, MD5)`` per data file, in manifest order, or
            None if the task was cancelled meanwhile.

        Raises:
            OSError: If the manifest or a data file cannot be read.
        """
        text = self.manifest.read_text(encoding="utf-8", errors="replace")
        result = []
        for line in text.splitlines():
            key, _, value = line.partition("\t")
            if key.strip().upper() not in _DATA_FIELDS or not value.strip():
                continue
            path = self.input_dir / value.strip()
            # MD5 is what ENA records; it is not used for security here.
            digest = hashlib.md5(usedforsecurity=False)
            with path.open("rb") as handle:
                while chunk := handle.read(_MD5_CHUNK):
                    if self._cancel.is_set():
                        return None
                    digest.update(chunk)
            result.append((path.name, digest.hexdigest()))
        return result

    def _manifest_value(self, field: str) -> str | None:
        """Read one field back from this task's manifest.

        Args:
            field: Manifest field name, e.g. ``SAMPLE``.

        Returns:
            The field's value, or None if the manifest cannot be read
            or lacks the field.
        """
        try:
            text = self.manifest.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        for line in text.splitlines():
            name, _, value = line.partition("\t")
            if name.strip().upper() == field and value.strip():
                return value.strip()
        return None

    def _sample_missing(self) -> str:
        """Explain Webin-CLI's crash on a sample it could not find.

        Returns:
            What most likely happened and what to do about it.
        """
        environment = self.settings.environment
        service = environment.name
        sample = self._manifest_value("SAMPLE")
        message = (
            f"Webin-CLI could not find sample {sample or 'of this row'} "
            f"on the ENA {service} service (it stops with the internal "
            "error below instead of saying so). Check the accession, and "
            "that the sample was registered with this Webin account "
            f"({_PORTALS[environment]})."
        )
        if environment is Environment.TEST:
            message += (
                " The TEST service only knows samples registered on it, "
                "or copied to it from PRODUCTION some time after they "
                "were registered there: validate against PRODUCTION "
                "(without --test), or register the sample on TEST."
            )
        return message

    def _result(
        self,
        status: Status,
        start: float,
        *,
        accessions: dict[str, str] | None = None,
        errors: list[str] | None = None,
        notes: list[str] | None = None,
        warnings: list[str] | None = None,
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
            warnings: Messages the user must not miss.
            retryable: Whether a retry may help.
            attempts: Number of Webin-CLI launches (0 or 1).
            log: Whether the log file exists.

        Returns:
            The result.
        """
        return TaskResult(
            object_type=self.object_type,
            alias=self.alias,
            status=status,
            accessions=dict(accessions or {}),
            errors=[self._redact(m) for m in errors or []],
            notes=list(dict.fromkeys(self._redact(m) for m in notes or [])),
            log_path=self.log_path if log else None,
            duration=time.monotonic() - start,
            attempts=attempts,
            retryable=retryable,
            row=self.row,
            environment=self.settings.environment,
            account=self.settings.credentials.username,
            warnings=[self._redact(m) for m in warnings or []],
        )

    def _unknown_warning(self) -> str:
        """Return the short warning for a submission in an unknown state.

        Returns:
            A sentence telling the user to check the Webin portal.
        """
        return (
            f"Submission state unknown for {self._label()}: check the "
            f"Webin portal ({_PORTALS[self.settings.environment]}) for "
            "this row before running submit again."
        )

    def _label(self) -> str:
        """Name this row for messages.

        Returns:
            ``row N (alias)`` if the row is known, else the alias.
        """
        if self.row is None:
            return repr(self.alias)
        return f"row {self.row} ({self.alias!r})"

    # -- files -------------------------------------------------------------

    def _run_dir(self) -> Path | None:
        """Return Webin-CLI's directory for this manifest, if known.

        Returns:
            ``<output_dir>/reads/<safe name>`` if it exists, else the
            only subdirectory of ``<output_dir>/reads`` if there is
            exactly one, else None.
        """
        context_dir = self.output_dir / _CONTEXT
        expected = context_dir / _safe_name(self.alias)
        if expected.is_dir():
            return expected
        if not context_dir.is_dir():
            return None
        subdirs = [p for p in context_dir.iterdir() if p.is_dir()]
        return subdirs[0] if len(subdirs) == 1 else None

    def _set_aside_old_output(self) -> None:
        """Move receipts and reports of earlier attempts out of the way.

        Moving (rather than trusting modification times, whose
        granularity is up to seconds on some file systems) guarantees
        that every receipt and report read afterwards was written by
        the attempt about to start. Webin-CLI's own state files
        (``submit.json``, ``validate.json``) are left alone.
        """
        context_dir = self.output_dir / _CONTEXT
        if not context_dir.is_dir():
            return
        old = [
            *context_dir.glob("*/validate/**/*.report"),
            *context_dir.glob("*/submit/receipt.xml"),
            *context_dir.glob(f"*/submit/{_SIDECAR}"),
        ]
        old = sorted(p for p in old if p.is_file())
        if not old:
            return
        parent = self.output_dir / _PREVIOUS_DIR
        parent.mkdir(exist_ok=True)
        # A sequence number, not the clock, orders the folders, so the
        # newest is found reliably even within one second.
        seq = max((n for n, _ in self._previous_attempts()), default=0) + 1
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        while True:
            target_dir = parent / f"{seq:06d}-{stamp}"
            try:
                target_dir.mkdir()
                break
            except FileExistsError:  # pragma: no cover - defensive
                seq += 1
        for path in old:
            target = target_dir / path.relative_to(self.output_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            path.replace(target)

    def _previous_attempts(self) -> list[tuple[int, Path]]:
        """List the folders earlier attempts' files were moved to.

        Returns:
            ``(sequence number, folder)`` pairs, newest first.
        """
        parent = self.output_dir / _PREVIOUS_DIR
        if not parent.is_dir():
            return []
        found = []
        for path in parent.iterdir():
            match = _SEQ_RE.match(path.name)
            if match and path.is_dir():
                found.append((int(match.group(1)), path))
        return sorted(found, reverse=True)

    def _write_sidecar(self, submit_dir: Path) -> None:
        """Record which service and account a receipt came from.

        Written next to this attempt's ``receipt.xml`` and moved aside
        with it, so a receipt can later be matched to its service.

        Args:
            submit_dir: Webin-CLI's ``submit`` directory.
        """
        data = {
            "environment": self.settings.environment.value,
            "account": self.settings.credentials.username,
            "alias": self.alias,
            "written": datetime.now().astimezone().isoformat(),
        }
        with contextlib.suppress(OSError):
            (submit_dir / _SIDECAR).write_text(json.dumps(data) + "\n")

    def _same_service(self, submit_dir: Path, receipt: _Receipt) -> bool:
        """Whether a set-aside receipt can belong to this service/account.

        Args:
            submit_dir: Folder holding the receipt (and its sidecar).
            receipt: The parsed receipt.

        Returns:
            False if the sidecar names another service or account, or
            if a production run meets a receipt that says it is a TEST
            submission; True otherwise.
        """
        try:
            meta = json.loads((submit_dir / _SIDECAR).read_text())
        except (OSError, ValueError):
            meta = None
        if isinstance(meta, dict) and (
            meta.get("environment") != self.settings.environment.value
            or meta.get("account") != self.settings.credentials.username
        ):
            return False
        return not (
            self.settings.environment is Environment.PRODUCTION
            and any(_TEST_RECEIPT in info.lower() for info in receipt.infos)
        )

    def _recover_receipt(
        self, run_dir: Path | None
    ) -> tuple[_Receipt, Path] | None:
        """Find this row's newest earlier successful receipt.

        Only ``<output_dir>/previous-attempts/<n>-<time>/reads/<this
        row's run dir name>/submit/receipt.xml`` is considered, newest
        (highest ``n``) first; nothing outside ``output_dir`` is ever
        read.

        Args:
            run_dir: Webin-CLI's directory for this manifest, if known.

        Returns:
            ``(receipt, path)`` of the newest receipt with
            ``success="true"`` and accessions that passes
            :meth:`_same_service`, or None.
        """
        name = run_dir.name if run_dir is not None else _safe_name(self.alias)
        for _, folder in self._previous_attempts():
            submit_dir = folder / _CONTEXT / name / "submit"
            receipt = _read_receipt(submit_dir / "receipt.xml")
            if (
                receipt is not None
                and receipt.success is True
                and receipt.accessions
                and self._same_service(submit_dir, receipt)
            ):
                return receipt, submit_dir / "receipt.xml"
        return None

    def _file_errors(self, path: Path, offset: int = 0) -> list[str]:
        """Collect ``ERROR:`` messages from a report file.

        Args:
            path: Report file.
            offset: Byte offset to start at (ignored if the file is now
                shorter, i.e. was replaced).

        Returns:
            Redacted error messages, at most
            :data:`_MAX_STORED_ERRORS`.
        """
        errors: list[str] = []
        try:
            with path.open("rb") as handle:
                if offset <= path.stat().st_size:
                    handle.seek(offset)
                while len(errors) < _MAX_STORED_ERRORS:
                    raw = handle.readline(_MAX_LINE)
                    if not raw:
                        break
                    text = self._redact_bytes(raw).decode("utf-8", "replace")
                    message = _error_message(text)
                    if message is not None:
                        errors.append(message)
        except OSError:
            pass
        return errors

    def _report_errors(self, run_dir: Path | None, offset: int) -> list[str]:
        """Collect errors from this attempt's Webin-CLI report files.

        Args:
            run_dir: Webin-CLI's directory for this manifest.
            offset: Size of ``webin-cli.report`` before the launch.

        Returns:
            Errors from the validation reports, then from the part of
            ``webin-cli.report`` written by this attempt.
        """
        errors: list[str] = []
        if run_dir is not None:
            for report in sorted((run_dir / "validate").glob("**/*.report")):
                errors += self._file_errors(report)
        errors += self._file_errors(
            self.output_dir / "webin-cli.report", offset
        )
        return errors

    # -- execution ---------------------------------------------------------

    def _execute(self, start: float) -> TaskResult:
        """Launch Webin-CLI, supervise it and interpret the outcome.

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
        self._set_aside_old_output()
        webin_log = self.output_dir / "webin-cli.report"
        offset = webin_log.stat().st_size if webin_log.is_file() else 0
        env = dict(os.environ)
        env[PASSWORD_ENV] = self.settings.credentials.password
        with self._lock:
            self._launches += 1
            attempt = self._launches
        log = _Log(self.log_path, append=attempt > 1)
        capture = _Capture()
        try:
            log.write(
                self._redact(
                    f"# bulk-webincli: Webin-CLI {self.mode} of "
                    f"{self.alias!r}, attempt {attempt}\n"
                    f"# started: {datetime.now().astimezone().isoformat()}"
                    f"\n# command: {shlex.join(argv)}\n\n"
                )
            )
            with self._lock:
                if self._cancel.is_set():
                    log.write("# cancelled before start\n")
                    return self._result(
                        Status.CANCELLED,
                        start,
                        errors=["Cancelled before Webin-CLI was started."],
                        attempts=0,
                        log=log.exists,
                    )
                try:
                    proc = subprocess.Popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        env=env,
                        start_new_session=True,
                        close_fds=True,
                        pass_fds=tuple(self.settings.pass_fds),
                    )
                except OSError as exc:
                    message = (
                        f"Could not start Java ({self.settings.java}): "
                        f"{exc.strerror or exc}. Install Java {MIN_JAVA} "
                        "or newer, or check the java path."
                    )
                    log.write(self._redact(f"# {message}\n"))
                    return self._result(
                        Status.FAILED, start, errors=[message], log=log.exists
                    )
            code, stopped = self._supervise(proc, log, capture, start)
            log.write(
                self._redact(
                    f"\n# finished: {datetime.now().astimezone().isoformat()}"
                    f" exit code {code}"
                    f"{f' ({stopped})' if stopped else ''}\n"
                )
            )
        finally:
            log.close()
        notes = [n for n in (log.note(),) if n]
        result = self._interpret(code, stopped, capture, offset, notes, start)
        if not log.exists:
            result.log_path = None
        return result

    def _supervise(
        self,
        proc: subprocess.Popen[bytes],
        log: _Log,
        capture: _Capture,
        start: float,
    ) -> tuple[int, str | None]:
        """Drain the child's output and wait for it, whatever happens.

        Args:
            proc: The child, just started.
            log: Log to copy the output to.
            capture: Where to remember the output.
            start: ``time.monotonic()`` when the run began.

        Returns:
            ``(return code, stopped)`` where ``stopped`` is
            ``"cancelled"`` or ``"timeout"`` if we had to stop it.
        """
        assert proc.stdout is not None  # noqa: S101 - stdout=PIPE
        stream = proc.stdout
        reader = threading.Thread(
            target=self._pump,
            args=(stream, log, capture),
            name=f"webin-cli-output-{self.alias}",
            daemon=True,
        )
        stopped = None
        try:
            reader.start()
            stopped = self._wait(proc, reader, start)
            reader.join(_READER_JOIN)
            if reader.is_alive():
                # A leftover process in the group still holds the pipe.
                # The leader is not reaped yet, so the group id is safe.
                _signal_group(proc, signal.SIGKILL)
                reader.join(_READER_JOIN)
        finally:
            if not _has_exited(proc):
                _signal_group(proc, signal.SIGKILL)
            proc.wait()
            if reader.ident is None:
                stream.close()
        return proc.returncode, stopped

    def _pump(self, stream: IO[bytes], log: _Log, capture: _Capture) -> None:
        """Copy the child's output to the log, redacted, until EOF.

        Keeps reading even if the log cannot be written, so the child
        never blocks on a full pipe. Very long lines are processed in
        pieces, holding back enough bytes that a password split across
        two pieces is still redacted. Closes ``stream`` at the end.

        Args:
            stream: The child's combined stdout and stderr.
            log: Log file.
            capture: Where to remember the output.
        """
        pending = b""
        try:
            while chunk := stream.readline(_MAX_LINE):
                data, pending = pending + chunk, b""
                if len(chunk) == _MAX_LINE and not chunk.endswith(b"\n"):
                    redacted = self._redact_bytes(data)
                    cut = max(len(redacted) - self._hold, 0)
                    pending = redacted[cut:]
                    self._emit(redacted[:cut], log, capture, redacted=True)
                else:
                    self._emit(data, log, capture)
            if pending:
                self._emit(pending, log, capture, redacted=True)
        except (OSError, ValueError):  # pragma: no cover - pipe closed
            pass
        finally:
            with contextlib.suppress(OSError):
                stream.close()

    def _emit(
        self,
        data: bytes,
        log: _Log,
        capture: _Capture,
        *,
        redacted: bool = False,
    ) -> None:
        """Process one piece of output.

        Args:
            data: Output bytes, normally one complete line.
            log: Log file.
            capture: Where to remember the output.
            redacted: ``data`` is an already redacted piece of an
                overlong line (not searched for evidence).
        """
        if not redacted:
            capture.raw(data.decode("utf-8", "replace"))
            data = self._redact_bytes(data)
        text = data.decode("utf-8", "replace")
        log.write(text)
        capture.line(text.rstrip("\r\n"))

    def _wait(
        self,
        proc: subprocess.Popen[bytes],
        reader: threading.Thread,
        start: float,
    ) -> str | None:
        """Wait until the child exits, stopping it on cancel or timeout.

        The child is left unreaped so its group can still be signalled.

        Args:
            proc: The running child.
            reader: The thread draining its output.
            start: ``time.monotonic()`` when the run began.

        Returns:
            ``"cancelled"`` or ``"timeout"`` if we stopped the child,
            None if it exited by itself.
        """
        timeout = self.settings.timeout
        deadline = None if timeout is None else start + timeout
        while not _has_exited(proc):
            cancelled = self._cancel.wait(_POLL_INTERVAL)
            expired = deadline is not None and time.monotonic() >= deadline
            if (cancelled or expired) and not _has_exited(proc):
                self._stop(proc, reader)
                return "cancelled" if cancelled else "timeout"
        return None

    @staticmethod
    def _stop(proc: subprocess.Popen[bytes], reader: threading.Thread) -> None:
        """Terminate the child's process group, killing what remains.

        Sends SIGTERM to the group, waits up to :data:`_KILL_GRACE`
        seconds for the leader to exit and the output pipe to close,
        then sends SIGKILL to the group to remove anything left (also
        members that outlived the leader). The leader is not reaped
        here, so its group id cannot have been reused.

        Args:
            proc: The running child.
            reader: The thread draining its output.
        """
        _signal_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + _KILL_GRACE
        while time.monotonic() < deadline and (
            not _has_exited(proc) or reader.is_alive()
        ):
            time.sleep(_POLL_INTERVAL)
        _signal_group(proc, signal.SIGKILL)
        while not _has_exited(proc):
            time.sleep(_POLL_INTERVAL)

    # -- interpretation ----------------------------------------------------

    def _interpret(
        self,
        code: int,
        stopped: str | None,
        capture: _Capture,
        offset: int,
        notes: list[str],
        start: float,
    ) -> TaskResult:
        """Turn the exit code, output and files into a result.

        The real outcome comes first: a run that finished (exit 0, or
        a failure before we signalled it) keeps its result even if a
        cancel arrived; only a run we actually stopped is CANCELLED.

        Args:
            code: Return code of the child.
            stopped: Why we stopped the child, if we did.
            capture: Remembered output.
            offset: Size of ``webin-cli.report`` before the launch.
            notes: Notes collected so far.
            start: ``time.monotonic()`` when the run began.

        Returns:
            The outcome.
        """
        run_dir = self._run_dir()
        receipt = None
        receipt_path = None
        if self.mode is Mode.SUBMIT and run_dir is not None:
            receipt_path = run_dir / "submit" / "receipt.xml"
            if receipt_path.is_file():
                self._write_sidecar(receipt_path.parent)
            receipt = _read_receipt(receipt_path)
        if receipt is not None:
            notes += receipt.infos
        if self._cancel.is_set() and (code == 0 or stopped is None):
            notes.append(
                "A cancel was requested, but Webin-CLI had already "
                "finished; this is its real result."
            )
        if code == 0:
            return self._success(receipt, capture, notes, start, run_dir)
        if (
            receipt is not None
            and receipt.success is True
            and receipt.accessions
        ):
            # ENA accepted it before Webin-CLI was stopped or failed.
            how = {
                "cancelled": "was cancelled",
                "timeout": "timed out and was stopped",
            }.get(stopped or "", f"exited with code {code}")
            notes.append(
                f"Webin-CLI {how}, but this attempt's receipt "
                f"({receipt_path}) shows ENA accepted the submission; "
                "the accessions come from it."
            )
            return self._result(
                Status.SUBMITTED,
                start,
                accessions=receipt.accessions,
                notes=notes,
            )
        if stopped == "cancelled":
            message = "Cancelled while Webin-CLI was running."
            warnings = []
            if self.mode is Mode.SUBMIT:
                message = (
                    "Cancelled while Webin-CLI was submitting; whether "
                    "ENA received the submission is unknown. "
                    + self._portal_hint()
                )
                warnings = [self._unknown_warning()]
            return self._result(
                Status.CANCELLED,
                start,
                errors=[message],
                notes=notes,
                warnings=warnings,
            )
        if stopped == "timeout":
            return self._timed_out(notes, start)
        if code == 1 and capture.jvm_errors:
            return self._result(
                Status.FAILED,
                start,
                errors=[
                    "Java could not start Webin-CLI: " + capture.jvm_errors[0],
                    *capture.jvm_errors[1:],
                ],
                notes=notes,
            )
        errors = [
            *self._report_errors(run_dir, offset),
            *(receipt.errors if receipt else []),
            *capture.errors,
        ]
        if not errors:
            tail = [_clean(x) for x in capture.tail]
            errors = [_exit_meaning(code), *tail[-_TAIL_LINES:]]
        retryable = code not in (2, 3)
        exists = next(filter(None, map(_EXISTS_RE.search, errors)), None)
        if exists is not None and self.mode is Mode.SUBMIT:
            return self._already_exists(exists.group(1), errors, notes, start)
        if any(_SAMPLE_MISSING_RE.search(error) for error in errors):
            # The same lookup fails the same way again.
            errors = [self._sample_missing(), *errors]
            retryable = False
        return self._result(
            Status.FAILED,
            start,
            errors=_dedupe_and_cap(errors, capture.dropped),
            notes=notes,
            retryable=retryable,
        )

    def _timed_out(self, notes: list[str], start: float) -> TaskResult:
        """Build the result of a run stopped by the timeout.

        Args:
            notes: Notes collected so far.
            start: ``time.monotonic()`` when the run began.

        Returns:
            FAILED; retryable only for validation, since a submission
            may have reached ENA.
        """
        seconds = self.settings.timeout or 0.0
        limit = f"{seconds:g} s" if seconds < 60 else f"{seconds / 60:g} min"
        message = (
            f"Webin-CLI did not finish within the time limit of {limit} "
            "and was stopped."
        )
        if self.mode is Mode.SUBMIT:
            message = (
                f"Webin-CLI did not finish within the time limit of "
                f"{limit} and was stopped while "
                "submitting; whether ENA received the submission is "
                "unknown. " + self._portal_hint()
            )
        return self._result(
            Status.FAILED,
            start,
            errors=[message],
            notes=notes,
            warnings=(
                [self._unknown_warning()] if self.mode is Mode.SUBMIT else []
            ),
            retryable=self.mode is Mode.VALIDATE,
        )

    def _success(
        self,
        receipt: _Receipt | None,
        capture: _Capture,
        notes: list[str],
        start: float,
        run_dir: Path | None,
    ) -> TaskResult:
        """Build the result of a run that exited with code 0.

        A submission only counts as SUBMITTED with positive evidence:
        this attempt's receipt saying ``success="true"``, or accession
        lines or the "completed successfully" message on stdout.

        "Nothing to submit" is the one case where the evidence comes
        from an earlier attempt. Webin-CLI prints it only when this
        exact bundle is listed in ``<output_dir>/submit.json``, which
        it writes after a submission ENA accepted from this folder. The
        newest receipt with ``success="true"`` set aside from this
        row's run dir in the same folder is ENA's own record of that
        submission, so reporting its accessions (with a warning that
        they were not issued now) still rests on ENA's evidence, not on
        a guess. It assumes, as the caller guarantees, that
        ``output_dir`` is used for one row, one service and one
        account only; as a safeguard nothing outside ``output_dir`` is
        searched, a receipt whose sidecar names another service or
        account is ignored, and a production run never uses a receipt
        that calls itself a TEST submission.

        Args:
            receipt: This attempt's receipt, if any.
            capture: Remembered output.
            notes: Notes collected so far.
            start: ``time.monotonic()`` when the run began.
            run_dir: Webin-CLI's directory for this manifest, if known.

        Returns:
            VALIDATED or SUBMITTED, or FAILED (not retryable) when a
            submit did not demonstrably succeed.
        """
        if self.mode is Mode.VALIDATE:
            return self._result(Status.VALIDATED, start, notes=notes)
        if receipt is not None and receipt.success is False:
            return self._result(
                Status.FAILED,
                start,
                errors=[
                    *receipt.errors,
                    "ENA rejected the submission (receipt.xml has "
                    'success="false").',
                ],
                notes=notes,
            )
        accessions = dict(receipt.accessions) if receipt else {}
        for kind, accession in capture.accessions.items():
            accessions.setdefault(kind, accession)
        receipt_ok = receipt is not None and (
            receipt.success is True
            or (receipt.success is None and bool(receipt.accessions))
        )
        if receipt_ok or capture.accessions or capture.completed:
            if not accessions:
                notes.append(
                    "Webin-CLI reported success but no accession was "
                    "found in its receipt or output; check the log."
                )
            return self._result(
                Status.SUBMITTED, start, accessions=accessions, notes=notes
            )
        portal = _PORTALS[self.settings.environment]
        if capture.nothing_to_submit:
            found = self._recover_receipt(run_dir)
            if found is not None:
                earlier, path = found
                message = (
                    "Webin-CLI reported this row as already submitted "
                    "from this folder; the accessions were recovered "
                    f"from the earlier receipt at {path} (not issued now)."
                )
                return self._result(
                    Status.SUBMITTED,
                    start,
                    accessions=earlier.accessions,
                    notes=[*notes, message],
                    warnings=[message],
                )
            message = (
                "Nothing was sent: Webin-CLI says 'Nothing to submit. "
                "Submission(s) may have already been sent.' It believes "
                "this row was already submitted from this output folder "
                f"({self.output_dir}; see its submit.json), but no "
                "earlier receipt with accessions was found there. An "
                "earlier record may be in the history/ folder beside "
                f"results.tsv, or in the Webin portal ({portal})."
            )
            warning = (
                f"{self._label()} was not sent: Webin-CLI says it was "
                "already submitted, but its accessions were not found; "
                f"check the Webin portal ({portal}) for this row before "
                "running submit again."
            )
        else:
            message = (
                "Webin-CLI exited successfully but left no receipt and "
                "printed no accession, so the outcome is unknown. "
                + self._portal_hint()
            )
            warning = self._unknown_warning()
        return self._result(
            Status.FAILED,
            start,
            errors=[message],
            notes=notes,
            warnings=[warning],
        )
