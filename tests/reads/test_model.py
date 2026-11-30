import csv
from pathlib import Path

import pytest

from ena_bulk_webincli import __version__
from ena_bulk_webincli.reads.model import (
    FileKind,
    ReadFile,
    ReadRow,
    RowError,
    infer_kind,
    known_columns,
    parse_row,
    parse_rows,
    unknown_columns,
)

TEMPLATE = Path(__file__).parents[2] / "examples" / "reads_template.tsv"


def legacy_row(**changes: str | None) -> dict[str, str]:
    """A valid row using the legacy friendly column names."""
    values = {
        "study_accession": "PRJEB00000",
        "sample_accession": "SAMEA0000000",
        "experiment_name": "exp1",
        "sequencing_platform": "ILLUMINA",
        "sequencing_instrument": "Illumina MiSeq",
        "library_name": "lib1",
        "library_source": "METAGENOMIC",
        "library_selection": "PCR",
        "library_strategy": "AMPLICON",
        "library_description": "16S V4",
        "insert_size": "300",
        "uploaded file 1": "a_1.fastq.gz",
        "uploaded file 2": "a_2.fastq.gz",
    }
    for key, value in changes.items():
        key = key.replace("__", " ")
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    return values


def problems_of(values: dict[str, str], row: int = 2) -> list[str]:
    with pytest.raises(RowError) as info:
        parse_row(values, row)
    assert info.value.row == row
    return info.value.problems


def test_parse_row_legacy_columns():
    """A legacy-style row maps onto manifest fields in a fixed order."""
    row = parse_row(legacy_row(), 7)
    assert row == ReadRow(
        row=7,
        name="exp1",
        study="PRJEB00000",
        sample="SAMEA0000000",
        fields={
            "PLATFORM": "ILLUMINA",
            "INSTRUMENT": "Illumina MiSeq",
            "LIBRARY_NAME": "lib1",
            "LIBRARY_SOURCE": "METAGENOMIC",
            "LIBRARY_SELECTION": "PCR",
            "LIBRARY_STRATEGY": "AMPLICON",
            "DESCRIPTION": "16S V4",
            "INSERT_SIZE": "300",
            "SUBMISSION_TOOL": "ena-bulk-webincli",
            "SUBMISSION_TOOL_VERSION": __version__,
        },
        files=(
            ReadFile(FileKind.FASTQ, "a_1.fastq.gz"),
            ReadFile(FileKind.FASTQ, "a_2.fastq.gz"),
        ),
    )
    assert list(row.fields) == [
        "PLATFORM",
        "INSTRUMENT",
        "LIBRARY_NAME",
        "LIBRARY_SOURCE",
        "LIBRARY_SELECTION",
        "LIBRARY_STRATEGY",
        "DESCRIPTION",
        "INSERT_SIZE",
        "SUBMISSION_TOOL",
        "SUBMISSION_TOOL_VERSION",
    ]


def test_parse_row_field_order_independent_of_column_order():
    """Fields come out in manifest order whatever the sheet order."""
    values = dict(reversed(list(legacy_row().items())))
    row = parse_row(values, 2)
    assert list(row.fields)[:2] == ["PLATFORM", "INSTRUMENT"]
    assert [f.path for f in row.files] == ["a_2.fastq.gz", "a_1.fastq.gz"]


def test_parse_row_raw_manifest_names():
    """Raw manifest field names, in any case, are accepted."""
    values = {
        "NAME": "exp1",
        "STUDY": "PRJEB1",
        "sample": "SAMEA1",
        "Instrument": "Illumina MiSeq",
        "LIBRARY_SOURCE": "GENOMIC",
        "LIBRARY_SELECTION": "RANDOM",
        "LIBRARY_STRATEGY": "WGS",
        "LIBRARY_CONSTRUCTION_PROTOCOL": "Nextera",
        "DESCRIPTION": "desc",
        "PLATFORM": "ILLUMINA",
        "FASTQ": "r.fq",
    }
    row = parse_row(values, 3)
    assert (row.name, row.study, row.sample) == ("exp1", "PRJEB1", "SAMEA1")
    assert row.fields["LIBRARY_CONSTRUCTION_PROTOCOL"] == "Nextera"
    assert row.fields["DESCRIPTION"] == "desc"
    assert row.files == (ReadFile(FileKind.FASTQ, "r.fq"),)


