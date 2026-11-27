"""Tests for the Webin-CLI backend, run against the fake ``java``."""

import hashlib
import io
import itertools
import os
import threading
import time
import urllib.error
from dataclasses import replace
from pathlib import Path

import pytest

from ena_bulk_webincli.backends import webin_cli
from ena_bulk_webincli.backends.webin_cli import (
    JAR_ENV,
    MIN_JAVA,
    WEBIN_CLI_SHA256,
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
) -> WebinCliTask:
    """Build a task for manifest NAME ``name`` with its own dirs."""
    safe = name.replace("/", "_").replace(" ", "_")
    manifest = fake_webin.write_manifest(tmp_path / "manifests", name)
    manifest = manifest.rename(manifest.with_name(f"{safe}.txt"))
    return WebinCliTask(
        settings,
        mode,
        alias=name if alias is None else alias,
        manifest=manifest,
        input_dir=tmp_path / "data",
        output_dir=tmp_path / "webin" / safe,
        log_path=tmp_path / "logs" / f"{safe}.log",
        row=row,
    )


def assert_no_password(result: TaskResult, password: str) -> None:
    """Fail if the password is anywhere in the result or its log."""
    assert password not in repr(result)
    for message in [*result.errors, *result.notes]:
        assert password not in message
    if result.log_path is not None and result.log_path.exists():
        assert password not in result.log_path.read_text()


