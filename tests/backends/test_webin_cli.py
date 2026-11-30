"""Tests for the Webin-CLI backend, run against the fake ``java``."""

import dataclasses
import errno
import hashlib
import http.client
import io
import itertools
import json
import os
import stat
import threading
import time
import urllib.error
from dataclasses import replace
from pathlib import Path

import pytest

from ena_bulk_webincli.backends import webin_cli
from ena_bulk_webincli.backends.ena_portal import (
    ArchivedFile,
    ArchivedRun,
    PortalError,
)
from ena_bulk_webincli.backends.webin_cli import (
    JAR_ENV,
    MIN_JAVA,
    WEBIN_CLI_VERSION,
    WebinCliError,
    WebinCliSettings,
    WebinCliTask,
    build_argv,
    cache_dir,
    check_java,
    fetch_jar,
    jar_url,
    jar_version,
    java_version,
    parse_receipt,
    resolve_jar,
)
from ena_bulk_webincli.config import Credentials, Environment, Mode
from ena_bulk_webincli.core.task import Status, Task, TaskResult

GITHUB_PREFIX = "https://github.com/enasequence/webin-cli/releases/download/"
UNKNOWN = "whether ENA received the submission is unknown"
TEST_PORTAL = "https://wwwdev.ebi.ac.uk/ena/submit/webin/"
REDACTED = "********"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def make_task(
    fake_webin,
    settings: WebinCliSettings,
    tmp_path: Path,
    name: str,
    mode: Mode = Mode.VALIDATE,
    *,
    alias: str | None = None,
    row: int | None = 7,
    log_path: Path | None = None,
) -> WebinCliTask:
    """Build a task for manifest NAME ``name`` with its own dirs."""
    safe = webin_cli._safe_name(name)
    manifest = fake_webin.write_manifest(tmp_path / "manifests", name)
    manifest = manifest.rename(manifest.with_name(f"{safe}.txt"))
    return WebinCliTask(
        settings,
        mode,
        alias=name if alias is None else alias,
        manifest=manifest,
        input_dir=tmp_path / "data",
        output_dir=tmp_path / "webin" / safe,
        log_path=log_path or tmp_path / "logs" / f"{safe}.log",
        row=row,
    )


def assert_no_password(result: TaskResult, password: str) -> None:
    """Fail if the password is anywhere in the result or its log."""
    assert password not in repr(result)
    for message in [*result.errors, *result.notes]:
        assert password not in message
    if result.log_path is not None and result.log_path.exists():
        assert password.encode() not in result.log_path.read_bytes()


def is_gone(pid: int, timeout: float = 3.0) -> bool:
    """Whether a process has exited (zombies count as gone)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            state = Path(f"/proc/{pid}/stat").read_text()
            if state.rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (OSError, IndexError):
            return True
        time.sleep(0.02)
    return False


def run_in_thread(task: WebinCliTask) -> tuple[threading.Thread, list]:
    """Start ``task.run`` in a thread; the result lands in the list."""
    box: list[TaskResult] = []
    thread = threading.Thread(target=lambda: box.append(task.run()))
    thread.start()
    return thread, box


def open_fds() -> int:
    """Number of file descriptors open in this process."""
    return len(list(Path("/proc/self/fd").iterdir()))


# ---------------------------------------------------------------------------
# jar location
# ---------------------------------------------------------------------------


def test_jar_url_points_at_github_release():
    """The jar URL is the pinned GitHub release asset."""
    assert jar_url() == (
        f"{GITHUB_PREFIX}{WEBIN_CLI_VERSION}/webin-cli-{WEBIN_CLI_VERSION}.jar"
    )
    assert jar_url("9.1.2").endswith("/9.1.2/webin-cli-9.1.2.jar")


@pytest.mark.parametrize(
    "bad", ["latest", "11.0", "../11.0.0", "1.2.3/x", "11.0.0\n", " 11.0.0"]
)
def test_jar_url_rejects_odd_versions(bad):
    """Only exact X.Y.Z versions can be turned into a URL."""
    with pytest.raises(ValueError, match="version"):
        jar_url(bad)


def test_cache_dir_uses_xdg_cache_home(tmp_path, monkeypatch):
    """XDG_CACHE_HOME decides the cache directory when absolute."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert cache_dir() == tmp_path / "ena-bulk-webincli"


@pytest.mark.parametrize("value", [None, "", "relative/dir"])
def test_cache_dir_falls_back_to_home(tmp_path, monkeypatch, value):
    """Unset, empty or relative XDG_CACHE_HOME means ~/.cache."""
    monkeypatch.setenv("HOME", str(tmp_path))
    if value is None:
        monkeypatch.delenv("XDG_CACHE_HOME")
    else:
        monkeypatch.setenv("XDG_CACHE_HOME", value)
    assert cache_dir() == tmp_path / ".cache" / "ena-bulk-webincli"


@pytest.fixture
def cached_jar(monkeypatch) -> Path:
    """A jar in the cache whose checksum is registered as the pinned one."""
    data = b"cached jar"
    monkeypatch.setattr(
        webin_cli, "WEBIN_CLI_SHA256", hashlib.sha256(data).hexdigest()
    )
    cached = cache_dir() / f"webin-cli-{WEBIN_CLI_VERSION}.jar"
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(data)
    return cached


def test_resolve_jar_prefers_explicit_path(tmp_path, monkeypatch, cached_jar):
    """--jar wins over WEBIN_CLI_JAR and the cache."""
    explicit = tmp_path / "explicit.jar"
    explicit.write_bytes(b"any version the user likes")
    env_jar = tmp_path / "env.jar"
    env_jar.write_bytes(b"x")
    monkeypatch.setenv(JAR_ENV, str(env_jar))
    assert resolve_jar(explicit) == explicit


def test_resolve_jar_uses_env_before_cache(tmp_path, monkeypatch, cached_jar):
    """WEBIN_CLI_JAR wins over the cache and is not checksummed."""
    env_jar = tmp_path / "env.jar"
    env_jar.write_bytes(b"x")
    monkeypatch.setenv(JAR_ENV, str(env_jar))
    assert resolve_jar() == env_jar


def test_resolve_jar_uses_cache_last(cached_jar):
    """The fetch-jar cache is used when nothing else is given."""
    assert resolve_jar() == cached_jar


def test_resolve_jar_rejects_damaged_cached_jar(cached_jar):
    """A cached jar with the wrong checksum asks for a new fetch-jar."""
    cached_jar.write_bytes(b"truncated")
    with pytest.raises(WebinCliError, match="bulk-webincli fetch-jar"):
        resolve_jar()


def test_resolve_jar_missing_explicit_is_an_error(tmp_path, cached_jar):
    """A wrong --jar never falls through to the cache."""
    with pytest.raises(WebinCliError, match="--jar"):
        resolve_jar(tmp_path / "nope.jar")


def test_resolve_jar_missing_env_is_an_error(
    tmp_path, monkeypatch, cached_jar
):
    """A wrong WEBIN_CLI_JAR never falls through to the cache."""
    monkeypatch.setenv(JAR_ENV, str(tmp_path / "nope.jar"))
    with pytest.raises(WebinCliError, match=JAR_ENV):
        resolve_jar()


def test_resolve_jar_nothing_found_says_fetch_jar():
    """With no jar anywhere the error tells the user what to run."""
    with pytest.raises(WebinCliError, match="bulk-webincli fetch-jar"):
        resolve_jar()


# ---------------------------------------------------------------------------
# fetch_jar
# ---------------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    """Minimal stand-in for an HTTP response."""

    def __init__(self, data: bytes, url: str, length: str | None, fail=None):
        super().__init__(data)
        self._url = url
        self._fail = fail
        self.headers = {} if length is None else {"Content-Length": length}

    def geturl(self) -> str:
        return self._url

    def read(self, size=-1):
        if self._fail is not None and self.tell() > 0:
            raise self._fail
        return super().read(size)


class FakeOpener:
    """Records requested URLs and serves fixed bytes."""

    def __init__(
        self, data=b"jar" * 1000, final_url=None, length=True, fail=None
    ):
        self.data = data
        self.final_url = final_url
        self.length = length
        self.fail = fail
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        length = str(len(self.data)) if self.length is True else self.length
        return FakeResponse(
            self.data, self.final_url or url, length, self.fail
        )


@pytest.fixture
def jar_bytes(monkeypatch):
    """Bytes the fake opener serves, registered as the pinned checksum."""
    data = b"fake webin-cli jar " * 200_000  # spans several chunks
    monkeypatch.setattr(
        webin_cli, "WEBIN_CLI_SHA256", hashlib.sha256(data).hexdigest()
    )
    return data


def test_fetch_jar_downloads_verifies_and_reports_progress(jar_bytes):
    """A good download lands in the cache with progress callbacks."""
    opener = FakeOpener(jar_bytes)
    progress = []
    path = fetch_jar(
        opener=opener, on_progress=lambda d, t: progress.append((d, t))
    )
    assert path == cache_dir() / f"webin-cli-{WEBIN_CLI_VERSION}.jar"
    assert path.read_bytes() == jar_bytes
    assert len(progress) >= 2
    assert progress[-1] == (len(jar_bytes), len(jar_bytes))
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_fetch_jar_result_is_world_readable(jar_bytes, tmp_path):
    """The saved jar has mode 0644, not mkstemp's 0600."""
    path = fetch_jar(tmp_path, opener=FakeOpener(jar_bytes))
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_fetch_jar_only_requests_the_github_release(jar_bytes, tmp_path):
    """The only URL ever requested is the pinned github.com asset."""
    opener = FakeOpener(jar_bytes)
    fetch_jar(tmp_path, opener=opener)
    assert [url for url, _ in opener.calls] == [jar_url()]
    assert opener.calls[0][0].startswith(
        f"{GITHUB_PREFIX}{WEBIN_CLI_VERSION}/"
    )
    assert opener.calls[0][1] > 0


def test_fetch_jar_checksum_mismatch_deletes_file(tmp_path):
    """A wrong checksum is reported and nothing is left behind."""
    opener = FakeOpener(b"tampered")
    with pytest.raises(WebinCliError, match="SHA-256"):
        fetch_jar(tmp_path / "cache", opener=opener)
    assert list((tmp_path / "cache").iterdir()) == []