@pytest.mark.parametrize(
    "header",
    [
        "Study_Accession",
        "  study_accession  ",
        "study accession",
        "STUDY  ACCESSION",
        "study__accession",
        "Study",
    ],
)
def test_parse_row_column_spelling_variants(header):
    """Case, whitespace and space/underscore differences are ignored."""
    values = legacy_row(study_accession=None)
    values[header] = "PRJEB42"
    assert parse_row(values, 2).study == "PRJEB42"


def test_parse_row_strips_values_and_ignores_blank_cells():
    """Values are stripped; blank optional cells are left out."""
    values = legacy_row(
        experiment_name="  exp1 \n",
        library_name="   ",
        library_description="",
        sequencing_platform=None,
    )
    values["uploaded file 3"] = ""
    row = parse_row(values, 2)
    assert row.name == "exp1"
    assert "LIBRARY_NAME" not in row.fields
    assert "DESCRIPTION" not in row.fields
    assert "PLATFORM" not in row.fields
    assert len(row.files) == 2


def test_parse_row_tolerates_none_cells():
    """None cells (e.g. empty spreadsheet cells) count as blank."""
    values = legacy_row()
    values["library_name"] = None  # type: ignore[assignment]
    values[None] = None  # type: ignore[index]
    assert "LIBRARY_NAME" not in parse_row(values, 2).fields


def test_parse_row_value_in_unnamed_column():
    """A value under a column without a header is a problem."""
    values = legacy_row()
    values[""] = "stray"
    assert problems_of(values) == ["value 'stray' is in a column with no name"]


@pytest.mark.parametrize(
    ("header", "message"),
    [
        (
            "sequencing_instrumnet",
            "unknown column 'sequencing_instrumnet'"
            " (did you mean 'sequencing_instrument'?)",
        ),
        (
            "uploaded file1",
            "unknown column 'uploaded file1'"
            " (did you mean 'uploaded file 1'?)",
        ),
        (
            "uploaded file 11",
            "unknown column 'uploaded file 11'"
            " (did you mean 'uploaded file 1'?)",
        ),
        ("zzz", "unknown column 'zzz'"),
    ],
)
def test_parse_row_unknown_column(header, message):
    """Unknown columns are reported, with a suggestion when close."""
    values = legacy_row()
    values[header] = "x"
    assert problems_of(values) == [message]


def test_parse_row_unknown_column_even_when_blank():
    """An unknown column is reported even if the cell is empty."""
    values = legacy_row()
    values["notes"] = ""
    assert problems_of(values) == ["unknown column 'notes'"]


@pytest.mark.parametrize(
    ("missing", "message"),
    [
        ("experiment_name", "missing experiment_name (NAME)"),
        ("study_accession", "missing study_accession (STUDY)"),
        ("sample_accession", "missing sample_accession (SAMPLE)"),
        (
            "sequencing_instrument",
            "missing sequencing_instrument (INSTRUMENT)",
        ),
        ("library_source", "missing library_source (LIBRARY_SOURCE)"),
        (
            "library_selection",
            "missing library_selection (LIBRARY_SELECTION)",
        ),
        ("library_strategy", "missing library_strategy (LIBRARY_STRATEGY)"),
    ],
)
def test_parse_row_missing_mandatory(missing, message):
    """Missing mandatory fields are named in the user's terms."""
    assert problems_of(legacy_row(**{missing: None})) == [message]
    assert problems_of(legacy_row(**{missing: " "})) == [message]


