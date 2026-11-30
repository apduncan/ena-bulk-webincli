# CLAUDE.md

Guidance for AI agents (and people) working on ena-bulk-webincli. Workflow
details for humans are in [CONTRIBUTING.md](CONTRIBUTING.md); user docs
are [README.md](README.md) and [docs/reference.md](docs/reference.md).

## Safety rules (read first)

The tool submits data to a public archive with the user's password.

- **Never contact ENA/EBI** (anything under `ebi.ac.uk`) from tests,
  scripts or agent sessions. Never run the real Webin-CLI jar with
  `-validate` or `-submit`; only `-help`, `-version` or `-fields`, with
  networking off:
  ```
  docker run --rm --network none -v <jar dir>:/jar:ro eclipse-temurin:17-jre java -jar /jar/webin-cli-11.0.0.jar -version
  ```
- **The password never appears in argv, logs, reports, results,
  exceptions or `repr`.** Webin-CLI gets it only through the child's
  `WEBIN_PASSWORD` variable (`-passwordEnv=WEBIN_PASSWORD`);
  `Credentials.password` is `repr=False`; the backend redacts its own log
  and messages. Webin-CLI's files under `webin/` are not rewritten (there is
  no redaction pass over them), so the password must never reach Webin-CLI
  any other way. Tests grep for the dummy password; keep them.
