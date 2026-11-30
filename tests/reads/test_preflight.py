import bz2
import gzip
import os
from pathlib import Path

import pytest

from ena_bulk_webincli.reads import preflight
from ena_bulk_webincli.reads.model import FileKind, ReadFile, ReadRow
from ena_bulk_webincli.reads.preflight import check_rows, resolve_file

GZ = gzip.compress(b"@r1\nACGT\n+\nIIII\n", mtime=0)
CONTENT = {
    ".gz": GZ,
    ".bz2": b"BZh91AY&SY",
    ".bam": GZ,
    ".cram": b"CRAM\x03\x00",
}


def write(directory: Path, name: str, data: bytes | None = None) -> Path:
    """Write a data file whose content matches its extension."""
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if data is None:
        data = CONTENT.get(path.suffix.lower(), b"@r1\nACGT\n+\nIIII\n")
    path.write_bytes(data)
    return path


def row(
    number: int, name: str, *paths: str, kind: FileKind = FileKind.FASTQ
) -> ReadRow:
    """A ReadRow with the given data files."""
    return ReadRow(
        row=number,
        name=name,
        study="PRJEB1",
        sample="SAMEA1",
        fields={},
        files=tuple(ReadFile(kind, p) for p in paths),
    )


def test_resolve_file_relative(tmp_path):
    """Relative paths are resolved against the data directory."""
    assert resolve_file("sub/a.fq", tmp_path) == tmp_path / "sub" / "a.fq"


def test_resolve_file_absolute(tmp_path):
    """Absolute paths are used as they are."""
    other = tmp_path / "elsewhere" / "a.fq"
    assert resolve_file(str(other), tmp_path / "data") == other


def test_resolve_file_normalises_dots(tmp_path):
    """'..' and '.' components are resolved."""
    assert resolve_file("./x/../a.fq", tmp_path) == tmp_path / "a.fq"


def test_resolve_file_relative_data_dir(tmp_path, monkeypatch):
    """A relative data directory gives an absolute path."""
    monkeypatch.chdir(tmp_path)
    assert resolve_file("a.fq", Path("data")) == tmp_path / "data" / "a.fq"


def test_check_rows_all_good(tmp_path):
    """Valid rows with existing files have no problems."""
    write(tmp_path, "a_1.fastq.gz")
    write(tmp_path, "a_2.fastq.gz")
    write(tmp_path, "b.fq")
    write(tmp_path, "c.fq.bz2")
    write(tmp_path, "d.bam")
    write(tmp_path, "e.cram")
    rows = [
        row(2, "a", "a_1.fastq.gz", "a_2.fastq.gz"),
        row(3, "b", "b.fq"),
        row(4, "c", "c.fq.bz2"),
        row(5, "d", "d.bam", kind=FileKind.BAM),
        row(6, "e", "e.cram", kind=FileKind.CRAM),
    ]
    assert check_rows(rows, tmp_path) == {}


def test_check_rows_empty():
    """No rows, no problems."""
    assert check_rows([], Path()) == {}


def test_check_rows_absolute_path(tmp_path):
    """Absolute paths are accepted regardless of the data directory."""
    path = write(tmp_path / "x", "a.fq.gz")
    assert check_rows([row(2, "a", str(path))], tmp_path / "y") == {}


def test_check_rows_duplicate_names(tmp_path):
    """Duplicate names are reported on every row, naming the others."""
    write(tmp_path, "a.fq")
    write(tmp_path, "b.fq")
    write(tmp_path, "c.fq")
    write(tmp_path, "d.fq")
    rows = [
        row(2, "dup", "a.fq"),
        row(3, "ok", "b.fq"),
        row(4, "dup", "c.fq"),
        row(5, "dup", "d.fq"),
    ]
    assert check_rows(rows, tmp_path) == {
        2: [
            "experiment_name 'dup' is also used in row(s) 4, 5; every"
            " experiment_name must be unique"
        ],
        4: [
            "experiment_name 'dup' is also used in row(s) 2, 5; every"
            " experiment_name must be unique"
        ],
        5: [
            "experiment_name 'dup' is also used in row(s) 2, 4; every"
            " experiment_name must be unique"
        ],
    }


