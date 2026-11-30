"""A fake ``java`` that pretends to run Webin-CLI 11.0.0.

Tests never run real Java or contact ENA. Instead, the ``fake_webin``
fixture in ``tests/conftest.py`` writes a tiny launcher called ``java``
that execs this script, and passes it as ``WebinCliSettings.java``.

Behaviour
---------
``java -version``
    Prints an OpenJDK 17 banner to stderr (like real Java). Set
    ``FAKE_JAVA_VERSION`` (e.g. ``1.8.0_292``) to pretend to be another
    version, or ``FAKE_JAVA_BROKEN=1`` to print garbage.

``java [-Xmx..] -jar <jar> -version``
    Prints logback noise and ``11.0.0``.

``java [-Xmx..] -jar <jar> -context=reads -manifest=... -submit ...``
    Parses the options like Webin-CLI (``-opt=value`` or ``-opt value``),
    reads the manifest ``NAME``, prints logback noise, creates
    ``<outputDir>/reads/<safe name>/{validate,process,submit}`` and
    ``<outputDir>/webin-cli.report``, then acts out the scenario chosen
    for that NAME (see below). Exits 99 if ``-password`` or
    ``-passwordFile`` is used, and 2 if the password variable named by
    ``-passwordEnv`` is missing.

Environment variables read (all set by the fixture)
---------------------------------------------------
``FAKE_WEBIN_SCENARIOS``
    JSON file ``{NAME: scenario, "*": default scenario}``. A scenario
    is either an outcome string or a dict ``{"outcome": ..., ...}``.
    Missing file or name means ``"ok"``.
``FAKE_WEBIN_LOG``
    JSON-lines file; one line is appended per invocation.
``FAKE_WEBIN_STATE``
    Directory for counters (``flaky``).
``FAKE_WEBIN_SECRET``
    The expected password, to check it is in the environment and not
    in argv.

Outcomes
--------
``ok``                 exit 0; validate prints the success message;
                       submit writes ``submit/receipt.xml``, prints
                       accession lines and records the manifest's
                       checksum in ``<outputDir>/submit.json`` like the
                       real jar, so submitting the same manifest again
                       into the same output dir prints "Nothing to
                       submit..." and exits 0 (unless
                       ``ignore_submit_json``). Options: ``receipt``
                       (bool, default true), ``garbled_receipt``
                       (bool), ``receipt_success`` (false: receipt
                       says success="false" with an ERROR, still exit
                       0), ``stdout_accessions`` (bool, default true),
                       ``stdout_completed`` (print only the "completed
                       successfully" line), ``accessions`` (dict kind
                       -> accession).
``validation_error``   exit 3; ``validate/*.report`` holds ``ERROR:``
                       lines from ``errors`` (list of str).
``user_error``         exit 2; ``ERROR: <message>`` on stdout.
``system_error``       exit 1; ``ERROR: <message>`` on stdout.
``flaky``              exit 1 for the first ``fail_times`` (default 1)
                       runs of this NAME, then behaves like ``ok``.
``already_submitted``  exit 0, prints "Nothing to submit..." only.
``hang``               sleeps until killed (records the kill on
                       SIGTERM unless ``ignore_term`` is true; with
                       ``spawn_child`` it starts a sleeping grandchild
                       and writes its pid to ``<outputDir>/child.pid``).
``finish_on_term``     like ``hang``, but on SIGTERM it completes like
                       ``ok`` (receipt, accession lines) and exits 0:
                       a submission that finished as the cancel came.
``receipt_then_hang``  completes like ``ok`` (receipt with success="true",
                       accession lines, submit.json updated) and then
                       hangs until killed: ENA accepted the submission
                       but Webin-CLI was stopped before exiting.
``leak_password``      prints the password (plain, URL-quoted, inside
                       a base64 ``user:password`` header and, with
                       ``leak_encoding``, as raw bytes in that
                       encoding) to stdout, into ``webin-cli.report``
                       and a validation report, then exits 3.
``exit``               prints ``stdout`` lines and exits with ``code``.

Options valid for every outcome: ``sleep`` (seconds before acting),
``stdout`` (extra lines printed first), ``stderr`` (text printed to
stderr), ``exit`` (override the exit code at the end), ``spam_kb``
(print that many KiB of output first), ``linger_child`` (seconds: start
a grandchild that keeps stdout open that long after the fake exits; it
writes its pid to ``<outputDir>/linger.pid`` and, with
``linger_ignore_term``, ignores SIGTERM), ``files`` (``{path relative to
the run dir: content}`` written first, e.g. ``validate/x.report``),
``report_errors`` (messages appended to ``webin-cli.report`` as ERROR
lines), ``report_fds`` (list of fd numbers; the invocation record gets
``open_fds``: ``{"<fd>": is_open}``).

The fake writes ``<outputDir>/.fake-started`` (its pid) atomically once
its SIGTERM handling is installed; ``FakeWebin.wait_started`` waits for
it. Run directories use Webin-CLI's exact NAME sanitising rule.
"""