@pytest.mark.parametrize(
    "optional",
    [
        "sequencing_platform",
        "library_name",
        "library_description",
        "insert_size",
    ],
)
def test_parse_row_optional_fields(optional):
    """Optional fields may be left out."""
    row = parse_row(legacy_row(**{optional: None}), 2)
    assert row.name == "exp1"


def test_parse_row_reports_all_problems_at_once():
    """Every problem in a row is listed, not just the first."""
    values = legacy_row(
        experiment_name=None,
        library_strategy=None,
        insert_size="big",
        uploaded__file__1="a.txt",
        uploaded__file__2=None,
    )
    values["colour"] = "red"
    problems = problems_of(values)
    assert problems == [
        "unknown column 'colour'",
        "missing experiment_name (NAME)",
        "missing library_strategy (LIBRARY_STRATEGY)",
        "insert_size (INSERT_SIZE) must be a positive whole number, not 'big'",
        "uploaded file 1: cannot tell the file type of 'a.txt'; expected"
        " .fastq or .fq (optionally followed by .gz or .bz2), .bam or"
        " .cram",
    ]


def test_row_error_message():
    """RowError carries the row and a readable summary."""
    error = RowError(5, ["a", "b"])
    assert error.row == 5
    assert error.problems == ["a", "b"]
    assert str(error) == "row 5: a; b"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("20", "20"),
        ("20.0", "20"),
        ("20.", "20"),
        ("020", "20"),
        ("1", "1"),
    ],
)
def test_parse_row_insert_size_accepted(value, expected):
    """Insert sizes are whole numbers, written without decimals."""
    row = parse_row(legacy_row(insert_size=value), 2)
    assert row.fields["INSERT_SIZE"] == expected


@pytest.mark.parametrize(
    "value", ["0", "0.0", "-5", "20.5", "abc", "1e3", "20 bp"]
)
def test_parse_row_insert_size_rejected(value):
    """Insert sizes must be positive whole numbers."""
    assert problems_of(legacy_row(insert_size=value)) == [
        "insert_size (INSERT_SIZE) must be a positive whole number,"
        f" not {value!r}"
    ]


def test_parse_row_submission_tool_defaults():
    """SUBMISSION_TOOL and its version default to this package."""
    row = parse_row(legacy_row(), 2)
    assert row.fields["SUBMISSION_TOOL"] == "ena-bulk-webincli"
    assert row.fields["SUBMISSION_TOOL_VERSION"] == __version__


def test_parse_row_submission_tool_from_sheet():
    """The sheet may override SUBMISSION_TOOL and its version."""
    values = legacy_row()
    values["submission_tool"] = "my-pipeline"
    values["SUBMISSION_TOOL_VERSION"] = "2.1"
    row = parse_row(values, 2)
    assert row.fields["SUBMISSION_TOOL"] == "my-pipeline"
    assert row.fields["SUBMISSION_TOOL_VERSION"] == "2.1"
    assert list(row.fields)[-2:] == [
        "SUBMISSION_TOOL",
        "SUBMISSION_TOOL_VERSION",
    ]


@pytest.mark.parametrize(
    "bad", ["a\tb", "a\nb", "a\rb", "a\x00b", "a\x1b[31mb", "a\x7fb", "a\x85b"]
)
@pytest.mark.parametrize("column", ["library_description", "experiment_name"])
def test_parse_row_rejects_control_characters(bad, column):
    """Any C0 or C1 control character in a value is refused."""
    problems = problems_of(legacy_row(**{column: bad}))
    assert problems[0] == (
        f"{column} contains a control character (such as a tab or line"
        " break), which would corrupt the manifest"
    )


def test_parse_row_allows_non_ascii_text():
    """Ordinary non-ASCII letters are not control characters."""
    row = parse_row(legacy_row(library_description="Ünïcödé 日本 é"), 2)
    assert row.fields["DESCRIPTION"] == "Ünïcödé 日本 é"


def test_parse_row_same_field_two_spellings_agree():
    """A field given twice with the same value is fine."""
    values = legacy_row()
    values["STUDY"] = "PRJEB00000"
    assert parse_row(values, 2).study == "PRJEB00000"