def test_check_rows_names_case_sensitive_but_clash_on_disk(tmp_path):
    """Names differing only in case are distinct but clash on disk."""
    write(tmp_path, "a.fq")
    write(tmp_path, "b.fq")
    problems = check_rows(
        [row(2, "Sample", "a.fq"), row(3, "sample", "b.fq")], tmp_path
    )
    assert problems == {
        2: [
            "experiment_name 'Sample' clashes with 'sample' in row 3:"
            " they are saved as 'Sample' and 'sample', which clash on"
            " case-insensitive file systems; rename one of them"
        ],
        3: [
            "experiment_name 'sample' clashes with 'Sample' in row 2:"
            " they are saved as 'sample' and 'Sample', which clash on"
            " case-insensitive file systems; rename one of them"
        ],
    }
    assert not any("also used" in p for p in problems[2])


def test_check_rows_names_collide_after_safe_name(tmp_path):
    """Distinct names that become the same file name are reported."""
    write(tmp_path, "a.fq")
    write(tmp_path, "b.fq")
    write(tmp_path, "c.fq")
    rows = [
        row(2, "a b", "a.fq"),
        row(3, "a/b", "b.fq"),
        row(4, "a_b", "c.fq"),
    ]
    problems = check_rows(rows, tmp_path)
    assert problems[2] == [
        "experiment_name 'a b' clashes with 'a/b' in row 3: both are saved"
        " as 'a_b'; rename one of them",
        "experiment_name 'a b' clashes with 'a_b' in row 4: both are saved"
        " as 'a_b'; rename one of them",
    ]
    assert len(problems[3]) == 2
    assert len(problems[4]) == 2


def test_check_rows_missing_file_relative(tmp_path):
    """A missing file names the path as written and where it looked."""
    problems = check_rows([row(2, "a", "sub/a.fq.gz")], tmp_path)
    assert problems == {
        2: [
            "FASTQ file 'sub/a.fq.gz' not found (looked for"
            f" {tmp_path / 'sub' / 'a.fq.gz'} in data directory"
            f" {tmp_path})"
        ]
    }


def test_check_rows_missing_file_absolute(tmp_path):
    """A missing absolute path is reported as written."""
    path = tmp_path / "nope.bam"
    problems = check_rows(
        [row(2, "a", str(path), kind=FileKind.BAM)], tmp_path
    )
    assert problems == {2: [f"BAM file '{path}' not found"]}


def test_check_rows_directory_not_regular_file(tmp_path):
    """A directory named like a data file is reported."""
    (tmp_path / "reads.fq").mkdir()
    problems = check_rows([row(2, "a", "reads.fq")], tmp_path)
    assert problems[2] == [
        "FASTQ file 'reads.fq' is not a regular file (looked for"
        f" {tmp_path / 'reads.fq'} in data directory {tmp_path})"
    ]


def test_check_rows_empty_file(tmp_path):
    """Empty files are reported."""
    write(tmp_path, "a.fq.gz", b"")
    problems = check_rows([row(2, "a", "a.fq.gz")], tmp_path)
    assert problems[2][0].startswith("FASTQ file 'a.fq.gz' is empty")


# What a sequencer writes for a sample without reads: 20 bytes.
EMPTY_GZ = gzip.compress(b"", mtime=0)


@pytest.mark.parametrize(
    ("name", "data", "packed"),
    [
        ("a.fastq.gz", EMPTY_GZ, "an empty gzip file"),
        ("a.fq.gz", gzip.compress(b"\n \n", mtime=0), "an empty gzip file"),
        ("a.fq.gz", EMPTY_GZ + EMPTY_GZ, "an empty gzip file"),
        ("a.fastq.bz2", bz2.compress(b""), "an empty bzip2 file"),
        ("a.fastq", b"\n\n", "blank"),
    ],
    ids=["gzip", "gzip-blank-lines", "gzip-two-members", "bzip2", "plain"],
)
def test_check_rows_fastq_without_reads(tmp_path, name, data, packed):
    """A FASTQ file holding nothing is reported before it is sent."""
    write(tmp_path, name, data)
    problems = check_rows([row(2, "a", name)], tmp_path)
    assert len(problems[2]) == 1
    message = problems[2][0]
    assert message.startswith(f"FASTQ file {name!r} contains no reads")
    assert f"(it is {packed})" in message
    assert "remove the row" in message


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.fq.gz", gzip.compress(b"@r\nA\n+\nI\n", mtime=0)),
        ("a.fq.gz", GZ[:-6]),
        ("a.fq.gz", b"\x1f\x8b not really gzip"),
        ("a.fq.bz2", bz2.compress(b"@r\nA\n+\nI\n")),
        ("a.fq.bz2", b"BZh91AY&SY"),
        ("a.fq", b"@r\nA\n+\nI\n"),
    ],
    ids=["gzip", "gzip-cut", "gzip-bad", "bzip2", "bzip2-bad", "plain"],
)
def test_check_rows_small_fastq_with_content_passes(tmp_path, name, data):
    """Small files with reads, or damaged ones, are left to Webin-CLI."""
    write(tmp_path, name, data)
    assert check_rows([row(2, "a", name)], tmp_path) == {}