def test_fetch_jar_reuses_good_existing_jar(jar_bytes, tmp_path):
    """An existing jar with the right checksum is not downloaded again."""
    fetch_jar(tmp_path, opener=FakeOpener(jar_bytes))
    opener = FakeOpener(jar_bytes)
    path = fetch_jar(tmp_path, opener=opener)
    assert opener.calls == []
    assert path.read_bytes() == jar_bytes


def test_fetch_jar_force_downloads_again(jar_bytes, tmp_path):
    """force=True re-downloads a good jar."""
    fetch_jar(tmp_path, opener=FakeOpener(jar_bytes))
    opener = FakeOpener(jar_bytes)
    fetch_jar(tmp_path, opener=opener, force=True)
    assert len(opener.calls) == 1


def test_fetch_jar_replaces_corrupt_existing_jar(jar_bytes, tmp_path):
    """An existing jar with a wrong checksum is replaced."""
    target = tmp_path / f"webin-cli-{WEBIN_CLI_VERSION}.jar"
    target.write_bytes(b"corrupt")
    path = fetch_jar(tmp_path, opener=FakeOpener(jar_bytes))
    assert path.read_bytes() == jar_bytes


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("no route to host"),
        urllib.error.HTTPError("u", 404, "Not Found", {}, None),
        http.client.RemoteDisconnected("closed"),
    ],
)
def test_fetch_jar_network_error_is_reported(tmp_path, error):
    """Network errors become a WebinCliError and leave no temp file."""

    def opener(url, timeout):
        raise error

    with pytest.raises(WebinCliError, match="Could not download"):
        fetch_jar(tmp_path, opener=opener)
    assert list(tmp_path.iterdir()) == []


def test_fetch_jar_incomplete_read_is_reported(jar_bytes, tmp_path):
    """A connection dropped mid-download is a WebinCliError."""
    opener = FakeOpener(jar_bytes, fail=http.client.IncompleteRead(b"x", 9))
    with pytest.raises(WebinCliError, match="Could not download"):
        fetch_jar(tmp_path, opener=opener)
    assert list(tmp_path.iterdir()) == []


def test_fetch_jar_disk_full_is_not_blamed_on_network(
    jar_bytes, tmp_path, monkeypatch
):
    """A local write error says so instead of blaming the connection."""
    real_fdopen = os.fdopen

    class FullDisk(io.RawIOBase):
        def __init__(self, fd):
            self._file = real_fdopen(fd, "wb")

        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        def close(self):
            self._file.close()
            super().close()

    monkeypatch.setattr(webin_cli.os, "fdopen", lambda fd, mode: FullDisk(fd))
    with pytest.raises(WebinCliError) as info:
        fetch_jar(tmp_path, opener=FakeOpener(jar_bytes))
    assert "Could not write" in str(info.value)
    assert "internet" not in str(info.value)
    assert list(tmp_path.iterdir()) == []


def test_fetch_jar_refuses_non_https_redirect(jar_bytes, tmp_path):
    """A redirect to plain HTTP is refused."""
    opener = FakeOpener(jar_bytes, final_url="http://evil.example/x.jar")
    with pytest.raises(WebinCliError, match="non-HTTPS"):
        fetch_jar(tmp_path, opener=opener)
    assert list(tmp_path.iterdir()) == []


def test_fetch_jar_unusable_destination(tmp_path):
    """A destination that is a file gives a clear WebinCliError."""
    target = tmp_path / "file"
    target.write_text("not a dir")
    with pytest.raises(WebinCliError, match="Could not prepare"):
        fetch_jar(target, opener=FakeOpener())


@pytest.mark.parametrize("length", [None, "garbage"])
def test_fetch_jar_unknown_size_gives_none_total(jar_bytes, tmp_path, length):
    """Missing or bad Content-Length is reported as an unknown total."""
    progress = []
    fetch_jar(
        tmp_path,
        opener=FakeOpener(jar_bytes, length=length),
        on_progress=lambda d, t: progress.append(t),
    )
    assert set(progress) == {None}


# ---------------------------------------------------------------------------
# Java
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('openjdk version "17.0.9" 2023-10-17', 17),
        ('java version "1.8.0_292"', 8),
        ('openjdk version "21" 2023-09-19', 21),
        ('openjdk version "11.0.21" 2023-10-17 LTS', 11),
        ('java version "22-ea" 2024-03-19', 22),
        ('Picked up JAVA_TOOL_OPTIONS\nopenjdk version "25.0.1"', 25),
        ('java version "1.7.0_80"', 7),
        ("no version here", None),
    ],
)
def test_java_version_parsing(text, expected):
    """Major versions are parsed from old and new style banners."""
    assert webin_cli._parse_java_version(text) == expected


def test_java_version_reads_stderr_of_fake(fake_webin):
    """java_version runs `java -version` and parses stderr."""
    assert java_version(fake_webin.java) == 17
    assert check_java(fake_webin.java) == 17


def test_check_java_rejects_old_java(fake_webin, monkeypatch):
    """Java 8 is too old and the error says what to install."""
    monkeypatch.setenv("FAKE_JAVA_VERSION", "1.8.0_292")
    assert java_version(fake_webin.java) == 8
    with pytest.raises(WebinCliError, match=f"Java {MIN_JAVA} or newer"):
        check_java(fake_webin.java)


def test_check_java_missing_java(tmp_path):
    """A java that does not exist gives a clear setup error."""
    with pytest.raises(WebinCliError, match="Install Java"):
        check_java(str(tmp_path / "no-java"))


def test_java_version_unrecognised_output(fake_webin, monkeypatch):
    """Output without a version string is a setup error."""
    monkeypatch.setenv("FAKE_JAVA_BROKEN", "1")
    with pytest.raises(WebinCliError, match="Could not tell"):
        java_version(fake_webin.java)


def test_jar_version_returns_version_from_fake(fake_webin):
    """The version is returned; logback's own version is ignored."""
    assert jar_version(fake_webin.jar, java=fake_webin.java) == "11.0.0"


def test_jar_version_ignores_stderr_noise(tmp_path):
    """A JAVA_TOOL_OPTIONS line on stderr is not taken as the version."""
    java = tmp_path / "java"
    java.write_text(
        "#!/bin/sh\n"
        "echo 'Picked up JAVA_TOOL_OPTIONS: -Dx=1.2.3' >&2\n"
        "echo 'Webin-CLI 11.0.0'\n"
    )
    java.chmod(0o755)
    assert jar_version(tmp_path / "x.jar", java=str(java)) == "11.0.0"


def test_jar_version_none_when_jar_missing(fake_webin, tmp_path):
    """A missing jar gives None rather than an exception."""
    assert jar_version(tmp_path / "x.jar", java=fake_webin.java) is None


def test_jar_version_none_when_java_missing(tmp_path):
    """A missing java gives None rather than an exception."""
    assert jar_version(tmp_path / "x.jar", java=str(tmp_path / "j")) is None


def test_jar_version_none_when_no_version_printed(tmp_path):
    """A jar that prints no version gives None."""
    java = tmp_path / "java"
    java.write_text("#!/bin/sh\necho hello\n")
    java.chmod(0o755)
    assert jar_version(tmp_path / "x.jar", java=str(java)) is None


# ---------------------------------------------------------------------------
# argv
# ---------------------------------------------------------------------------

CREDS = Credentials(username="Webin-123", password="hunter2-PW")


@pytest.mark.parametrize(
    ("mode", "environment", "ascp", "center", "mem"),
    list(
        itertools.product(
            list(Mode),
            list(Environment),
            [False, True],
            [None, "", "My Centre"],
            ["1g", None, "512m"],
        )
    ),
)
def test_build_argv_every_option_combination(
    tmp_path, mode, environment, ascp, center, mem
):
    """argv holds exactly the expected options and never the password."""
    settings = WebinCliSettings(
        jar=tmp_path / "w c.jar",
        credentials=CREDS,
        environment=environment,
        java="/opt/java/bin/java",
        java_mem=mem,
        center_name=center,
        ascp=ascp,
    )
    argv = build_argv(
        settings,
        mode,
        manifest=tmp_path / "m 1.txt",
        input_dir=tmp_path / "in",
        output_dir=tmp_path / "out",
    )
    expected = ["/opt/java/bin/java"]
    if mem:
        expected.append(f"-Xmx{mem}")
    expected += [
        *webin_cli._JVM_FLAGS,
        "-jar",
        str(tmp_path / "w c.jar"),
        "-context=reads",
        f"-manifest={tmp_path / 'm 1.txt'}",
        f"-inputDir={tmp_path / 'in'}",
        f"-outputDir={tmp_path / 'out'}",
        "-userName=Webin-123",
        "-passwordEnv=WEBIN_PASSWORD",
        "-submit" if mode is Mode.SUBMIT else "-validate",
    ]
    if environment is Environment.TEST:
        expected.append("-test")
    if ascp:
        expected.append("-ascp")
    if center:
        expected.append(f"-centerName={center}")
    assert argv == expected
    assert not any("hunter2" in a for a in argv)
    assert not any(a.startswith(("-password=", "-passwordFile")) for a in argv)


def test_build_argv_jvm_flags_are_plain_system_properties():
    """Only -D properties are added, which no Java 17+ JVM rejects."""
    assert webin_cli._JVM_FLAGS
    for flag in webin_cli._JVM_FLAGS:
        assert flag.startswith("-D")
        assert flag.endswith("=UTF-8")
    names = {flag[2:].split("=")[0] for flag in webin_cli._JVM_FLAGS}
    assert {"sun.stdout.encoding", "stdout.encoding"} <= names


def test_build_argv_production_has_no_test_flag(tmp_path):
    """-test is present iff the environment is TEST."""
    base = WebinCliSettings(
        jar=tmp_path / "j.jar",
        credentials=CREDS,
        environment=Environment.PRODUCTION,
    )
    kwargs = {
        "manifest": tmp_path / "m",
        "input_dir": tmp_path,
        "output_dir": tmp_path,
    }
    assert "-test" not in build_argv(base, Mode.SUBMIT, **kwargs)
    test = replace(base, environment=Environment.TEST)
    assert "-test" in build_argv(test, Mode.SUBMIT, **kwargs)