def test_parse_row_same_field_two_spellings_disagree():
    """A field given twice with different values is a problem."""
    values = legacy_row()
    values["STUDY"] = "PRJEB11111"
    assert problems_of(values) == [
        "columns 'study_accession' and 'STUDY' both give STUDY but"
        " disagree ('PRJEB00000' vs 'PRJEB11111'); keep only one"
    ]


def test_parse_row_same_field_one_spelling_blank():
    """A blank duplicate spelling does not hide the filled one."""
    values = legacy_row()
    values["NAME"] = ""
    assert parse_row(values, 2).name == "exp1"


def test_parse_row_same_file_column_two_spellings_disagree():
    """'fastq_1' and 'fastq 1' are the same column."""
    values = legacy_row(uploaded__file__1=None, uploaded__file__2=None)
    values["fastq_1"] = "a.fq"
    values["fastq 1"] = "b.fq"
    assert problems_of(values) == [
        "columns 'fastq_1' and 'fastq 1' both give fastq_1 but disagree"
        " ('a.fq' vs 'b.fq'); keep only one"
    ]


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("r.fastq", FileKind.FASTQ),
        ("r.fq", FileKind.FASTQ),
        ("r.fastq.gz", FileKind.FASTQ),
        ("r.fq.gz", FileKind.FASTQ),
        ("r.fastq.bz2", FileKind.FASTQ),
        ("dir/R.FQ.BZ2", FileKind.FASTQ),
        ("my.fastq.files/r.fq.gz", FileKind.FASTQ),
        ("r.bam", FileKind.BAM),
        ("R.BAM", FileKind.BAM),
        ("r.cram", FileKind.CRAM),
        ("fastq.bam", FileKind.BAM),
        ("r.fastq.gz.bam", FileKind.BAM),
        ("r.fastq.txt", None),
        ("r.fqz", None),
        ("r.fastq.zip", None),
        ("r.bam.bai", None),
        ("r.cram.crai", None),
        ("r.fastq.gz.md5", None),
        ("fastq", None),
        ("r.gz", None),
    ],
)
def test_infer_kind_matches_real_suffix(path, kind):
    """The kind comes from the real suffix, not a substring."""
    assert infer_kind(path) == kind


@pytest.mark.parametrize(
    ("column", "path", "kind"),
    [
        ("uploaded file 1", "x.bam", FileKind.BAM),
        ("uploaded file 1", "x.cram", FileKind.CRAM),
        ("uploaded file 1", "x.fq.gz", FileKind.FASTQ),
        ("fastq", "x.fq.gz", FileKind.FASTQ),
        ("FASTQ_1", "x.fastq", FileKind.FASTQ),
        ("fastq 1", "x.fastq", FileKind.FASTQ),
        ("bam", "x.bam", FileKind.BAM),
        ("cram", "x.cram", FileKind.CRAM),
        ("fastq", "reads_without_extension", FileKind.FASTQ),
        ("bam", "aligned", FileKind.BAM),
        ("cram", "aligned.data", FileKind.CRAM),
    ],
)
def test_parse_row_single_file_columns(column, path, kind):
    """Each file column yields a file of the right kind."""
    values = legacy_row(uploaded__file__1=None, uploaded__file__2=None)
    values[column] = path
    assert parse_row(values, 2).files == (ReadFile(kind, path),)


def test_parse_row_explicit_column_contradicts_extension():
    """An explicit kind that contradicts the extension is a problem."""
    values = legacy_row(uploaded__file__1=None, uploaded__file__2=None)
    values["bam"] = "x.fastq.gz"
    assert problems_of(values) == [
        "bam: 'x.fastq.gz' looks like a FASTQ file, not BAM"
    ]