def test_check_rows_large_fastq_is_not_decompressed(tmp_path, monkeypatch):
    """Files above the size limit are not read to look for reads."""
    monkeypatch.setattr(preflight, "_SMALL_FILE", 10)
    write(tmp_path, "a.fq.gz", EMPTY_GZ)
    assert check_rows([row(2, "a", "a.fq.gz")], tmp_path) == {}


def test_check_rows_empty_bam_is_not_checked_for_reads(tmp_path):
    """Only FASTQ files are looked into; BAM is Webin-CLI's business."""
    write(tmp_path, "a.bam", EMPTY_GZ)
    rows = [row(2, "a", "a.bam", kind=FileKind.BAM)]
    assert check_rows(rows, tmp_path) == {}


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="root can read anything",
)
def test_check_rows_unreadable_file(tmp_path):
    """Files without read permission are reported."""
    path = write(tmp_path, "a.fq.gz")
    path.chmod(0)
    try:
        problems = check_rows([row(2, "a", "a.fq.gz")], tmp_path)
    finally:
        path.chmod(0o644)
    assert problems[2][0].startswith("FASTQ file 'a.fq.gz' cannot be read")
    assert "Permission denied" in problems[2][0]


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="root can read anything",
)
def test_check_rows_inaccessible_directory(tmp_path):
    """Files in a directory that cannot be searched are reported."""
    path = write(tmp_path / "locked", "a.fq.gz")
    path.parent.chmod(0)
    try:
        problems = check_rows([row(2, "a", "locked/a.fq.gz")], tmp_path)
    finally:
        path.parent.chmod(0o755)
    assert problems[2][0].startswith(
        "FASTQ file 'locked/a.fq.gz' cannot be accessed"
    )


@pytest.mark.parametrize(
    ("name", "kind", "data", "fmt"),
    [
        ("a.fastq.gz", FileKind.FASTQ, b"@r1\nACGT\n", "gzip"),
        ("a.FQ.GZ", FileKind.FASTQ, b"BZh91AY", "gzip"),
        ("a.fq.bz2", FileKind.FASTQ, GZ, "bzip2"),
        ("a.bam", FileKind.BAM, b"BAM\x01", "BAM (BGZF/gzip)"),
        ("aligned", FileKind.BAM, b"@HD\tVN:1.6", "BAM (BGZF/gzip)"),
        ("a.cram", FileKind.CRAM, GZ, "CRAM"),
        ("x", FileKind.FASTQ, b"\x1f", None),
    ],
)
def test_check_rows_magic_bytes_mismatch(tmp_path, name, kind, data, fmt):
    """Compressed or binary files must start with their signature."""
    write(tmp_path, name, data)
    problems = check_rows([row(2, "a", name, kind=kind)], tmp_path)
    if fmt is None:
        assert problems == {}
        return
    assert problems[2] == [
        f"{kind} file {name!r} is not a {fmt} file: it does not start"
        f" with the {fmt} signature (looked for {tmp_path / name} in data"
        f" directory {tmp_path}); check that it was compressed or"
        " converted correctly and not just renamed"
    ]


def test_check_rows_reads_only_a_few_bytes(tmp_path, monkeypatch):
    """Only the first bytes of each file are read."""
    write(tmp_path, "a.fq.gz", GZ + b"\x00" * 100_000)
    sizes: list[int] = []
    original = Path.open

    def spy(self, *args, **kwargs):
        handle = original(self, *args, **kwargs)
        read = handle.read

        def limited(size=-1):
            sizes.append(size)
            return read(size)

        handle.read = limited
        return handle

    monkeypatch.setattr(Path, "open", spy)
    assert check_rows([row(2, "a", "a.fq.gz")], tmp_path) == {}
    assert sizes and all(0 < s <= 16 for s in sizes)


