"""Tests for the synthetic amplicon read generator."""

import csv
import gzip
import hashlib
import re
from pathlib import Path

import pytest

from ena_bulk_webincli import synth
from ena_bulk_webincli.synth import (
    SHEET_NAME,
    SynthConfig,
    SynthResult,
    SynthSample,
    generate,
    placeholders_used,
)

TINY = 0.05
HEADER_RE = re.compile(
    r"^@(M\d{5}:\d+:000000000-[A-Z0-9]{5}:\d+:\d{4}:\d+:\d+) "
    r"([12]):N:0:([ACGT]{8}\+[ACGT]{8})$"
)
PAIRED_HEADER = [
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
    "insert_size",
    "uploaded file 1",
    "uploaded file 2",
]


def _records(path: Path) -> list[tuple[str, str, str, str]]:
    with gzip.open(path, "rt", encoding="ascii") as handle:
        lines = handle.read().split("\n")
    assert lines[-1] == ""
    lines = lines[:-1]
    assert len(lines) % 4 == 0
    return [tuple(lines[i : i + 4]) for i in range(0, len(lines), 4)]


def _tiny(**kwargs: object) -> SynthConfig:
    params = {"samples": 1, "size_mb": TINY, "jobs": 1}
    params.update(kwargs)
    return SynthConfig(**params)


