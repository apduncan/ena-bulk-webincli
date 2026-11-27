"""Synthetic amplicon read generator for benchmarks and tests.

Writes gzip-compressed FASTQ files that look like 16S V3-V4 amplicon
sequencing from an Illumina MiSeq, plus a matching ``reads.tsv`` sheet
in the legacy column format. The data is random but structured like
the real thing so that compression ratios, validation work and upload
sizes are realistic:

* Each sample has a few hundred template amplicons derived from a
  handful of "ancestral" sequences, flanked by the 341F/785R primer
  pair, with a skewed (Zipf-like) abundance distribution.
* R1 is the first ``read_length`` bases of a template and R2 the
  reverse complement of its last ``read_length`` bases. Each read gets
  independent substitution errors, more likely towards its 3' end.
* Qualities are Phred+33, high at the 5' end and declining towards
  the 3' end with per-read and per-base noise, snapped to a few bins
  between Q2 and Q38 as recent Illumina software does. They are drawn
  from a per-sample pool of pre-generated strings, which is large
  enough that gzip rarely finds a repeat inside its window.
* Headers follow the Illumina CASAVA 1.8 convention and are unique.

Sizes: ``size_mb`` is in decimal megabytes (1 MB = 1,000,000 bytes) of
*compressed* output for R1; R2 has the same read count and a similar
size. Files are written with gzip level 3: on this kind of data it is
about three times faster than the default level 6 for roughly 10%
larger output. With the model below the compression ratio is about
4.4x, within the 4-6x typical of real 16S ``fastq.gz`` files. A 90 MB
paired sample (about 700,000 read pairs) takes about 11 s on one core.

Everything is deterministic: each sample's random generator is seeded
from ``(seed, sample index)`` and the gzip header carries no file name
or timestamp, so the same configuration always produces byte-identical
files, independent of the number of worker processes.
"""

import bisect
import csv
import gzip
import math
import multiprocessing
import os
import random
import re
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from ena_bulk_webincli import __version__

__all__ = [
    "SHEET_NAME",
    "SynthConfig",
    "SynthResult",
    "SynthSample",
    "generate",
    "placeholders_used",
]

_DEFAULT_STUDY = "PRJEB00000"
_DEFAULT_SAMPLE = "SAMEA0000000"
SHEET_NAME = "reads.tsv"
_MIN_READ_LENGTH = 50
_PREFIX_RE = re.compile(r"[A-Za-z0-9_-]+")
_ACCESSION_RE = re.compile(r"[^\s]+")

# Universal 16S V3-V4 primers (341F / 785R) in IUPAC notation.
_FWD_PRIMER = "CCTACGGGNGGCWGCAG"
_REV_PRIMER = "GACTACHVGGGTATCTAATCC"
_IUPAC = {
    "A": "A",
    "C": "C",
    "G": "G",
    "T": "T",
    "R": "AG",
    "Y": "CT",
    "S": "CG",
    "W": "AT",
    "K": "GT",
    "M": "AC",
    "B": "CGT",
    "D": "AGT",
    "H": "ACT",
    "V": "ACG",
    "N": "ACGT",
}
_COMPLEMENT = str.maketrans("ACGTN", "TGCAN")
_ALTERNATIVES = {"A": "CGT", "C": "AGT", "G": "ACT", "T": "ACG"}

# Template model.
_ANCESTORS = 8
_TEMPLATES_MIN = 200
_TEMPLATES_MAX = 400
_DIVERGENCE = 0.06
_ZIPF_EXPONENT = 1.1

# Read error model: mean substitutions per base for R1 and R2 (spread
# along the read following the 3'-rising error probability implied by
# the mean quality curve), a global scale (0 disables errors), the rate
# of reads with one N base and the cap on substitutions per read.
_ERROR_RATE = (0.002, 0.004)
_ERROR_SCALE = 1.0
_N_RATE = 0.0002
_MAX_ERRORS = 8

