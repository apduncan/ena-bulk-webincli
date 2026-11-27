import pytest

from ena_bulk_webincli import __version__
from ena_bulk_webincli.reads.manifest import (
    render_manifest,
    safe_name,
    write_manifest,
)
from ena_bulk_webincli.reads.model import (
    FileKind,
    ReadFile,
    ReadRow,
    parse_row,
)


def make_row(*files: ReadFile, name: str = "exp1", **fields: str) -> ReadRow:
    """A ReadRow with a few fields."""
    return ReadRow(
        row=2,
        name=name,
        study="PRJEB1",
        sample="SAMEA1",
        fields=fields or {"INSTRUMENT": "Illumina MiSeq"},
        files=files or (ReadFile(FileKind.FASTQ, "a.fq.gz"),),
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("simple", "simple"),
        ("with-dash_under.dot", "with-dash_under.dot"),
        ("with space", "with_space"),
        ("a/b\\c", "a_b_c"),
        ("..", ".."),
        ("../x", ".._x"),
        ("tab\there", "tab_here"),
        ("Ünïcödé", "n_c_d"),
        ("emoji\U0001f600", "emoji"),
        ('a:b*c?d"e<f>g|h', "a_b_c_d_e_f_g_h"),
        ("x+y=z (1) [2] {3}", "x_y_z_1_2_3"),
        ("ABCxyz0189", "ABCxyz0189"),
        ("__a__b__", "a_b"),
        ("___", "_"),
        ("", ""),
        (" . ", "."),
    ],
)
def test_safe_name_matches_webin_cli(name, expected):
    """Unsafe characters become '_', runs collapse, ends are trimmed."""
    assert safe_name(name) == expected


AWKWARD_NAMES = [
    "",
    "_",
    "__",
    "a",
    "_a",
    "a_",
    "__a__",
    "a  b",
    "a__b",
    "a_ _b",
    ".",
    "..",
    "._.",
    "_._",
    " .. ",
    "-_-",
    "x/../y",
    "tab\there",
    "\x00\x1b[31m",
    "Ünïcödé",
    "über_",
    "日本語",
    "a.b-c_d",
    "(1)",
    "___x___y___",
]


@pytest.mark.parametrize("name", AWKWARD_NAMES)
def test_safe_name_agrees_with_backend(name):
    """The reads rule and the backend's copy of Webin-CLI's rule agree."""
    from ena_bulk_webincli.backends.webin_cli import _safe_name

    assert safe_name(name) == _safe_name(name)


def test_render_manifest_paired_fastq():
    """Single/paired FASTQ: header fields, other fields, one line each."""
    row = make_row(
        ReadFile(FileKind.FASTQ, "a_1.fq.gz"),
        ReadFile(FileKind.FASTQ, "a_2.fq.gz"),
        INSTRUMENT="Illumina MiSeq",
        INSERT_SIZE="300",
    )
    assert render_manifest(row) == (
        "NAME\texp1\n"
        "STUDY\tPRJEB1\n"
        "SAMPLE\tSAMEA1\n"
        "INSTRUMENT\tIllumina MiSeq\n"
        "INSERT_SIZE\t300\n"
        "FASTQ\ta_1.fq.gz\n"
        "FASTQ\ta_2.fq.gz\n"
    )


@pytest.mark.parametrize(
    ("kind", "path"),
    [
        (FileKind.FASTQ, "single.fastq.bz2"),
        (FileKind.BAM, "aligned.bam"),
        (FileKind.CRAM, "aligned.cram"),
    ],
)
def test_render_manifest_single_file(kind, path):
    """The data file line uses the file kind as the field name."""
    text = render_manifest(make_row(ReadFile(kind, path)))
    assert text.splitlines()[-1] == f"{kind}\t{path}"
    assert text.count("\n") == 5


def test_render_manifest_overrides():
    """Study and sample overrides replace the references."""
    text = render_manifest(make_row(), study="PRJEB9", sample="SAMEA9")
    assert text.splitlines()[1:3] == ["STUDY\tPRJEB9", "SAMPLE\tSAMEA9"]


@pytest.mark.parametrize("override", ["study", "sample"])
@pytest.mark.parametrize("bad", ["A\tB", "A\nB", "A\x1bB", "A\x85B"])
def test_render_manifest_override_rejects_tabs(override, bad):
    """An override with a control character would corrupt the manifest."""
    with pytest.raises(ValueError, match="control character"):
        render_manifest(make_row(), **{override: bad})


