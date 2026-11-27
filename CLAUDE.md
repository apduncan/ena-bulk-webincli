# CLAUDE.md

Guidance for AI agents (and people) working on ena-bulk-webincli. Workflow
details for humans are in [CONTRIBUTING.md](CONTRIBUTING.md); user
documentation is in [README.md](README.md).

## Safety rules (read first)

This tool submits data to a public archive. Mistakes can create permanent
records or leak a user's password. These rules are not negotiable:

- **Never contact ENA/EBI** (anything under `ebi.ac.uk`) from tests, scripts
  or agent sessions, by any means. Never run the real Webin-CLI jar with
  `-validate` or `-submit`. Only `-help`, `-version` and `-fields` may be run
  against the real jar, and only with networking disabled, e.g.:
  ```
  docker run --rm --network none -v <jar dir>:/jar:ro eclipse-temurin:17-jre java -jar /jar/webin-cli-11.0.0.jar -version
  ```
  Real `validate`/`submit` runs are done only by the user.
- **The password never appears in argv, logs, reports, results, exception
  messages or `repr`.** It reaches Webin-CLI only through the child's
  `WEBIN_PASSWORD` environment variable (`-passwordEnv=WEBIN_PASSWORD`).
  `Credentials.password` is `repr=False`; the backend redacts its own log
  and messages. Tests grep for the dummy password to prove this; keep them.
- **A row is reported `SUBMITTED` only on fresh positive evidence** from
  this attempt: a `receipt.xml` with `success="true"` (or accessions), or
  Webin-CLI's accession / "completed successfully" lines on stdout. Exit
  code 0 alone is not enough; anything ambiguous is `FAILED` with an
  "outcome is unknown" message that sends the user to the Webin portal.
  Never weaken this, and never let a TEST result count for PRODUCTION.
- **No `shell=True`.** Subprocesses get an argument list built by this
  package (ruff's S603 is ignored for that reason; S602/S604 are not).
- Tests run with sockets disabled (`pytest-socket`); keep it that way.

## Project

`bulk-webincli` validates and submits many sequencing read sets to the
European Nucleotide Archive (ENA). Users are biologists and
bioinformaticians with a spreadsheet (one row per read set) and FASTQ, BAM
or CRAM files, on a laptop or an HPC cluster. For each row the tool writes a
Webin-CLI manifest and runs ENA's Webin-CLI jar (pinned to 11.0.0, Java 17+)
as a subprocess, several rows at once, then writes `report.md` and
`results.tsv`. Study and sample registration is out of scope (users do it
beforehand); the architecture leaves room for it (see below). This is a fork
of `nadimm-rahman/ena-bulk-webincli`, rewritten as a uv-managed package.

Domain terms used throughout the code:
- **Webin account**: the user's ENA submission account (`Webin-12345`),
  read from `WEBIN_USERNAME` / `WEBIN_PASSWORD` or prompted for
  (`config.Credentials`).
- **Service / environment**: ENA's TEST service (practice; discarded within
  a day) or PRODUCTION service (permanent accessions);
  `config.Environment`. Results, logs and Webin-CLI output are always kept
  per service.
- **Mode**: `validate` (Webin-CLI `-validate`, nothing submitted) or
  `submit` (`-submit`); `config.Mode`.
- **Sheet**: the user's `.tsv`/`.txt`/`.csv`/`.xlsx` spreadsheet; one data
  row per read set. Row numbers are as shown in a spreadsheet program
  (header is row 1).
- **Manifest**: the `FIELD<TAB>value` text file Webin-CLI reads for one
  submission (`NAME`, `STUDY`, `SAMPLE`, `INSTRUMENT`, ..., one `FASTQ` line
  per file, or `BAM` / `CRAM`).
- **Context**: Webin-CLI's object type (`-context=reads`). Only `reads` is
  supported.
- **Study / sample accession**: references to objects already registered
  with ENA (`PRJEB...`/`ERP...`, `SAMEA...`/`ERS...`); manifest `STUDY` and
  `SAMPLE`. Treated as references (`ReadRow.study`/`.sample`) so a future
  resolver can map aliases to accessions.
- **Experiment / run / submission accession**: what ENA assigns on submit
  (`ERX...`, `ERR...`, `ERA...`), read from `receipt.xml` or stdout and
  stored in `TaskResult.accessions` keyed by lower-case kind.
- **Name / alias**: the manifest `NAME` (`experiment_name` column); unique
  per sheet and the key of a row in results. **Safe name**
  (`reads.manifest.safe_name`): the name as Webin-CLI's
  `getSafeOutputDir` turns it into a folder name (characters outside
  `[A-Za-z0-9._-]` become `_`, runs of `_` collapse, leading and trailing
  `_` are dropped), used for this tool's file and folder names too.
