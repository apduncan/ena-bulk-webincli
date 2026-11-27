from pathlib import Path

import pytest

from ena_bulk_webincli.config import Environment, Mode
from ena_bulk_webincli.core.ledger import (
    COLUMNS,
    LedgerError,
    atomic_write_text,
    carry_forward,
    is_done,
    ledger_key,
    merge_results,
    read_ledger,
    supersedes,
    write_ledger,
)
from ena_bulk_webincli.core.task import Status, TaskResult

TEST = Environment.TEST
PROD = Environment.PRODUCTION


def _result(alias: str = "s1", status: Status = Status.SUBMITTED, **kw):
    kw.setdefault("environment", TEST)
    return TaskResult(object_type="reads", alias=alias, status=status, **kw)


def _values(**overrides: str) -> dict[str, str]:
    values = {
        "object_type": "reads",
        "alias": "s1",
        "row": "2",
        "status": "SUBMITTED",
        "original_status": "",
        "environment": "test",
        "account": "",
        "fingerprint": "",
        "accessions": "run=ERR1",
        "error": "",
        "notes": "",
        "log": "",
        "duration_s": "1.0",
        "attempts": "1",
    }
    values.update(overrides)
    return values


def _header() -> str:
    return "\t".join(COLUMNS) + "\n"


def test_write_ledger_columns_and_formatting(tmp_path):
    """Each column is formatted as documented."""
    path = tmp_path / "results.tsv"
    write_ledger(
        path,
        [
            _result(
                accessions={"run": "ERR1", "experiment": "ERX1"},
                errors=["bad\tthing\nhere", "second"],
                notes=["note"],
                log_path=Path("logs/s1.log"),
                duration=1.23456,
                attempts=2,
                row=5,
            )
        ],
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0].split("\t") == list(COLUMNS)
    assert lines[1].split("\t") == [
        "reads",
        "s1",
        "5",
        "SUBMITTED",
        "",
        "test",
        "",
        "",
        "experiment=ERX1;run=ERR1",
        "bad thing here | second",
        "note",
        "logs/s1.log",
        "1.235",
        "2",
    ]


def test_write_ledger_round_trip(tmp_path):
    """Results read back equal to what was written (except retryable)."""
    path = tmp_path / "deep" / "dir" / "results.tsv"
    results = [
        _result(
            "a",
            accessions={"experiment": "ERX1", "run": "ERR1"},
            notes=["x", "y"],
            log_path=Path("/abs/a.log"),
            duration=2.5,
            row=2,
            fingerprint="abc123",
            account="Webin-1",
        ),
        _result(
            "b",
            Status.FAILED,
            errors=["oops"],
            duration=0.0,
            attempts=3,
            retryable=True,
        ),
        TaskResult(object_type="sample", alias="a", status=Status.VALIDATED),
    ]
    write_ledger(path, results)
    back = read_ledger(path)
    assert list(back) == [
        ("reads", "a", TEST),
        ("reads", "b", TEST),
        ("sample", "a", None),
    ]
    assert back[("reads", "a", TEST)] == results[0]
    assert back[("reads", "b", TEST)].retryable is False
    assert back[("reads", "b", TEST)].errors == ["oops"]
    assert back[("reads", "b", TEST)].attempts == 3
    assert back[("reads", "b", TEST)].row is None
    assert back[("reads", "b", TEST)].log_path is None
    assert back[("sample", "a", None)] == results[2]


def test_write_ledger_empty_results(tmp_path):
    """An empty run writes just the header and reads back empty."""
    path = tmp_path / "results.tsv"
    write_ledger(path, [])
    assert path.read_text(encoding="utf-8") == _header()
    assert read_ledger(path) == {}


def test_write_ledger_replaces_atomically(tmp_path):
    """Writing again replaces the file and leaves no temp files."""
    path = tmp_path / "results.tsv"
    write_ledger(path, [_result("a")])
    write_ledger(path, [_result("b")])
    assert list(read_ledger(path)) == [("reads", "b", TEST)]
    assert [p.name for p in tmp_path.iterdir()] == ["results.tsv"]


def test_atomic_write_text_cleans_up_on_failure(tmp_path, monkeypatch):
    """A failed replace removes the temp file and keeps the old file."""
    path = tmp_path / "f.txt"
    path.write_text("old", encoding="utf-8")

    def boom(self, target):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["f.txt"]


def test_read_ledger_missing_file(tmp_path):
    """A missing ledger means no earlier results."""
    assert read_ledger(tmp_path / "results.tsv") == {}