def _digest(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()  # noqa: S324


def _revcomp(seq: str) -> str:
    return seq.translate(str.maketrans("ACGTN", "TGCAN"))[::-1]


def _hamming(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(a, b, strict=True))


def test_generate_writes_valid_fastq(tmp_path: Path) -> None:
    """Every record is 4-line FASTQ with valid header, bases, qualities."""
    result = generate(tmp_path, _tiny())
    sample = result.samples[0]
    assert [f.name for f in sample.files] == [
        "synth_001_1.fastq.gz",
        "synth_001_2.fastq.gz",
    ]
    for mate, path in enumerate(sample.files, start=1):
        assert path.read_bytes()[:2] == b"\x1f\x8b"
        records = _records(path)
        assert len(records) == sample.reads
        names = set()
        for header, seq, plus, qual in records:
            match = HEADER_RE.match(header)
            assert match, header
            assert match.group(2) == str(mate)
            names.add(match.group(1))
            assert plus == "+"
            assert len(seq) == len(qual) == 250
            assert set(seq) <= set("ACGTN")
            assert all("#" <= c <= "I" for c in qual)
        assert len(names) == len(records)


def test_generate_gzip_header_has_no_name_or_mtime(tmp_path: Path) -> None:
    """The gzip header carries mtime 0 and no file name."""
    sample = generate(tmp_path, _tiny()).samples[0]
    head = sample.files[0].read_bytes()[:10]
    assert head[3] & 0x08 == 0
    assert head[4:8] == b"\x00\x00\x00\x00"


def test_generate_mates_match(tmp_path: Path) -> None:
    """R1 and R2 have equal counts and headers differing only by mate."""
    sample = generate(tmp_path, _tiny()).samples[0]
    r1, r2 = (_records(path) for path in sample.files)
    assert len(r1) == len(r2) == sample.reads
    for a, b in zip(r1, r2, strict=True):
        assert a[0].replace(" 1:N:0:", " 2:N:0:") == b[0]


def test_generate_r2_is_reverse_complement_of_template_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without errors, R1/R2 are the start and revcomp end of a template."""
    monkeypatch.setattr(synth, "_ERROR_SCALE", 0.0)
    monkeypatch.setattr(synth, "_N_RATE", 0.0)
    config = _tiny()
    sample = generate(tmp_path, config).samples[0]
    model = synth._SampleModel(config, 0)
    pairs = {(t[:250], _revcomp(t[-250:])): len(t) for t in model.templates}
    assert all(250 < length <= 450 for length in pairs.values())
    r1, r2 = (_records(path) for path in sample.files)
    for a, b in zip(r1, r2, strict=True):
        assert (a[1], b[1]) in pairs
        assert a[1].startswith("CCTACGGG")
        assert b[1].startswith("GACTAC")


def test_generate_reads_have_few_errors(tmp_path: Path) -> None:
    """With errors, reads stay within a few substitutions of a template."""
    config = _tiny()
    sample = generate(tmp_path, config).samples[0]
    model = synth._SampleModel(config, 0)
    starts = [t[:250] for t in model.templates]
    ends = [_revcomp(t[-250:]) for t in model.templates]
    r1, r2 = (_records(path) for path in sample.files)
    distances = []
    for records, refs in ((r1, starts), (r2, ends)):
        index: dict[str, list[str]] = {}
        for ref in refs:
            index.setdefault(ref[20:40], []).append(ref)
        for record in records[:200]:
            seq = record[1]
            candidates = index.get(seq[20:40], refs)
            distances.append(min(_hamming(seq, r) for r in candidates))
    assert max(distances) <= synth._MAX_ERRORS + 1
    assert any(d > 0 for d in distances)
    assert sum(distances) / len(distances) < 3


def test_generate_quality_declines_towards_3_end(tmp_path: Path) -> None:
    """Mean quality of the first bases exceeds that of the last bases."""
    sample = generate(tmp_path, _tiny()).samples[0]
    for path in sample.files:
        records = _records(path)
        head = sum(ord(c) for r in records for c in r[3][:20])
        tail = sum(ord(c) for r in records for c in r[3][-20:])
        assert head > tail * 1.1


def test_generate_adds_n_with_low_quality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An N base always carries quality '#'."""
    monkeypatch.setattr(synth, "_N_RATE", 1.0)
    sample = generate(tmp_path, _tiny()).samples[0]
    for path in sample.files:
        for _, seq, _, qual in _records(path):
            assert "N" in seq
            for pos, base in enumerate(seq):
                if base == "N":
                    assert qual[pos] == "#"


def test_generate_size_reaches_target(tmp_path: Path) -> None:
    """The R1 file reaches the target size and does not overshoot much."""
    sample = generate(tmp_path, _tiny()).samples[0]
    assert TINY * 1e6 <= sample.bytes[0] <= TINY * 1e6 * 1.25
    assert sample.bytes == tuple(f.stat().st_size for f in sample.files)
    assert 0.8 < sample.bytes[1] / sample.bytes[0] < 1.2


def test_generate_is_deterministic(tmp_path: Path) -> None:
    """The same seed gives identical bytes; another seed differs."""
    first = generate(tmp_path / "a", _tiny()).samples[0]
    again = generate(tmp_path / "b", _tiny()).samples[0]
    other = generate(tmp_path / "c", _tiny(seed=2)).samples[0]
    for x, y, z in zip(first.files, again.files, other.files, strict=True):
        assert x.read_bytes() == y.read_bytes()
        assert x.read_bytes() != z.read_bytes()


def test_generate_parallel_matches_serial(tmp_path: Path) -> None:
    """Running with two worker processes gives the same bytes as one."""
    serial = generate(tmp_path / "a", _tiny(samples=2, jobs=1))
    parallel = generate(tmp_path / "b", _tiny(samples=2, jobs=2))
    assert [s.reads for s in serial.samples] == [
        s.reads for s in parallel.samples
    ]
    for x, y in zip(serial.samples, parallel.samples, strict=True):
        for a, b in zip(x.files, y.files, strict=True):
            assert a.read_bytes() == b.read_bytes()
    assert serial.sheet.read_text().replace(
        str(tmp_path / "a"), ""
    ) == parallel.sheet.read_text().replace(str(tmp_path / "b"), "")


def test_generate_samples_differ(tmp_path: Path) -> None:
    """Every file of every sample has a distinct MD5."""
    result = generate(tmp_path, _tiny(samples=3))
    digests = [_digest(f) for s in result.samples for f in s.files]
    assert len(set(digests)) == len(digests) == 6
    assert [s.name for s in result.samples] == [
        "synth_001",
        "synth_002",
        "synth_003",
    ]


def test_generate_single_end(tmp_path: Path) -> None:
    """Single-end mode writes R1 only and omits the paired-only columns."""
    result = generate(tmp_path, _tiny(paired=False, prefix="se-run"))
    sample = result.samples[0]
    assert [f.name for f in sample.files] == ["se-run_001_1.fastq.gz"]
    assert len(sample.bytes) == 1
    assert not (tmp_path / "se-run_001_2.fastq.gz").exists()
    assert len(_records(sample.files[0])) == sample.reads
    with result.sheet.open(newline="") as handle:
        rows = list(csv.reader(handle, delimiter="\t"))
    assert rows[0] == [
        c for c in PAIRED_HEADER if c not in ("insert_size", "uploaded file 2")
    ]
    assert rows[1][2] == "se-run_001"
    assert rows[1][-1] == "se-run_001_1.fastq.gz"
    assert len(rows[1]) == len(rows[0])


def test_generate_writes_sheet(tmp_path: Path) -> None:
    """The sheet has the legacy header and one exact row per sample."""
    config = _tiny(samples=2, study="PRJEB12345", sample="SAMEA7654321")
    result = generate(tmp_path, config)
    assert result.sheet == tmp_path / SHEET_NAME == tmp_path / "reads.tsv"
    text = result.sheet.read_text(encoding="utf-8")
    assert "\r" not in text
    rows = [line.split("\t") for line in text.splitlines()]
    assert rows[0] == PAIRED_HEADER
    assert len(rows) == 3
    for row, sample in zip(rows[1:], result.samples, strict=True):
        description = row[9]
        assert "ynthetic" in description
        assert "ena-bulk-webincli" in description
        insert = int(row[10])
        assert 250 < insert <= 450
        assert row[:9] + row[11:] == [
            "PRJEB12345",
            "SAMEA7654321",
            sample.name,
            "ILLUMINA",
            "Illumina MiSeq",
            sample.name,
            "METAGENOMIC",
            "PCR",
            "AMPLICON",
            f"{sample.name}_1.fastq.gz",
            f"{sample.name}_2.fastq.gz",
        ]
        assert re.fullmatch(r"[A-Za-z0-9_-]+", row[2])


def test_generate_refuses_to_overwrite(tmp_path: Path) -> None:
    """An existing output file aborts the run before anything is written."""
    (tmp_path / "synth_002_2.fastq.gz").write_bytes(b"keep")
    with pytest.raises(FileExistsError, match="synth_002_2"):
        generate(tmp_path, _tiny(samples=2))
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "synth_002_2.fastq.gz"
    ]
    assert (tmp_path / "synth_002_2.fastq.gz").read_bytes() == b"keep"