- **Preflight**: offline checks of the whole sheet before anything is sent
  (columns, required fields, unique names, files exist / readable /
  non-empty / right signature, no file used twice). Failures are
  `PREFLIGHT_FAILED` and never sent.
- **Task / TaskResult / Status**: the generic unit of work run by the
  engine, its outcome, and `VALIDATED`, `SUBMITTED`, `FAILED`,
  `PREFLIGHT_FAILED`, `SKIPPED`, `CANCELLED`.
- **Ledger**: `results.tsv`, the cumulative machine-readable record of
  outcomes, one line per object per service; it decides which rows are
  already done. A `SUBMITTED` line is never replaced except by a fresh
  `SUBMITTED` for the same object and service.
- **Report**: `report.md`, the human-readable summary of a run.
- **Receipt**: ENA's `receipt.xml`, written by Webin-CLI after a submit.
- **"Nothing to submit"**: Webin-CLI's own per-folder memory
  (`submit.json` in its output dir) refusing to send the same bundle twice;
  reported as `FAILED`, never as `SUBMITTED`.

## Commands
```
uv sync                                   # install env from uv.lock
uv run pytest                             # all tests (sockets disabled)
uv run pytest -m "not slow" -n auto       # the short suite, in parallel
uv run pytest --cov                       # tests with coverage (CI floor in pyproject.toml)
uv run ruff check --fix . && uv run ruff format .
uv run bulk-webincli --help               # the CLI (check and synth are offline)
uv add <pkg> / uv add --group dev <pkg>   # dependencies (never edit uv.lock by hand)
```
Before declaring a change done, run `uv run ruff check .`,
`uv run ruff format --check .` and `uv run pytest`. All must pass.

Never run `bulk-webincli validate` or `submit` against the real jar. To
exercise them by hand, use the fake Webin-CLI (next section).

## Layout and architecture
- `src/ena_bulk_webincli/__init__.py`: `__version__`, read from the
  installed package metadata.
- `src/ena_bulk_webincli/cli.py`: the typer app. Parses options, checks the
  setup (Java, jar, credentials), handles signals, maps outcomes to exit
  codes. Thin: no business logic.
- `src/ena_bulk_webincli/console.py`: everything shown on the terminal
  (rich): run header, live per-row lines, summary, prompts, errors. The only
  module that prints.
- `src/ena_bulk_webincli/config.py`: `Credentials`, `Environment`, `Mode`,
  shared by every backend.
- `src/ena_bulk_webincli/core/`: generic machinery; knows nothing about
  reads or Webin-CLI.
  - `table.py`: read `.tsv`/`.txt`/`.csv`/`.xlsx` into rows with sheet row
    numbers.
  - `task.py`: `Task` protocol, `TaskResult`, `Status`.
  - `engine.py`: run tasks in a thread pool (`--jobs`), retry retryable
    failures, cancel cleanly on Ctrl-C.
  - `ledger.py`: read/write `results.tsv`; decide what counts as done.
  - `report.py`: render `report.md` from `TaskResult`s, grouped by object
    type.
- `src/ena_bulk_webincli/reads/`: the reads object type.
  - `model.py`: `ReadRow`, sheet column mapping (`known_columns()`), per-row
    validation.
  - `manifest.py`: `ReadRow` to manifest text; `safe_name`.
  - `preflight.py`: whole-sheet and file-system checks.
  - `task.py`: `ReadTask`, the `Task` that runs one row via the backend.
  - `workflow.py`: `prepare` (read, check, write manifests), `plan_run`
    (decide each row), `execute` (run, write ledger and report); output
    layout; resource warnings.
- `src/ena_bulk_webincli/backends/webin_cli.py`: pinned version and
  checksum, jar resolution (`--jar`, `WEBIN_CLI_JAR`, cache) and
  `fetch_jar`, Java version check, argv building, running Webin-CLI
  (no shell, own process group, redacted log, cancel/timeout), and turning
  exit code, `receipt.xml` and `*.report` files into a `TaskResult`.
- `src/ena_bulk_webincli/synth.py`: synthetic 16S amplicon FASTQ and a
  matching sheet, for benchmarks and tests.
- `tests/`: mirrors the package (`tests/core/`, `tests/reads/`,
  `tests/backends/`, `tests/test_cli.py`, ...); `conftest.py` and
  `fake_java.py` provide the fake Webin-CLI.

