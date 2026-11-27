# ENA bulk Webin-CLI

[![CI](https://github.com/apduncan/ena-bulk-webincli/actions/workflows/ci.yml/badge.svg)](https://github.com/apduncan/ena-bulk-webincli/actions/workflows/ci.yml)

`bulk-webincli` validates and submits many sets of sequencing reads to the
[European Nucleotide Archive (ENA)](https://www.ebi.ac.uk/ena/browser/). You
describe each read set as one row of a spreadsheet. The tool checks the
sheet, runs ENA's [Webin-CLI](https://github.com/enasequence/webin-cli) for
every row (several at once), and writes a report of the accessions ENA
assigned and anything that went wrong.

What it does not do:

- **Register studies or samples.** Do that first (in the Webin portal or
  programmatically) and put their accessions in the sheet.
- **Submit anything but reads** (FASTQ, BAM or CRAM).
- **Check controlled vocabularies** such as instrument or library strategy.
  Webin-CLI checks those when you validate. Permitted values, and how to
  register studies and samples, are in the ENA documentation:
  https://ena-docs.readthedocs.io/

## Install

You need **uv and Java 17+**, or **Docker**, or **Apptainer**. All three run
the same pinned Webin-CLI release (11.0.0).

### uv (laptop or cluster)

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
Java 17 or newer (`java -version`; on a cluster often `module load java`):

```bash
uv tool install git+https://github.com/apduncan/ena-bulk-webincli
bulk-webincli fetch-jar
```

`fetch-jar` downloads the Webin-CLI jar from GitHub, checks its checksum and
keeps it in `~/.cache/ena-bulk-webincli/`. Update with
`uv tool upgrade ena-bulk-webincli`.

### Docker

The image includes Python, Java and Webin-CLI. From the first release it is
published as `ghcr.io/apduncan/ena-bulk-webincli`; until then, build it:

```bash
git clone https://github.com/apduncan/ena-bulk-webincli.git
cd ena-bulk-webincli
docker build -t ena-bulk-webincli .
```

Run it from the folder holding your sheet and read files:

```bash
cd /path/to/my-project
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/data" \
    -e WEBIN_USERNAME -e WEBIN_PASSWORD \
    ena-bulk-webincli validate reads.tsv --test
```

`--user` makes the output files yours; `-e NAME` passes the variable from
your shell without putting the password on the command line. Paths in the
sheet must be relative and inside the mounted folder. For a published
image, use `ghcr.io/apduncan/ena-bulk-webincli:latest`.

### Apptainer (HPC)

Apptainer passes your environment and binds your home and current
directory, so no extra options are needed. Once a release is published:

```bash
apptainer pull docker://ghcr.io/apduncan/ena-bulk-webincli:latest
apptainer run ena-bulk-webincli_latest.sif validate reads.tsv --test
```

Before the first release, build the Docker image as above on a machine with
both Docker and Apptainer, convert it, and copy the `.sif` to the cluster:

```bash
apptainer build --build-arg BOOTSTRAP=docker-daemon \
    --build-arg IMAGE=ena-bulk-webincli:latest \
    ena-bulk-webincli.sif ena-bulk-webincli.def
```

Add `--bind /path/to/data` if your data is elsewhere.

## Webin credentials

`validate` and `submit` log in with your Webin account, read from
`WEBIN_USERNAME` (e.g. `Webin-12345`) and `WEBIN_PASSWORD`. If they are not
set and you are at a terminal, you are asked for them. Batch jobs have no
terminal, so set both.

**Never type the password on the command line**: it ends up in your shell
history. Set it without echo (bash or zsh):

```bash
export WEBIN_USERNAME=Webin-12345
printf 'Webin password: '; read -rs WEBIN_PASSWORD; echo
export WEBIN_PASSWORD
```

The tool passes the password to Webin-CLI through the environment and never
writes it to its logs or reports.

## The sheet

One row per read set (one ENA experiment and its run). Start from
[`examples/reads_template.tsv`](examples/reads_template.tsv). Accepted
formats: `.tsv`/`.txt` (tab-separated), `.csv` (both UTF-8) and `.xlsx`
(first worksheet). Column names ignore case, and spaces and underscores are
interchangeable.

| Column | Required | Example |
|---|---|---|
| `study_accession` | yes | `PRJEB12345` |
| `sample_accession` | yes | `ERS1234567` or `SAMEA1234567` |
| `experiment_name` | yes | `soil_16S_1`; unique in the sheet |
| `sequencing_instrument` | yes | `Illumina MiSeq` |
| `library_source` | yes | `METAGENOMIC` |
| `library_selection` | yes | `PCR` |
| `library_strategy` | yes | `AMPLICON` |
| `sequencing_platform`, `library_name`, `library_description`, `library_construction_protocol` | no | |
| `insert_size` | no | `300` (a whole number) |
| `uploaded file 1`, `uploaded file 2`, ... | at least one | `soil_16S_1_R1.fastq.gz` |

Each row needs 1 to 10 FASTQ files, or one BAM, or one CRAM file. The type
is taken from the extension (`.fastq`/`.fq`, optionally `.gz`/`.bz2`;
`.bam`; `.cram`). File paths are relative to the sheet's folder unless you
pass `--data-dir` or use absolute paths. Other accepted column names are
listed in [docs/reference.md](docs/reference.md).

Before anything is sent, every row is checked offline (required values,
unique names, readable and correctly compressed files, no file used twice).
Rows that fail are `PREFLIGHT_FAILED` and never sent; the others carry on.

## Step by step

1. **Check the sheet** (offline; no credentials or Java needed):

   ```bash
   bulk-webincli check reads.tsv
   ```

   Fix the rows it reports until every row says `OK`.

2. **Validate with ENA.** Webin-CLI checks each row's files and metadata,
   including vocabularies and your study and sample. Nothing is submitted.

   ```bash
   bulk-webincli validate reads.tsv
   ```

   This uses ENA's PRODUCTION service, where your real study and sample
   are registered. Studies and samples are registered separately on each
   service: add `--test` only if you registered them on the TEST service.

3. **Submit to the TEST service** to rehearse the whole submission:

   ```bash
   bulk-webincli submit reads.tsv --test
   ```

   TEST accepts the submission and returns accessions, but **keeps
   nothing**: it is discarded within a day.

4. **Read `webin-runs/reads/report.md`** (next to your sheet). Every row
   should be under *Submitted*.

5. **Submit for real:**

   ```bash
   bulk-webincli submit reads.tsv --production
   ```

   **Production accessions are permanent**, and the data becomes public
   when the study is released. Keep `report.md` and `results.tsv`.

`submit` always needs `--test` or `--production`. **Running a command again
carries on where it left off**: rows already done on that service are
skipped, so after fixing some rows you just run the same command again.

## What you get

Everything goes to `webin-runs/<sheet name>/` next to the sheet (or
`--out DIR`):

```text
webin-runs/reads/
├── results.tsv              record of every row on each service
├── report.md                report of the latest run
├── manifests/<name>.txt     the Webin-CLI manifest of each row
├── logs/<service>/<name>.log      full Webin-CLI output of each row
├── webin/<service>/<name>/        Webin-CLI's own files for each row
└── history/<timestamp>/     results.tsv and report.md before each run
```

`<service>` is `test` or `production`; `<name>` is the `experiment_name`
made safe for file names. Only one run at a time may use a folder.

While running, the tool prints a line per row and then a summary
(shortened, from a second run after fixing one row):

```text
SKIPPED           row   2  soil_1  experiment ERX1234561, run ERR1234561, submission ERA1234561
SUBMITTED         row   8  soil_7  0.1s  experiment ERX1234565, run ERR1234565, submission ERA1234565
FAILED            row   4  soil_3  0.4s  Invalid quality score in read soil_3.1 [line: 4]
─────────────────── ENA TEST submit: 5 of 7 rows submitted ───────────────────
Took 0.4s with 4 jobs, about 1.5x faster than running one at a time.
```

**report.md** says what happened, in plain language (excerpt):

```markdown
# Submission to the ENA TEST service: 5 of 7 succeeded

> **Attention: `soil_1` (sheet row 2).** This row has changed since it was submitted to ENA TEST as experiment ERX1234561, run ERR1234561, submission ERA1234561 and was NOT sent again. To deposit the changed data, give the row a new experiment_name.

### Failed (2)

#### `soil_3` (sheet row 4)

- Invalid quality score in read soil_3.1 [line: 4]
- Sequence length 0 in read soil_3.9 [line: 37]

Full log: `/home/me/project/webin-runs/reads/logs/test/soil_3.log`
```

**results.tsv** is the lasting record: one line per row per service (TEST
and PRODUCTION side by side), kept across runs, opening in any spreadsheet
program. A `SUBMITTED` line is never overwritten. Excerpt (some columns
left out):

```text
alias   row  status     environment  accessions
soil_1  2    SUBMITTED  test         experiment=ERX1234561;run=ERR1234561;submission=ERA1234561
soil_3  4    FAILED     test
```

Exit codes: `0` every row succeeded or was already done; `1` some row did
not (or the results could not be saved); `2` usage or setup problem,
nothing sent; `130`/`143`/`129` interrupted by Ctrl-C, SIGTERM or SIGHUP,
after writing the reports.

## When things go wrong

**Failed rows.** Read the messages in `report.md` (and the row's log), fix
the sheet or the files, and run the same command again. Rows done on that
service are shown as `SKIPPED` with their accessions; only the rest run.
For `validate`, a validated row runs again if its sheet values or data
files (size or modification time) have changed; `--rerun` validates all
unsubmitted rows again. A TEST result never counts for PRODUCTION.

**A submitted row is never sent again**, even if you change it; the report
then shows an *Attention* note like the one above. To deposit changed data,
give the row a new `experiment_name`. To start a completely fresh record
(for example to repeat a TEST submission), use a new `--out` folder.

**"Nothing was sent: Webin-CLI says 'Nothing to submit...'"** Webin-CLI
remembers what it submitted from each row's `webin/<service>/<name>/`
folder and refuses to send it twice. The row is `FAILED`, but it was very
likely submitted earlier without the tool recording it (for example after
`results.tsv` was deleted, or the tool was killed at that moment). Find
its accessions in `history/*/report.md` or the Webin portal (TEST:
https://wwwdev.ebi.ac.uk/ena/submit/webin/, PRODUCTION:
https://www.ebi.ac.uk/ena/submit/webin/). Do not try to force it again.

**"The outcome is unknown."** Webin-CLI finished without a receipt or
accession, or the run was stopped while a row was being submitted. Check
the row's log and look for the row in the Webin portal before submitting
again. If it is there, note its accessions and remove the row from the
sheet; if not, run the same command again.

**Interrupted runs.** Ctrl-C (or Slurm `scancel` and time limits, which
send SIGTERM) stops the running Webin-CLI processes, marks unfinished rows
`CANCELLED` and writes the reports. `results.tsv` is also updated after
every finished row, so even a hard kill loses nothing already done. Run
the same command again to carry on.

**Where to look:** `report.md`, then `logs/<service>/<name>.log` (full
Webin-CLI output), then Webin-CLI's own files in `webin/<service>/<name>/`.

## Running rows in parallel

Each row runs in its own Webin-CLI Java process. Most of the time goes on
reading and uploading files and waiting for ENA, so rows run in parallel:
`--jobs N` (default 4) sets how many at once, and `--java-mem` (default
`1g`) the memory limit of each.

- Start with the default of 4. On a cluster node, 8 is a reasonable try.
- Allow at least `--jobs` × `--java-mem` of memory, plus headroom; the tool
  warns if this exceeds the machine's memory.
- More than 16 rarely helps (ENA may throttle you); the tool warns.

The maintainers have not measured how this scales against the real ENA
service; these are starting points, not tested figures.

On Slurm, set the credentials in your shell first; `sbatch` passes your
environment to the job by default, so the password is never in a script.
The compute node must be able to reach ENA.

```bash
sbatch --cpus-per-task=8 --mem=12G --wrap "bulk-webincli validate reads.tsv --jobs 8"
```

### Measuring the benefit on your system

`synth` writes realistic synthetic 16S amplicon reads and a matching sheet.
Register a study and a sample on the TEST service (Webin TEST portal, link
above) on the day you run this, since TEST discards them within a day:

```bash
bulk-webincli synth bench --samples 16 --size-mb 90 \
    --study PRJEB12345 --sample ERS1234567
cd bench
for jobs in 1 4 8; do
    bulk-webincli validate reads.tsv --test --jobs "$jobs" --out "runs/jobs-$jobs"
done
grep -H "Wall time" runs/jobs-*/report.md
```

Each run needs its own `--out` (in one folder the second run would skip
everything). This writes about 2.9 GB. Compare the wall times. Never submit
synthetic data to PRODUCTION.

## Options

| Option | Commands | Default | Meaning |
|---|---|---|---|
| `--test` | validate, submit | | Use the ENA TEST service |
| `--production` | submit | | Use the real ENA service |
| `--rerun` | validate | off | Validate again rows that passed before |
| `--data-dir DIR` | check, validate, submit | the sheet's folder | Where the sheet's file paths start |
| `-o`, `--out DIR` | check, validate, submit | `webin-runs/<sheet name>` next to the sheet | Output folder |
| `-j`, `--jobs N` | validate, submit | 4 | Rows run at the same time |

Advanced options (`--java-mem`, `--center-name` for broker accounts,
`--ascp` for Aspera uploads, `--jar`), the `synth` and `fetch-jar`
options and the full list of sheet columns are in
[docs/reference.md](docs/reference.md); `bulk-webincli COMMAND --help`
shows them too.

## Migrating from `bulk_webincli.py`

| Old option | Now |
|---|---|
| `-u`, `-p` (username, password) | `WEBIN_USERNAME`, `WEBIN_PASSWORD` or the prompt |
| `-g` (context) | Removed: reads only |
| `-s` (spreadsheet) | The `SHEET` argument |
| `-d` (directory) | `--data-dir` for the data files; outputs go to `--out` |
| `-m validate` / `-m submit` | The `validate` / `submit` commands |
| `-t` (test) | `--test` (`submit` needs `--test` or `--production`) |
| `-pc N` (parallel) | `--jobs N` (default 4) |
| `-c` (center name), `-a` (Aspera) | `--center-name`, `--ascp` |
| `-w` (jar path) | `fetch-jar`, or `--jar` / `WEBIN_CLI_JAR` |

Old spreadsheets keep working: the original column names, including
`uploaded file 1` and `uploaded file 2`, are accepted. Unknown columns are
now an error instead of being copied into the manifest. Outputs moved from
`manifests/`, `submissions/` and `failed_validation.txt` in the `-d` folder
to `webin-runs/<sheet name>/`, and manifests are named after
`experiment_name`.

## Credits and licence

Written by Nadim Rahman and Colman O'Cathail at EMBL-EBI
([nadimm-rahman/ena-bulk-webincli](https://github.com/nadimm-rahman/ena-bulk-webincli));
this fork, rewritten for current Webin-CLI, is maintained by Anthony
Duncan. If it helps your work, please cite
https://github.com/apduncan/ena-bulk-webincli. Contributions are welcome:
see [CONTRIBUTING.md](CONTRIBUTING.md).

Licensed under the [Apache License 2.0](LICENSE).