@pytest.mark.parametrize(
    "mem", ["1 g", "-1g", "1g -Dx=y", "lots", "1g\n", "1gb"]
)
def test_build_argv_rejects_bad_java_mem(tmp_path, mem):
    """Odd -Xmx values are refused rather than passed to java."""
    settings = WebinCliSettings(
        jar=tmp_path / "j.jar",
        credentials=CREDS,
        environment=Environment.TEST,
        java_mem=mem,
    )
    with pytest.raises(WebinCliError, match="Java memory"):
        build_argv(
            settings,
            Mode.VALIDATE,
            manifest=tmp_path,
            input_dir=tmp_path,
            output_dir=tmp_path,
        )


# ---------------------------------------------------------------------------
# receipt and output parsing
# ---------------------------------------------------------------------------

RECEIPT = """<?xml version="1.0" encoding="UTF-8"?>
<RECEIPT receiptDate="2026-01-01T00:00:00.000Z" success="true">
  <EXPERIMENT accession="ERX111" alias="exp" status="PRIVATE"/>
  <RUN accession="ERR222" alias="run" status="PRIVATE"/>
  <RUN accession="ERR333" alias="run2" status="PRIVATE"/>
  <SUBMISSION accession="ERA444" alias="sub"/>
  <SAMPLE alias="no-accession"/>
  <MESSAGES>
    <INFO>This submission is a TEST submission
      and will be discarded within 24 hours</INFO>
    <INFO>   </INFO>
    <ERROR>Something odd</ERROR>
  </MESSAGES>
  <ACTIONS>ADD</ACTIONS>
</RECEIPT>
"""


def test_parse_receipt_reads_accessions_and_messages(tmp_path):
    """Accessions are keyed by lower-case kind; messages are split."""
    path = tmp_path / "receipt.xml"
    path.write_text(RECEIPT)
    accessions, infos, errors = parse_receipt(path)
    assert accessions == {
        "experiment": "ERX111",
        "run": "ERR222",
        "run_2": "ERR333",
        "submission": "ERA444",
    }
    assert infos == [
        "This submission is a TEST submission and will be discarded "
        "within 24 hours"
    ]
    assert errors == ["Something odd"]


@pytest.mark.parametrize(
    ("attribute", "expected"),
    [
        ('success="true"', True),
        ('success="FALSE"', False),
        ("", None),
        ('success="maybe"', None),
    ],
)
def test_read_receipt_exposes_success_flag(tmp_path, attribute, expected):
    """The receipt's success attribute is available to the task."""
    path = tmp_path / "receipt.xml"
    path.write_text(f"<RECEIPT {attribute}><RUN accession='ERR1'/></RECEIPT>")
    receipt = webin_cli._read_receipt(path)
    assert receipt is not None
    assert receipt.success is expected
    assert receipt.accessions == {"run": "ERR1"}


@pytest.mark.parametrize(
    "content", [None, "", "<RECEIPT><RUN", "not xml at all"]
)
def test_parse_receipt_tolerates_missing_or_garbled(tmp_path, content):
    """A missing or broken receipt gives empty results, never raises."""
    path = tmp_path / "receipt.xml"
    if content is not None:
        path.write_text(content)
    assert parse_receipt(path) == ({}, [], [])
    assert webin_cli._read_receipt(path) is None


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("sample_1", "sample_1"),
        ("my sample/1", "my_sample_1"),
        ("a.b-c_d", "a.b-c_d"),
        ("_a_", "a"),
        ("__a__b__", "a_b"),
        ("a  b", "a_b"),
        (" a ", "a"),
        ("ü:x*", "x"),
        ("___", "_"),
        ("***", "_"),
    ],
)
def test_safe_name_matches_webin_cli_rule(name, safe):
    """The NAME is sanitised exactly as Webin-CLI's getSafeOutputDir."""
    assert webin_cli._safe_name(name) == safe


@pytest.mark.parametrize(
    ("line", "clean"),
    [
        ("2026-01-02T03:04:05 ERROR: bad file", "bad file"),
        ("12:00:01,123 INFO : hello", "hello"),
        ("WARNING: careful", "careful"),
        ("plain text", "plain text"),
    ],
)
def test_clean_strips_timestamps_and_levels(line, clean):
    """Timestamps and level prefixes are removed from messages."""
    assert webin_cli._clean(line) == clean


def test_error_lines_skip_logback_noise():
    """ERROR lines are extracted; logback status lines are ignored."""
    lines = [
        "17:12:43,650 |-ERROR in ch.qos.logback - ERROR: noise",
        "2026-01-02T03:04:05 ERROR: real problem",
        "ERROR:   ",
        "INFO : fine",
        "",
    ]
    assert webin_cli._error_lines(lines) == ["real problem"]


def test_exit_meaning_covers_signals_and_unknown_codes():
    """Exit codes are described for users."""
    assert "signal 9" in webin_cli._exit_meaning(-9)
    assert "unexpected code 42" in webin_cli._exit_meaning(42)
    assert "validation error" in webin_cli._exit_meaning(3)


def test_secret_forms_cover_encodings():
    """Password variants include URL-quoted and base64 forms."""
    creds = Credentials(username="Webin-1", password="p w/ü")
    texts = webin_cli._secret_texts(creds)
    assert "p w/ü" in texts
    assert "p%20w%2F%C3%BC" in texts
    assert "p+w%2F%C3%BC" in texts
    import base64

    assert base64.b64encode("Webin-1:p w/ü".encode()).decode() in texts
    raw = webin_cli._secret_bytes(creds)
    assert "p w/ü".encode() in raw
    assert "p w/ü".encode("latin-1") in raw
    assert webin_cli._secret_texts(Credentials("u", "")) == []


# ---------------------------------------------------------------------------
# WebinCliTask: validate and submit outcomes
# ---------------------------------------------------------------------------


def test_task_satisfies_task_protocol(fake_webin, webin_settings, tmp_path):
    """WebinCliTask is a Task for the engine."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    assert isinstance(task, Task)
    assert task.object_type == "reads"
    assert task.alias == "s1"


def test_task_validate_ok(fake_webin, webin_settings, tmp_path):
    """Exit 0 on validate is VALIDATED with a full log."""
    fake_webin.set_scenarios({"s1": "ok"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    result = task.run()
    assert result.status is Status.VALIDATED
    assert result.errors == []
    assert result.retryable is False
    assert result.attempts == 1
    assert result.row == 7
    assert result.environment is Environment.TEST
    assert result.account == fake_webin.username
    assert result.warnings == []
    assert result.duration > 0
    assert result.log_path == tmp_path / "logs" / "s1.log"
    log = result.log_path.read_text()
    assert "attempt 1" in log
    assert "# command: " in log
    assert "-passwordEnv=WEBIN_PASSWORD" in log
    assert " |-INFO in ch.qos.logback" in log  # raw output kept
    assert "Submission(s) validated successfully." in log
    assert "exit code 0" in log
    assert (tmp_path / "webin" / "s1" / "reads" / "s1" / "validate").is_dir()
    [call] = fake_webin.invocations()
    assert call["name"] == "s1"
    assert "-validate" in call["argv"]
    assert "-test" in call["argv"]
    assert call["jvm_options"] == ["-Xmx256m", *webin_cli._JVM_FLAGS]


def test_task_submit_ok_reads_receipt(fake_webin, webin_settings, tmp_path):
    """Exit 0 on submit is SUBMITTED with receipt accessions and notes."""
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "ok",
                "accessions": {
                    "experiment": "ERX9",
                    "run": "ERR9",
                    "submission": "ERA9",
                },
            }
        }
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions == {
        "experiment": "ERX9",
        "run": "ERR9",
        "submission": "ERA9",
    }
    assert any("TEST submission" in n for n in result.notes)
    assert "-submit" in fake_webin.invocations()[0]["argv"]


@pytest.mark.parametrize(
    "scenario",
    [
        {"outcome": "ok", "receipt": False},
        {"outcome": "ok", "garbled_receipt": True},
    ],
)
def test_task_submit_falls_back_to_stdout_accessions(
    fake_webin, webin_settings, tmp_path, scenario
):
    """Without a usable receipt accessions come from stdout."""
    fake_webin.set_scenarios({"s1": scenario})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions == {
        "experiment": "ERX0000001",
        "run": "ERR0000001",
    }
    assert not any("no accession" in n for n in result.notes)


def test_task_submit_completed_message_without_accessions(
    fake_webin, webin_settings, tmp_path
):
    """The 'completed successfully' line alone is enough evidence."""
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "ok",
                "receipt": False,
                "stdout_accessions": False,
                "stdout_completed": True,
            }
        }
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions == {}
    assert any("no accession" in n for n in result.notes)


def test_task_submit_without_evidence_is_unknown_failure(
    fake_webin, webin_settings, tmp_path
):
    """Exit 0 on submit with no receipt or accession is not SUBMITTED."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "ok", "receipt": False, "stdout_accessions": False}}
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.accessions == {}
    assert "outcome is unknown" in result.errors[0]
    assert TEST_PORTAL in result.errors[0]
    assert str(task.log_path) in result.errors[0]
    assert result.warnings == [
        "Submission state unknown for row 7 ('s1'): check the Webin portal "
        f"({TEST_PORTAL}) for this row before running submit again."
    ]


def test_task_submit_receipt_success_false(
    fake_webin, webin_settings, tmp_path
):
    """Exit 0 with a receipt saying success="false" is FAILED."""
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "ok",
                "receipt_success": False,
                "stdout_accessions": False,
            }
        }
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.errors[0] == "The object being added already exists"
    assert 'success="false"' in result.errors[1]
    assert result.notes == ["Submission has been rolled back."]