Dependency direction: `cli` -> `console`, `reads.workflow` -> `reads.*`,
`backends.*`, `core.*` -> `config`. **`core/` must not import `reads/` or
`backends/`**, and backends must not import `reads/`. `core/` only sees the
`Task` protocol and `TaskResult` (accessions are a generic mapping, results
carry an `object_type`), so `results.tsv` and `report.md` work for any
object type unchanged.

The recurring pattern is a plain function pipeline driven by a thin CLI:
`cli.validate` -> `workflow.prepare` -> `workflow.plan_run` ->
`workflow.execute` -> `core.engine.run_tasks` -> `ReadTask.run` ->
`WebinCliTask.run`, with `console.Ui` drawing the results.
`reads/workflow.py` is the best example of current conventions to copy.

Adding a new object type (e.g. study or sample registration through the
Webin REST service, planned but not built): add a sibling package
(`samples/`, `studies/`) with its own row model, preflight and `Task`, and a
new `backends/webin_rest.py` beside `webin_cli.py` using the same
`Credentials` and `Environment`. `core/` stays untouched and results appear
in the same ledger and report. Registration would arrive as a new CLI
command (e.g. `register`); the reads commands stay as they are. Do not add
placeholder modules for this.

### The fake Webin-CLI

No test runs Java. `tests/fake_java.py` is a Python script that behaves like
`java -version` (OpenJDK 17) and like Webin-CLI 11.0.0 for
`java -jar <jar> ...`: same options, same output layout
(`<outputDir>/reads/<safe name>/{validate,process,submit}`,
`<outputDir>/webin-cli.report`, `submit/receipt.xml`), same exit codes
(0 ok, 1 internal, 2 user, 3 validation), logback noise on stdout, and the
same `submit.json` memory that makes a repeat submit print "Nothing to
submit". It exits 99 if the password is passed with `-password` or
`-passwordFile`.

The `fake_webin` fixture (`tests/conftest.py`) writes a `java` launcher
script that execs the fake, a dummy jar, and sets:
- `FAKE_WEBIN_SCENARIOS`: a JSON file `{NAME: scenario, "*": default}`
  choosing what the fake does per manifest `NAME`; set it with
  `fake_webin.set_scenarios(...)`. Outcomes: `ok`, `validation_error`,
  `user_error`, `system_error`, `flaky`, `already_submitted`, `hang`,
  `finish_on_term`, `leak_password`, `exit`, with options such as `sleep`,
  `accessions`, `receipt`, `errors`, `message` (full list in the
  `fake_java.py` docstring).
- `FAKE_WEBIN_LOG`: JSON-lines record of every invocation (argv, start/end
  times, exit code, whether the password was in argv or the environment);
  read it with `fake_webin.invocations()`.
- `FAKE_WEBIN_STATE`: counters for `flaky`.
- `FAKE_WEBIN_SECRET`: the dummy password, to check it arrives only via the
  environment.

Pass `fake_webin.java` as `WebinCliSettings.java` (or use the
`webin_settings` fixture: TEST service, dummy account). CLI tests put the
launcher's folder first on `PATH` and set `WEBIN_CLI_JAR`,
`WEBIN_USERNAME` and `WEBIN_PASSWORD`. The autouse `_isolate_environment`
fixture points `XDG_CACHE_HOME` at a temporary folder and unsets the real
credentials and `WEBIN_CLI_JAR`.

To try the CLI by hand outside pytest, do the same: a folder with an
executable `java` script containing
`exec python3 /path/to/tests/fake_java.py "$@"` first on `PATH`,
`WEBIN_CLI_JAR` pointing at any existing file, dummy `WEBIN_USERNAME` /
`WEBIN_PASSWORD`, and the `FAKE_WEBIN_*` variables above.

## Code style
ruff enforces formatting and linting (`pyproject.toml`). The formatter
output is authoritative. Enabled rule sets: `E`, `W` (pycodestyle, PEP 8),
`F` (pyflakes), `I` (isort), `N` (pep8-naming), `D` (pydocstyle, Google
convention), `UP` (pyupgrade), `B` (bugbear), `SIM`, `S` (bandit, `S603`
ignored), `PTH` (pathlib). `tests/` is exempt from `D` and `S`. Beyond what
ruff checks:

- **Python 3.12** only (`requires-python = ">=3.12"`, `target-version =
  "py312"`, `.python-version`). Use 3.12 syntax freely (`type` aliases, PEP
  695 generics, `StrEnum`).
- **uv** manages the environment and dependencies; **ruff** formats and
  lints; **pytest** runs the tests.