# Quality model: (Q at 5' end, total drop by the 3' end) per mate,
# per-read (offset, weight) profiles, per-base noise s.d. at the 5' and
# 3' ends, rate and size of quality dips, segment length of the
# translation tables, pool size, Phred range and bins.
_QUALITY_CURVE = ((37.0, 10.0), (36.0, 15.0))
_PROFILES = ((0.0, 0.55), (-2.0, 0.25), (-5.0, 0.15), (-10.0, 0.05))
_QUALITY_NOISE = (0.8, 2.5)
_QUALITY_DIP_RATE = 0.06
_QUALITY_SEGMENT = 10
_QUALITY_POOL = 4096
_Q_MIN = 2
_Q_MAX = 40
_Q_BINS = (2, 14, 21, 27, 32, 36, 38)

# Header model (MiSeq v3 flow cell tiles, coordinate ranges).
_TILES = tuple(
    surface * 1000 + 100 + tile for surface in (1, 2) for tile in range(1, 20)
)
_X_MIN = 1000
_X_MAX = 29000
_Y_MAX = 29000
_X_STEP = 60
_Y_STEP = 3

# Batching: reads per batch are adapted to approach the target size.
_FIRST_BATCH = 256
_MIN_BATCH = 16
_MAX_BATCH = 8192
_COMPRESSLEVEL = 3


@dataclass(frozen=True)
class SynthConfig:
    """Parameters of a synthetic data set.

    Attributes:
        samples: Number of samples (one run each) to generate.
        size_mb: Target compressed size of each R1 file in decimal
            megabytes (1 MB = 1,000,000 bytes).
        paired: Write R1 and R2 files; otherwise single-end R1 only.
        read_length: Length of every read in bases.
        study: Study accession written to the sheet.
        sample: Sample accession written to the sheet.
        seed: Seed of the random generators.
        prefix: Prefix of the sample names and file names.
        jobs: Worker processes; ``None`` means one per sample up to
            the number of CPUs.
    """

    samples: int = 8
    size_mb: float = 90.0
    paired: bool = True
    read_length: int = 250
    study: str = _DEFAULT_STUDY
    sample: str = _DEFAULT_SAMPLE
    seed: int = 1
    prefix: str = "synth"
    jobs: int | None = None

    def __post_init__(self) -> None:
        """Validate the parameters.

        Raises:
            ValueError: If any parameter is out of range or malformed.
        """
        if self.samples < 1:
            raise ValueError("samples must be at least 1")
        if not self.size_mb > 0 or not math.isfinite(self.size_mb):
            raise ValueError("size_mb must be a positive number")
        if self.read_length < 1:
            raise ValueError("read_length must be positive")
        if self.read_length < _MIN_READ_LENGTH:
            raise ValueError(
                f"read_length must be at least {_MIN_READ_LENGTH}"
            )
        if not _PREFIX_RE.fullmatch(self.prefix):
            raise ValueError(
                "prefix may only contain letters, digits, '_' and '-'"
            )
        for label, value in (("study", self.study), ("sample", self.sample)):
            if not _ACCESSION_RE.fullmatch(value):
                raise ValueError(f"{label} must be non-empty, no spaces")
        if self.jobs is not None and self.jobs < 1:
            raise ValueError("jobs must be at least 1")


@dataclass(frozen=True)
class SynthSample:
    """One generated sample.

    Attributes:
        name: Sample (and experiment) name.
        files: Paths of the FASTQ files written (R1, then R2).
        reads: Number of reads in each file (spots).
        bytes: Size of each file in bytes, in the order of ``files``.
    """

    name: str
    files: tuple[Path, ...]
    reads: int
    bytes: tuple[int, ...]


@dataclass(frozen=True)
class SynthResult:
    """Result of :func:`generate`.

    Attributes:
        sheet: Path of the ``reads.tsv`` sheet.
        samples: Generated samples in sample order.
    """

    sheet: Path
    samples: tuple[SynthSample, ...]


def placeholders_used(config: SynthConfig) -> bool:
    """Tell whether the sheet would carry placeholder accessions.

    Args:
        config: Generator configuration.

    Returns:
        True when study or sample is still the built-in placeholder,
        so the sheet is only usable for offline checks.
    """
    return config.study == _DEFAULT_STUDY or config.sample == _DEFAULT_SAMPLE