def test_task_already_submitted_is_a_failure(
    fake_webin, webin_settings, tmp_path
):
    """'Nothing to submit' on submit is FAILED, not SUBMITTED."""
    fake_webin.set_scenarios({"s1": "already_submitted"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.accessions == {}
    assert result.errors[0].startswith("Nothing was sent")
    assert str(task.output_dir) in result.errors[0]
    assert "no earlier receipt with accessions was found" in result.errors[0]
    assert "history/ folder beside results.tsv" in result.errors[0]
    assert TEST_PORTAL in result.errors[0]
    [warning] = result.warnings
    assert warning.startswith("row 7 ('s1') was not sent")
    assert TEST_PORTAL in warning


def test_task_second_submit_in_same_dir_is_nothing_to_submit(
    fake_webin, webin_settings, tmp_path
):
    """A repeat submit recovers the accessions of the earlier receipt."""
    fake_webin.set_scenarios({"s1": "ok"})
    first = make_task(
        fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT
    ).run()
    assert first.status is Status.SUBMITTED
    again = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    second = again.run()
    [moved] = list(
        (again.output_dir / "previous-attempts").rglob("receipt.xml")
    )
    assert second.status is Status.SUBMITTED
    assert second.retryable is False
    assert second.accessions == first.accessions
    message = (
        "Webin-CLI reported this row as already submitted from this "
        "folder; the accessions were recovered from the earlier receipt "
        f"at {moved} (not issued now)."
    )
    assert second.warnings == [message]
    assert message in second.notes
    assert second.errors == []


def test_task_stale_receipt_is_not_this_runs_result(
    fake_webin, webin_settings, tmp_path
):
    """A TEST receipt left in the dir is never read on a later run."""
    settings = replace(webin_settings, environment=Environment.PRODUCTION)
    task = make_task(fake_webin, settings, tmp_path, "s1", Mode.SUBMIT)
    submit_dir = task.output_dir / "reads" / "s1" / "submit"
    submit_dir.mkdir(parents=True)
    (submit_dir / "receipt.xml").write_text(RECEIPT)
    fake_webin.set_scenarios({"s1": "already_submitted"})
    result = task.run()
    assert result.status is Status.FAILED
    assert result.accessions == {}
    assert result.environment is Environment.PRODUCTION
    assert not any("TEST submission" in n for n in result.notes)
    assert "-test" not in fake_webin.invocations()[0]["argv"]


def test_task_validate_ignores_stale_receipt(
    fake_webin, webin_settings, tmp_path
):
    """A receipt left by an earlier submit does not leak into validate."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    submit_dir = task.output_dir / "reads" / "s1" / "submit"
    submit_dir.mkdir(parents=True)
    (submit_dir / "receipt.xml").write_text(RECEIPT)
    result = task.run()
    assert result.status is Status.VALIDATED
    assert result.accessions == {}
    assert result.notes == []


def test_task_stale_reports_are_set_aside(
    fake_webin, webin_settings, tmp_path
):
    """Old *.report files and old webin-cli.report lines are ignored."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    validate_dir = task.output_dir / "reads" / "s1" / "validate"
    validate_dir.mkdir(parents=True)
    (validate_dir / "old.report").write_text("ERROR: stale report\n")
    (task.output_dir / "webin-cli.report").write_text(
        "2025-01-01T00:00:00 ERROR: stale log line\n"
    )
    fake_webin.set_scenarios(
        {"s1": {"outcome": "user_error", "message": "fresh problem"}}
    )
    result = task.run()
    assert result.errors == ["fresh problem"]
    moved = task.output_dir / "previous-attempts"
    assert [p.name for p in moved.rglob("*.report")] == ["old.report"]
    # the jar's own log is appended to, never moved
    assert (
        "stale log line" in (task.output_dir / "webin-cli.report").read_text()
    )


def test_task_rerun_of_same_object_reads_only_new_output(
    fake_webin, webin_settings, tmp_path
):
    """A retry of the same task appends to the log and ignores old files."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "validation_error", "errors": ["attempt-1 bad"]}}
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    first = task.run()
    assert first.errors[0] == "attempt-1 bad"
    fake_webin.set_scenarios(
        {"s1": {"outcome": "system_error", "message": "ENA is down"}}
    )
    second = task.run()
    assert second.errors == ["ENA is down"]
    assert second.retryable is True
    log = task.log_path.read_text()
    assert "attempt 1" in log
    assert "attempt 2" in log
    assert log.index("Submission validation failed") < log.index("ENA is down")


def test_task_new_task_object_starts_a_fresh_log(
    fake_webin, webin_settings, tmp_path
):
    """A new run of the tool (new task object) truncates the old log."""
    fake_webin.set_scenarios({"s1": {"outcome": "ok", "stdout": ["FIRST"]}})
    make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    fake_webin.set_scenarios({"s1": {"outcome": "ok", "stdout": ["SECOND"]}})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    log = result.log_path.read_text()
    assert "SECOND" in log
    assert "FIRST" not in log
    assert log.count("# started:") == 1


def test_task_finds_single_run_dir_when_alias_differs(
    fake_webin, webin_settings, tmp_path
):
    """With one run dir under reads/ it is used even if alias differs."""
    fake_webin.set_scenarios({"s1": {"outcome": "ok"}})
    task = make_task(
        fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT, alias="x"
    )
    result = task.run()
    assert result.accessions["submission"] == "ERA0000001"


def test_task_does_not_guess_among_several_run_dirs(
    fake_webin, webin_settings, tmp_path
):
    """With several run dirs and no match, no receipt is read."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "ok", "stdout_accessions": False}}
    )
    task = make_task(
        fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT, alias="x"
    )
    (task.output_dir / "reads" / "other").mkdir(parents=True)
    result = task.run()
    assert result.status is Status.FAILED
    assert "outcome is unknown" in result.errors[0]


def test_task_unsafe_name_uses_webin_cli_directory(
    fake_webin, webin_settings, tmp_path
):
    """A NAME with odd characters maps to Webin-CLI's directory."""
    name = "_my  sample/1_"
    fake_webin.set_scenarios({name: "ok"})
    task = make_task(fake_webin, webin_settings, tmp_path, name, Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions["submission"] == "ERA0000001"
    run_dir = task.output_dir / "reads" / "my_sample_1"
    assert (run_dir / "submit" / "receipt.xml").is_file()
    (task.output_dir / "reads" / "decoy").mkdir()
    assert task._run_dir() == run_dir


# ---------------------------------------------------------------------------
# WebinCliTask: failures and error extraction
# ---------------------------------------------------------------------------


def test_task_validation_error(fake_webin, webin_settings, tmp_path):
    """Exit 3 is FAILED, not retryable, with report errors first."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "validation_error", "errors": ["bad read 1"]}}
    )
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.errors[0] == "bad read 1"
    assert result.errors[1] == "Submission validation failed."
    assert result.errors[2].startswith("Submission validation failed because")
    assert len(result.errors) == 3


def test_task_error_order_and_sources(fake_webin, webin_settings, tmp_path):
    """Reports, then webin-cli.report, receipt, then stdout errors."""
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "exit",
                "code": 2,
                "files": {
                    "validate/a.report": "INFO : ok\nERROR: from report a\n",
                    "validate/b.report": "ERROR: from report b\n",
                    "submit/receipt.xml": (
                        "<RECEIPT success='false'><MESSAGES>"
                        "<ERROR>from receipt</ERROR>"
                        "<INFO>receipt info</INFO></MESSAGES></RECEIPT>"
                    ),
                },
                "report_errors": ["from webin-cli.report"],
                "stdout": ["ERROR: from stdout", "ERROR: from report a"],
            }
        }
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.errors == [
        "from report a",
        "from report b",
        "from webin-cli.report",
        "from receipt",
        "from stdout",
    ]
    assert result.notes == ["receipt info"]


def test_task_errors_are_capped(fake_webin, webin_settings, tmp_path):
    """Long error lists are cut with an '... and N more' line."""
    errors = [f"problem {i}" for i in range(30)] + ["problem 0"]
    fake_webin.set_scenarios(
        {"s1": {"outcome": "validation_error", "errors": errors}}
    )
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert len(result.errors) == 21
    assert result.errors[:20] == [f"problem {i}" for i in range(20)]
    assert result.errors[20].startswith("... and 12 more")


def test_task_stored_stdout_errors_are_bounded(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """Only a bounded number of stdout errors is kept; the rest counted."""
    monkeypatch.setattr(webin_cli, "_MAX_STORED_ERRORS", 5)
    lines = [f"ERROR: e{i}" for i in range(12)]
    fake_webin.set_scenarios(
        {"s1": {"outcome": "exit", "code": 2, "stdout": lines}}
    )
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert len(result.errors) == 6
    assert result.errors[:5] == [f"e{i}" for i in range(5)]
    assert result.errors[5].startswith("... and 7 more")


@pytest.mark.parametrize(
    ("code", "mode", "status", "retryable"),
    [
        (0, Mode.VALIDATE, Status.VALIDATED, False),
        (1, Mode.VALIDATE, Status.FAILED, True),
        (2, Mode.VALIDATE, Status.FAILED, False),
        (3, Mode.SUBMIT, Status.FAILED, False),
        (4, Mode.VALIDATE, Status.FAILED, True),
        (137, Mode.SUBMIT, Status.FAILED, True),
    ],
)
def test_task_exit_code_mapping(
    fake_webin, webin_settings, tmp_path, code, mode, status, retryable
):
    """Each Webin-CLI exit code maps to the right status."""
    fake_webin.set_scenarios({"s1": {"outcome": "exit", "code": code}})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1", mode).run()
    assert result.status is status
    assert result.retryable is retryable
    assert result.environment is Environment.TEST
    if status is Status.FAILED:
        assert f"code {code}" in result.errors[0]


def test_task_without_error_lines_shows_output_tail(
    fake_webin, webin_settings, tmp_path
):
    """With no ERROR lines the exit meaning and output tail are shown."""
    lines = [f"2026-01-01T00:00:00 INFO: step {i}" for i in range(8)]
    fake_webin.set_scenarios(
        {"s1": {"outcome": "exit", "code": 1, "stdout": lines}}
    )
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert result.errors[0].startswith("Webin-CLI internal error")
    assert result.errors[1:] == [f"step {i}" for i in range(3, 8)]
    assert not any("|-" in e for e in result.errors)


def test_task_system_error_is_retryable(fake_webin, webin_settings, tmp_path):
    """Exit 1 with an ERROR line is FAILED and retryable."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "system_error", "message": "ENA is down"}}
    )
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert result.status is Status.FAILED
    assert result.retryable is True
    assert result.errors == ["ENA is down"]


SAMPLE_NULL = (
    "Failed to initialise validator. Cannot invoke "
    '"uk.ac.ebi.ena.webin.cli.validator.reference.Sample.getTaxId()" '
    'because "sample" is null'
)


def test_task_unknown_sample_is_explained(
    fake_webin, webin_settings, tmp_path
):
    """Webin-CLI's crash on an unknown sample names the sample."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "system_error", "message": SAMPLE_NULL}}
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    sample = task._manifest_value("SAMPLE")
    result = task.run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert sample
    assert (
        f"could not find sample {sample} on the ENA TEST" in result.errors[0]
    )
    assert "without --test" in result.errors[0]
    assert "wwwdev.ebi.ac.uk" in result.errors[0]
    assert result.errors[1] == SAMPLE_NULL


def test_task_unknown_sample_on_production(
    fake_webin, webin_settings, tmp_path
):
    """On production the advice does not mention the TEST copy."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "system_error", "message": SAMPLE_NULL}}
    )
    settings = dataclasses.replace(
        webin_settings, environment=Environment.PRODUCTION
    )
    result = make_task(fake_webin, settings, tmp_path, "s1").run()
    assert result.retryable is False
    assert "on the ENA PRODUCTION service" in result.errors[0]
    assert "--test" not in result.errors[0]
    assert "wwwdev" not in result.errors[0]