- **Layout**: PEP 8, **79-character lines**, double quotes, 4-space
  indentation. Two blank lines between top-level definitions.
- **Imports**: absolute only (`from ena_bulk_webincli.core.task import
  ...`), never relative. Use `pathlib` for paths.
- **Type hints** on every function argument and return value, including
  `-> None`. Use built-in generics and `|` unions (`list[str]`,
  `Path | None`), not `typing.List` or `Optional`.
- **Docstrings**: **Google style**, on every module, class and function,
  public and private (ruff only enforces public ones; the code base has
  them everywhere). The summary is one line ending with a period, on the
  same line as the opening `"""`. Use `Args:`, `Returns:`, `Raises:`,
  `Yields:`, `Attributes:`; don't repeat types, they are in the hints.
  Module-level constants get a docstring on the line after them.
- **Naming**: `snake_case` functions and variables, `CapWords` classes,
  `UPPER_SNAKE` constants. Private helpers use one leading underscore.
- **Data**: prefer frozen dataclasses and `StrEnum`s for values passed
  between modules.
- **Output**: only `console.py` writes to the terminal. Other modules
  return values or raise; no `print`, no `logging`.
- **Errors**: raise a specific exception with a message that tells the user
  what to do next (`SetupError`, `WebinCliError`, `TableError`,
  `LedgerError`, `ValueError`). Use `raise ... from exc` / `from None` when
  re-raising. Expected per-row failures are results (`Status.FAILED`), not
  exceptions; `Task.run` must not raise for them.
- **Subprocesses**: argument lists only, never `shell=True`; capture output;
  check the return code.
- **Standard library first.** Runtime dependencies are `typer`, `rich` and
  `openpyxl`; ask before adding another.
- **Comments**: sparse, full-line, explaining why. No commented-out code.

## Tests
- pytest functions (no classes) in files mirroring the package
  (`tests/core/test_engine.py` for `core/engine.py`), named
  `test_<unit>_<behaviour>`, each with a one-line docstring stating the
  expected behaviour and real assertions.
- Fixtures use `@pytest.fixture`. Prefer small in-memory data. Write outputs
  to `tmp_path`. Never hard-code absolute or machine-specific paths.
- Use the `fake_webin` / `webin_settings` fixtures for anything that runs
  Webin-CLI (see above). Use distinctive dummy credentials and assert the
  password is absent from argv, logs and results.
- `addopts` includes `--disable-socket --allow-unix-socket`
  (`pytest-socket`): any network access fails the test. `--strict-markers`
  is on.
- Mark tests taking more than about 2 seconds `@pytest.mark.slow` (the only
  registered marker): realistic-size `synth`, timing-based concurrency
  tests, anything needing Java or Docker. Unmarked tests must run anywhere,
  quickly.
- The short suite runs in parallel with pytest-xdist
  (`uv run pytest -m "not slow" -x -q --no-cov -n auto`, about 5 s; this is
  the pre-commit hook). Tests must therefore be independent of each other
  and of execution order. CI runs the full suite with coverage
  (`fail_under` in `pyproject.toml`).

## Git and releases
- Commit messages and PR titles use Conventional Commits
  (`feat(scope): ...`, `fix: ...`, `test: ...`, `docs: ...`,
  `refactor: ...`, `perf: ...`, `build: ...`, `ci: ...`, `chore: ...`,
  `revert: ...`). Use `!` for breaking changes. A `commit-msg` hook and the
  PR-title workflow enforce this.
- Work on a branch, never directly on `master`. PRs are squash merged; the
  PR title becomes the commit on `master`.
- Don't change the version in `pyproject.toml`, `uv.lock`,
  `ena-bulk-webincli.def`, `CHANGELOG.md` or
  `.release-please-manifest.json`; release-please manages them.
- **Bumping the pinned Webin-CLI** (one PR, all together):
  `WEBIN_CLI_VERSION` and `WEBIN_CLI_SHA256` in
  `src/ena_bulk_webincli/backends/webin_cli.py`, and `ARG WEBIN_CLI_VERSION`
  and `ARG WEBIN_CLI_SHA256` in `Dockerfile`. Nothing checks that the Python
  constants and the Dockerfile agree, so check by hand. Then update
  `VERSION` in `tests/fake_java.py` and the tests that hard-code the
  version or jar file name (`grep -rn 11.0.0 tests`), and re-check the
  "Webin-CLI facts" in the `backends/webin_cli.py` module docstring against
  the new jar's `-help` (offline, as above). CI's Docker smoke test checks
  that the image's jar reports the Dockerfile version.