def test_parse_row_legacy_uploaded_file_2_kind_inferred():
    """Legacy bug: every unmapped column was treated as a data file.

    The old code tested ``field == "uploaded file 1" or "uploaded file
    2"``, which is always true. Here 'uploaded file 2' is a file column
    but library_name is not, even if its value looks like a file name.
    """
    values = legacy_row(library_name="lib.bam")
    row = parse_row(values, 2)
    assert row.fields["LIBRARY_NAME"] == "lib.bam"
    assert [f.kind for f in row.files] == [FileKind.FASTQ, FileKind.FASTQ]


def test_parse_row_legacy_substring_extension_bug():
    """Legacy bug: '.fq' anywhere in the path made it a FASTQ."""
    values = legacy_row(uploaded__file__2=None)
    values["uploaded file 1"] = "my.fq.files/sample.txt"
    assert problems_of(values) == [
        "uploaded file 1: cannot tell the file type of"
        " 'my.fq.files/sample.txt'; expected .fastq or .fq (optionally"
        " followed by .gz or .bz2), .bam or .cram"
    ]


def test_parse_row_ten_fastq_files_allowed():
    """Up to ten FASTQ files are allowed."""
    values = legacy_row(uploaded__file__1=None, uploaded__file__2=None)
    for number in range(1, 11):
        values[f"uploaded file {number}"] = f"r{number}.fq.gz"
    assert len(parse_row(values, 2).files) == 10


def test_parse_row_eleven_fastq_files_rejected():
    """More than ten FASTQ files is a problem."""
    values = legacy_row(uploaded__file__1=None, uploaded__file__2=None)
    for number in range(1, 11):
        values[f"fastq_{number}"] = f"r{number}.fq.gz"
    values["fastq"] = "r0.fq.gz"
    assert problems_of(values) == [
        "11 FASTQ files; give 1 to 10 FASTQ files, or exactly 1 BAM, or"
        " exactly 1 CRAM"
    ]


@pytest.mark.parametrize(
    ("files", "message"),
    [
        (
            {"bam": "a.bam", "uploaded file 1": "b.bam"},
            "2 BAM files; give 1 to 10 FASTQ files, or exactly 1 BAM, or"
            " exactly 1 CRAM",
        ),
        (
            {"cram": "a.cram", "uploaded file 1": "b.cram"},
            "2 CRAM files; give 1 to 10 FASTQ files, or exactly 1 BAM,"
            " or exactly 1 CRAM",
        ),
        (
            {"uploaded file 1": "a.fq.gz", "uploaded file 2": "b.bam"},
            "mixes FASTQ and BAM files; give 1 to 10 FASTQ files, or"
            " exactly 1 BAM, or exactly 1 CRAM",
        ),
        (
            {"bam": "a.bam", "cram": "a.cram", "fastq": "a.fq"},
            "mixes FASTQ and BAM and CRAM files; give 1 to 10 FASTQ"
            " files, or exactly 1 BAM, or exactly 1 CRAM",
        ),
    ],
)
def test_parse_row_file_combination_rules(files, message):
    """Only 1-10 FASTQ, or one BAM, or one CRAM, never mixed."""
    values = legacy_row(uploaded__file__1=None, uploaded__file__2=None)
    values.update(files)
    assert problems_of(values) == [message]


def test_parse_row_no_data_file():
    """A row without any data file is a problem."""
    values = legacy_row(uploaded__file__1=None, uploaded__file__2="")
    assert problems_of(values) == [
        "no data file: fill in 'uploaded file 1' (and 'uploaded file 2'"
        " for paired FASTQ), or a fastq, bam or cram column"
    ]


def test_parse_row_file_path_kept_as_written():
    """File paths are kept exactly as written (after trimming)."""
    values = legacy_row(uploaded__file__2=None)
    values["uploaded file 1"] = " sub dir/My Reads.FQ.GZ "
    assert parse_row(values, 2).files == (
        ReadFile(FileKind.FASTQ, "sub dir/My Reads.FQ.GZ"),
    )