import base64
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

VERSION = "11.0.0"
FLAGS = {
    "ascp",
    "fields",
    "help",
    "sampleUpdate",
    "submit",
    "test",
    "validate",
    "validateFiles",
    "version",
}
VALUED = {
    "centerName",
    "context",
    "inputDir",
    "manifest",
    "outputDir",
    "password",
    "passwordEnv",
    "passwordFile",
    "userName",
}
NOISE = [
    "17:12:43,650 |-INFO in ch.qos.logback.classic.LoggerContext[default]"
    " - This is logback-classic version 1.5.6",
    "17:12:43,652 |-INFO in ch.qos.logback.classic.util.ContextInitializer"
    "@1c2c22f3 - No custom configurators were discovered as a service.",
]

_record: dict = {}


def out(line: str = "") -> None:
    """Print one stdout line immediately."""
    print(line, flush=True)


def write_atomic(path: Path, text: str) -> None:
    """Write a small file so readers never see it half written."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def fd_is_open(fd: int) -> bool:
    """Whether a file descriptor number is open in this process."""
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def safe_name(name: str) -> str:
    """Webin-CLI's getSafeOutputDir rule."""
    safe = re.sub(r"[^a-zA-Z0-9\-_.]", "_", name)
    safe = re.sub(r"_+", "_", safe)
    safe = re.sub(r"^_+(?=[^_])", "", safe)
    return re.sub(r"(?<=[^_])_+$", "", safe)


SLEEPER = """
import os, signal, sys, time
if sys.argv[3] == "1":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
tmp = sys.argv[2] + ".tmp"
with open(tmp, "w") as handle:
    handle.write(str(os.getpid()))
os.replace(tmp, sys.argv[2])
time.sleep(float(sys.argv[1]))
"""


def spawn_sleeper(
    seconds: float, pid_file: Path, ignore_term: bool = False
) -> subprocess.Popen:
    """Start a grandchild that inherits stdout and just sleeps.

    The grandchild writes its own pid to ``pid_file`` (atomically) once
    its signal handling is set up.
    """
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            SLEEPER,
            str(seconds),
            str(pid_file),
            "1" if ignore_term else "0",
        ]
    )