def is_gone(pid: int, timeout: float = 3.0) -> bool:
    """Whether a process has exited (zombies count as gone)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        try:
            if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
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


# ---------------------------------------------------------------------------
# jar location
# ---------------------------------------------------------------------------


def test_jar_url_points_at_github_release():
    """The jar URL is the pinned GitHub release asset."""
    assert jar_url() == (
        f"{GITHUB_PREFIX}{WEBIN_CLI_VERSION}/webin-cli-{WEBIN_CLI_VERSION}.jar"
    )
    assert jar_url("9.1.2").endswith("/9.1.2/webin-cli-9.1.2.jar")


@pytest.mark.parametrize("bad", ["latest", "11.0", "../11.0.0", "1.2.3/x"])
def test_jar_url_rejects_odd_versions(bad):
    """Only X.Y.Z versions can be turned into a URL."""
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


def _put_cached_jar() -> Path:
    cached = cache_dir() / f"webin-cli-{WEBIN_CLI_VERSION}.jar"
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"cached")
    return cached


def test_resolve_jar_prefers_explicit_path(tmp_path, monkeypatch):
    """--jar wins over WEBIN_CLI_JAR and the cache."""
    explicit = tmp_path / "explicit.jar"
    explicit.write_bytes(b"x")
    env_jar = tmp_path / "env.jar"
    env_jar.write_bytes(b"x")
    monkeypatch.setenv(JAR_ENV, str(env_jar))
    _put_cached_jar()
    assert resolve_jar(explicit) == explicit


def test_resolve_jar_uses_env_before_cache(tmp_path, monkeypatch):
    """WEBIN_CLI_JAR wins over the cache."""
    env_jar = tmp_path / "env.jar"
    env_jar.write_bytes(b"x")
    monkeypatch.setenv(JAR_ENV, str(env_jar))
    _put_cached_jar()
    assert resolve_jar() == env_jar


def test_resolve_jar_uses_cache_last():
    """The fetch-jar cache is used when nothing else is given."""
    cached = _put_cached_jar()
    assert resolve_jar() == cached


def test_resolve_jar_missing_explicit_is_an_error(tmp_path):
    """A wrong --jar never falls through to the cache."""
    _put_cached_jar()
    with pytest.raises(WebinCliError, match="--jar"):
        resolve_jar(tmp_path / "nope.jar")


def test_resolve_jar_missing_env_is_an_error(tmp_path, monkeypatch):
    """A wrong WEBIN_CLI_JAR never falls through to the cache."""
    _put_cached_jar()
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

    def __init__(self, data: bytes, url: str, length: str | None):
        super().__init__(data)
        self._url = url
        self.headers = {} if length is None else {"Content-Length": length}

    def geturl(self) -> str:
        return self._url


class FakeOpener:
    """Records requested URLs and serves fixed bytes."""

    def __init__(self, data=b"jar-bytes" * 1000, final_url=None, length=True):
        self.data = data
        self.final_url = final_url
        self.length = length
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        length = str(len(self.data)) if self.length is True else self.length
        return FakeResponse(self.data, self.final_url or url, length)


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


def test_fetch_jar_network_error_is_reported(tmp_path):
    """Network errors become a WebinCliError and leave no temp file."""

    def opener(url, timeout):
        raise urllib.error.URLError("no route to host")

    with pytest.raises(WebinCliError, match="Could not download"):
        fetch_jar(tmp_path, opener=opener)
    assert list(tmp_path.iterdir()) == []


def test_fetch_jar_refuses_non_https_redirect(jar_bytes, tmp_path):
    """A redirect to plain HTTP is refused."""
    opener = FakeOpener(jar_bytes, final_url="http://evil.example/x.jar")
    with pytest.raises(WebinCliError, match="non-HTTPS"):
        fetch_jar(tmp_path, opener=opener)
    assert list(tmp_path.iterdir()) == []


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


def test_fetch_jar_pinned_checksum_is_the_real_one():
    """The pinned checksum matches the verified 11.0.0 release."""
    assert WEBIN_CLI_SHA256 == (
        "2202cd76cda299c05ee831811c210c574f2fe7f53b28a2824ff2c3532aea48b8"
    )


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


def test_jar_version_returns_last_meaningful_line(fake_webin):
    """The version line is returned and logback noise is skipped."""
    assert jar_version(fake_webin.jar, java=fake_webin.java) == "11.0.0"


def test_jar_version_none_when_jar_missing(fake_webin, tmp_path):
    """A missing jar gives None rather than an exception."""
    assert jar_version(tmp_path / "x.jar", java=fake_webin.java) is None


def test_jar_version_none_when_java_missing(tmp_path):
    """A missing java gives None rather than an exception."""
    assert jar_version(tmp_path / "x.jar", java=str(tmp_path / "j")) is None


def test_jar_version_none_when_no_output(tmp_path):
    """A jar that prints nothing gives None."""
    java = tmp_path / "java"
    java.write_text("#!/bin/sh\nexit 0\n")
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


@pytest.mark.parametrize("mem", ["1 g", "-1g", "1g -Dx=y", "lots"])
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
    "content", [None, "", "<RECEIPT><RUN", "not xml at all"]
)
def test_parse_receipt_tolerates_missing_or_garbled(tmp_path, content):
    """A missing or broken receipt gives empty results, never raises."""
    path = tmp_path / "receipt.xml"
    if content is not None:
        path.write_text(content)
    assert parse_receipt(path) == ({}, [], [])


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("sample_1", "sample_1"),
        ("my sample/1", "my_sample_1"),
        ("a.b-c_d", "a.b-c_d"),
        ("ü:x*", "__x_"),
    ],
)
def test_safe_name_matches_webin_cli_rule(name, safe):
    """Unsafe characters become underscores like in Webin-CLI."""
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


# ---------------------------------------------------------------------------
# WebinCliTask outcomes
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
    assert result.duration > 0
    assert result.log_path == tmp_path / "logs" / "s1.log"
    log = result.log_path.read_text()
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
    assert call["jvm_options"] == ["-Xmx256m"]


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


def test_task_submit_without_any_accession_adds_note(
    fake_webin, webin_settings, tmp_path
):
    """Success without accessions stays SUBMITTED but says so."""
    fake_webin.set_scenarios(
        {"s1": {"outcome": "ok", "receipt": False, "stdout_accessions": False}}
    )
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions == {}
    assert any("no accession" in n for n in result.notes)


def test_task_already_submitted_is_a_note(
    fake_webin, webin_settings, tmp_path
):
    """'Nothing to submit' becomes a note on a SUBMITTED result."""
    fake_webin.set_scenarios({"s1": "already_submitted"})
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert (
        "Nothing to submit. Submission(s) may have already been sent."
        in result.notes
    )


def test_task_receipt_found_when_alias_differs(
    fake_webin, webin_settings, tmp_path
):
    """The receipt is found even if alias and NAME directory differ."""
    task = make_task(
        fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT, alias="x"
    )
    fake_webin.set_scenarios({"s1": {"outcome": "ok"}})
    result = task.run()
    assert result.accessions["submission"] == "ERA0000001"


def test_task_unsafe_name_uses_webin_cli_directory(
    fake_webin, webin_settings, tmp_path
):
    """A NAME with spaces maps to Webin-CLI's sanitised directory."""
    fake_webin.set_scenarios({"my sample 1": "ok"})
    task = make_task(
        fake_webin, webin_settings, tmp_path, "my sample 1", Mode.SUBMIT
    )
    result = task.run()
    assert result.status is Status.SUBMITTED
    assert result.accessions["submission"] == "ERA0000001"
    receipt = task.output_dir / "reads" / "my_sample_1" / "submit"
    assert (receipt / "receipt.xml").is_file()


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
    task = make_task(fake_webin, webin_settings, tmp_path, "s1", Mode.SUBMIT)
    run_dir = task.output_dir / "reads" / "s1"
    (run_dir / "validate").mkdir(parents=True)
    (run_dir / "submit").mkdir(parents=True)
    (run_dir / "validate" / "a.report").write_text(
        "INFO : ok\nERROR: from report a\n"
    )
    (run_dir / "validate" / "b.report").write_text("ERROR: from report b\n")
    (run_dir / "submit" / "receipt.xml").write_text(
        "<RECEIPT success='false'><MESSAGES><ERROR>from receipt</ERROR>"
        "<INFO>receipt info</INFO></MESSAGES></RECEIPT>"
    )
    fake_webin.set_scenarios(
        {
            "s1": {
                "outcome": "exit",
                "code": 2,
                "stdout": ["ERROR: from stdout", "ERROR: from report a"],
            }
        }
    )
    result = task.run()
    assert result.errors == [
        "from report a",
        "from report b",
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


@pytest.mark.parametrize(
    ("code", "mode", "status", "retryable"),
    [
        (0, Mode.VALIDATE, Status.VALIDATED, False),
        (0, Mode.SUBMIT, Status.SUBMITTED, False),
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


def test_task_user_error(fake_webin, webin_settings, tmp_path):
    """Exit 2 is FAILED and not retryable."""
    fake_webin.set_scenarios({"s1": "user_error"})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    assert result.status is Status.FAILED
    assert result.retryable is False
    assert result.errors == ["Invalid username or password."]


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
    """A password echoed by the child is redacted everywhere."""
    fake_webin.set_scenarios({"s1": "leak_password"})
    result = make_task(fake_webin, webin_settings, tmp_path, "s1").run()
    log = result.log_path.read_text()
    assert "WEBIN_PASSWORD=********" in log
    assert fake_webin.password not in log
    assert "password ******** rejected" in result.errors
    assert any("********" in e for e in result.errors[1:])
    assert_no_password(result, fake_webin.password)


def test_fake_java_refuses_password_on_command_line(fake_webin, tmp_path):
    """The fake itself fails loudly if given -password=."""
    import subprocess

    manifest = fake_webin.write_manifest(tmp_path, "s1")
    proc = subprocess.run(
        [
            fake_webin.java,
            "-jar",
            str(fake_webin.jar),
            "-context=reads",
            f"-manifest={manifest}",
            "-userName=u",
            "-password",
            fake_webin.password,
            "-validate",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 99
    [call] = fake_webin.invocations()
    assert call["password_in_argv"] is True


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
    child_pid_file = task.output_dir / "child.pid"
    deadline = time.monotonic() + 5
    while not child_pid_file.is_file() and time.monotonic() < deadline:
        time.sleep(0.01)
    child = int(child_pid_file.read_text())
    task.cancel()
    task.cancel()  # idempotent
    thread.join(10)
    assert not thread.is_alive()
    [result] = box
    assert result.status is Status.CANCELLED
    assert result.attempts == 1
    assert is_gone(pid)
    assert is_gone(child)
    [call] = fake_webin.invocations()
    assert call["killed"] is True
    assert_no_password(result, fake_webin.password)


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


def test_task_timeout_is_retryable_failure(
    fake_webin, webin_settings, tmp_path
):
    """A run exceeding the timeout is stopped and FAILED, retryable."""
    fake_webin.set_scenarios({"s1": "hang"})
    settings = replace(webin_settings, timeout=0.5)
    task = make_task(fake_webin, settings, tmp_path, "s1")
    start = time.monotonic()
    result = task.run()
    assert time.monotonic() - start < 5
    assert result.status is Status.FAILED
    assert result.retryable is True
    assert result.errors == [
        "Webin-CLI did not finish within 0.5 s and was stopped."
    ]
    assert "(timeout)" in result.log_path.read_text()
    [call] = fake_webin.invocations()
    assert is_gone(call["pid"])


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
    assert "Could not start Java" in result.errors[0]
    assert "Could not start Java" in result.log_path.read_text()


def test_task_bad_java_mem_fails_cleanly(fake_webin, webin_settings, tmp_path):
    """A bad --java-mem gives FAILED instead of an exception."""
    settings = replace(webin_settings, java_mem="huge")
    result = make_task(fake_webin, settings, tmp_path, "s1").run()
    assert result.status is Status.FAILED
    assert "Java memory" in result.errors[0]
    assert result.log_path is None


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
