import email.message
import io
import urllib.error
import urllib.parse

import pytest

from ena_bulk_webincli.backends import ena_portal
from ena_bulk_webincli.backends.ena_portal import (
    ArchivedFile,
    PortalError,
    experiment_runs,
)

HEADER = "\t".join(ena_portal._FIELDS)
MD5_1 = "0" * 31 + "1"
MD5_2 = "0" * 31 + "2"
LINE = "\t".join(
    [
        "ERR9",
        "ERX7",
        "PRJEB1",
        "ERP1",
        "SAMEA1",
        "ERS1",
        f"{MD5_1};{MD5_2}",
        "ftp.sra.ebi.ac.uk/vol1/run/ERR9/a_1.fq.gz;"
        "ftp.sra.ebi.ac.uk/vol1/run/ERR9/a_2.fq.gz",
    ]
)


class Response(io.BytesIO):
    """Minimal stand-in for an HTTP response."""

    def __init__(self, text: str | bytes, status: int = 200):
        data = text if isinstance(text, bytes) else text.encode()
        super().__init__(data)
        self.status = status


class Opener:
    """Answers each call with the next prepared response or error."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append((request, timeout))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://x", code, "nope", email.message.Message(), None
    )


def no_sleep(seconds: float) -> None:
    raise AssertionError("should not wait")


def test_experiment_runs_parses_a_run():
    """A run's accessions and submitted files are read from the table."""
    opener = Opener(Response(f"{HEADER}\n{LINE}\n"))
    (run,) = experiment_runs("ERX7", opener=opener, sleep=no_sleep)
    assert run.run == "ERR9"
    assert run.experiment == "ERX7"
    assert run.studies == {"PRJEB1", "ERP1"}
    assert run.samples == {"SAMEA1", "ERS1"}
    assert run.files == (
        ArchivedFile("a_1.fq.gz", MD5_1),
        ArchivedFile("a_2.fq.gz", MD5_2),
    )


def test_experiment_runs_request_has_no_credentials(fake_webin):
    """The request names only the accession and fields, over HTTPS."""
    opener = Opener(Response(""))
    experiment_runs("ERX7", opener=opener, sleep=no_sleep)
    request, timeout = opener.requests[0]
    url = urllib.parse.urlsplit(request.full_url)
    assert (url.scheme, url.netloc) == ("https", "www.ebi.ac.uk")
    assert url.path == "/ena/portal/api/filereport"
    query = urllib.parse.parse_qs(url.query)
    assert query["accession"] == ["ERX7"]
    assert query["result"] == ["read_run"]
    assert query["fields"] == [",".join(ena_portal._FIELDS)]
    assert timeout == 60.0
    assert request.get_method() == "GET"
    assert request.data is None
    assert "Authorization" not in dict(request.header_items())
    assert fake_webin.password not in request.full_url


@pytest.mark.parametrize(
    "answer",
    [Response("", status=204), Response(""), Response(HEADER + "\n")],
    ids=["204", "empty", "header-only"],
)
def test_experiment_runs_none_found(answer):
    """No content, an empty answer or just a header mean no runs."""
    assert experiment_runs("ERX7", opener=Opener(answer), sleep=no_sleep) == []


def test_experiment_runs_ignores_other_experiments():
    """Lines about another experiment are not returned."""
    other = LINE.replace("ERX7", "ERX8")
    opener = Opener(Response(f"{HEADER}\n{other}\n{LINE}\n"))
    runs = experiment_runs("ERX7", opener=opener, sleep=no_sleep)
    assert [run.experiment for run in runs] == ["ERX7"]


def test_experiment_runs_upper_case_md5_is_normalised():
    """Checksums are compared in lower case."""
    line = LINE.replace(MD5_1, "ABCDEF" + "0" * 26)
    opener = Opener(Response(f"{HEADER}\n{line}\n"))
    (run,) = experiment_runs("ERX7", opener=opener, sleep=no_sleep)
    assert run.files[0].md5 == "abcdef" + "0" * 26


@pytest.mark.parametrize("accession", ["", "ERR1", "ERX", "ERX1&x=1", "erx1"])
def test_experiment_runs_refuses_other_accessions(accession):
    """Only experiment accessions are ever put in a request."""
    opener = Opener()
    with pytest.raises(PortalError, match="not an experiment accession"):
        experiment_runs(accession, opener=opener, sleep=no_sleep)
    assert opener.requests == []


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("run_accession\tsubmitted_md5\nERR9\tx\n", "lacks the field"),
        (f"{HEADER}\nERR9\tERX7\n", "malformed line"),
        (f"{HEADER}\n{LINE}\textra\n", "malformed line"),
        (f"{HEADER}\n{LINE.replace(';' + MD5_2, '')}\n", "1 checksum"),
        (f"{HEADER}\n{LINE.replace(MD5_1, 'nonsense')}\n", "not an MD5"),
        (f"{HEADER}\n{LINE.replace('ERR9', '')}\n", "unnamed"),
        ("<html>Service unavailable</html>", "lacks the field"),
    ],
    ids=["fields", "short", "long", "pairs", "md5", "no-run", "html"],
)
def test_experiment_runs_rejects_unexpected_answers(text, match):
    """An answer that is not exactly as expected is never interpreted."""
    with pytest.raises(PortalError, match=match):
        experiment_runs("ERX7", opener=Opener(Response(text)), sleep=no_sleep)


def test_experiment_runs_rejects_other_status():
    """A success status other than 200 or 204 is not interpreted."""
    opener = Opener(Response(f"{HEADER}\n{LINE}\n", status=206))
    with pytest.raises(PortalError, match="HTTP 206"):
        experiment_runs("ERX7", opener=opener, sleep=no_sleep)


def test_experiment_runs_rejects_binary_and_huge_answers(monkeypatch):
    """Answers that are not text, or too long, are refused."""
    with pytest.raises(PortalError, match="not text"):
        experiment_runs(
            "ERX7", opener=Opener(Response(b"\xff\xfe")), sleep=no_sleep
        )
    monkeypatch.setattr(ena_portal, "_MAX_BYTES", 10)
    with pytest.raises(PortalError, match="too long"):
        experiment_runs(
            "ERX7", opener=Opener(Response(HEADER)), sleep=no_sleep
        )


def test_experiment_runs_retries_temporary_failures():
    """A busy or failing server is asked again, with a growing wait."""
    waits = []
    opener = Opener(
        http_error(503),
        urllib.error.URLError("connection reset"),
        Response(f"{HEADER}\n{LINE}\n"),
    )
    runs = experiment_runs("ERX7", opener=opener, sleep=waits.append)
    assert len(runs) == 1
    assert waits == [2.0, 4.0]


def test_experiment_runs_gives_up_after_three_attempts():
    """Repeated failures end in an error naming the last problem."""
    waits = []
    opener = Opener(
        TimeoutError("timed out"), http_error(500), http_error(429)
    )
    with pytest.raises(PortalError, match="HTTP 429"):
        experiment_runs("ERX7", opener=opener, sleep=waits.append)
    assert len(opener.requests) == 3
    assert waits == [2.0, 4.0]


def test_experiment_runs_does_not_retry_refusals():
    """A client error is final."""
    opener = Opener(http_error(400))
    with pytest.raises(PortalError, match="HTTP 400"):
        experiment_runs("ERX7", opener=opener, sleep=no_sleep)
    assert len(opener.requests) == 1