def test_read_ledger_column_order_and_extras(tmp_path):
    """Columns are found by name; extra columns are ignored."""
    path = tmp_path / "r.tsv"
    header = ["extra", *reversed(COLUMNS)]
    values = _values(row="", status="VALIDATED", duration_s="1")
    row = ["zzz", *(values[c] for c in reversed(COLUMNS))]
    path.write_text(
        "\t".join(header) + "\r\n" + "\t".join(row) + "\r\n\n",
        encoding="utf-8",
    )
    result = read_ledger(path)[("reads", "s1", TEST)]
    assert result.status is Status.VALIDATED
    assert result.duration == 1.0


def test_read_ledger_last_duplicate_wins(tmp_path):
    """If an object appears twice the last line wins."""
    path = tmp_path / "r.tsv"
    write_ledger(path, [_result(status=Status.FAILED), _result()])
    assert read_ledger(path)[("reads", "s1", TEST)].status is Status.SUBMITTED
    write_ledger(
        path,
        [_result(status=Status.FAILED), _result(status=Status.VALIDATED)],
    )
    assert read_ledger(path)[("reads", "s1", TEST)].status is Status.VALIDATED


@pytest.mark.parametrize(
    "later",
    [
        Status.VALIDATED,
        Status.FAILED,
        Status.PREFLIGHT_FAILED,
        Status.CANCELLED,
    ],
)
def test_read_ledger_duplicate_never_downgrades_submission(tmp_path, later):
    """A later duplicate line never hides an earlier submission."""
    path = tmp_path / "r.tsv"
    write_ledger(
        path,
        [_result(accessions={"run": "ERR1"}), _result(status=later)],
    )
    kept = read_ledger(path)[("reads", "s1", TEST)]
    assert kept.status is Status.SUBMITTED
    assert kept.accessions == {"run": "ERR1"}


def test_read_ledger_keeps_both_services(tmp_path):
    """The same object on TEST and PRODUCTION gives two records."""
    path = tmp_path / "r.tsv"
    write_ledger(
        path,
        [
            _result(accessions={"run": "ERR1"}),
            _result(accessions={"run": "ERR2"}, environment=PROD),
        ],
    )
    back = read_ledger(path)
    assert back[("reads", "s1", TEST)].accessions == {"run": "ERR1"}
    assert back[("reads", "s1", PROD)].accessions == {"run": "ERR2"}


def _line(**overrides: str) -> str:
    values = _values(**overrides)
    return "\t".join(values[c] for c in COLUMNS) + "\n"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("", "empty"),
        ("\n\n", "empty"),
        ("object_type\talias\n", "missing column"),
        (_header() + "reads\ts1\n", "line 2: expected 14"),
        (_header() + _line(environment="dev"), "invalid environment"),
        (_header() + _line(original_status="X"), "invalid original_status"),
        (_header() + _line(status="DONE"), "unknown status 'DONE'"),
        (_header() + _line(row="two"), "invalid row 'two'"),
        (_header() + _line(duration_s="x"), "invalid duration_s"),
        (_header() + _line(attempts="1.5"), "invalid attempts"),
        (_header() + _line(accessions="ERR1"), "invalid accession"),
        (_header() + _line(accessions="run="), "invalid accession"),
        (_header() + _line(alias=""), "must not be empty"),
    ],
)
def test_read_ledger_malformed(tmp_path, content, message):
    """Malformed ledgers raise LedgerError with a useful message."""
    path = tmp_path / "r.tsv"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(LedgerError, match=message):
        read_ledger(path)


def test_read_ledger_accepts_empty_accession_parts(tmp_path):
    """Stray separators in the accessions cell are tolerated."""
    path = tmp_path / "r.tsv"
    path.write_text(
        _header() + _line(accessions=";run=ERR1;"), encoding="utf-8"
    )
    assert read_ledger(path)[("reads", "s1", TEST)].accessions == {
        "run": "ERR1"
    }


def test_read_ledger_not_utf8(tmp_path):
    """An unreadable file raises LedgerError."""
    path = tmp_path / "r.tsv"
    path.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(LedgerError, match="cannot read"):
        read_ledger(path)


def test_read_ledger_directory(tmp_path):
    """A directory in place of the ledger raises LedgerError."""
    with pytest.raises(LedgerError, match="cannot read"):
        read_ledger(tmp_path)


def test_read_ledger_old_format_without_new_columns(tmp_path):
    """Ledgers lacking environment/original_status read with None."""
    old = [
        c
        for c in COLUMNS
        if c
        not in ("environment", "original_status", "fingerprint", "account")
    ]
    values = _values(status="SKIPPED")
    path = tmp_path / "r.tsv"
    path.write_text(
        "\t".join(old) + "\n" + "\t".join(values[c] for c in old) + "\n",
        encoding="utf-8",
    )
    result = read_ledger(path)[("reads", "s1", None)]
    assert result.environment is None
    assert result.original_status is None
    assert result.fingerprint is None
    assert result.account is None
    assert is_done(result, Mode.VALIDATE, TEST) is False


