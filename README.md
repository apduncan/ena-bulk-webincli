# ENA bulk Webin-CLI

[![CI](https://github.com/apduncan/ena-bulk-webincli/actions/workflows/ci.yml/badge.svg)](https://github.com/apduncan/ena-bulk-webincli/actions/workflows/ci.yml)

`bulk-webincli` validates and submits many sets of sequencing reads to the
[European Nucleotide Archive (ENA)](https://www.ebi.ac.uk/ena/browser/) in one
go. You describe each read set as one row of a spreadsheet; the tool checks
the sheet, writes a Webin-CLI manifest for every row, runs ENA's
[Webin-CLI](https://github.com/enasequence/webin-cli) for each row (several at
once) and writes a report listing the accessions ENA assigned and anything
that went wrong.

What it does not do:

- **It does not register studies or samples.** Register them first, in the
  Webin portal or by programmatic submission, and put their accessions in the
  sheet. See the ENA submission documentation:
  https://ena-docs.readthedocs.io/ (general guide:
  https://ena-docs.readthedocs.io/en/latest/submit/general-guide.html).
- **It submits reads only** (FASTQ, BAM or CRAM). Genomes, transcriptomes,
  annotated sequences and other Webin-CLI contexts are not supported.
- **It does not check controlled vocabularies** such as instrument, library
  source, selection or strategy. Webin-CLI checks those during `validate`;
  the permitted values are listed in the ENA documentation for reads:
  https://ena-docs.readthedocs.io/en/latest/submit/reads/webin-cli.html

## Contents

- [Install](#install)
- [Webin credentials](#webin-credentials)
- [The sheet](#the-sheet)
- [Step by step](#step-by-step)
- [What you get](#what-you-get)
- [When things go wrong](#when-things-go-wrong)
- [Running rows in parallel](#running-rows-in-parallel)
- [Command reference](#command-reference)
- [Migrating from `bulk_webincli.py`](#migrating-from-bulk_webinclipy)
- [Credits and licence](#credits-and-licence)

## Install

You need one of: **uv and Java 17+**, **Docker**, or **Apptainer**. Every
option runs the same pinned Webin-CLI release (11.0.0).

### With uv (laptop or cluster)

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
Java 17 or newer (on a cluster this is often `module load java`; check with
`java -version`). Then:

```bash
uv tool install git+https://github.com/apduncan/ena-bulk-webincli
bulk-webincli fetch-jar
```

`uv tool install` puts the `bulk-webincli` command on your `PATH` and fetches
Python 3.12 if you do not have it. `fetch-jar` downloads the pinned Webin-CLI
jar from GitHub, checks its SHA-256 checksum and stores it in
`~/.cache/ena-bulk-webincli/` (or `$XDG_CACHE_HOME/ena-bulk-webincli/`). To
use a jar you already have, pass `--jar PATH` or set `WEBIN_CLI_JAR=PATH`
instead.

To install a particular release, add its tag:
`uv tool install git+https://github.com/apduncan/ena-bulk-webincli@vX.Y.Z`.
To update later: `uv tool upgrade ena-bulk-webincli`.

### With Docker

The image contains Python, Java and the Webin-CLI jar, so `fetch-jar` is not
needed. From the first release onwards the image is published as
`ghcr.io/apduncan/ena-bulk-webincli`. Until then, or to build it yourself:

```bash
git clone https://github.com/apduncan/ena-bulk-webincli.git
cd ena-bulk-webincli
docker build -t ena-bulk-webincli .
```

Run it from the folder that holds your sheet and read files. That folder is
mounted at `/data`, the container's working directory:

```bash
cd /path/to/my-project
docker run --rm \
    --user "$(id -u):$(id -g)" \
    -v "$PWD:/data" \
    -e WEBIN_USERNAME -e WEBIN_PASSWORD \
    ena-bulk-webincli validate reads.tsv --test
```

- `--user` makes the output files yours rather than root's.
- `-e WEBIN_USERNAME -e WEBIN_PASSWORD` (names only, no `=value`) passes the
  variables from your shell without the password appearing on the command
  line; see [Webin credentials](#webin-credentials). To be prompted instead,
  add `-it` and leave out the `-e` options.
- Paths in the sheet must point inside the mounted folder. Use paths relative
  to the sheet; absolute paths from your machine do not exist in the
  container.
- Replace `ena-bulk-webincli` with
  `ghcr.io/apduncan/ena-bulk-webincli:latest` (or `:X.Y.Z`) to use a published
  image.

### With Apptainer (HPC)

Apptainer passes your environment variables into the container and binds
your home directory and the current directory by default, so credentials and
relative paths work without extra options. Once a release has been published:

```bash
apptainer pull docker://ghcr.io/apduncan/ena-bulk-webincli:latest
apptainer run ena-bulk-webincli_latest.sif validate reads.tsv --test
```

Before the first release, build the Docker image as above on a machine that
has both Docker and Apptainer, and convert it with the definition file in this
repository:

```bash
docker build -t ena-bulk-webincli:dev .
apptainer build --build-arg BOOTSTRAP=docker-daemon \
    --build-arg IMAGE=ena-bulk-webincli:dev \
    ena-bulk-webincli.sif ena-bulk-webincli.def
```

Copy the `.sif` file to the cluster and run it with `apptainer run`. If your
data lives outside your home and current directory, add
`--bind /path/to/data`. After a release, `apptainer build
ena-bulk-webincli.sif ena-bulk-webincli.def` (Apptainer 1.2 or newer) builds
directly from the published image.

## Webin credentials

`validate` and `submit` log in to ENA with your Webin submission account. The
tool reads it from two environment variables:

- `WEBIN_USERNAME`: your account name, e.g. `Webin-12345`.
- `WEBIN_PASSWORD`: its password.

If either is missing and you are at a terminal, the tool asks for them (the
password is not echoed). In a batch job there is no terminal, so set both
variables.

**Never put the password on the command line**, where it is saved in your
shell history and visible to other users in the process list. To set the
variable without it being echoed or saved (works in bash and zsh):

```bash
export WEBIN_USERNAME=Webin-12345
printf 'Webin password: '; read -rs WEBIN_PASSWORD; echo
export WEBIN_PASSWORD
```

Run `unset WEBIN_PASSWORD` when you are done. The tool hands the password to
Webin-CLI through an environment variable, never as a command-line argument,
and removes it from every log and report it writes.

## The sheet

One row per read set (one ENA experiment and its run). Start from
[`examples/reads_template.tsv`](examples/reads_template.tsv).

**Formats:** tab-separated `.tsv` or `.txt`, comma-separated `.csv` (both
UTF-8), or Excel `.xlsx` (the first worksheet is read). Old Excel `.xls` files
are not supported; save them as `.xlsx` or `.tsv`. The first non-empty row is
the header. Row numbers in messages are the ones your spreadsheet program
shows.

**Column names** are matched ignoring case, and spaces and underscores are
interchangeable. The raw manifest field names (`STUDY`, `SAMPLE`, `NAME`,
`PLATFORM`, `INSTRUMENT`, `DESCRIPTION`, ...) are accepted too. An
unrecognised column stops the whole run, with a suggestion if it looks like
a typo. Empty cells are ignored.

| Column | Manifest field | Required | Notes |
|---|---|---|---|
| `study_accession` | `STUDY` | yes | An existing study, e.g. `PRJEB12345` |
| `sample_accession` | `SAMPLE` | yes | An existing sample, e.g. `ERS1234567` or `SAMEA1234567` |
| `experiment_name` | `NAME` | yes | Unique within the sheet; also names this row's output files |
| `sequencing_platform` | `PLATFORM` | no | e.g. `ILLUMINA` |
| `sequencing_instrument` | `INSTRUMENT` | yes | e.g. `Illumina MiSeq` |
| `library_name` | `LIBRARY_NAME` | no | |
| `library_source` | `LIBRARY_SOURCE` | yes | e.g. `METAGENOMIC`, `GENOMIC` |
| `library_selection` | `LIBRARY_SELECTION` | yes | e.g. `PCR`, `RANDOM` |
| `library_strategy` | `LIBRARY_STRATEGY` | yes | e.g. `AMPLICON`, `WGS` |
| `library_description` | `DESCRIPTION` | no | |
| `library_construction_protocol` | `LIBRARY_CONSTRUCTION_PROTOCOL` | no | |
| `insert_size` | `INSERT_SIZE` | no | A positive whole number |
| `submission_tool` | `SUBMISSION_TOOL` | no | Defaults to `ena-bulk-webincli` |
| `submission_tool_version` | `SUBMISSION_TOOL_VERSION` | no | Defaults to this tool's version |

**Data files.** Each row needs 1 to 10 FASTQ files, or exactly one BAM
file, or exactly one CRAM file, never a mix. Put them in any of these
columns:

- `uploaded file 1` to `uploaded file 10`: the type is taken from the
  extension (`.fastq` or `.fq`, optionally followed by `.gz` or `.bz2`;
  `.bam`; `.cram`). Paired-end FASTQ goes in `uploaded file 1` and
  `uploaded file 2`.
- `fastq`, `fastq_1` to `fastq_10`, `bam`, `cram`.

File paths are relative to the folder the sheet is in, unless you pass
`--data-dir` or write absolute paths.

`experiment_name` names the row's files and folders, the same way Webin-CLI
names its own: every character other than letters, digits, `-`, `_` and `.`
becomes `_`, repeated `_` become one, and `_` at the start or end are
dropped. Names must therefore still be unique after that change and
ignoring case, and must not turn into an empty or dots-only name.

Before anything is sent, every row is checked offline: required columns
filled in, `experiment_name` unique and usable as described above, data
files present, readable and not empty, compressed files really compressed
(gzip, bzip2, BAM and CRAM files must start with the right signature), each
data file used only once, and no tabs, line breaks or other control
characters in values. Rows that fail these checks are reported as
`PREFLIGHT_FAILED` and never sent to ENA; the other rows carry on.

## Step by step

1. **Check the sheet offline.** No credentials, Java or network are needed.

   ```bash
   bulk-webincli check reads.tsv
   ```

   This prints a table with the result for each row and writes the manifests
   to `webin-runs/reads/manifests/` next to the sheet. Fix any problems and
   run it again until every row says `OK`.

2. **Validate with ENA.** Webin-CLI checks each row's files and metadata,
   including the controlled vocabularies and your study and sample
   accessions. Nothing is submitted.

   ```bash
   bulk-webincli validate reads.tsv
   ```

   Without `--test` this uses ENA's PRODUCTION service, where your real
   study and sample are registered. Studies and samples are registered
   separately on each service, so use `--test` only for study and sample
   accessions you registered on the TEST service.

3. **Submit to the TEST service.**

   ```bash
   bulk-webincli submit reads.tsv --test
   ```

   The TEST service behaves like the real one and returns accessions, but
   **nothing is kept**: ENA discards test submissions within a day and their
   accessions are not valid anywhere. Use it to check that the whole
   submission goes through.

4. **Read the report.** Open `webin-runs/reads/report.md`. Every row should
   be listed under *Submitted*. If not, see
   [When things go wrong](#when-things-go-wrong).

5. **Submit for real.**

   ```bash
   bulk-webincli submit reads.tsv --production
   ```

   The tool shows a red **SUBMITTING TO THE ENA PRODUCTION SERVICE** banner.
   **Accessions from the PRODUCTION service are permanent** and the data
   becomes public when the study is released. Rows submitted to the TEST
   service are submitted again here: TEST results never count for
   PRODUCTION. Keep `report.md` and `results.tsv`: they record the
   accessions.

`submit` refuses to run unless you give exactly one of `--test` or
`--production`, so a production submission is never the default.

**Running a command again carries on where it left off.** Rows already done
on the same service are skipped, so after fixing some rows you simply run
the same command again. See
[When things go wrong](#when-things-go-wrong).

All results for a sheet go to one output folder, by default
`webin-runs/<sheet name without extension>/` in the folder that holds the
sheet (for `reads.tsv`, `webin-runs/reads/`). Use `--out DIR` to choose
another folder; a new folder starts afresh.

## What you get

While it runs, the tool prints one line per finished row, then a summary.
Shortened example from a `submit --test` run:

```text
Submitting to the ENA TEST service: nothing will be kept by ENA.
Command   submit on ENA TEST
Sheet     /home/me/project/reads.tsv
Data      /home/me/project
Output    /home/me/project/webin-runs/reads
Rows      7 (6 to run, 1 failed local checks)
Jobs      4 at once, Java heap 1g each
Versions  bulk-webincli 0.1.0, Webin-CLI 11.0.0

PREFLIGHT_FAILED  row   8  soil_7  FASTQ file 'soil_7_R1.fastq.gz' not found (looked for ...)
FAILED            row   4  soil_3  0.4s  Invalid quality score in read soil_3.1 [line: 4]
SUBMITTED         row   5  soil_4  0.8s  experiment ERX1234563, run ERR1234563, submission ERA1234563
FAILED            row   7  soil_6  0.1s  Unknown study PRJEB99999
SUBMITTED         row   3  soil_2  1.3s  experiment ERX1234562, run ERR1234562, submission ERA1234562
SUBMITTED         row   2  soil_1  1.7s  experiment ERX1234561, run ERR1234561, submission ERA1234561
SUBMITTED         row   6  soil_5  1.5s  experiment ERX1234564, run ERR1234564, submission ERA1234564
─────────────────── ENA TEST submit: 4 of 7 rows submitted ───────────────────
  Outcome                Rows
  Submitted                 4
  Failed                    2
  Failed local checks       1
  Total                     7
Wall time 1.8s, summed row time 5.6s, speed-up 3.0x with 4 jobs.
```

It is followed by a box listing the rows not done, the paths of the report
files and a hint about what to run next. Progress and the per-row lines go to
standard error and the final summary to standard output, so
`bulk-webincli validate reads.tsv > summary.txt` keeps just the outcome.

### The output folder

```text
webin-runs/reads/
├── manifests/<name>.txt       the Webin-CLI manifest written for each row
├── logs/test/<name>.log       full Webin-CLI output for each row
├── logs/production/<name>.log
├── webin/test/<name>/         Webin-CLI's own output folder for each row
├── webin/production/<name>/
├── results.tsv                the record of every row on each service
├── report.md                  the report of the latest run
└── history/<timestamp>/       copies of results.tsv and report.md from before each run
```

`<name>` is the row's `experiment_name` made safe for file names as
described in [The sheet](#the-sheet). TEST and PRODUCTION runs
are kept apart in `logs/` and `webin/`. At the start of each run the
existing `results.tsv` and `report.md` are copied into
`history/<timestamp>/`. `check` writes only `manifests/`.

Only one run at a time can use an output folder. If you start a second
`validate` or `submit` on the same folder while one is running, it stops
with exit code 2.

### report.md

A Markdown report for people. Shortened example:

```markdown
# Submission to the ENA TEST service: 4 of 7 succeeded

> **Warning: this was the ENA TEST service. Nothing was really submitted.** Test submissions are discarded by ENA and their accessions are not permanent.

## Run details

- Command: `submit`
- Service: ENA TEST
- Sheet: `/home/me/project/reads.tsv`
- Started: 2026-11-27 17:59:50+00:00
- Parallel jobs: 4
- Tool version: 0.1.0
- Webin-CLI version: 11.0.0
- Wall time: 1.8s
- Summed task time: 5.6s
- Speed-up from parallelism: 3.0x

## Summary

| Outcome | Rows |
|---|---|
| Submitted | 4 |
| Failed | 2 |
| Failed local checks | 1 |
| **Total** | **7** |

## Reads

### Submitted (4)

| Row | Name | Experiment | Run | Submission | Time | Notes |
|---|---|---|---|---|---|---|
| 2 | soil_1 | ERX1234561 | ERR1234561 | ERA1234561 | 1.7s | This submission is a TEST submission and will be discarded within 24 hours |
| 3 | soil_2 | ERX1234562 | ERR1234562 | ERA1234562 | 1.3s | This submission is a TEST submission and will be discarded within 24 hours |

### Failed (2)

#### `soil_3` (sheet row 4)

- Invalid quality score in read soil_3.1 [line: 4]
- Sequence length 0 in read soil_3.9 [line: 37]
- Submission validation failed.

Full log: `/home/me/project/webin-runs/reads/logs/test/soil_3.log`

### Failed local checks (1)

#### `soil_7` (sheet row 8)

- FASTQ file 'soil_7_R1.fastq.gz' not found (looked for /home/me/project/soil_7_R1.fastq.gz in data directory /home/me/project)
```

### results.tsv

The record of the sheet as a tab-separated table, which opens in any
spreadsheet program. It is cumulative: it keeps one line per row for each
service (TEST and PRODUCTION side by side), across all runs into the same
output folder, and it is what decides which rows are already done. A
`SUBMITTED` line is never overwritten. Several accessions share one cell as
`kind=ACCESSION` pairs separated by `;`. Shortened example (some columns
left out):

```text
alias   row  status            environment  accessions                                                   error
soil_1  2    SUBMITTED         test         experiment=ERX1234561;run=ERR1234561;submission=ERA1234561
soil_3  4    FAILED            test                                                                      Invalid quality score in read soil_3.1 [line: 4] | ...
soil_7  8    PREFLIGHT_FAILED  test                                                                      FASTQ file 'soil_7_R1.fastq.gz' not found ...
```

### Row status

| Status | In the report | Meaning |
|---|---|---|
| `VALIDATED` | Validated | Webin-CLI validation passed; nothing was submitted |
| `SUBMITTED` | Submitted | Submitted; accessions were assigned |
| `FAILED` | Failed | Webin-CLI ran and reported a problem, or the outcome could not be confirmed |
| `PREFLIGHT_FAILED` | Failed local checks | The offline checks failed; never sent to ENA |
| `SKIPPED` | Skipped | Already done on this service in an earlier run; earlier accessions are repeated |
| `CANCELLED` | Cancelled | The run was interrupted before this row finished |

A row is only reported `SUBMITTED` when this run's Webin-CLI receipt or
output confirms it.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Every row succeeded (validated, submitted or skipped) |
| 1 | At least one row did not succeed; see the report |
| 2 | Usage or setup problem (bad option, unreadable sheet, no Java, no jar, no credentials, output folder in use by another run); nothing was sent |
| 130 | Interrupted by Ctrl-C (reports were written) |
| 143 | Stopped by SIGTERM, e.g. Slurm `scancel` or a time limit (reports were written) |
| 129 | Stopped by SIGHUP, e.g. the terminal was closed (reports were written) |

## When things go wrong

### Fixing rows and running again

Fix the rows listed under *Failed* or *Failed local checks* (in the sheet or
the data files), then run the same command again:

```bash
bulk-webincli submit reads.tsv --test
```

Rows that are already done on that service are skipped and shown as
`SKIPPED`, with their earlier accessions, so the new report still lists
every accession. Done means:

- for `submit`: `SUBMITTED` on the same service;
- for `validate`: `VALIDATED` or `SUBMITTED` on the same service.

A TEST result never counts for PRODUCTION, and a validation never counts as
a submission. Rows are matched by `experiment_name`, in the same output
folder; a new `--out` folder starts afresh.

If a row's manifest or data files have changed since it was validated, it
is validated again automatically. To validate every row that has not been
submitted again anyway, add `--rerun`:

```bash
bulk-webincli validate reads.tsv --rerun
```

A submitted row is never sent again. If you change a row after it was
submitted, the tool does not re-send it and flags the change in the report.
To deposit the changed data, give the row a new `experiment_name`. There is
no option to force a row to be submitted again.

### "Nothing to submit"

Webin-CLI itself remembers what it has submitted from each row's folder in
`webin/<service>/<name>/` and will not send the same submission twice. If it
is asked to, the row is marked `FAILED` with a message beginning
`Nothing was sent: Webin-CLI says 'Nothing to submit. Submission(s) may have
already been sent.'`. Webin-CLI believes the row was already submitted from
that folder, but this tool has no record of it, for example because
`results.tsv` was deleted or edited, or the tool was killed before it could
record the result. Look up the row's accessions in `history/*/report.md` or
in the Webin portal (TEST: https://wwwdev.ebi.ac.uk/ena/submit/webin/,
PRODUCTION: https://www.ebi.ac.uk/ena/submit/webin/). Do not try to force it
through again.

### "The outcome is unknown"

Sometimes the tool cannot tell whether a submission reached ENA: Webin-CLI
finished without a receipt or accession, or it was stopped (the run was
interrupted, or timed out) while a row was being submitted. The row is then
`FAILED` or `CANCELLED` with a message saying the outcome is unknown and
naming the log and the Webin portal. Before submitting that row again, check
the log and look for the row in the Webin portal:

- If it is there, note its accessions and remove the row from the sheet (or
  leave it; Webin-CLI will answer "Nothing to submit").
- If it is not there, run the same command again.

### Interrupted runs

Press Ctrl-C once to stop. The tool stops the running Webin-CLI processes,
marks unfinished rows `CANCELLED`, writes `results.tsv` and `report.md`, and
exits with code 130. On a cluster, `scancel` or reaching the job's time limit
sends SIGTERM, which is handled the same way (exit code 143). `results.tsv`
is also updated after every finished row, so even a hard kill loses nothing
that had already finished. To carry on, run the same command again; check
any row whose submission was interrupted as described above.

### Where to look

- `report.md`: every error message for every row in the latest run.
- `logs/<service>/<name>.log`: the full Webin-CLI output for a row,
  including the exact command run (without the password).
- `webin/<service>/<name>/reads/<name>/validate/`: Webin-CLI's own
  validation reports, one per data file.
- `webin/<service>/<name>/reads/<name>/submit/receipt.xml`: ENA's receipt
  after a submission.
- `history/<timestamp>/`: `results.tsv` and `report.md` as they were before
  each run.

## Running rows in parallel

Each row is validated or submitted by its own Webin-CLI Java process. Most of
the time is spent reading and checksumming files, uploading them and waiting
for ENA, so several rows run at once:

- `--jobs N` (default 4): how many rows run at the same time.
- `--java-mem SIZE` (default `1g`): the maximum Java heap of each process,
  e.g. `512m` or `2g`.

Choosing them:

- The default of 4 is a reasonable start on a laptop or a shared node.
- Memory: allow at least `--jobs` times `--java-mem`, plus some headroom for
  Java itself. The tool warns if this exceeds the machine's memory. Raise
  `--java-mem` only if a log shows Java running out of memory.
- More than 16 rarely helps: ENA may throttle many simultaneous connections,
  and the tool warns above 16.
- Large files are limited by disk and network speed, so more jobs may not
  make them faster.

The maintainers have not measured how validation scales against the real ENA
service, so these are starting points rather than tested figures. Every
report shows the wall time, the summed time of all rows and the resulting
speed-up, so you can see the effect on your own runs.

### On a Slurm cluster

```bash
#!/bin/bash
#SBATCH --job-name=ena-validate
#SBATCH --cpus-per-task=8
#SBATCH --mem=12G
#SBATCH --time=04:00:00

bulk-webincli validate reads.tsv --test --jobs 8 --java-mem 1g
```

Set `WEBIN_USERNAME` and `WEBIN_PASSWORD` in your shell as shown in
[Webin credentials](#webin-credentials) and then run `sbatch`; Slurm passes
your environment to the job by default, so the password never has to be
written into the script. The compute node must be able to reach ENA over the
internet; if it cannot, run the tool on a node that can. Run `fetch-jar` once
on a node with internet access; the jar is stored in your home directory.

### Measuring the benefit on your system

`synth` generates synthetic 16S amplicon reads (gzipped paired FASTQ of a
realistic size) and a matching `reads.tsv`, so you can time validation with
different `--jobs` values. Validation contacts ENA, so the sheet needs a
study and a sample that exist on the TEST service: register them in the
Webin TEST portal (https://wwwdev.ebi.ac.uk/ena/submit/webin/) on the day you
run the benchmark, since the TEST service discards them within a day.

```bash
bulk-webincli synth bench --samples 16 --size-mb 90 \
    --study PRJEB12345 --sample ERS1234567
cd bench
for jobs in 1 4 8; do
    bulk-webincli validate reads.tsv --test --jobs "$jobs" --out "runs/jobs-$jobs"
done
grep -H -e "Wall time" -e "Speed-up" runs/jobs-*/report.md
```

Each run needs its own `--out` folder: in the same folder, a second run
would skip the rows the first one validated. This writes
`samples x 2 x size-mb` of data (about 2.9 GB here). Compare the
**wall time** between runs: that is the real benefit. The speed-up line
within one report compares the summed row time to the wall time; it is
about 1.0x with `--jobs 1` by definition, and it can look better than the
real gain when rows slow each other down. Never submit synthetic data to
the PRODUCTION service.

## Command reference

Run `bulk-webincli COMMAND --help` for the same information. `--version`
prints the tool's version and the Webin-CLI version it is made for.

### `bulk-webincli check SHEET`

Checks the sheet offline and writes the manifests; sends nothing.

| Option | Default | Description |
|---|---|---|
| `--data-dir DIR` | the sheet's folder | Folder that data file paths in the sheet are relative to |
| `-o`, `--out DIR` | `webin-runs/<sheet name>` next to the sheet | Output folder |

### `bulk-webincli validate SHEET` and `bulk-webincli submit SHEET`

`validate` has ENA validate every row and submits nothing; `submit`
submits every row. Both skip rows already done on the same service in the
output folder.

| Option | Default | Description |
|---|---|---|
| `--test` | | Use the ENA TEST service. Without it, `validate` uses the PRODUCTION service |
| `--production` | | `submit` only: submit to the real ENA service. `submit` needs exactly one of `--test` or `--production` |
| `--rerun` | off | `validate` only: validate again every row not yet submitted |
| `--data-dir DIR` | the sheet's folder | Folder that data file paths in the sheet are relative to |
| `-o`, `--out DIR` | `webin-runs/<sheet name>` next to the sheet | Output folder for manifests, logs, `results.tsv` and `report.md` |
| `-j`, `--jobs N` | 4 | Rows run at the same time |

Advanced options:

| Option | Default | Description |
|---|---|---|
| `--java-mem SIZE` | `1g` | Maximum Java heap per row, e.g. `512m` or `2g` |
| `--center-name NAME` | | Center name; for broker accounts only |
| `--ascp` | off | Upload with Aspera instead of FTP; `ascp` must be on your `PATH` (it is not in the container images) |
| `--jar FILE` | | Webin-CLI jar to use instead of the one from `fetch-jar` |

### Setup and testing commands

#### `bulk-webincli fetch-jar`

Downloads the pinned Webin-CLI jar from GitHub into the cache and verifies
its checksum. Not needed in the containers or when `--jar` or
`WEBIN_CLI_JAR` points at a jar.

| Option | Default | Description |
|---|---|---|
| `--force` | off | Download again even if the jar is already there |

#### `bulk-webincli synth OUT_DIR`

Generates synthetic amplicon reads and a matching `reads.tsv` in `OUT_DIR`,
for trying the tool out and for benchmarks. It refuses to overwrite existing
files.

| Option | Default | Description |
|---|---|---|
| `--samples N` | 8 | Number of samples (rows) |
| `--size-mb MB` | 90.0 | Compressed size of each FASTQ file, in MB |
| `--paired` / `--single` | paired | Paired or single-end reads |
| `--read-length N` | 250 | Read length in bases |
| `--study ACCESSION` | placeholder | Study accession on the ENA TEST service |
| `--sample ACCESSION` | placeholder | Sample accession on the ENA TEST service |
| `--seed N` | 1 | Random seed; the same seed gives the same files |
| `--prefix TEXT` | `synth` | Start of sample and file names |
| `-j`, `--jobs N` | one per CPU | Worker processes used to generate the files |

Without `--study` and `--sample` the sheet holds placeholder accessions and
is only useful with `check`.

### Environment variables

| Variable | Used for |
|---|---|
| `WEBIN_USERNAME` | Webin account name |
| `WEBIN_PASSWORD` | Webin account password |
| `WEBIN_CLI_JAR` | Path of a Webin-CLI jar; used when `--jar` is not given (set in the containers) |
| `XDG_CACHE_HOME` | If set, `fetch-jar` stores the jar in `$XDG_CACHE_HOME/ena-bulk-webincli/` instead of `~/.cache/ena-bulk-webincli/` |

The jar is looked for in this order: `--jar`, `WEBIN_CLI_JAR`, the
`fetch-jar` cache.

## Migrating from `bulk_webincli.py`

The original `bulk_webincli.py` script has been replaced by the
`bulk-webincli` command.

| Old option | Now |
|---|---|
| `-u`, `--username` | `WEBIN_USERNAME` environment variable, or the prompt |
| `-p`, `--password` | `WEBIN_PASSWORD` environment variable, or the prompt |
| `-g`, `--geneticContext` | Removed: reads only |
| `-s`, `--spreadsheet` | The `SHEET` argument |
| `-d`, `--directory` | `--data-dir` for the data files (default: the sheet's folder); outputs go to `--out` |
| `-c`, `--centerName` | `--center-name` |
| `-m`, `--mode validate` / `submit` | The `validate` and `submit` commands |
| `-pc`, `--parallel N` | `--jobs N` (default 4; no upper limit, warning above 16) |
| `-t`, `--test` | `--test` |
| `-a`, `--ascp` | `--ascp` |
| `-w`, `--webinCliPath` | `--jar` or `WEBIN_CLI_JAR`; or run `fetch-jar` once |

For example, `python bulk_webincli.py -u Webin-12345 -p ... -g reads -s
reads.tsv -d data -m submit -t` becomes, with the credentials in the
environment:

```bash
bulk-webincli submit reads.tsv --data-dir data --test
```

What changed:

- **The password is no longer given on the command line.** Use the
  environment variables or the prompt.
- **Reads only.** Other contexts (`genome`, `transcriptome`, `sequence`,
  `taxrefset`) are gone.
- **`submit` needs `--test` or `--production`.** There is no default
  service for submissions. `validate` without `--test` still validates
  against PRODUCTION, as before.
- **Old spreadsheets still work.** The original column names, including
  `uploaded file 1` and `uploaded file 2`, are accepted. Columns the tool
  does not recognise are now an error instead of being copied into the
  manifest. Data file paths are relative to the sheet's folder unless you
  pass `--data-dir` (the old script used `-d`).
- **Outputs moved.** Instead of `manifests/`, `submissions/` and
  `failed_validation.txt` in the `-d` folder, everything goes to
  `webin-runs/<sheet name>/` next to the sheet (or `--out`), with a
  `report.md` and a cumulative `results.tsv`. Manifests are named after
  `experiment_name`, not the first data file.
- **Running a command again carries on.** Rows already done on that service
  are skipped instead of being sent again.
- **Rows run in parallel by default** (4 at a time).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and the release
process, and [CLAUDE.md](CLAUDE.md) for code conventions.

## Credits and licence

`ena-bulk-webincli` was written by Nadim Rahman and Colman O'Cathail at
EMBL-EBI ([nadimm-rahman/ena-bulk-webincli](https://github.com/nadimm-rahman/ena-bulk-webincli)).
This fork, rewritten for current Webin-CLI releases, is maintained by Anthony
Duncan. It runs ENA's [Webin-CLI](https://github.com/enasequence/webin-cli).

If the tool helps your work, please cite this repository
(https://github.com/apduncan/ena-bulk-webincli) and acknowledge the ENA as
described in its own guidance.

Licensed under the [Apache License 2.0](LICENSE).
