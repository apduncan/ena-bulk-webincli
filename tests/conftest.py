"""Shared fixtures, including the fake Webin-CLI used by the whole suite.

No test ever runs real Java or contacts ENA. Instead:

* ``fake_webin`` gives a :class:`FakeWebin` whose ``.java`` is an
  executable standing in for ``java``. It runs ``tests/fake_java.py``,
  which behaves like ``java -version`` and like Webin-CLI 11.0.0 for
  ``java -jar <jar> ...`` (same options, same output directory layout,
  same exit codes). What it does for each manifest is chosen by the
  manifest ``NAME`` through :meth:`FakeWebin.set_scenarios`. Every
  invocation is recorded and can be inspected with
  :meth:`FakeWebin.invocations`. See the module docstring of
  ``tests/fake_java.py`` for the full list of outcomes and options.
* ``webin_settings`` builds a ``WebinCliSettings`` for the fake (TEST
  environment, dummy account with password ``FAKE_PASSWORD``).
* ``_isolate_environment`` (autouse) makes sure no test can see the
  developer's real jar cache or Webin credentials.

Typical use::

    def test_something(fake_webin, webin_settings, tmp_path):
        fake_webin.set_scenarios(
            {
                "sample1": "ok",
                "sample2": {"outcome": "validation_error", "sleep": 0.2},
                "*": "ok",  # default for any other NAME
            }
        )
        manifest = fake_webin.write_manifest(tmp_path, "sample1")
        ...  # run a WebinCliTask / the engine / the CLI with the fake
        calls = fake_webin.invocations()
        assert not any(c["password_in_argv"] for c in calls)

Each invocation record (one dict per call to the fake with ``-jar``)
holds: ``argv`` (list, without the program name), ``jvm_options``
(e.g. ``["-Xmx1g"]``), ``jar``, ``pid``, ``name`` (manifest NAME or
None), ``outcome``, ``start`` and ``end`` (``time.time()`` floats),
``exit_code``, ``password_env_var`` (the ``-passwordEnv`` value),
``password_in_env`` (that variable was set), ``password_env_matches``
(it held ``FAKE_PASSWORD``), ``password_in_argv`` (the password
appeared anywhere in argv), ``killed`` (present and true if it was
stopped by SIGTERM), ``count`` (``flaky`` only: this run's number),
``open_fds`` (only with the ``report_fds`` option).
Processes killed with SIGKILL write no record.

Like the real jar, a successful submit records the manifest's checksum
in ``<outputDir>/submit.json``; submitting the same manifest again into
the same output directory prints "Nothing to submit..." and exits 0
(which ``WebinCliTask`` reports as FAILED). Use a fresh output
directory per run, or the scenario option ``ignore_submit_json``.
"""

import json
import os
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import typer.rich_utils

from ena_bulk_webincli.backends.webin_cli import WebinCliSettings
from ena_bulk_webincli.config import Credentials, Environment

FAKE_JAVA_SCRIPT = Path(__file__).with_name("fake_java.py")
FAKE_USERNAME = "Webin-00000"
FAKE_PASSWORD = "s3cr3t-PASSWORD-xyz"  # deliberately easy to grep for