@pytest.mark.parametrize(
    ("status", "submit", "validate"),
    [
        (Status.SUBMITTED, True, True),
        (Status.VALIDATED, False, False),
        (Status.FAILED, False, False),
        (Status.PREFLIGHT_FAILED, False, False),
        (Status.CANCELLED, False, False),
        (Status.SKIPPED, False, False),
    ],
)
def test_is_done_by_status_and_mode(status, submit, validate):
    """Without a fingerprint only a submission counts as done."""
    result = _result(status=status)
    assert is_done(result, Mode.SUBMIT, TEST) is submit
    assert is_done(result, Mode.VALIDATE, TEST) is validate


def test_is_done_validated_needs_same_fingerprint():
    """A validation counts only for unchanged content, and not on rerun."""
    result = _result(status=Status.VALIDATED, fingerprint="f1")
    assert is_done(result, Mode.VALIDATE, TEST, "f1") is True
    assert is_done(result, Mode.VALIDATE, TEST, "f2") is False
    assert is_done(result, Mode.VALIDATE, TEST, None) is False
    assert is_done(result, Mode.VALIDATE, TEST, "f1", rerun=True) is False
    assert is_done(result, Mode.SUBMIT, TEST, "f1") is False
    unknown = _result(status=Status.VALIDATED)
    assert is_done(unknown, Mode.VALIDATE, TEST, "f1") is False


def test_is_done_submitted_whatever_the_fingerprint():
    """A submitted object is never sent again, even changed or on rerun."""
    result = _result(fingerprint="f1")
    for mode in Mode:
        assert is_done(result, mode, TEST, "other", rerun=True) is True


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("status", [Status.SUBMITTED, Status.VALIDATED])
def test_is_done_never_crosses_services(mode, status):
    """A success on one service never counts for the other or unknown."""
    on_test = _result(status=status, environment=TEST)
    assert is_done(on_test, mode, PROD) is False
    unknown = _result(status=status, environment=None)
    assert is_done(unknown, mode, TEST) is False
    assert is_done(unknown, mode, PROD) is False
    skipped = carry_forward(on_test)
    assert is_done(skipped, mode, PROD) is False


def test_is_done_skipped_uses_original_status():
    """A SKIPPED result counts as its original_status."""
    sub = _result(status=Status.SKIPPED, original_status=Status.SUBMITTED)
    val = _result(status=Status.SKIPPED, original_status=Status.VALIDATED)
    assert is_done(sub, Mode.SUBMIT, TEST) is True
    assert is_done(val, Mode.SUBMIT, TEST) is False
    assert is_done(val, Mode.VALIDATE, TEST) is False
    val.fingerprint = "f"
    assert is_done(val, Mode.VALIDATE, TEST, "f") is True


def test_carry_forward_keeps_details():
    """A carried-forward result is SKIPPED but keeps accessions etc."""
    previous = _result(
        accessions={"run": "ERR1"},
        notes=["from ENA"],
        log_path=Path("l.log"),
        duration=9.0,
        attempts=2,
        row=7,
        errors=["old warning"],
        environment=PROD,
    )
    skipped = carry_forward(previous)
    assert skipped.status is Status.SKIPPED
    assert skipped.original_status is Status.SUBMITTED
    assert skipped.environment is PROD
    assert skipped.accessions == {"run": "ERR1"}
    assert skipped.accessions is not previous.accessions
    assert skipped.notes == [
        "Already SUBMITTED on the PRODUCTION service in an earlier run; "
        "not run again.",
        "from ENA",
    ]
    assert skipped.errors == []
    assert (skipped.row, skipped.log_path) == (7, Path("l.log"))
    assert (skipped.duration, skipped.attempts) == (0.0, 0)


def test_carry_forward_unknown_environment_note():
    """A success of unknown service can be carried but is never done."""
    skipped = carry_forward(_result(status=Status.VALIDATED, environment=None))
    assert "on the unknown service" in skipped.notes[0]
    assert is_done(skipped, Mode.VALIDATE, TEST) is False


@pytest.mark.parametrize("origin", [Status.SUBMITTED, Status.VALIDATED])
def test_carry_forward_survives_repeated_runs(tmp_path, origin):
    """A skipped result written by an older version stays done."""
    path = tmp_path / "results.tsv"
    write_ledger(
        path,
        [_result(status=origin, notes=["n1", "n2"], fingerprint="f")],
    )
    for _ in range(3):
        previous = read_ledger(path)[("reads", "s1", TEST)]
        write_ledger(path, [carry_forward(previous)])
    final = read_ledger(path)[("reads", "s1", TEST)]
    assert final.status is Status.SKIPPED
    assert final.original_status is origin
    assert final.environment is TEST
    assert final.fingerprint == "f"
    assert final.notes[1:] == ["n1", "n2"]
    assert len(final.notes) == 3
    assert is_done(final, Mode.VALIDATE, TEST, "f") is True
    assert is_done(final, Mode.SUBMIT, TEST) is (origin is Status.SUBMITTED)
    assert is_done(final, Mode.VALIDATE, PROD, "f") is False