def test_check_rows_same_file_across_rows(tmp_path):
    """A data file used by two rows is reported on both."""
    write(tmp_path, "a.fq.gz")
    write(tmp_path, "b.fq.gz")
    rows = [
        row(2, "a", "a.fq.gz", "b.fq.gz"),
        row(3, "b", "./a.fq.gz"),
    ]
    assert check_rows(rows, tmp_path) == {
        2: [
            "data file 'a.fq.gz' is also used in row 3 as './a.fq.gz';"
            " each data file can be submitted only once"
        ],
        3: [
            "data file './a.fq.gz' is also used in row 2 as 'a.fq.gz';"
            " each data file can be submitted only once"
        ],
    }


def test_check_rows_same_file_same_spelling(tmp_path):
    """The same path written identically in two rows is reported."""
    write(tmp_path, "a.fq.gz")
    rows = [row(2, "a", "a.fq.gz"), row(3, "b", "a.fq.gz")]
    problems = check_rows(rows, tmp_path)
    assert problems[2] == [
        "data file 'a.fq.gz' is also used in row 3; each data file can be"
        " submitted only once"
    ]


def test_check_rows_same_file_within_row(tmp_path):
    """A data file listed twice in one row is reported once."""
    write(tmp_path, "a.fq.gz")
    problems = check_rows([row(2, "a", "a.fq.gz", "a.fq.gz")], tmp_path)
    assert problems == {
        2: [
            "data file 'a.fq.gz' is also used elsewhere in this row; each"
            " data file can be submitted only once"
        ]
    }


def test_check_rows_same_file_absolute_and_relative(tmp_path):
    """Absolute and relative spellings of one file are compared."""
    path = write(tmp_path, "a.fq.gz")
    rows = [row(2, "a", "a.fq.gz"), row(3, "b", str(path))]
    problems = check_rows(rows, tmp_path)
    assert set(problems) == {2, 3}
    assert "also used in row 2" in problems[3][0]


def test_check_rows_same_missing_file_reported_once_per_row(tmp_path):
    """A missing file listed twice in a row gives one 'not found'."""
    problems = check_rows([row(2, "a", "x.fq", "x.fq")], tmp_path)
    assert len(problems[2]) == 2
    assert problems[2][0].startswith("FASTQ file 'x.fq' not found")
    assert "elsewhere in this row" in problems[2][1]


def test_check_rows_symlink_to_same_file(tmp_path):
    """A symbolic link to a file already used counts as the same file."""
    target = write(tmp_path, "a.fq.gz")
    (tmp_path / "link.fq.gz").symlink_to(target)
    rows = [row(2, "a", "a.fq.gz"), row(3, "b", "link.fq.gz")]
    assert set(check_rows(rows, tmp_path)) == {2, 3}


def test_check_rows_sorted_by_row_and_combined(tmp_path):
    """Problems are keyed by row in order, names and files together."""
    rows = [
        row(9, "x", "missing9.fq"),
        row(3, "x", "missing3.fq"),
    ]
    problems = check_rows(rows, tmp_path)
    assert list(problems) == [3, 9]
    assert problems[3][0].startswith("experiment_name 'x' is also used")
    assert problems[3][1].startswith("FASTQ file 'missing3.fq' not found")


@pytest.mark.parametrize(
    "name", ["..", ".", "/", "../", "_._", "...", "\u00e9"]
)
def test_check_rows_rejects_names_without_a_usable_folder(tmp_path, name):
    """Names whose safe form is empty or only dots/underscores fail."""
    write(tmp_path, "a.fq")
    problems = check_rows([row(2, name, "a.fq")], tmp_path)
    assert len(problems[2]) == 1
    assert "not a usable folder name" in problems[2][0]


@pytest.mark.parametrize("name", ["a", "._a", "1", "-"])
def test_check_rows_accepts_names_with_a_usable_folder(tmp_path, name):
    """A safe form with any letter, digit or dash is fine."""
    write(tmp_path, "a.fq")
    assert check_rows([row(2, name, "a.fq")], tmp_path) == {}