def append_invocation(**extra: object) -> None:
    """Append this invocation's record to the invocations log."""
    path = os.environ.get("FAKE_WEBIN_LOG")
    if not path or _record.get("written"):
        return
    _record["written"] = True
    record = {k: v for k, v in _record.items() if k != "written"}
    record.update(extra)
    record.setdefault("end", time.time())
    data = (json.dumps(record) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def finish(code: int, **extra: object) -> None:
    """Record the invocation and exit."""
    append_invocation(exit_code=code, **extra)
    sys.exit(code)


def on_term(signum: int, frame: object) -> None:
    """Record that we were terminated, then exit like a killed JVM."""
    finish(128 + signum, killed=True)


def java_version() -> None:
    """Act like ``java -version``."""
    if os.environ.get("FAKE_JAVA_BROKEN"):
        print("this is not java", file=sys.stderr)
        sys.exit(0)
    version = os.environ.get("FAKE_JAVA_VERSION", "17.0.9")
    print(
        f'openjdk version "{version}" 2023-10-17\n'
        "OpenJDK Runtime Environment (build 17.0.9+9)\n"
        "OpenJDK 64-Bit Server VM (build 17.0.9+9, mixed mode)",
        file=sys.stderr,
    )
    sys.exit(0)


def parse_options(args: list[str]) -> tuple[dict, list[str]]:
    """Parse Webin-CLI options; return (options, unknown)."""
    options: dict = {}
    unknown = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        name, eq, value = arg.lstrip("-").partition("=")
        if not arg.startswith("-"):
            unknown.append(arg)
        elif name in FLAGS and not eq:
            options[name] = True
        elif name in VALUED:
            if not eq:
                value = args[i] if i < len(args) else ""
                i += 1
            options[name] = value
        else:
            unknown.append(arg)
    return options, unknown


def read_manifest(path: Path) -> dict[str, str]:
    """Read a FIELD<TAB>value manifest (first value of each field)."""
    fields: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("\t")
        if key.strip():
            fields.setdefault(key.strip().upper(), value.strip())
    return fields


def load_scenario(name: str) -> dict:
    """Return the scenario dict for a manifest NAME."""
    path = os.environ.get("FAKE_WEBIN_SCENARIOS")
    table = {}
    if path and Path(path).is_file():
        table = json.loads(Path(path).read_text(encoding="utf-8"))
    scenario = table.get(name, table.get("*", "ok"))
    if isinstance(scenario, str):
        scenario = {"outcome": scenario}
    return scenario


def bump_counter(name: str) -> int:
    """Increment and return the per-NAME run counter."""
    state = Path(os.environ.get("FAKE_WEBIN_STATE", "."))
    state.mkdir(parents=True, exist_ok=True)
    counter = state / (re.sub(r"[^\w.-]", "_", name) + ".count")
    count = int(counter.read_text()) + 1 if counter.is_file() else 1
    counter.write_text(str(count))
    return count


def log_report(output_dir: Path, level: str, message: str) -> None:
    """Append a line to <outputDir>/webin-cli.report."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    with (output_dir / "webin-cli.report").open("a") as handle:
        handle.write(f"{stamp} {level}: {message}\n")


def write_receipt(
    path: Path, accessions: dict, garbled: bool, success: bool = True
) -> None:
    """Write an ENA-style receipt.xml."""
    if garbled:
        path.write_text("<RECEIPT success='true'><EXPERIMENT")
        return
    if not success:
        path.write_text(
            '<RECEIPT success="false"><MESSAGES>'
            "<ERROR>The object being added already exists</ERROR>"
            "<INFO>Submission has been rolled back.</INFO>"
            "</MESSAGES><ACTIONS>ADD</ACTIONS></RECEIPT>\n"
        )
        return
    body = "".join(
        f'    <{kind.upper()} accession="{acc}" alias="x" status="PRIVATE"/>\n'
        for kind, acc in accessions.items()
    )
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<RECEIPT receiptDate="2026-01-01T00:00:00.000Z" '
        'submissionFile="submission.xml" success="true">\n'
        f"{body}"
        "    <MESSAGES>\n"
        "        <INFO>This submission is a TEST submission and will be "
        "discarded within 24 hours</INFO>\n"
        "    </MESSAGES>\n"
        "    <ACTIONS>ADD</ACTIONS>\n"
        "</RECEIPT>\n"
    )


def act_ok(opts: dict, sc: dict, run_dir: Path, output_dir: Path) -> int:
    """Successful validation or submission."""
    (run_dir / "validate" / "manifest.report").write_text("")
    if not opts.get("submit"):
        log_report(output_dir, "INFO", "Submission(s) validated successfully.")
        out("INFO : Submission(s) validated successfully.")
        return 0
    # Like the real jar: <outputDir>/submit.json remembers what was
    # submitted from this folder, and a repeat submits nothing.
    status_file = output_dir / "submit.json"
    submitted = (
        json.loads(status_file.read_text()) if status_file.is_file() else []
    )
    checksum = hashlib.sha256(Path(opts["manifest"]).read_bytes()).hexdigest()
    if checksum in submitted and not sc.get("ignore_submit_json"):
        out(
            "INFO : Nothing to submit. Submission(s) may have already "
            "been sent."
        )
        return 0
    accessions = sc.get(
        "accessions",
        {
            "experiment": "ERX0000001",
            "run": "ERR0000001",
            "submission": "ERA0000001",
        },
    )
    success = sc.get("receipt_success", True)
    if sc.get("receipt", True):
        write_receipt(
            run_dir / "submit" / "receipt.xml",
            accessions,
            sc.get("garbled_receipt", False),
            success,
        )
    if not success:
        return 0
    status_file.write_text(json.dumps([*submitted, checksum]))
    if sc.get("stdout_completed"):
        out("INFO : The submission has been completed successfully.")
    if sc.get("stdout_accessions", True):
        for kind in ("experiment", "run"):
            if kind in accessions:
                out(
                    "INFO : The submission has been completed successfully."
                    f" The following {kind} accession was assigned to the"
                    f" submission: {accessions[kind]}"
                )
    log_report(output_dir, "INFO", "The submission has been completed.")
    return 0


def main() -> None:
    """Entry point."""
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if args == ["-version"]:
        java_version()
    jvm = []
    while args and args[0] != "-jar":
        jvm.append(args.pop(0))
    if len(args) < 2:
        print(
            "Usage: java [options] -jar <jarfile> [args...]", file=sys.stderr
        )
        sys.exit(1)
    jar = Path(args[1])
    opts, unknown = parse_options(args[2:])

    env_var = opts.get("passwordEnv")
    secret = os.environ.get("FAKE_WEBIN_SECRET") or (
        os.environ.get(env_var, "") if env_var else ""
    )
    _record.update(
        argv=sys.argv[1:],
        jvm_options=jvm,
        jar=str(jar),
        pid=os.getpid(),
        start=time.time(),
        password_env_var=env_var,
        password_in_env=bool(env_var and os.environ.get(env_var)),
        password_env_matches=bool(
            env_var and secret and os.environ.get(env_var) == secret
        ),
        password_in_argv=bool(secret) and any(secret in a for a in sys.argv),
        name=None,
        outcome=None,
    )

    if not jar.is_file():
        print(f"Error: Unable to access jarfile {jar}", file=sys.stderr)
        finish(1)
    for line in NOISE:
        out(line)
    if "password" in opts or "passwordFile" in opts:
        print(
            "FAKE WEBIN-CLI: password given on the command line!",
            file=sys.stderr,
        )
        finish(99)
    if opts.get("version"):
        out(VERSION)
        finish(0)
    if unknown:
        out(f"ERROR: Unknown options: {unknown}")
        finish(2)
    missing = [o for o in ("context", "manifest", "userName") if o not in opts]
    if missing or not (opts.get("validate") or opts.get("submit")):
        out(f"ERROR: Missing options: {missing or '-validate/-submit'}")
        finish(2)
    if not env_var or not os.environ.get(env_var):
        out(
            "ERROR: Missing password (use -password, -passwordEnv or "
            "-passwordFile)"
        )
        finish(2)

    manifest = Path(opts["manifest"])
    if not manifest.is_file():
        out(f"ERROR: Manifest file not found: {manifest}")
        finish(2)
    name = read_manifest(manifest).get("NAME", "")
    _record["name"] = name
    scenario = load_scenario(name)
    outcome = scenario.get("outcome", "ok")
    _record["outcome"] = outcome

    output_dir = Path(opts.get("outputDir", "."))
    run_dir = output_dir / opts["context"] / safe_name(name)
    for sub in ("validate", "process", "submit"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    log_report(output_dir, "INFO", f"Manifest: {manifest}")

    if scenario.get("ignore_term"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    elif outcome == "finish_on_term":

        def complete_on_term(signum: int, frame: object) -> None:
            finish(act_ok(opts, scenario, run_dir, output_dir), killed=True)

        signal.signal(signal.SIGTERM, complete_on_term)
    else:
        signal.signal(signal.SIGTERM, on_term)
    # Lets tests wait until signal handling is in place.
    write_atomic(output_dir / ".fake-started", str(os.getpid()))

    if scenario.get("report_fds"):
        _record["open_fds"] = {
            str(fd): fd_is_open(int(fd)) for fd in scenario["report_fds"]
        }
    if scenario.get("linger_child"):
        spawn_sleeper(
            float(scenario["linger_child"]),
            output_dir / "linger.pid",
            bool(scenario.get("linger_ignore_term")),
        )
    for rel, content in scenario.get("files", {}).items():
        (run_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (run_dir / rel).write_text(content)
    for message in scenario.get("report_errors", []):
        log_report(output_dir, "ERROR", message)
    if scenario.get("spam_kb"):
        line = "INFO : " + "x" * 120
        for _ in range(int(scenario["spam_kb"]) * 1024 // len(line) + 1):
            out(line)
    for line in scenario.get("stdout", []):
        out(line)
    if scenario.get("stderr"):
        print(scenario["stderr"], file=sys.stderr, flush=True)
    if scenario.get("sleep"):
        time.sleep(float(scenario["sleep"]))

    if outcome == "flaky":
        count = bump_counter(name)
        _record["count"] = count
        outcome = (
            "system_error" if count <= scenario.get("fail_times", 1) else "ok"
        )

    if outcome == "ok":
        code = act_ok(opts, scenario, run_dir, output_dir)
    elif outcome == "validation_error":
        errors = scenario.get(
            "errors", ["Invalid quality score in read 1 [line: 4]"]
        )
        report = run_dir / "validate" / "reads_1.fastq.gz.report"
        report.write_text(
            "".join(f"ERROR: {e}\n" for e in errors) + "INFO : Some info\n"
        )
        (run_dir / "validate" / "manifest.report").write_text("")
        log_report(output_dir, "ERROR", "Submission validation failed.")
        out(
            "ERROR: Submission validation failed because of a user error. "
            f"Please check report file or directory for errors: "
            f"{run_dir / 'validate'}"
        )
        code = 3
    elif outcome == "user_error":
        msg = scenario.get("message", "Invalid username or password.")
        out(f"ERROR: {msg}")
        code = 2
    elif outcome == "system_error":
        msg = scenario.get("message", "A server error occurred.")
        out(f"ERROR: {msg}")
        code = 1
    elif outcome == "already_submitted":
        out(
            "INFO : Nothing to submit. Submission(s) may have already "
            "been sent."
        )
        code = 0
    elif outcome == "receipt_then_hang":
        act_ok(opts, scenario, run_dir, output_dir)
        out("INFO : Receipt written; now pretending to hang")
        while True:
            time.sleep(0.05)
    elif outcome in ("hang", "finish_on_term"):
        if scenario.get("spawn_child"):
            spawn_sleeper(600, output_dir / "child.pid")
        out("INFO : Uploading files (pretending to hang)")
        while True:
            time.sleep(0.05)
    elif outcome == "leak_password":
        pw = os.environ.get(env_var, "")
        user = opts["userName"]
        basic = base64.b64encode(f"{user}:{pw}".encode()).decode()
        out(f"DEBUG Authorization: Basic {basic}")
        out(f"DEBUG url: https://example.invalid/?p={urllib.parse.quote(pw)}")
        if scenario.get("leak_encoding"):
            raw = pw.encode(scenario["leak_encoding"])
            sys.stdout.buffer.write(b"DEBUG raw: " + raw + b"\n")
            sys.stdout.flush()
        out(f"DEBUG environment: {env_var}={pw}")
        out(f"ERROR: Authentication failed for password {pw}")
        log_report(output_dir, "ERROR", f"login failed with {pw}")
        (run_dir / "validate" / "manifest.report").write_text(
            f"ERROR: password {pw} rejected\n"
        )
        code = 3
    elif outcome == "exit":
        code = int(scenario.get("code", 0))
    else:
        out(f"ERROR: fake_java: unknown outcome {outcome!r}")
        code = 98
    finish(int(scenario.get("exit", code)))


if __name__ == "__main__":
    main()