def test_task_unknown_sample_without_manifest_value(
    fake_webin, webin_settings, tmp_path
):
    """The explanation still appears if the manifest cannot be read back."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "system_error", "message": SAMPLE_NULL}}
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    task._manifest_value = lambda field: None
    result = task.run()
    assert "could not find sample of this row on" in result.errors[0]


def test_manifest_value(fake_webin, webin_settings, tmp_path):
    """Fields are read back by name; missing ones and files give None."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    assert task._manifest_value("NAME") == "s1"
    assert task._manifest_value("NO_SUCH_FIELD") is None
    task.manifest.unlink()
    assert task._manifest_value("NAME") is None


EXISTS = (
    'In experiment, alias: "webin-reads-s1". The object being added '
    'already exists in the submission account with accession: "ERX7". '
    "The submission has failed because of a system error."
)
DATA = b"@r1\nACGT\n+\nIIII\n"
DATA_MD5 = hashlib.md5(DATA).hexdigest()


def archived(md5=DATA_MD5, name="s1_1.fastq.gz", **changes):
    """A public run as ENA would list it for the fake manifest."""
    values = {
        "run": "ERR9",
        "experiment": "ERX7",
        "studies": frozenset({"PRJEB00000", "ERP0"}),
        "samples": frozenset({"SAMEA0", "ERS0000000"}),
        "files": (ArchivedFile(name, md5),),
        **changes,
    }
    return ArchivedRun(**values)


def exists_task(fake_webin, settings, tmp_path, runs, *, mode=Mode.SUBMIT):
    """A submit that ENA refuses because the experiment exists.

    Returns:
        The task and the list of accessions looked up.
    """
    fake_webin.set_scenarios(
        {"s1": {"outcome": "system_error", "message": EXISTS}}
    )
    asked = []

    def lookup(accession):
        asked.append(accession)
        if isinstance(runs, Exception):
            raise runs
        return runs

    settings = dataclasses.replace(
        settings, environment=Environment.PRODUCTION, lookup_runs=lookup
    )
    task = make_task(fake_webin, settings, tmp_path, "s1", mode)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "s1_1.fastq.gz").write_bytes(DATA)
    return task, asked


def test_task_existing_experiment_with_same_files_is_submitted(
    fake_webin, webin_settings, tmp_path
):
    """Identical files, study and sample in ENA count as submitted."""
    task, asked = exists_task(
        fake_webin, webin_settings, tmp_path, [archived()]
    )
    result = task.run()
    assert asked == ["ERX7"]
    assert result.status is Status.SUBMITTED
    assert result.accessions == {"experiment": "ERX7", "run": "ERR9"}
    assert result.errors == []
    (warning,) = result.warnings
    assert warning.startswith("NOT SUBMITTED BY THIS RUN")
    assert "ERX7" in warning and "ERR9" in warning
    assert "identical MD5 checksums" in warning
    assert "File names in ENA differ" not in warning
    assert warning in result.notes
    assert_no_password(result, fake_webin.password)


def test_task_existing_experiment_picks_the_matching_run(
    fake_webin, webin_settings, tmp_path
):
    """Among several runs the one with this row's files is recorded."""
    runs = [archived("f" * 32, run="ERR8"), archived(run="ERR10")]
    task, _ = exists_task(fake_webin, webin_settings, tmp_path, runs)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions["run"] == "ERR10"


def test_task_existing_experiment_reports_renamed_files(
    fake_webin, webin_settings, tmp_path
):
    """Same content under another name still matches, and is said."""
    runs = [archived(name="old_name.fastq.gz")]
    task, _ = exists_task(fake_webin, webin_settings, tmp_path, runs)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert (
        "File names in ENA differ: old_name.fastq.gz (here s1_1.fastq.gz)."
        in result.warnings[0]
    )


def no_match(result, accession="ERX7"):
    """Check a refused row that was not shown to be in ENA already."""
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.accessions == {}
    assert result.warnings == []
    assert result.errors[0].startswith(
        f"Nothing was submitted: ENA already has {accession}"
    )
    assert "system error" not in " ".join(result.errors)
    assert "already exists in the submission account" in result.errors[1]
    return result.errors[0]


def test_task_existing_experiment_with_other_files_fails(
    fake_webin, webin_settings, tmp_path
):
    """Different checksums are reported with both sides' files."""
    runs = [archived("f" * 32, name="x.fq.gz")]
    task, _ = exists_task(fake_webin, webin_settings, tmp_path, runs)
    message = no_match(task.run())
    assert "DIFFERENT" in message
    assert f"run ERR9 has x.fq.gz (MD5 {'f' * 32})" in message
    assert f"this row has s1_1.fastq.gz (MD5 {DATA_MD5})" in message


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ((), "no submitted files"),
        (
            (
                ArchivedFile("s1_1.fastq.gz", DATA_MD5),
                ArchivedFile("s1_2.fastq.gz", "e" * 32),
            ),
            "s1_2.fastq.gz",
        ),
        (
            (
                ArchivedFile("s1_1.fastq.gz", DATA_MD5),
                ArchivedFile("copy.fastq.gz", DATA_MD5),
            ),
            "copy.fastq.gz",
        ),
    ],
    ids=["none", "extra", "duplicate"],
)
def test_task_existing_experiment_needs_exactly_the_same_files(
    fake_webin, webin_settings, tmp_path, files, why
):
    """A run with fewer, more or repeated files is not a match."""
    runs = [archived(files=files)]
    task, _ = exists_task(fake_webin, webin_settings, tmp_path, runs)
    message = no_match(task.run())
    assert "DIFFERENT" in message and why in message


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"studies": frozenset({"PRJEB5"})}, "different study (PRJEB5;"),
        ({"samples": frozenset({"ERS5"})}, "different sample (ERS5;"),
        ({"samples": frozenset()}, "different sample (none;"),
    ],
    ids=["study", "sample", "no-sample"],
)
def test_task_existing_experiment_with_other_study_or_sample_fails(
    fake_webin, webin_settings, tmp_path, change, why
):
    """Same files under another study or sample are not a match."""
    task, _ = exists_task(
        fake_webin, webin_settings, tmp_path, [archived(**change)]
    )
    assert why in no_match(task.run())


def test_task_existing_experiment_without_public_run_fails(
    fake_webin, webin_settings, tmp_path
):
    """Nothing public to compare with leaves the row failed."""
    task, _ = exists_task(fake_webin, webin_settings, tmp_path, [])
    assert "list no run" in no_match(task.run())


def test_task_existing_experiment_lookup_error_fails(
    fake_webin, webin_settings, tmp_path
):
    """A lookup that fails leaves the row failed, with the reason."""
    task, _ = exists_task(
        fake_webin, webin_settings, tmp_path, PortalError("ENA is away.")
    )
    assert "could not be compared" in (message := no_match(task.run()))
    assert "ENA is away." in message


def test_task_existing_experiment_unreadable_file_fails(
    fake_webin, webin_settings, tmp_path
):
    """A data file that cannot be read means no comparison, no lookup."""
    task, asked = exists_task(
        fake_webin, webin_settings, tmp_path, [archived()]
    )
    (tmp_path / "data" / "s1_1.fastq.gz").unlink()
    assert "could not be read" in no_match(task.run())
    assert asked == []


def test_task_existing_experiment_on_test_service_is_not_looked_up(
    fake_webin, webin_settings, tmp_path
):
    """A TEST submission is never confirmed from production records."""
    task, asked = exists_task(
        fake_webin, webin_settings, tmp_path, [archived()]
    )
    task.settings = dataclasses.replace(
        task.settings, environment=Environment.TEST
    )
    message = no_match(task.run())
    assert "TEST service cannot be compared" in message
    assert "wwwdev" in message
    assert asked == []


def test_task_existing_experiment_without_lookup_fails(
    fake_webin, webin_settings, tmp_path
):
    """Without a lookup function nothing is asked and the row fails."""
    task, _ = exists_task(fake_webin, webin_settings, tmp_path, [archived()])
    task.settings = dataclasses.replace(task.settings, lookup_runs=None)
    assert "was not compared" in no_match(task.run())


def test_task_existing_object_that_is_not_an_experiment_fails(
    fake_webin, webin_settings, tmp_path
):
    """Only experiments are compared."""
    task, asked = exists_task(
        fake_webin, webin_settings, tmp_path, [archived()]
    )
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "system_error",
                "message": EXISTS.replace("ERX7", "ERR7"),
            }
        }
    )
    assert "not an experiment" in no_match(task.run(), "ERR7")
    assert asked == []


def test_task_existing_experiment_cancelled_while_hashing_fails(
    fake_webin, webin_settings, tmp_path
):
    """A cancel during the comparison does not record a submission."""
    task, asked = exists_task(
        fake_webin, webin_settings, tmp_path, [archived()]
    )
    task._cancel.set()
    assert task._local_md5s() is None
    assert asked == []


def test_task_existing_message_in_validate_is_left_alone(
    fake_webin, webin_settings, tmp_path
):
    """Only a submit is ever turned into SUBMITTED."""
    task, asked = exists_task(
        fake_webin, webin_settings, tmp_path, [archived()], mode=Mode.VALIDATE
    )
    result = task.run()
    assert result.status is Status.FAILED
    assert result.accessions == {}
    assert asked == []