def generate(
    out_dir: Path,
    config: SynthConfig,
    *,
    on_sample: Callable[[SynthSample], None] | None = None,
) -> SynthResult:
    """Generate synthetic read files and their sheet.

    Args:
        out_dir: Output directory, created if missing.
        config: Generator configuration.
        on_sample: Called in the calling thread with each sample as it
            finishes (in completion order).

    Returns:
        The sheet path and the samples in sample order.

    Raises:
        FileExistsError: If any output file already exists; nothing is
            written in that case.
    """
    out_dir = Path(out_dir)
    names = [_sample_name(config, index) for index in range(config.samples)]
    sheet = out_dir / SHEET_NAME
    targets = [sheet]
    for name in names:
        targets.extend(out_dir / f for f in _file_names(name, config.paired))
    existing = [str(path) for path in targets if path.exists()]
    if existing:
        raise FileExistsError(
            "refusing to overwrite existing files: " + ", ".join(existing)
        )
    out_dir.mkdir(parents=True, exist_ok=True)

    jobs = config.jobs or min(config.samples, os.cpu_count() or 1)
    jobs = min(jobs, config.samples)
    results: dict[int, tuple[SynthSample, int]] = {}
    if jobs == 1:
        for index in range(config.samples):
            results[index] = _generate_sample(out_dir, config, index)
            if on_sample is not None:
                on_sample(results[index][0])
    else:
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(jobs, mp_context=context) as pool:
            futures = {
                pool.submit(_generate_sample, out_dir, config, index): index
                for index in range(config.samples)
            }
            for future in as_completed(futures):
                index = futures[future]
                results[index] = future.result()
                if on_sample is not None:
                    on_sample(results[index][0])

    ordered = [results[index] for index in range(config.samples)]
    _write_sheet(sheet, config, ordered)
    return SynthResult(
        sheet=sheet, samples=tuple(sample for sample, _ in ordered)
    )


def _sample_name(config: SynthConfig, index: int) -> str:
    """Build the name of a sample.

    Args:
        config: Generator configuration.
        index: Zero-based sample index.

    Returns:
        ``<prefix>_<NNN>`` with a 1-based, zero-padded number.
    """
    width = max(3, len(str(config.samples)))
    return f"{config.prefix}_{index + 1:0{width}d}"


def _file_names(name: str, paired: bool) -> tuple[str, ...]:
    """Build the FASTQ file names of a sample.

    Args:
        name: Sample name.
        paired: Whether an R2 file is written.

    Returns:
        The R1 (and R2) file names.
    """
    mates = (1, 2) if paired else (1,)
    return tuple(f"{name}_{mate}.fastq.gz" for mate in mates)


def _sample_rng(seed: int, index: int) -> random.Random:
    """Create the random generator of one sample.

    Args:
        seed: Data set seed.
        index: Zero-based sample index.

    Returns:
        A generator that depends only on ``seed`` and ``index``.
    """
    return random.Random(f"synth:{seed}:{index}")  # noqa: S311


def _reverse_complement(seq: str) -> str:
    """Reverse-complement a DNA sequence.

    Args:
        seq: Sequence over ACGTN.

    Returns:
        The reverse complement.
    """
    return seq.translate(_COMPLEMENT)[::-1]


def _resolve(rng: random.Random, iupac: str) -> str:
    """Resolve IUPAC ambiguity codes to random concrete bases.

    Args:
        rng: Random generator.
        iupac: Sequence in IUPAC notation.

    Returns:
        A sequence over ACGT.
    """
    return "".join(rng.choice(_IUPAC[code]) for code in iupac)


def _random_seq(rng: random.Random, length: int) -> str:
    """Draw a uniformly random DNA sequence.

    Args:
        rng: Random generator.
        length: Sequence length.

    Returns:
        A sequence over ACGT.
    """
    return "".join(rng.choices("ACGT", k=length))


def _mutate(
    rng: random.Random, seq: str, count: int, weights: list[float]
) -> str:
    """Substitute bases at random positions.

    Args:
        rng: Random generator.
        seq: Sequence over ACGT.
        count: Number of substitutions to make.
        weights: Cumulative weights of the positions, one per base.

    Returns:
        The mutated sequence (positions may repeat).
    """
    random_ = rng.random
    total = weights[-1]
    for _ in range(count):
        pos = bisect.bisect(weights, random_() * total)
        alt = _ALTERNATIVES[seq[pos]][int(random_() * 3)]
        seq = seq[:pos] + alt + seq[pos + 1 :]
    return seq