def test_generate_refuses_existing_sheet(tmp_path: Path) -> None:
    """An existing sheet also aborts the run."""
    (tmp_path / SHEET_NAME).write_text("x")
    with pytest.raises(FileExistsError, match=SHEET_NAME):
        generate(tmp_path, _tiny())


def test_generate_creates_nested_out_dir(tmp_path: Path) -> None:
    """Missing parent directories are created."""
    out = tmp_path / "x" / "y"
    result = generate(out, _tiny())
    assert isinstance(result, SynthResult)
    assert result.samples[0].files[0].parent == out


@pytest.mark.parametrize("jobs", [1, 2])
def test_generate_calls_on_sample_once_per_sample(
    tmp_path: Path, jobs: int
) -> None:
    """The callback sees each sample exactly once."""
    seen: list[SynthSample] = []
    result = generate(
        tmp_path, _tiny(samples=3, jobs=jobs), on_sample=seen.append
    )
    assert sorted(s.name for s in seen) == [s.name for s in result.samples]
    assert set(seen) == set(result.samples)


def test_generate_default_jobs_capped_by_samples(tmp_path: Path) -> None:
    """With jobs unset, a single sample runs in-process."""
    config = SynthConfig(samples=1, size_mb=TINY)
    assert config.jobs is None
    assert generate(tmp_path, config).samples[0].reads > 0


def test_generate_other_read_length(tmp_path: Path) -> None:
    """Reads have the configured length."""
    sample = generate(tmp_path, _tiny(read_length=100)).samples[0]
    for path in sample.files:
        for _, seq, _, qual in _records(path)[:50]:
            assert len(seq) == len(qual) == 100


def test_batch_rolls_over_tiles_and_lanes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coordinates move on to new tiles and lanes and stay unique."""
    monkeypatch.setattr(synth, "_TILES", (1101, 1102))
    monkeypatch.setattr(synth, "_X_MAX", synth._X_MIN + 100)
    monkeypatch.setattr(synth, "_Y_MAX", 20)
    model = synth._SampleModel(_tiny(read_length=50), 0)
    r1, _ = model.batch(2000)
    headers = r1.split("\n")[0::4][:-1]
    assert len(headers) == 2000
    assert len(set(headers)) == 2000
    fields = [h.split(" ")[0].split(":") for h in headers]
    assert {f[4] for f in fields} == {"1101", "1102"}
    assert int(fields[-1][3]) > 1


def test_sample_name_widens_for_many_samples() -> None:
    """Sample numbers are padded to at least three digits."""
    assert synth._sample_name(SynthConfig(samples=5), 0) == "synth_001"
    assert synth._sample_name(SynthConfig(samples=1000), 9) == "synth_0010"


def test_placeholders_used() -> None:
    """Default accessions count as placeholders; real ones do not."""
    assert placeholders_used(SynthConfig())
    assert placeholders_used(SynthConfig(study="PRJEB1"))
    assert placeholders_used(SynthConfig(sample="SAMEA1"))
    assert not placeholders_used(SynthConfig(study="PRJEB1", sample="SAMEA1"))


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"samples": 0}, "samples"),
        ({"size_mb": 0}, "size_mb"),
        ({"size_mb": -1.0}, "size_mb"),
        ({"size_mb": float("nan")}, "size_mb"),
        ({"size_mb": float("inf")}, "size_mb"),
        ({"read_length": 0}, "read_length"),
        ({"read_length": 49}, "read_length"),
        ({"prefix": ""}, "prefix"),
        ({"prefix": "a b"}, "prefix"),
        ({"prefix": "a/b"}, "prefix"),
        ({"study": ""}, "study"),
        ({"sample": "SAM\tEA"}, "sample"),
        ({"jobs": 0}, "jobs"),
    ],
)
def test_config_rejects_invalid(kwargs: dict, message: str) -> None:
    """Out-of-range or malformed parameters raise ValueError."""
    with pytest.raises(ValueError, match=message):
        SynthConfig(**kwargs)


def test_config_defaults() -> None:
    """Defaults match the documented benchmark setup."""
    config = SynthConfig()
    assert (config.samples, config.size_mb, config.paired) == (8, 90.0, True)
    assert (config.read_length, config.seed, config.prefix) == (
        250,
        1,
        "synth",
    )


@pytest.mark.slow
def test_generate_realistic_size_within_tolerance(tmp_path: Path) -> None:
    """A 5 MB target lands within 10% for both mates."""
    sample = generate(tmp_path, _tiny(size_mb=5.0)).samples[0]
    for size in sample.bytes:
        assert abs(size - 5_000_000) <= 500_000
    uncompressed = len(gzip.decompress(sample.files[0].read_bytes()))
    assert 3.5 < uncompressed / sample.bytes[0] < 6.0