- **`SUBMITTED` only on positive evidence**: this attempt's `receipt.xml`
  with `success="true"` (or accessions, even if Webin-CLI was then stopped
  or failed), Webin-CLI's accession / "completed successfully" lines, or,
  on "Nothing to submit", an earlier receipt for the same service, account
  and alias recovered from `previous-attempts/` (reported with a warning),
  or, when ENA refuses a PRODUCTION submit because the experiment "already
  exists", a public run of that experiment with exactly the row's files
  (MD5), study and sample (`backends/ena_portal.py`; reported with a "NOT
  SUBMITTED BY THIS RUN" warning; never for TEST).
  Exit code 0 alone is not enough; anything ambiguous is `FAILED` or
  `CANCELLED` with a "Submission state unknown" warning and a non-zero
  exit code.
- **Never lose or downgrade a submission record.** In `results.tsv` a
  `SUBMITTED` line is replaced only by a fresh `SUBMITTED` for the same
  object and service; a submitted row is never sent again; a TEST result
  never counts for PRODUCTION. Webin-CLI folders are per service and per
  row (`webin/<service>/<safe name>/`): its `submit.json` must never let a
  TEST submission hide a PRODUCTION one, or one row affect another.
- **No `shell=True`.** Subprocesses get argument lists (S603 is ignored in
  ruff for that reason only).
- Tests run with sockets disabled (`pytest-socket`); keep it that way.

## Project

`bulk-webincli` validates and submits many read sets to ENA for
biologists with a spreadsheet (one row per read set) on a laptop or HPC
cluster. Per row it writes a manifest and runs the pinned Webin-CLI jar
(11.0.0, Java 17+) as a subprocess, several rows at once, then merges the
outcomes into `results.tsv` and writes `report.md`. Fork of
`nadimm-rahman/ena-bulk-webincli`; study/sample registration is planned.

Domain terms:
- **Webin account** (`config.Credentials`); **service** TEST (discarded
  within a day) or PRODUCTION (permanent), `config.Environment`; **mode**
  `validate`/`submit`, `config.Mode`.
- **Sheet / row**: the user's spreadsheet; spreadsheet row numbers;
  unparsable rows are `row N`. **Manifest**: Webin-CLI's `FIELD<TAB>value`
  input for one row. **Context**: Webin-CLI object type; only `reads`.
- **Study / sample accessions** (`PRJEB`, `SAMEA`/`ERS`) are existing
  registrations, treated as references; **experiment / run / submission
  accessions** (`ERX`, `ERR`, `ERA`) are assigned on submit.
- **Name / alias**: manifest `NAME` (`experiment_name`); **safe name**:
  `reads.manifest.safe_name`, Webin-CLI's `getSafeOutputDir` rule.
- **Preflight**: offline whole-sheet checks. **Task / TaskResult /
  Status**: generic unit of work and outcome; `TaskResult.warnings` are
  must-see messages, not stored.
- **Ledger**: `results.tsv`, cumulative, one line per `(object_type, alias,
  environment)`; decides what is done; `SKIPPED` results are not written.
- **Fingerprint**: `<manifest digest>:<data digest>`; data = each file's
  size and first and last MiB (no paths, no mtimes, so moving or mounting
  elsewhere is not a change). A changed validated row is validated again;
  a changed submitted row is not re-sent but warned about.
- **Record checks**: the ledger has an `account` column; a run refuses
  (exit 2) on a submitted line without service, conflicting accessions
  for one row, another account's record, or (for `submit`) a new record
  while a sibling folder records the same names (`--new-record` overrides).
- **Lock**: `flock` on `<out>/.lock` (one run, `check` too, per folder),
  passed to the JVMs via `WebinCliSettings.pass_fds` so leftover Webin-CLI
  processes keep it; where `flock` is unsupported, warn and carry on.
- **"Nothing to submit"**: Webin-CLI's own `submit.json` refusing a
  repeat from its folder; reported as `FAILED`.

## Commands
```
uv sync                                   # install env from uv.lock
uv run pytest                             # all tests (sockets disabled)
uv run pytest -m "not slow" -n auto       # short suite, parallel (~7 s)
uv run pytest --cov                       # with coverage (CI floor in pyproject.toml)
uv run ruff check --fix . && uv run ruff format .
uv add <pkg> / uv add --group dev <pkg>   # dependencies (never edit uv.lock by hand)
```
Before declaring a change done: `uv run ruff check .`,
`uv run ruff format --check .` and `uv run pytest` must all pass.

## Layout and architecture
Modules under `src/ena_bulk_webincli/`; tests mirror them under `tests/`.
- `cli.py`: typer app; options, setup checks (Java, jar, credentials),
  signal handling, exit codes. Thin.
- `console.py`: everything shown on the terminal (rich). The only module
  that prints.
- `config.py`: `Credentials`, `Environment`, `Mode`, shared by backends.
- `core/` (generic; knows nothing about reads or Webin-CLI): `table.py`
  (read sheets), `task.py` (`Task`, `TaskResult`, `Status`), `engine.py`
  (thread pool, retries, cancellation), `ledger.py` (read/merge/write
  `results.tsv`, `is_done`, `supersedes`), `report.py` (`report.md`).
- `reads/workflow.py` also has `write_accession_table` (the `accessions`
  command): the sheet again with experiment and run accessions from the
  ledger's `SUBMITTED` lines for one service; read-only on sheet and
  ledger.
- `reads/`: `model.py` (`ReadRow`, column mapping, `known_columns()`),
  `manifest.py` (manifest text, `safe_name`), `preflight.py` (whole-sheet
  and file checks), `workflow.py` (`lock_output`, `prepare`, `plan_run`,
  `execute`, output layout, history copies, fingerprints).
- `backends/webin_cli.py`: pinned version and checksum, jar lookup and
  `fetch_jar`, Java check, argv, `WebinCliTask` (runs Webin-CLI in its own
  process group, redacted log, cancel with SIGTERM then SIGKILL) and
  outcome parsing. Before each launch the previous attempt's receipt and
  reports move to `<row folder>/previous-attempts/<seq>-<timestamp>/`
  with a `receipt.bulk-webincli.json` sidecar (service, account, alias;
  never the password), used to recover accessions on "Nothing to submit".
- `backends/ena_portal.py`: the tool's only own request to ENA: the
  public Portal API file report of an experiment (no credentials sent),
  asked only after an "already exists" refusal on PRODUCTION. Tests inject
  a fake `opener` / `lookup_runs`; the rule above about never contacting
  ENA from tests and agent sessions still holds.
- `synth.py`: synthetic amplicon FASTQ plus sheet.

Pipeline: `cli` -> `workflow.lock_output` -> `prepare` -> `plan_run` ->
`execute` -> `core.engine.run_tasks` -> `WebinCliTask.run`, drawn by
`console.Ui`. `reads/workflow.py` is the best example to copy. Per row,
Webin-CLI writes to `webin/<service>/<safe name>/` and the tool to
`logs/<service>/<safe name>.log`; nothing is shared between rows.

Dependencies point one way: `cli`/`console` -> `reads` -> `backends`,
`core` -> `config`. **`core/` must not import `reads/` or `backends/`**,
and `backends/` must not import `reads/`.

A new object type (study or sample registration through the Webin REST
service, planned, not built) is a sibling package (`samples/`,
`studies/`) with its own row model, preflight and `Task`, plus a
`backends/webin_rest.py` using the same `Credentials` and `Environment`.
`core/` and the ledger/report formats stay unchanged; the CLI gains a
command such as `register`. Do not add placeholder modules.

## The fake Webin-CLI
No test runs Java. `tests/fake_java.py` behaves like `java -version`
(OpenJDK 17) and like Webin-CLI 11.0.0 (options, output layout, exit codes
0/1/2/3, logback noise, receipts, `submit.json`), and exits 99 if the
password is passed in argv. The `fake_webin` fixture (`tests/conftest.py`)
installs a `java` launcher and a dummy jar; `fake_webin.set_scenarios({NAME:
outcome, "*": default})` picks what happens per manifest `NAME` (`ok`,
`validation_error`, `user_error`, `system_error`, `flaky`,
`already_submitted`, `hang`, `leak_password`, ...; see the `fake_java.py`
docstring) and `fake_webin.invocations()` returns every call (argv, times,
exit code, where the password was). It works through `FAKE_WEBIN_*`
environment variables, so the CLI can be driven by hand the same way:
launcher first on `PATH`, `WEBIN_CLI_JAR` at any file, dummy credentials.

## Code style
ruff (`pyproject.toml`) enforces `E`, `W`, `F`, `I`, `N`, `D` (Google),
`UP`, `B`, `SIM`, `S` (minus S603), `PTH`; `tests/` is exempt from `D` and
`S`. Beyond that:
- **Python 3.12**, **PEP 8**, **79-character lines**, double quotes; uv
  for environments, ruff for formatting and linting, pytest for tests.
- Absolute imports only; `pathlib`; type hints on every argument and
  return (`-> None` too) with built-in generics and `|` unions.
- **Google-style docstrings** on every module, class and function, public
  and private (ruff checks only public ones); one-line summary; no types
  repeated in `Args:`. Constants get a docstring on the next line.
- Frozen dataclasses and `StrEnum`s between modules; no `print` or
  `logging` outside `console.py`.
- Errors: specific exceptions whose message says what to do next
  (`SetupError`, `WebinCliError`, `TableError`, `LedgerError`); re-raise
  with `from`. Expected per-row failures are `FAILED` results; `Task.run`
  does not raise for them.
- Runtime deps are `typer`, `rich`, `openpyxl`; ask before adding. Sparse
  comments explaining why; no commented-out code.

## Tests
- pytest functions (no classes) mirroring the package, named
  `test_<unit>_<behaviour>`, one-line docstring, real assertions, outputs
  in `tmp_path`. `addopts` has `--strict-markers --disable-socket`.
- `@pytest.mark.slow` (the only marker) for anything over about 2 s. The
  pre-commit hook runs `uv run pytest -m "not slow" -x -q --no-cov -n auto`
  (pytest-xdist), so tests must be order-independent. CI runs all, with
  coverage.

## Git and releases
- Conventional Commits for commits and PR titles (`feat`, `fix`, `docs`,
  `test`, `refactor`, `perf`, `build`, `ci`, `chore`, `revert`; `!` for
  breaking). Enforced by a commit-msg hook and the PR-title check.
- Branch from `master`; never commit to it directly. PRs are squash
  merged.
- release-please owns the version in `pyproject.toml`, `uv.lock`,
  `ena-bulk-webincli.def`, `.release-please-manifest.json` and
  `CHANGELOG.md`; never edit them by hand.
- `scripts/watch_webin_cli.py` (weekly workflow) keeps one issue labelled
  `webin-cli-update` open while a newer Webin-CLI release exists; it reads
  the pin with a regex on the `WEBIN_CLI_VERSION` line, so keep that line's
  form (`tests/test_watch_webin_cli.py` checks it).
- **Bumping Webin-CLI** (one PR): `WEBIN_CLI_VERSION` and
  `WEBIN_CLI_SHA256` in `backends/webin_cli.py` **and** `ARG
  WEBIN_CLI_VERSION` / `ARG WEBIN_CLI_SHA256` in `Dockerfile`;
  `tests/test_pins.py` checks they agree (and the `.def` tag against the
  package version). Then `VERSION` in `tests/fake_java.py`, tests that
  hard-code `11.0.0` (`grep -rn 11.0.0 tests`), and the "Webin-CLI facts"
  in the `backends/webin_cli.py` docstring, re-checked offline against the
  new jar's `-help`.