def _cumulative(weights: list[float]) -> list[float]:
    """Return the running sums of weights.

    Args:
        weights: Non-negative weights.

    Returns:
        Cumulative sums, same length.
    """
    total = 0.0
    out = []
    for weight in weights:
        total += weight
        out.append(total)
    return out


def _mean_quality(mate: int, fraction: float) -> float:
    """Mean quality of a base at a relative position.

    Args:
        mate: 0 for R1, 1 for R2.
        fraction: Position in the read, 0 (5' end) to 1 (3' end).

    Returns:
        The mean Phred score at that position.
    """
    start, drop = _QUALITY_CURVE[mate]
    return start - drop * fraction**2.5


class _SampleModel:
    """Random model of one sample: templates, errors, qualities, headers.

    Attributes:
        rng: The sample's random generator.
        read_length: Read length.
        paired: Whether R2 reads are drawn.
        templates: Template amplicons.
        weights: Cumulative abundance weights of the templates.
        reads: Per-template (R1, R2) sequences.
        insert_size: Abundance-weighted mean template length.
    """

    def __init__(self, config: SynthConfig, index: int) -> None:
        """Draw the model of a sample.

        Args:
            config: Generator configuration.
            index: Zero-based sample index.
        """
        self.rng = rng = _sample_rng(config.seed, index)
        self.read_length = length = config.read_length
        self.paired = config.paired
        self.templates = self._make_templates(length)
        abundance = [
            1.0 / (rank + 1) ** _ZIPF_EXPONENT
            for rank in range(len(self.templates))
        ]
        rng.shuffle(abundance)
        self.weights = _cumulative(abundance)
        self.reads = [
            (t[:length], _reverse_complement(t[-length:]))
            for t in self.templates
        ]
        self.insert_size = round(
            sum(
                len(t) * w
                for t, w in zip(self.templates, abundance, strict=True)
            )
            / sum(abundance)
        )
        self._error_cdf = []
        self._error_positions = []
        for mate in (0, 1):
            per_base = [
                10 ** (-_mean_quality(mate, (i + 0.5) / length) / 10)
                for i in range(length)
            ]
            mean = _ERROR_RATE[mate] * length * _ERROR_SCALE
            self._error_cdf.append(_poisson_cdf(mean))
            self._error_positions.append(_cumulative(per_base))
        self._qualities = [self._quality_pool(mate) for mate in (0, 1)]
        self._instrument = f"M{rng.randint(10000, 99999)}"
        self._run = rng.randint(1, 999)
        flowcell = "".join(
            rng.choices("ABCDEFGHJKLMNPRSTVWXYZ0123456789", k=5)
        )
        self._flowcell = f"000000000-{flowcell}"
        index_seq = _random_seq(rng, 8) + "+" + _random_seq(rng, 8)
        self._index = index_seq
        self._lane = 1
        self._tile = 0
        self._x = _X_MIN
        self._y = 1 + rng.randint(0, 100)

    def _make_templates(self, read_length: int) -> list[str]:
        """Draw the template amplicons of the sample.

        Args:
            read_length: Read length; templates are longer than this.

        Returns:
            Templates over ACGT, primer to reverse-complemented primer.
        """
        rng = self.rng
        shortest = read_length + 10
        longest = int(read_length * 1.8)
        centre = rng.randint(int(read_length * 1.3), longest)
        spread = max(1, centre // 25)
        flanks = len(_FWD_PRIMER) + len(_REV_PRIMER)
        ancestors = [
            _random_seq(rng, longest + spread - flanks)
            for _ in range(_ANCESTORS)
        ]
        count = rng.randint(_TEMPLATES_MIN, _TEMPLATES_MAX)
        uniform = _cumulative([1.0] * len(ancestors[0]))
        templates = []
        for _ in range(count):
            body = rng.choice(ancestors)
            body = _mutate(rng, body, int(len(body) * _DIVERGENCE), uniform)
            length = rng.randint(centre - spread, centre + spread)
            length = min(max(length, shortest), longest) - flanks
            cut = len(body) - length
            start = rng.randint(0, length)
            body = body[:start] + body[start + cut :]
            templates.append(
                _resolve(rng, _FWD_PRIMER)
                + body
                + _reverse_complement(_resolve(rng, _REV_PRIMER))
            )
        return templates

    def _quality_pool(self, mate: int) -> list[str]:
        """Pre-generate quality strings for one mate.

        Each read is split into short segments; every segment has a
        translation table mapping random bytes to qualities drawn from
        that segment's distribution, so a string costs one
        ``randbytes`` call plus a ``translate`` per segment.

        Args:
            mate: 0 for R1, 1 for R2.

        Returns:
            Quality strings of ``read_length`` Phred+33 characters.
        """
        rng = self.rng
        length = self.read_length
        bounds = [
            (start, min(start + _QUALITY_SEGMENT, length))
            for start in range(0, length, _QUALITY_SEGMENT)
        ]
        snap = {
            q: 33 + min(_Q_BINS, key=lambda b, q=q: abs(b - q))
            for q in range(_Q_MIN, _Q_MAX + 1)
        }
        profiles = []
        for offset, _ in _PROFILES:
            tables = []
            for start, end in bounds:
                fraction = (start + end) / 2 / length
                mean = _mean_quality(mate, fraction)
                low, high = _QUALITY_NOISE
                spread = low + (high - low) * fraction
                values = []
                for _ in range(256):
                    q = mean + offset + rng.gauss(0.0, spread)
                    if rng.random() < _QUALITY_DIP_RATE:
                        q -= rng.expovariate(1 / 10)
                    values.append(snap[min(max(round(q), _Q_MIN), _Q_MAX)])
                tables.append((start, end, bytes(values)))
            profiles.append(tables)
        cdf = _cumulative([weight for _, weight in _PROFILES])
        pool = []
        for _ in range(_QUALITY_POOL):
            tables = profiles[bisect.bisect(cdf, rng.random() * cdf[-1])]
            noise = rng.randbytes(length)
            pool.append(
                b"".join(
                    noise[start:end].translate(table)
                    for start, end, table in tables
                ).decode("ascii")
            )
        return pool

    def batch(self, count: int) -> tuple[str, str]:
        """Draw a batch of read pairs as FASTQ text.

        Args:
            count: Number of read pairs.

        Returns:
            The R1 and R2 FASTQ records of the batch (R2 is empty
            when the sample is single-end).
        """
        rng = self.rng
        random_ = rng.random
        reads = self.reads
        picks = rng.choices(
            range(len(reads)), cum_weights=self.weights, k=count
        )
        cdf1, cdf2 = self._error_cdf
        pos1, pos2 = self._error_positions
        quals1, quals2 = self._qualities
        npool = len(quals1)
        bisect_ = bisect.bisect
        paired = self.paired
        n_rate = _N_RATE
        index = self._index
        prefix = f"@{self._instrument}:{self._run}:{self._flowcell}:"
        lane, tile, x, y = self._lane, self._tile, self._x, self._y
        out1 = []
        out2 = []
        for pick in picks:
            seq1, seq2 = reads[pick]
            errors = bisect_(cdf1, random_())
            if errors:
                seq1 = _mutate(rng, seq1, errors, pos1)
            qual1 = quals1[int(random_() * npool)]
            if random_() < n_rate:
                seq1, qual1 = self._add_n(seq1, qual1)
            x += 1 + int(random_() * _X_STEP)
            if x > _X_MAX:
                x = _X_MIN + int(random_() * _X_STEP)
                y += 1 + int(random_() * _Y_STEP)
                if y > _Y_MAX:
                    y = 1 + int(random_() * _Y_STEP)
                    tile += 1
                    if tile == len(_TILES):
                        tile = 0
                        lane += 1
            name = f"{prefix}{lane}:{_TILES[tile]}:{x}:{y}"
            out1.append(f"{name} 1:N:0:{index}\n{seq1}\n+\n{qual1}\n")
            if paired:
                errors = bisect_(cdf2, random_())
                if errors:
                    seq2 = _mutate(rng, seq2, errors, pos2)
                qual2 = quals2[int(random_() * npool)]
                if random_() < n_rate:
                    seq2, qual2 = self._add_n(seq2, qual2)
                out2.append(f"{name} 2:N:0:{index}\n{seq2}\n+\n{qual2}\n")
        self._lane, self._tile, self._x, self._y = lane, tile, x, y
        return "".join(out1), "".join(out2)

    def _add_n(self, seq: str, qual: str) -> tuple[str, str]:
        """Replace one base by N with quality Q2.

        Args:
            seq: Read sequence.
            qual: Read qualities.

        Returns:
            The patched sequence and qualities.
        """
        pos = int(self.rng.random() * len(seq))
        return (
            seq[:pos] + "N" + seq[pos + 1 :],
            qual[:pos] + "#" + qual[pos + 1 :],
        )


def _poisson_cdf(mean: float) -> list[float]:
    """Cumulative Poisson probabilities for 0.._MAX_ERRORS - 1 events.

    Used with ``bisect`` on a uniform draw: the insertion point is the
    number of events, capped at ``_MAX_ERRORS``.

    Args:
        mean: Expected number of events.

    Returns:
        ``P(X <= k)`` for ``k`` in ``0.._MAX_ERRORS - 1``.
    """
    term = math.exp(-mean)
    total = term
    out = [total]
    for k in range(1, _MAX_ERRORS):
        term *= mean / k
        total += term
        out.append(total)
    return out


def _generate_sample(
    out_dir: Path, config: SynthConfig, index: int
) -> tuple[SynthSample, int]:
    """Write the FASTQ files of one sample.

    Runs in a worker process. Batches of reads are written until the
    compressed R1 file reaches the target size; the compressor is
    sync-flushed after every batch so that the position of the raw
    file is an exact measure of the compressed size so far. Batch
    sizes shrink as the target approaches, so the overshoot is small.

    Args:
        out_dir: Output directory.
        config: Generator configuration.
        index: Zero-based sample index.

    Returns:
        The sample and its insert size.
    """
    name = _sample_name(config, index)
    paths = tuple(out_dir / f for f in _file_names(name, config.paired))
    target = config.size_mb * 1_000_000
    model = _SampleModel(config, index)
    raws = [path.open("xb") for path in paths]
    try:
        zips = [
            gzip.GzipFile(
                filename="",
                mode="wb",
                fileobj=raw,
                compresslevel=_COMPRESSLEVEL,
                mtime=0,
            )
            for raw in raws
        ]
        reads = 0
        size = 0
        count = _FIRST_BATCH
        while size < target:
            texts = model.batch(count)
            for gz, text in zip(zips, texts, strict=False):
                gz.write(text.encode("ascii"))
                gz.flush()
            reads += count
            size = raws[0].tell()
            per_read = size / reads
            remaining = (target - size) / per_read
            count = min(max(int(remaining / 2), _MIN_BATCH), _MAX_BATCH)
        for gz in zips:
            gz.close()
    finally:
        for raw in raws:
            raw.close()
    sizes = tuple(path.stat().st_size for path in paths)
    sample = SynthSample(name=name, files=paths, reads=reads, bytes=sizes)
    return sample, model.insert_size


def _write_sheet(
    sheet: Path,
    config: SynthConfig,
    samples: list[tuple[SynthSample, int]],
) -> None:
    """Write the reads sheet in the legacy column format.

    Args:
        sheet: Path of the sheet.
        config: Generator configuration.
        samples: Samples with their insert sizes, in sample order.
    """
    header = [
        "study_accession",
        "sample_accession",
        "experiment_name",
        "sequencing_platform",
        "sequencing_instrument",
        "library_name",
        "library_source",
        "library_selection",
        "library_strategy",
        "library_description",
    ]
    if config.paired:
        header += ["insert_size", "uploaded file 1", "uploaded file 2"]
    else:
        header += ["uploaded file 1"]
    description = (
        f"Synthetic 16S amplicon reads generated by ena-bulk-webincli "
        f"{__version__} (synth); not real sequencing data"
    )
    with sheet.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        for sample, insert_size in samples:
            row = [
                config.study,
                config.sample,
                sample.name,
                "ILLUMINA",
                "Illumina MiSeq",
                sample.name,
                "METAGENOMIC",
                "PCR",
                "AMPLICON",
                description,
            ]
            if config.paired:
                row.append(str(insert_size))
            row += [path.name for path in sample.files]
            writer.writerow(row)