def test_render_manifest_path_written_as_given():
    """Paths are not resolved, normalised or quoted."""
    row = make_row(ReadFile(FileKind.FASTQ, "./sub dir/../R 1.FQ.GZ"))
    assert render_manifest(row).endswith("FASTQ\t./sub dir/../R 1.FQ.GZ\n")


def test_render_manifest_from_parsed_row():
    """End to end: legacy sheet cells give the expected manifest."""
    row = parse_row(
        {
            "study_accession": "PRJEB1",
            "sample_accession": "SAMEA1",
            "experiment_name": "exp 1",
            "sequencing_platform": "ILLUMINA",
            "sequencing_instrument": "Illumina MiSeq",
            "library_name": "lib",
            "library_source": "METAGENOMIC",
            "library_selection": "PCR",
            "library_strategy": "AMPLICON",
            "library_description": "desc",
            "insert_size": "300.0",
            "uploaded file 1": "r_1.fq.gz",
            "uploaded file 2": "r_2.fq.gz",
        },
        2,
    )
    assert render_manifest(row) == (
        "NAME\texp 1\n"
        "STUDY\tPRJEB1\n"
        "SAMPLE\tSAMEA1\n"
        "PLATFORM\tILLUMINA\n"
        "INSTRUMENT\tIllumina MiSeq\n"
        "LIBRARY_NAME\tlib\n"
        "LIBRARY_SOURCE\tMETAGENOMIC\n"
        "LIBRARY_SELECTION\tPCR\n"
        "LIBRARY_STRATEGY\tAMPLICON\n"
        "DESCRIPTION\tdesc\n"
        "INSERT_SIZE\t300\n"
        "SUBMISSION_TOOL\tena-bulk-webincli\n"
        f"SUBMISSION_TOOL_VERSION\t{__version__}\n"
        "FASTQ\tr_1.fq.gz\n"
        "FASTQ\tr_2.fq.gz\n"
    )


def test_write_manifest_creates_parents(tmp_path):
    """Missing parent directories are created (legacy bug: no parents)."""
    directory = tmp_path / "out" / "deep" / "manifests"
    path = write_manifest(make_row(name="my exp/1"), directory)
    assert path == directory / "my_exp_1.txt"
    assert path.read_bytes() == render_manifest(
        make_row(name="my exp/1")
    ).encode("utf-8")
    assert path.read_bytes().endswith(b"\n")
    assert b"\r\n" not in path.read_bytes()


def test_write_manifest_named_after_name_not_file(tmp_path):
    """Legacy bug: manifests were named from the first file's stem."""
    one = make_row(ReadFile(FileKind.FASTQ, "same.fq.gz"), name="a")
    two = make_row(ReadFile(FileKind.FASTQ, "same.fq.gz"), name="b")
    paths = {write_manifest(one, tmp_path), write_manifest(two, tmp_path)}
    assert paths == {tmp_path / "a.txt", tmp_path / "b.txt"}


def test_write_manifest_utf8_and_overrides(tmp_path):
    """Non-ASCII values are written as UTF-8; overrides are used."""
    row = make_row(DESCRIPTION="Ångström sample")
    path = write_manifest(row, tmp_path, study="PRJEB7", sample="SAMEA7")
    text = path.read_text(encoding="utf-8")
    assert "DESCRIPTION\tÅngström sample\n" in text
    assert "STUDY\tPRJEB7\n" in text
    assert "SAMPLE\tSAMEA7\n" in text


def test_write_manifest_overwrites(tmp_path):
    """Writing again replaces the earlier manifest."""
    write_manifest(make_row(INSTRUMENT="old"), tmp_path)
    path = write_manifest(make_row(INSTRUMENT="new"), tmp_path)
    assert "INSTRUMENT\tnew\n" in path.read_text(encoding="utf-8")
    assert len(list(tmp_path.iterdir())) == 1


def test_write_manifest_bad_override_writes_nothing(tmp_path):
    """A rejected override leaves no file behind."""
    with pytest.raises(ValueError, match="SAMPLE"):
        write_manifest(make_row(), tmp_path / "m", sample="x\ny")
    assert not (tmp_path / "m").exists()
