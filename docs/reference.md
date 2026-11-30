# bulk-webincli reference

Details that the [README](../README.md) leaves out. `bulk-webincli COMMAND
--help` shows the same options.

## Commands and options

`bulk-webincli --version` prints the tool's version and the Webin-CLI
version it is made for.

### `check SHEET`

Checks the sheet offline and writes the manifests; sends nothing and needs
no credentials or Java.

The start and end of every data file are read (up to 2 MiB per file,
several rows at a time) to detect later changes, so on a slow or network
drive this takes a moment; a progress bar shows how far it is. `validate`
and `submit` begin with the same step.

| Option | Default | Meaning |
|---|---|---|
| `--data-dir DIR` | the sheet's folder | Folder that data file paths in the sheet are relative to |
| `-o`, `--out DIR` | `webin-runs/<sheet name>` next to the sheet | Output folder |

### `validate SHEET` and `submit SHEET`

`validate` has ENA validate every row and submits nothing. It uses the
PRODUCTION service unless `--test` is given. `submit` needs exactly one of
`--test` or `--production`. Both skip rows already done on that service.

| Option | Default | Meaning |
|---|---|---|
| `--test` | | Use the ENA TEST service |
| `--production` | | `submit` only: use the real ENA service; accessions are permanent |
| `--rerun` | off | `validate` only: validate again rows that passed before and are unchanged |
| `--data-dir DIR` | the sheet's folder | Folder that data file paths in the sheet are relative to |
| `-o`, `--out DIR` | `webin-runs/<sheet name>` next to the sheet | Output folder |
| `-j`, `--jobs N` | 4 | Rows run at the same time |
| `--java-mem SIZE` | `1g` | Advanced. Maximum Java heap per row, e.g. `512m` or `2g` |
| `--center-name NAME` | | Advanced. Center name; for broker accounts only |
| `--ascp` | off | Advanced. Upload with Aspera instead of FTP; `ascp` must be on `PATH` (not included in the container images) |
| `--jar FILE` | | Advanced. Webin-CLI jar to use instead of the one from `fetch-jar` |
| `--timeout MINUTES` | no limit | Advanced. Stop a row whose Webin-CLI has run this long, upload included. A row stopped during `submit` may or may not have reached ENA, is never sent again automatically and must be checked in the Webin portal; see [the README](../README.md#a-row-that-never-finishes) |
| `--new-record` | off | Advanced, `submit` only. Start a new record in `--out` even though a folder next to it records submissions of rows with the same names |

### `accessions SHEET`

Writes a copy of the sheet with the columns `experiment_accession` and
`run_accession` appended, taken from the `SUBMITTED` lines of `results.tsv`
for one service. Every row and column of the sheet is kept, in order; the
output is tab-separated whatever the sheet's format. The sheet and the
record are not changed, nothing is sent and no credentials are needed.
Rows with no submission recorded on that service get empty cells and are
listed; the exit code is then 1, otherwise 0.

| Option | Default | Meaning |
|---|---|---|
| `--test` | | List accessions from the ENA TEST service instead of PRODUCTION |
| `-o`, `--out DIR` | `webin-runs/<sheet name>` next to the sheet | The output folder the submissions were recorded in |
| `--to FILE` | `<sheet name>_with_accessions.tsv` next to the sheet | File to write |
| `--force` | off | Replace the file if it exists |

### `fetch-jar`

Downloads the pinned Webin-CLI jar from GitHub into the cache and verifies
its SHA-256 checksum. Not needed in the containers or when `--jar` or
`WEBIN_CLI_JAR` points at a jar.

| Option | Default | Meaning |
|---|---|---|
| `--force` | off | Download again even if present |

### `synth OUT_DIR`

Writes synthetic 16S amplicon reads (gzipped FASTQ) and a matching
`reads.tsv` into `OUT_DIR`, for trying the tool out and for benchmarks. It
refuses to overwrite existing files. Never submit these to PRODUCTION.

| Option | Default | Meaning |
|---|---|---|
| `--samples N` | 8 | Number of samples (rows) |
| `--size-mb MB` | 90.0 | Compressed size of each file, in MB (1 MB = 1,000,000 bytes) |
| `--paired` / `--single` | paired | Paired or single-end reads |
| `--read-length N` | 250 | Read length in bases |
| `--study ACCESSION` | placeholder | Study accession on the ENA TEST service |
| `--sample ACCESSION` | placeholder | Sample accession on the ENA TEST service |
| `--seed N` | 1 | Random seed; the same seed gives the same files |
| `--prefix TEXT` | `synth` | Start of sample and file names |
| `-j`, `--jobs N` | one per CPU | Worker processes used to write the files |

Without `--study` and `--sample` the sheet has placeholder accessions and
only works with `check`.

## Environment variables

| Variable | Meaning |
|---|---|
| `WEBIN_USERNAME` | Webin account name, e.g. `Webin-12345` |
| `WEBIN_PASSWORD` | Webin account password |
| `WEBIN_CLI_JAR` | A Webin-CLI jar to use when `--jar` is not given (set in the containers) |
| `XDG_CACHE_HOME` | If set to an absolute path, `fetch-jar` uses `$XDG_CACHE_HOME/ena-bulk-webincli/` instead of `~/.cache/ena-bulk-webincli/` |

The jar is looked for in this order: `--jar`, `WEBIN_CLI_JAR`, the
`fetch-jar` cache. Java 17 or newer must be on `PATH`.

## Sheet columns

Column names are matched ignoring case and surrounding spaces, and spaces
and underscores are interchangeable. Each column can also be given by its
manifest field name (e.g. `STUDY`, `NAME`, `INSTRUMENT`, `DESCRIPTION`).
Empty cells are ignored.

| Column | Manifest field | Required |
|---|---|---|
| `study_accession` | `STUDY` | yes |
| `sample_accession` | `SAMPLE` | yes |
| `experiment_name` | `NAME` | yes |
| `sequencing_platform` | `PLATFORM` | no |
| `sequencing_instrument` | `INSTRUMENT` | yes |
| `library_name` | `LIBRARY_NAME` | no |
| `library_source` | `LIBRARY_SOURCE` | yes |
| `library_selection` | `LIBRARY_SELECTION` | yes |
| `library_strategy` | `LIBRARY_STRATEGY` | yes |
| `library_description` | `DESCRIPTION` | no |
| `library_construction_protocol` | `LIBRARY_CONSTRUCTION_PROTOCOL` | no |
| `insert_size` | `INSERT_SIZE` | no; a positive whole number |
| `submission_tool` | `SUBMISSION_TOOL` | no; defaults to `ena-bulk-webincli` |
| `submission_tool_version` | `SUBMISSION_TOOL_VERSION` | no; defaults to this tool's version |

Data file columns: `uploaded file 1` to `uploaded file 10` (type taken from
the extension), or `fastq`, `fastq_1` to `fastq_10`, `bam`, `cram`. A row
has 1 to 10 FASTQ files, or exactly one BAM, or exactly one CRAM file,
never a mix. Recognised extensions: `.fastq` and `.fq`, optionally followed
by `.gz` or `.bz2`; `.bam`; `.cram`.

`experiment_name` also names the row's files and folders, the way Webin-CLI
names its own: characters other than letters, digits, `-`, `_` and `.`
become `_`, repeated `_` become one, and `_` at the start or end are
dropped. Names must still be unique after this (also ignoring case) and
must not become empty or only dots. A row that cannot be read at all is
called `row N` in messages.

`.xlsx` files are read from the first worksheet; old `.xls` files are not
supported. Text files must be UTF-8. The first non-empty row is the
header, and row numbers are those a spreadsheet program shows.

## Row status

| Status | In the report | Meaning |
|---|---|---|
| `VALIDATED` | Validated | Webin-CLI validation passed; nothing was submitted |
| `SUBMITTED` | Submitted | Submitted; this run's receipt or output confirmed it |
| `FAILED` | Failed | Webin-CLI reported a problem, or the outcome could not be confirmed |
| `PREFLIGHT_FAILED` | Failed local checks | The offline checks failed; never sent |
| `SKIPPED` | Skipped | Already done on this service; earlier accessions are repeated in the report |
| `CANCELLED` | Cancelled | The run was interrupted before this row finished |

A row counts as done on a service when it was `SUBMITTED` there (for both
commands), or, for `validate`, `VALIDATED` there and unchanged since
(unless `--rerun`). A row is "changed" when its manifest text (all sheet
values and file paths as written) differs, or when a data file's size or
the content of its first or last MiB differs. Moving, copying, touching or
mounting files elsewhere (e.g. in a container) is not a change. A changed
submitted row is not sent again; the warning says whether the sheet row or
a data file changed.

A submit whose Webin-CLI was stopped or failed after ENA had accepted it
(a receipt is present) is `SUBMITTED`. If Webin-CLI answers "Nothing to
submit", the accessions are recovered from the earlier receipt in the
row's folder and the row is `SUBMITTED` with a note saying so; without a
receipt it is `FAILED`. A submit stopped with no receipt, or one that
ended without a receipt or accession, is reported as "Submission state
unknown" under *Needs your attention* and makes the exit code non-zero.

### Rows that are already in ENA

ENA refuses a submit when an experiment of the same name already exists in
the account ("The object being added already exists in the submission
account with accession ..."). Nothing is added. For `submit --production`
the tool then asks ENA's public Portal API (no login is sent) for the runs
of that experiment and compares them with the row:

- If a run has exactly the row's data files (same MD5 checksums, whatever
  their names) and the row's study and sample, the row is `SUBMITTED` with
  that experiment and run accession. It is flagged "NOT SUBMITTED BY THIS
  RUN" on its line during the run, counted and listed under *Needs your
  attention* at the end, and marked the same way in `report.md` and in the
  `notes` column of `results.tsv`. Other details (library, instrument,
  description) are not compared.
- Otherwise the row is `FAILED` and not retried, and the message says what
  differs: the files and checksums on both sides, the study or sample, or
  that nothing could be compared (no public run yet, ENA unreachable). On
  the TEST service nothing is compared.

Computing the checksums reads the row's data files in full.

## results.tsv

Tab-separated, one line per row per service, kept across runs. Columns:
`object_type`, `alias` (the `experiment_name`), `row`, `status`,
`original_status`, `environment` (`test` or `production`), `account` (the
Webin account), `fingerprint` (`<manifest digest>:<data digest>`, detects
changed rows), `accessions` (`kind=ACCESSION` pairs joined by `;`),
`error` and `notes` (messages joined by ` | `), `log`, `duration_s`,
`attempts`. A `SUBMITTED` line is only ever replaced by a newer
`SUBMITTED` line. Skipped rows do not change their line. Rows that could
not be read at all (`row N`) are reported in `report.md` but not kept
here. If `results.tsv` cannot be written at the end of a run, the
accessions are printed on the terminal instead and the exit code is 1.

The record belongs to its output folder. A run refuses to start (exit
code 2) when:

- `results.tsv` has a submitted line with an empty `environment`, or two
  submitted lines for one row and service with different accessions;
- the record for this service was made with a different Webin account;
- `submit` would start a new record while a folder next to it (for
  example the one of the same sheet under an older name) records
  submissions of rows with the same names to the same service; pass
  `--out <that folder>` to continue it, or `--new-record` to start afresh.
  With a new record nothing in this tool prevents a second submission of
  data already in ENA; only ENA's own checks do.

## Output folder

| Path | Contents |
|---|---|
| `results.tsv` | The record described above |
| `report.md` | Report of the latest run |
| `manifests/<name>.txt` | Webin-CLI manifest of each row |
| `logs/<service>/<name>.log` | Full Webin-CLI output of each row, with the command run (no password) |
| `webin/<service>/<name>/` | Webin-CLI's output folder for the row: `webin-cli.report`, `submit.json` (what Webin-CLI has submitted from here), `reads/<name>/validate/*.report`, `reads/<name>/submit/receipt.xml`, and `previous-attempts/` with the receipts and reports of earlier attempts |
| `history/<timestamp>/` | Copies of `results.tsv` and `report.md` taken before a run changed them |
| `.lock` | Held while a run (or `check`) uses the folder, and by its Webin-CLI processes. A second run exits with code 2; after a hard kill, leftover Webin-CLI processes (`pgrep -af webin-cli`) hold it until they finish. Where the file system cannot lock (some NFS or Lustre mounts) the tool warns and carries on |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Every row succeeded or was already done |
| 1 | At least one row did not succeed or has an unknown submission state, or the record could not be saved |
| 2 | Usage or setup problem (bad option, unreadable sheet, no Java or jar, no credentials, folder in use, a record that cannot be trusted as described above); nothing was sent |
| 130 | Interrupted by Ctrl-C, after writing the reports |
| 143 | Stopped by SIGTERM (e.g. Slurm `scancel` or a time limit), after writing the reports |
| 129 | Stopped by SIGHUP (e.g. the terminal closed), after writing the reports |

On Ctrl-C, SIGTERM or SIGHUP the tool asks every running Webin-CLI to
stop, kills any that has not stopped after a short grace period, and
writes the record and report before exiting. Further signals during that
shutdown do not cut it short: the stop request is sent again and the
record is still written.