def test_supersedes_rules():
    """Submissions are only replaced by fresh submissions; skips never."""
    submitted = _result()
    validated = _result(status=Status.VALIDATED)
    failed = _result(status=Status.FAILED)
    skipped = carry_forward(submitted)
    assert supersedes(validated, None) is True
    assert supersedes(skipped, None) is False
    assert supersedes(skipped, failed) is False
    for status in Status:
        newer = _result(status=status)
        if status is Status.SKIPPED:
            continue
        assert supersedes(newer, validated) is True
        assert supersedes(newer, failed) is True
        assert supersedes(newer, submitted) is (status is Status.SUBMITTED)
        assert supersedes(newer, skipped) is (status is Status.SUBMITTED)


def test_merge_results_keeps_order_and_other_records(tmp_path):
    """Merging keeps old lines in place and appends new objects."""
    records = {
        ledger_key(r): r
        for r in [
            _result("a", accessions={"run": "ERR1"}),
            _result("b", Status.VALIDATED),
            _result("a", accessions={"run": "ERR9"}, environment=PROD),
            _result("gone", accessions={"run": "ERR5"}),
        ]
    }
    merged = merge_results(
        records,
        [
            _result("a", Status.FAILED),
            carry_forward(records[("reads", "b", TEST)]),
            _result("b", Status.FAILED),
            _result("c", Status.VALIDATED),
        ],
    )
    assert list(merged) == [*records, ("reads", "c", TEST)]
    assert merged[("reads", "a", TEST)].status is Status.SUBMITTED
    assert merged[("reads", "b", TEST)].status is Status.FAILED
    assert merged[("reads", "a", PROD)].accessions == {"run": "ERR9"}
    assert merged[("reads", "gone", TEST)] is records[("reads", "gone", TEST)]
    assert len(records) == 4


def test_ledger_round_trip_is_byte_identical(tmp_path):
    """Reading and rewriting a ledger reproduces it exactly."""
    path = tmp_path / "results.tsv"
    write_ledger(
        path,
        [
            _result(
                "a",
                accessions={"run": "ERR1", "experiment": "ERX1"},
                errors=["e1", "e2"],
                notes=["n"],
                log_path=Path("/x/a.log"),
                duration=1.23456,
                row=4,
                fingerprint="f" * 64,
            ),
            _result("b", Status.FAILED, environment=PROD),
        ],
    )
    before = path.read_bytes()
    write_ledger(path, read_ledger(path).values())
    assert path.read_bytes() == before


def test_skipped_without_original_status_is_not_done():
    """A SKIPPED result with no original_status is not done."""
    result = _result(status=Status.SKIPPED, notes=["Already SUBMITTED"])
    assert is_done(result, Mode.VALIDATE, TEST) is False


@pytest.mark.parametrize(
    "status", [Status.FAILED, Status.CANCELLED, Status.PREFLIGHT_FAILED]
)
def test_carry_forward_rejects_failures(status):
    """Only successes can be carried forward."""
    with pytest.raises(ValueError, match="Cannot carry forward"):
        carry_forward(_result(status=status))


def test_carry_forward_rejects_skip_without_original_status():
    """A SKIPPED result of unknown origin cannot be carried forward."""
    with pytest.raises(ValueError, match="Cannot carry forward"):
        carry_forward(_result(status=Status.SKIPPED))


def test_read_ledger_strips_alias_and_account(tmp_path):
    """Whitespace around alias and account cells is ignored."""
    path = tmp_path / "r.tsv"
    path.write_text(
        _header() + _line(alias="  s1 ", account=" Webin-1 "),
        encoding="utf-8",
    )
    [(key, result)] = read_ledger(path).items()
    assert key == ("reads", "s1", TEST)
    assert result.account == "Webin-1"


def test_read_ledger_conflicting_submissions_refused(tmp_path):
    """Two submissions of one object with different accessions fail."""
    path = tmp_path / "r.tsv"
    write_ledger(
        path,
        [
            _result(accessions={"run": "ERR1"}),
            _result(accessions={"run": "ERR2"}),
        ],
    )
    with pytest.raises(LedgerError, match="line 3.*submitted twice"):
        read_ledger(path)


def test_read_ledger_repeated_identical_submission_is_fine(tmp_path):
    """The same submission written twice reads back once."""
    path = tmp_path / "r.tsv"
    write_ledger(path, [_result(accessions={"run": "ERR1"})] * 2)
    assert len(read_ledger(path)) == 1


def test_carry_forward_keeps_account():
    """The account of the earlier outcome is carried forward."""
    assert carry_forward(_result(account="Webin-9")).account == "Webin-9"