@pytest.fixture(autouse=True)
def _isolate_environment(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hide the real jar cache, credentials and CI colours from tests."""
    cache = tmp_path_factory.mktemp("xdg-cache")
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    for name in ("WEBIN_CLI_JAR", "WEBIN_USERNAME", "WEBIN_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    # typer forces coloured help and errors on GitHub Actions (decided
    # when it is imported), which would look like escape sequences
    # leaking from a sheet or from Webin-CLI.
    for name in ("GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(typer.rich_utils, "FORCE_TERMINAL", None)


@dataclass
class FakeWebin:
    """Handle on the fake ``java``/Webin-CLI for one test.

    Attributes:
        root: Directory holding everything below.
        java: Path (as str) of the fake ``java`` executable; pass it as
            ``WebinCliSettings.java``.
        jar: A dummy jar file (the fake only checks that it exists).
        scenarios_path: JSON file read by the fake on every call.
        invocations_path: JSON-lines file the fake appends to.
        state_dir: Where ``flaky`` keeps its per-NAME counters.
        username: Dummy Webin user name.
        password: Dummy password (``FAKE_PASSWORD``); search logs and
            results for it to prove it never leaks.
    """

    root: Path
    java: str
    jar: Path
    scenarios_path: Path
    invocations_path: Path
    state_dir: Path
    username: str = FAKE_USERNAME
    password: str = field(default=FAKE_PASSWORD, repr=False)

    def set_scenarios(self, scenarios: dict[str, Any]) -> None:
        """Choose what the fake does for each manifest NAME.

        Args:
            scenarios: ``{NAME: outcome-or-dict}``; key ``"*"`` is the
                default for unlisted names (``"ok"`` if absent). E.g.
                ``{"a": "ok", "b": {"outcome": "flaky", "fail_times":
                2}, "c": {"outcome": "ok", "sleep": 0.3}}``.
        """
        self.scenarios_path.write_text(json.dumps(scenarios))

    def invocations(self) -> list[dict[str, Any]]:
        """Return one record per finished call, in completion order."""
        if not self.invocations_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.invocations_path.read_text().splitlines()
            if line.strip()
        ]

    def write_manifest(
        self, directory: Path, name: str, **fields: str
    ) -> Path:
        """Write a minimal valid reads manifest called ``<name>.txt``.

        Any ``/`` in ``name`` becomes ``_`` in the file name only.

        Args:
            directory: Where to write it (created if needed).
            name: The manifest NAME, which selects the scenario.
            **fields: Extra or overriding FIELD=value pairs.

        Returns:
            Path of the manifest.
        """
        values = {
            "STUDY": "PRJEB00000",
            "SAMPLE": "ERS0000000",
            "NAME": name,
            "INSTRUMENT": "Illumina MiSeq",
            "LIBRARY_SOURCE": "METAGENOMIC",
            "LIBRARY_SELECTION": "PCR",
            "LIBRARY_STRATEGY": "AMPLICON",
            "FASTQ": f"{name}_1.fastq.gz",
            **fields,
        }
        directory.mkdir(parents=True, exist_ok=True)
        # "/" cannot be part of a file name; the NAME inside is unchanged
        path = directory / f"{name.replace('/', '_')}.txt"
        path.write_text("".join(f"{k}\t{v}\n" for k, v in values.items()))
        return path

    @staticmethod
    def wait_for_file(path: Path, timeout: float = 10.0) -> str:
        """Wait until a file the fake writes atomically exists.

        Returns:
            Its contents.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.is_file():
                return path.read_text()
            time.sleep(0.01)
        raise TimeoutError(f"{path} did not appear")

    def wait_started(self, output_dir: Path, timeout: float = 10.0) -> int:
        """Wait until the fake has started acting in ``output_dir``.

        The fake writes ``<output_dir>/.fake-started`` (holding its pid)
        once its SIGTERM handling is in place, so cancel tests can wait
        for it instead of sleeping.

        Returns:
            The pid of the fake process.
        """
        return int(self.wait_for_file(output_dir / ".fake-started", timeout))


@pytest.fixture
def fake_webin(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> FakeWebin:
    """Install the fake Webin-CLI and return a handle on it."""
    root = tmp_path_factory.mktemp("fake-webin")
    java = root / "bin" / "java"
    java.parent.mkdir()
    # A shell launcher avoids shebang length limits and spaces in paths;
    # exec keeps the pid, so killing it kills the fake itself.
    java.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_JAVA_SCRIPT}" "$@"\n'
    )
    java.chmod(java.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    jar = root / "webin-cli-11.0.0.jar"
    jar.write_bytes(b"PK\x03\x04 not really a jar")
    fake = FakeWebin(
        root=root,
        java=str(java),
        jar=jar,
        scenarios_path=root / "scenarios.json",
        invocations_path=root / "invocations.jsonl",
        state_dir=root / "state",
    )
    monkeypatch.setenv("FAKE_WEBIN_SCENARIOS", str(fake.scenarios_path))
    monkeypatch.setenv("FAKE_WEBIN_LOG", str(fake.invocations_path))
    monkeypatch.setenv("FAKE_WEBIN_STATE", str(fake.state_dir))
    monkeypatch.setenv("FAKE_WEBIN_SECRET", FAKE_PASSWORD)
    for name in ("FAKE_JAVA_VERSION", "FAKE_JAVA_BROKEN"):
        monkeypatch.delenv(name, raising=False)
    assert os.access(java, os.X_OK)
    return fake


@pytest.fixture
def webin_credentials() -> Credentials:
    """Dummy Webin credentials with a distinctive password."""
    return Credentials(username=FAKE_USERNAME, password=FAKE_PASSWORD)


@pytest.fixture
def webin_settings(
    fake_webin: FakeWebin, webin_credentials: Credentials
) -> WebinCliSettings:
    """Settings that run the fake Webin-CLI against the TEST service."""
    return WebinCliSettings(
        jar=fake_webin.jar,
        credentials=webin_credentials,
        environment=Environment.TEST,
        java=fake_webin.java,
        java_mem="256m",
    )