def test_local_md5s_lists_every_data_file(
    fake_webin, webin_settings, tmp_path
):
    """Each FASTQ, BAM or CRAM line is hashed, in manifest order."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    task.manifest.write_text(
        "NAME\ts1\nFASTQ\tb.fq\nfastq\tsub/a.fq\nSAMPLE\tS\n"
    )
    data = tmp_path / "data"
    (data / "sub").mkdir(parents=True)
    (data / "b.fq").write_bytes(b"bb")
    (data / "sub" / "a.fq").write_bytes(b"")
    assert task._local_md5s() == [
        ("b.fq", hashlib.md5(b"bb").hexdigest()),
        ("a.fq", hashlib.md5(b"").hexdigest()),
    ]


def test_task_user_error(fake_webin, webin_settings, tmp_path):
    """Exit 2 is FAILED and not retryable."""
    fake_webin.set_scenarios({"s1": "user_error"})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.errors == ["Invalid username or password."]


def test_task_missing_jar_is_not_retryable(
    fake_webin, webin_settings, tmp_path
):
    """'Unable to access jarfile' (exit 1) is a non-retryable failure."""
    settings = replace(webin_settings, jar=tmp_path / "gone.jar")
    result = make_task(fake_webin, settings, tmp_path, "s1").run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.errors[0].startswith(
        "Java could not start Webin-CLI: Error: Unable to access jarfile"
    )


def test_task_jvm_startup_errors_are_not_retryable(
    fake_webin, webin_settings, tmp_path
):
    """JVM start-up failures with exit 1 will not succeed on retry."""
    lines = [
        "Invalid maximum heap size: -Xmx99999t",
        "Error: Could not create the Java Virtual Machine.",
        "Error: A fatal exception has occurred. Program will exit.",
    ]
    fake_webin.set_scenarios(
        {"s1": {"outcome": "exit", "code": 1, "stdout": lines}}
    )
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert result.retryable is False
    assert result.errors == [
        "Java could not start Webin-CLI: " + lines[0],
        *lines[1:],
    ]


def test_task_flaky_then_ok(fake_webin, webin_settings, tmp_path):
    """The flaky scenario fails first, then succeeds on a new run."""
    fake_webin.set_scenarios({"s1": {"outcome": "flaky", "fail_times": 1}})
    first = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    second = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert (first.status, first.retryable) == (Status.FAILED, True)
    assert second.status is Status.VALIDATED
    assert [c["count"] for c in fake_webin.invocations()] == [1, 2]


def test_task_stderr_is_captured_in_log(fake_webin, webin_settings, tmp_path):
    """stderr is merged into the log rather than dropped."""
    fake_webin.set_scenarios({"s1": {"outcome": "ok", "stderr": "WARN-XYZ"}})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert "WARN-XYZ" in result.log_path.read_text()


# ---------------------------------------------------------------------------
# password handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario",
    [
        "ok",
        "validation_error",
        "user_error",
        "system_error",
        "already_submitted",
        "leak_password",
        {"outcome": "exit", "code": 5},
    ],
)
@pytest.mark.parametrize("mode", list(Mode))
def test_task_password_never_leaks(
    fake_webin, webin_settings, tmp_path, scenario, mode
):
    """The password is only in the child env, never argv/log/result."""
    fake_webin.set_scenarios({"s1": scenario})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1", mode).run()
    assert_no_password(result, fake_webin.password)
    [call] = fake_webin.invocations()
    assert call["password_in_env"] is True
    assert call["password_env_matches"] is True
    assert call["password_in_argv"] is False
    assert call["password_env_var"] == "WEBIN_PASSWORD"
    assert "WEBIN_PASSWORD" not in os.environ


def test_task_redacts_password_printed_by_webin_cli(
    fake_webin, webin_settings, tmp_path
):
    """A password echoed by the child is redacted in every form."""
    fake_webin.set_scenarios({"s1": "leak_password"})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    log = result.log_path.read_text()
    assert f"WEBIN_PASSWORD={REDACTED}" in log
    assert f"Authorization: Basic {REDACTED}" in log
    assert f"?p={REDACTED}" in log
    for secret in webin_cli._secret_texts(webin_settings.credentials):
        assert secret not in log
    assert f"password {REDACTED} rejected" in result.errors
    assert_no_password(result, fake_webin.password)


def test_task_redacts_password_split_across_long_line_pieces(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """Overlong lines read in pieces are still redacted across pieces."""
    monkeypatch.setattr(webin_cli, "_MAX_LINE", 7)
    fake_webin.set_scenarios({"s1": "leak_password"})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert_no_password(result, fake_webin.password)
    assert f"WEBIN_PASSWORD={REDACTED}" in result.log_path.read_text()


def test_task_non_ascii_password_redacted_in_all_encodings(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """UTF-8 and Latin-1 bytes of a non-ASCII password are redacted."""
    password = "pässwörd-ü"
    monkeypatch.setenv("FAKE_WEBIN_SECRET", password)
    creds = Credentials(username="Webin-1", password=password)
    settings = replace(webin_settings, credentials=creds)
    fake_webin.set_scenarios(
        {"s1": {"outcome": "leak_password", "leak_encoding": "latin-1"}}
    )
    result = make_task(fake_webin, settings, tmp_path, "s1").run()
    raw = result.log_path.read_bytes()
    assert password.encode("utf-8") not in raw
    assert password.encode("latin-1") not in raw
    assert f"DEBUG raw: {REDACTED}".encode() in raw
    assert_no_password(result, password)
    assert fake_webin.invocations()[0]["password_env_matches"] is True


def test_task_short_password_does_not_corrupt_accessions(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """A password that is a substring of an accession is still redacted
    in the log while the accession itself stays intact."""
    monkeypatch.setenv("FAKE_WEBIN_SECRET", "0000")
    settings = replace(
        webin_settings, credentials=Credentials(username="u", password="0000")
    )
    fake_webin.set_scenarios({"s1": {"outcome": "ok", "receipt": False}})
    task = make_task(fake_webin, settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions == {
        "experiment": "ERX0000001",
        "run": "ERR0000001",
    }
    log = result.log_path.read_text()
    assert "0000" not in log
    assert f"ERX{REDACTED}001" in log


# ---------------------------------------------------------------------------
# robustness: output volume, log failures, fds, concurrency
# ---------------------------------------------------------------------------


def test_task_output_larger_than_pipe_buffer(
    fake_webin, webin_settings, tmp_path
):
    """More output than a pipe holds is drained and logged in full."""
    fake_webin.set_scenarios({"s1": {"outcome": "ok", "spam_kb": 300}})
    settings = replace(webin_settings, timeout=30)
    result = make_task(fake_webin, settings, tmp_path, "s1").run()
    assert result.status is Status.VALIDATED
    assert result.log_path.stat().st_size > 300 * 1024


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_task_log_write_failure_does_not_change_outcome(
    fake_webin, webin_settings, tmp_path
):
    """With an unwritable log the pipe is still drained; a note says so."""
    fake_webin.set_scenarios({"s1": {"outcome": "ok", "spam_kb": 300}})
    settings = replace(webin_settings, timeout=30)
    result = make_task(
        fake_webin, settings, tmp_path, "s1", log_path=Path("/dev/full")
    ).run()
    assert result.status is Status.VALIDATED
    assert any("is incomplete" in n for n in result.notes)
    assert any("No space left" in n for n in result.notes)


def test_task_log_that_cannot_be_opened(fake_webin, webin_settings, tmp_path):
    """A log path that cannot be opened still gives the real result."""
    log_path = tmp_path / "logdir"
    log_path.mkdir()
    fake_webin.set_scenarios({"s1": "ok"})
    result = make_task(
        fake_webin, webin_settings, tmp_path, "s1", log_path=log_path
    ).run()
    assert result.status is Status.VALIDATED
    assert result.log_path is None
    assert any("is incomplete" in n for n in result.notes)


def test_task_does_not_leak_file_descriptors(
    fake_webin, webin_settings, tmp_path
):
    """Finished tasks hold no pipes, even while they are kept around."""
    fake_webin.set_scenarios({"*": "ok"})
    kept = []
    before = open_fds()
    for i in range(30):
        task = make_task(fake_webin, webin_settings, tmp_path, f"s{i}")
        assert task.run().status is Status.VALIDATED
        kept.append(task)
    assert open_fds() - before <= 3


def test_task_lingering_grandchild_does_not_block(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """A grandchild holding the pipe after exit is killed, not waited."""
    monkeypatch.setattr(webin_cli, "_READER_JOIN", 0.3)
    fake_webin.set_scenarios({"s1": {"outcome": "ok", "linger_child": 60}})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    start = time.monotonic()
    result = task.run()
    assert time.monotonic() - start < 5
    assert result.status is Status.VALIDATED
    linger = int((task.output_dir / "linger.pid").read_text())
    assert is_gone(linger)


def test_task_several_tasks_run_concurrently(
    fake_webin, webin_settings, tmp_path
):
    """Tasks in parallel threads overlap and keep their own results."""
    fake_webin.set_scenarios(
        {
            "a": {"outcome": "ok", "sleep": 0.4},
            "b": {"outcome": "validation_error", "sleep": 0.4},
            "c": {"outcome": "ok", "sleep": 0.4},
            "d": {"outcome": "user_error", "sleep": 0.4},
        }
    )
    tasks = {
        n: make_task(fake_webin, webin_settings, tmp_path, n) for n in "abcd"
    }
    runs = {n: run_in_thread(t) for n, t in tasks.items()}
    for thread, _ in runs.values():
        thread.join(30)
    status = {n: box[0].status for n, (_, box) in runs.items()}
    assert status == {
        "a": Status.VALIDATED,
        "b": Status.FAILED,
        "c": Status.VALIDATED,
        "d": Status.FAILED,
    }
    assert runs["d"][1][0].errors == ["Invalid username or password."]
    calls = fake_webin.invocations()
    assert max(c["start"] for c in calls) < min(c["end"] for c in calls)


# ---------------------------------------------------------------------------
# cancellation, timeout and launch failures
# ---------------------------------------------------------------------------


def test_task_cancel_before_start(fake_webin, webin_settings, tmp_path):
    """A task cancelled before run never launches Webin-CLI."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    task.cancel()
    result = task.run()
    assert result.status is Status.CANCELLED
    assert result.attempts == 0
    assert result.log_path is None
    assert result.environment is Environment.TEST
    assert fake_webin.invocations() == []