def test_parse_rows_splits_good_and_bad():
    """parse_rows returns good rows and problems keyed by row."""
    rows = [
        (2, legacy_row(experiment_name="a")),
        (3, legacy_row(experiment_name=None)),
        (4, legacy_row(experiment_name="c")),
        (5, legacy_row(insert_size="x", study_accession=None)),
    ]
    good, bad = parse_rows(rows)
    assert [(r.row, r.name) for r in good] == [(2, "a"), (4, "c")]
    assert bad == {
        3: ["missing experiment_name (NAME)"],
        5: [
            "missing study_accession (STUDY)",
            "insert_size (INSERT_SIZE) must be a positive whole number,"
            " not 'x'",
        ],
    }


def test_parse_rows_empty():
    """No rows gives nothing."""
    assert parse_rows([]) == ([], {})


def test_known_columns_order_and_content():
    """Known columns list friendly names first, in template order."""
    columns = known_columns()
    assert columns[:14] == [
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
        "library_construction_protocol",
        "insert_size",
        "submission_tool",
        "submission_tool_version",
    ]
    for expected in [
        "uploaded file 1",
        "uploaded file 10",
        "fastq",
        "fastq_1",
        "fastq_10",
        "bam",
        "cram",
        "NAME",
        "STUDY",
        "SAMPLE",
        "PLATFORM",
        "INSTRUMENT",
        "DESCRIPTION",
    ]:
        assert expected in columns
    assert len(columns) == len({c.lower() for c in columns})
    assert "LIBRARY_SOURCE" not in columns  # same as library_source


def test_known_columns_returns_copy():
    """Changing the returned list does not affect the module."""
    known_columns().clear()
    assert known_columns()


@pytest.mark.parametrize("column", known_columns())
def test_known_columns_are_all_accepted(column):
    """Every listed column is recognised by parse_row."""
    with pytest.raises(RowError) as info:
        parse_row({column: "x.fq", column.upper(): "x.fq"}, 2)
    assert not [p for p in info.value.problems if "unknown" in p]
    assert not [p for p in info.value.problems if "disagree" in p]


def test_template_is_tab_separated_and_valid():
    """The shipped template parses with csv and parse_row."""
    text = TEMPLATE.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert len(lines) >= 2
    width = lines[0].count("\t")
    assert width > 10
    assert all(line.count("\t") == width for line in lines)
    with TEMPLATE.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        assert reader.fieldnames == [
            c for c in known_columns() if c in reader.fieldnames
        ]
        rows = [(n, r) for n, r in enumerate(reader, start=2)]
    good, bad = parse_rows(rows)
    assert bad == {}
    assert len(good) == 1
    row = good[0]
    assert row.study == "PRJEB00000"
    assert row.sample == "SAMEA0000000"
    assert row.fields["INSTRUMENT"] == "Illumina MiSeq"
    assert row.fields["LIBRARY_STRATEGY"] == "AMPLICON"
    assert [f.kind for f in row.files] == [FileKind.FASTQ, FileKind.FASTQ]
    assert all(not Path(f.path).is_absolute() for f in row.files)


def test_unknown_columns_lists_each_once_with_suggestions():
    """Unrecognised headers give one message each, in sheet order."""
    headers = [
        "experiment_name",
        "uploaded file1",
        "zzz",
        "STUDY",
        "Library Source",
    ]
    assert unknown_columns(headers) == [
        "unknown column 'uploaded file1' (did you mean 'uploaded file 1'?)",
        "unknown column 'zzz'",
    ]


def test_unknown_columns_accepts_every_known_column():
    """Every accepted spelling, in any case, is recognised."""
    columns = known_columns()
    assert unknown_columns(columns) == []
    assert unknown_columns(c.upper() for c in columns) == []


def test_unknown_columns_ignores_blank_headers():
    """Blank header names are not reported as unknown columns."""
    assert unknown_columns(["", "  ", "experiment_name"]) == []


def test_unknown_columns_matches_parse_row_messages():
    """The message is the same one parse_row gives for that column."""
    values = legacy_row()
    values["notes"] = "x"
    assert unknown_columns(values) == problems_of(values)