def test_task_cancel_just_before_launch(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """A cancel racing with start-up still prevents the launch."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    real = webin_cli.build_argv

    def cancelling_build_argv(*args, **kwargs):
        task.cancel()
        return real(*args, **kwargs)

    monkeypatch.setattr(webin_cli, "build_argv", cancelling_build_argv)
    result = task.run()
    assert result.status is Status.CANCELLED
    assert result.attempts == 0
    assert "cancelled before start" in result.log_path.read_text()
    assert fake_webin.invocations() == []


def test_task_cancel_while_hanging(fake_webin, webin_settings, tmp_path):
    """Cancel terminates the running JVM and its children."""
    fake_webin.set_scenarios({"s1": {"outcome": "hang", "spawn_child": True}})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    thread, box = run_in_thread(task)
    pid = fake_webin.wait_started(task.output_dir)
    child = int(fake_webin.wait_for_file(task.output_dir / "child.pid"))
    task.cancel()
    task.cancel()  # idempotent
    thread.join(10)
    assert not thread.is_alive()
    [result] = box
    assert result.status is Status.CANCELLED
    assert result.errors == ["Cancelled while Webin-CLI was running."]
    assert result.attempts == 1
    assert is_gone(pid)
    assert is_gone(child)
    [call] = fake_webin.invocations()
    assert call["killed"] is True
    assert_no_password(result, fake_webin.password)


def test_task_cancel_during_submit_says_state_unknown(
    fake_webin, webin_settings, tmp_path
):
    """A submit we stopped is CANCELLED with how to check ENA's state."""
    fake_webin.set_scenarios({"s1": "hang"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    thread, box = run_in_thread(task)
    fake_webin.wait_started(task.output_dir)
    task.cancel()
    thread.join(10)
    [result] = box
    assert result.status is Status.CANCELLED
    assert UNKNOWN in result.errors[0]
    assert TEST_PORTAL in result.errors[0]
    assert str(task.log_path) in result.errors[0]


def test_task_cancel_arriving_after_completion_keeps_submission(
    fake_webin, webin_settings, tmp_path
):
    """A submit that completes as it is stopped keeps its accessions."""
    fake_webin.set_scenarios({"s1": "finish_on_term"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    thread, box = run_in_thread(task)
    fake_webin.wait_started(task.output_dir)
    task.cancel()
    thread.join(10)
    [result] = box
    assert result.status is Status.SUBMITTED
    assert result.accessions["run"] == "ERR0000001"
    assert any("already finished" in n for n in result.notes)


def test_task_failure_before_cancel_keeps_real_result(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """A process that failed on its own is FAILED even if cancelled."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    real = webin_cli._has_exited

    def exited_then_cancel(proc):
        done = real(proc)
        if done:
            task.cancel()
        return done

    monkeypatch.setattr(webin_cli, "_has_exited", exited_then_cancel)
    fake_webin.set_scenarios(
        {"s1": {"outcome": "validation_error", "errors": ["bad"]}}
    )
    result = task.run()
    assert result.status is Status.FAILED
    assert result.errors[0] == "bad"
    assert any("already finished" in n for n in result.notes)


def test_task_cancel_kills_process_ignoring_sigterm(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """A JVM that ignores SIGTERM is killed after the grace period."""
    monkeypatch.setattr(webin_cli, "_KILL_GRACE", 0.2)
    fake_webin.set_scenarios({"s1": {"outcome": "hang", "ignore_term": True}})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    thread, box = run_in_thread(task)
    pid = fake_webin.wait_started(task.output_dir)
    task.cancel()
    thread.join(10)
    assert box[0].status is Status.CANCELLED
    assert is_gone(pid)
    assert fake_webin.invocations() == []  # SIGKILL leaves no record


def test_task_cancel_kills_group_members_outliving_leader(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """Children still alive after the leader died are killed too."""
    monkeypatch.setattr(webin_cli, "_KILL_GRACE", 0.3)
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "hang",
                "linger_child": 60,
                "linger_ignore_term": True,
            }
        }
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    thread, box = run_in_thread(task)
    pid = fake_webin.wait_started(task.output_dir)
    linger = int(fake_webin.wait_for_file(task.output_dir / "linger.pid"))
    task.cancel()
    thread.join(10)
    assert box[0].status is Status.CANCELLED
    assert fake_webin.invocations()[0]["killed"] is True  # leader: SIGTERM
    assert is_gone(pid)
    assert is_gone(linger)


@pytest.mark.parametrize(
    ("mode", "retryable"), [(Mode.VALIDATE, True), (Mode.SUBMIT, False)]
)
def test_task_timeout(fake_webin, webin_settings, tmp_path, mode, retryable):
    """A run exceeding the timeout is stopped; only validate retries."""
    fake_webin.set_scenarios({"s1": "hang"})
    settings = replace(webin_settings, timeout=0.5)
    task = make_task(fake_webin, settings, tmp_path, "s1", mode)
    start = time.monotonic()
    result = task.run()
    assert time.monotonic() - start < 8
    assert result.status is Status.FAILED
    assert result.retryable is retryable
    assert result.errors[0].startswith(
        "Webin-CLI did not finish within the time limit of 0.5 s and "
        "was stopped"
    )
    if mode is Mode.SUBMIT:
        assert UNKNOWN in result.errors[0]
    else:
        assert result.errors == [
            "Webin-CLI did not finish within the time limit of 0.5 s "
            "and was stopped."
        ]
    assert "(timeout)" in result.log_path.read_text()
    marker = task.output_dir / ".fake-started"
    if marker.is_file():
        assert is_gone(int(marker.read_text()))


def test_task_missing_java_is_not_retryable(webin_settings, tmp_path):
    """Failure to launch Java is FAILED with a clear message."""
    settings = replace(webin_settings, java=str(tmp_path / "no" / "java"))
    task = WebinCliTask(
        settings,
        Mode.VALIDATE,
        alias="s1",
        manifest=tmp_path / "m.txt",
        input_dir=tmp_path,
        output_dir=tmp_path / "out",
        log_path=tmp_path / "s1.log",
    )
    result = task.run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.environment is Environment.TEST
    assert "Could not start Java" in result.errors[0]
    assert "Could not start Java" in result.log_path.read_text()


def test_task_bad_java_mem_fails_cleanly(fake_webin, webin_settings, tmp_path):
    """A bad --java-mem gives FAILED instead of an exception."""
    settings = replace(webin_settings, java_mem="huge")
    result = make_task(fake_webin, settings, tmp_path, "s1").run()
    assert result.status is Status.FAILED
    assert "Java memory" in result.errors[0]
    assert result.log_path is None
    assert result.environment is Environment.TEST


def test_task_unwritable_output_dir_fails_cleanly(
    fake_webin, webin_settings, tmp_path
):
    """An output dir that cannot be created gives FAILED."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    task.output_dir.parent.mkdir(parents=True)
    task.output_dir.write_text("a file, not a directory")
    result = task.run()
    assert result.status is Status.FAILED
    assert result.errors[0].startswith("Could not run Webin-CLI")
    assert fake_webin.invocations() == []


def test_task_unexpected_error_never_leaves_jvm_running(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """If supervising fails unexpectedly the child is still killed."""
    fake_webin.set_scenarios({"s1": "hang"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")

    def broken_wait(self, proc, reader, start):
        fake_webin.wait_started(task.output_dir)
        raise RuntimeError("boom")

    monkeypatch.setattr(WebinCliTask, "_wait", broken_wait)
    with pytest.raises(RuntimeError, match="boom"):
        task.run()
    pid = int((task.output_dir / ".fake-started").read_text())
    assert is_gone(pid)


def test_task_replaced_webin_cli_report_is_read_from_start(
    fake_webin, webin_settings, tmp_path
):
    """If webin-cli.report shrank (was replaced) it is read in full."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1")
    task.output_dir.mkdir(parents=True)
    (task.output_dir / "webin-cli.report").write_text(
        "2025-01-01T00:00:00 ERROR: stale\n" * 50
    )
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "exit",
                "code": 3,
                "files": {"../../webin-cli.report": "ERROR: rewritten\n"},
            }
        }
    )
    result = task.run()
    assert result.errors == ["rewritten"]


def test_task_account_set_on_every_result(
    fake_webin, webin_settings, tmp_path
):
    """Every result names the Webin account, never the password."""
    fake_webin.set_scenarios({"s1": "user_error", "s2": "ok"})
    results = [
        make_task(fake_webin, webin_settings, tmp_path, "s1").run(),
        make_task(fake_webin, webin_settings, tmp_path / "b", "s2").run(),
        make_task(
            fake_webin,
            replace(webin_settings, java_mem="bad"),
            tmp_path / "c",
            "s2",
        ).run(),
    ]
    cancelled = make_task(fake_webin, webin_settings, tmp_path / "d", "s2")
    cancelled.cancel()
    results.append(cancelled.run())
    assert [r.status for r in results] == [
        Status.FAILED,
        Status.VALIDATED,
        Status.FAILED,
        Status.CANCELLED,
    ]
    assert {r.account for r in results} == {fake_webin.username}
    assert all(r.warnings == [] for r in results)


def _cancel_when_started(fake_webin, task):
    thread, box = run_in_thread(task)
    fake_webin.wait_started(task.output_dir)
    marker = task.output_dir / "reads" / "s1" / "submit" / "receipt.xml"
    fake_webin.wait_for_file(marker)
    task.cancel()
    thread.join(10)
    return box[0]


def test_task_cancelled_after_receipt_is_submitted(
    fake_webin, webin_settings, tmp_path
):
    """A submit stopped after ENA accepted it reports its accessions."""
    fake_webin.set_scenarios({"s1": "receipt_then_hang"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = _cancel_when_started(fake_webin, task)
    assert result.status is Status.SUBMITTED
    assert result.accessions["run"] == "ERR0000001"
    receipt = task.output_dir / "reads" / "s1" / "submit" / "receipt.xml"
    assert (
        f"Webin-CLI was cancelled, but this attempt's receipt ({receipt}) "
        "shows ENA accepted the submission; the accessions come from it."
    ) in result.notes
    assert result.errors == []
    assert fake_webin.invocations()[0]["killed"] is True


def test_task_timed_out_after_receipt_is_submitted(
    fake_webin, webin_settings, tmp_path, monkeypatch
):
    """A submit that timed out after ENA accepted it is SUBMITTED."""
    fake_webin.set_scenarios({"s1": "receipt_then_hang"})
    settings = replace(webin_settings, timeout=0.2)
    task = make_task(fake_webin, settings, tmp_path, "s1", Mode.SUBMIT)
    real_wait = WebinCliTask._wait
    receipt = task.output_dir / "reads" / "s1" / "submit" / "receipt.xml"

    def wait_for_receipt_first(self, proc, reader, start):
        # make the timeout fire only once the receipt exists
        fake_webin.wait_for_file(receipt)
        return real_wait(self, proc, reader, start)

    monkeypatch.setattr(WebinCliTask, "_wait", wait_for_receipt_first)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions["submission"] == "ERA0000001"
    assert any("timed out and was stopped" in n for n in result.notes)


def test_task_failure_after_accepted_receipt_is_submitted(
    fake_webin, webin_settings, tmp_path
):
    """A non-zero exit after a success receipt still counts as submitted."""
    receipt = (
        '<RECEIPT success="true"><RUN accession="ERR77"/>'
        '<SUBMISSION accession="ERA77"/></RECEIPT>'
    )
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "exit",
                "code": 1,
                "files": {"submit/receipt.xml": receipt},
            }
        }
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions == {"run": "ERR77", "submission": "ERA77"}
    assert any("exited with code 1" in n for n in result.notes)


def test_task_cancelled_submit_without_receipt_warns(
    fake_webin, webin_settings, tmp_path
):
    """A stopped submit with no receipt carries the unknown-state warning."""
    fake_webin.set_scenarios({"s1": "hang"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    thread, box = run_in_thread(task)
    fake_webin.wait_started(task.output_dir)
    task.cancel()
    thread.join(10)
    [result] = box
    assert result.status is Status.CANCELLED
    assert result.warnings == [task._unknown_warning()]
    assert "Submission state unknown for row 7 ('s1')" in result.warnings[0]


def test_task_timed_out_submit_without_receipt_warns(
    fake_webin, webin_settings, tmp_path
):
    """A timed-out submit with no receipt carries the warning; validate not."""
    fake_webin.set_scenarios({"*": "hang"})
    settings = replace(webin_settings, timeout=0.3)
    submit = make_task(fake_webin, settings, tmp_path, "s1", Mode.SUBMIT)
    validate = make_task(fake_webin, settings, tmp_path / "v", "s1")
    assert submit.run().warnings == [submit._unknown_warning()]
    assert validate.run().warnings == []


def test_task_recovery_after_cancel_then_resubmit(
    fake_webin, webin_settings, tmp_path
):
    """Cancel after acceptance, then a resubmit recovers the accessions."""
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "receipt_then_hang",
                "accessions": {"experiment": "ERX5", "run": "ERR5"},
            }
        }
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    first = _cancel_when_started(fake_webin, task)
    assert first.status is Status.SUBMITTED
    fake_webin.set_scenarios({"s1": "ok"})
    second = make_task(
        fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT
    ).run()
    assert second.status is Status.SUBMITTED
    assert second.accessions == {"experiment": "ERX5", "run": "ERR5"}
    assert "recovered from the earlier receipt" in second.warnings[0]


def test_task_recovery_uses_newest_receipt(
    fake_webin, webin_settings, tmp_path
):
    """Recovery picks the newest set-aside receipt, even within a second."""
    for i in (1, 2):
        fake_webin.set_scenarios(
            {
                "s1": {
                    "outcome": "ok",
                    "ignore_submit_json": True,
                    "accessions": {"run": f"ERR{i}", "submission": f"ERA{i}"},
                }
            }
        )
        result = make_task(
            fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT
        ).run()
        assert result.accessions["run"] == f"ERR{i}"
    fake_webin.set_scenarios({"s1": "ok"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions == {"run": "ERR2", "submission": "ERA2"}
    folders = sorted(
        p.name for p in (task.output_dir / "previous-attempts").iterdir()
    )
    assert [f.split("-")[0] for f in folders] == ["000001", "000002"]
    assert folders[1] in result.warnings[0]


def _plant_previous(task, folder, row_dir, receipt, sidecar=None):
    submit = task.output_dir / "previous-attempts" / folder / "reads"
    submit = submit / row_dir / "submit"
    submit.mkdir(parents=True)
    (submit / "receipt.xml").write_text(receipt)
    if sidecar is not None:
        (submit / "receipt.bulk-webincli.json").write_text(sidecar)


GOOD_RECEIPT = (
    '<RECEIPT success="true"><RUN accession="ERR42"/>'
    '<SUBMISSION accession="ERA42"/></RECEIPT>'
)


def test_task_recovery_ignores_other_rows_and_bad_receipts(
    fake_webin, webin_settings, tmp_path
):
    """Only this row's successful receipts with accessions are used."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    _plant_previous(task, "000009-x", "other", GOOD_RECEIPT)
    _plant_previous(
        task, "000008-x", "s1", GOOD_RECEIPT.replace('"true"', '"false"')
    )
    _plant_previous(task, "000007-x", "s1", '<RECEIPT success="true"/>')
    _plant_previous(task, "notanattempt", "s1", GOOD_RECEIPT)
    fake_webin.set_scenarios({"s1": "already_submitted"})
    result = task.run()
    assert result.status is Status.FAILED
    assert result.accessions == {}


def test_task_recovery_finds_older_valid_receipt(
    fake_webin, webin_settings, tmp_path
):
    """Newer unusable receipts are skipped in favour of an older good one."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    _plant_previous(task, "000001-x", "s1", GOOD_RECEIPT)
    _plant_previous(task, "000002-x", "s1", "<RECEIPT garbled")
    fake_webin.set_scenarios({"s1": "already_submitted"})
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions == {"run": "ERR42", "submission": "ERA42"}
    assert "000001-x" in result.warnings[0]


@pytest.mark.parametrize(
    "sidecar",
    [
        '{"environment": "production", "account": "Webin-00000"}',
        '{"environment": "test", "account": "Webin-99999"}',
    ],
)
def test_task_recovery_ignores_other_service_or_account(
    fake_webin, webin_settings, tmp_path, sidecar
):
    """A receipt recorded for another service or account is never used."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    _plant_previous(task, "000001-x", "s1", GOOD_RECEIPT, sidecar)
    fake_webin.set_scenarios({"s1": "already_submitted"})
    assert task.run().status is Status.FAILED


def test_task_recovery_accepts_matching_sidecar(
    fake_webin, webin_settings, tmp_path
):
    """A receipt whose sidecar matches service and account is used."""
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    _plant_previous(
        task,
        "000001-x",
        "s1",
        GOOD_RECEIPT,
        '{"environment": "test", "account": "Webin-00000"}',
    )
    fake_webin.set_scenarios({"s1": "already_submitted"})
    assert task.run().accessions == {"run": "ERR42", "submission": "ERA42"}


def test_task_production_never_recovers_test_receipt(
    fake_webin, webin_settings, tmp_path
):
    """A production run ignores a receipt that says it is a TEST one."""
    settings = replace(webin_settings, environment=Environment.PRODUCTION)
    task = make_task(fake_webin, settings, tmp_path, "s1", Mode.SUBMIT)
    _plant_previous(task, "000001-x", "s1", RECEIPT)
    fake_webin.set_scenarios({"s1": "already_submitted"})
    result = task.run()
    assert result.status is Status.FAILED
    assert "https://www.ebi.ac.uk/ena/submit/webin/" in result.errors[0]
    plain = make_task(fake_webin, settings, tmp_path / "p", "s1", Mode.SUBMIT)
    _plant_previous(plain, "000001-x", "s1", GOOD_RECEIPT)
    assert plain.run().status is Status.SUBMITTED


def test_task_sidecar_records_service_and_moves_with_receipt(
    fake_webin, webin_settings, tmp_path
):
    """Each attempt's receipt gets a sidecar that is set aside with it."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "ok", "ignore_submit_json": True}}
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    task.run()
    sidecar = task.output_dir / "reads/s1/submit/receipt.bulk-webincli.json"
    data = json.loads(sidecar.read_text())
    assert data["environment"] == "test"
    assert data["account"] == fake_webin.username
    assert fake_webin.password not in sidecar.read_text()
    task.run()
    moved = list((task.output_dir / "previous-attempts").rglob(sidecar.name))
    assert len(moved) == 1


def test_task_pass_fds_are_inherited_and_others_closed(
    fake_webin, webin_settings, tmp_path
):
    """Only the fds in pass_fds reach Webin-CLI; others stay closed."""
    handle = (tmp_path / "f").open("w")
    passed = os.dup2(handle.fileno(), 251)
    other = os.dup2(handle.fileno(), 252)  # inheritable but not passed
    try:
        assert os.get_inheritable(other)
        fake_webin.set_scenarios(
            {"s1": {"outcome": "ok", "report_fds": [251, 252]}}
        )
        settings = replace(webin_settings, pass_fds=(passed,))
        result = make_task(fake_webin, settings, tmp_path, "s1").run()
        assert result.status is Status.VALIDATED
        [call] = fake_webin.invocations()
        assert call["open_fds"] == {"251": True, "252": False}
    finally:
        os.close(passed)
        os.close(other)
        handle.close()


def test_task_pass_fds_keeps_lock_held_by_running_jvm(
    fake_webin, webin_settings, tmp_path
):
    """An inherited flock stays held while the JVM runs, then is freed."""
    import fcntl

    lock_path = tmp_path / "out.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    fake_webin.set_scenarios({"s1": "hang"})
    settings = replace(webin_settings, pass_fds=(fd,))
    task = make_task(fake_webin, settings, tmp_path, "s1")
    thread, box = run_in_thread(task)
    fake_webin.wait_started(task.output_dir)
    os.close(fd)  # the tool "dies": only the JVM still holds the lock
    probe = os.open(lock_path, os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        task.cancel()
        thread.join(10)
        assert box[0].status is Status.CANCELLED
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(probe)
