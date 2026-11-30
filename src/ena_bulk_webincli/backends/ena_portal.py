"""Look up what ENA already holds for an experiment.

Used when ENA refuses a submission because the experiment exists: the
runs of that experiment and the files submitted with them are read
from ENA's public Portal API, so they can be compared with the row.

Facts this module relies on:

* ``GET https://www.ebi.ac.uk/ena/portal/api/filereport?accession=<id>
  &result=read_run&fields=<comma separated>`` answers with a
  tab-separated table, one line per run, first line the field names.
  An accession with no public run gives an empty answer (HTTP 204) or
  only the header line.
* Fields used: ``run_accession``, ``experiment_accession``,
  ``study_accession`` (``PRJ...``), ``secondary_study_accession``
  (``ERP...``), ``sample_accession`` (``SAM...``),
  ``secondary_sample_accession`` (``ERS...``), ``submitted_md5`` and
  ``submitted_ftp`` (the files as they were submitted, ``;`` between
  files, in the same order).
* It needs no login, so no credentials are ever sent, and it only
  knows public records of the PRODUCTION service: a private or very
  recent run is not found.

Any answer that does not look exactly like this raises
:class:`PortalError`; nothing is ever guessed from it.
"""

import csv
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

FILE_REPORT_URL: str = "https://www.ebi.ac.uk/ena/portal/api/filereport"
"""ENA Portal API endpoint listing the files of runs."""

_FIELDS: tuple[str, ...] = (
    "run_accession",
    "experiment_accession",
    "study_accession",
    "secondary_study_accession",
    "sample_accession",
    "secondary_sample_accession",
    "submitted_md5",
    "submitted_ftp",
)
_EXPERIMENT_RE = re.compile(r"[EDS]RX\d+")
_MD5_RE = re.compile(r"[0-9a-f]{32}")
_TIMEOUT: float = 60.0
_MAX_BYTES: int = 4 * 1024 * 1024
"""Largest answer read; one experiment's runs are a few hundred bytes."""
_ATTEMPTS: int = 3
_WAIT: float = 2.0
"""Seconds before asking again after a temporary failure."""
_TEMPORARY: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_USER_AGENT: str = "ena-bulk-webincli"


class PortalError(Exception):
    """Raised when ENA's record of an experiment could not be read."""


@dataclass(frozen=True)
class ArchivedFile:
    """One file as submitted with a run.

    Attributes:
        name: File name, without any folder.
        md5: MD5 checksum of the submitted file, lower-case hex.
    """

    name: str
    md5: str


@dataclass(frozen=True)
class ArchivedRun:
    """A public run of an experiment.

    Attributes:
        run: Run accession, e.g. ``ERR1``.
        experiment: Experiment accession, e.g. ``ERX1``.
        studies: Every accession of its study (``PRJEB...``,
            ``ERP...``).
        samples: Every accession of its sample (``SAMEA...``,
            ``ERS...``).
        files: The submitted files.
    """

    run: str
    experiment: str
    studies: frozenset[str]
    samples: frozenset[str]
    files: tuple[ArchivedFile, ...]


def experiment_runs(
    accession: str,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    sleep: Callable[[float], None] = time.sleep,
) -> list[ArchivedRun]:
    """List the public runs of an experiment with their submitted files.

    Args:
        accession: Experiment accession, e.g. ``ERX123``.
        opener: Function called as ``opener(request, timeout=...)``
            returning a readable response (context manager). Tests
            inject a fake here.
        sleep: Function used to wait before asking again.

    Returns:
        The experiment's public runs; empty if ENA lists none.

    Raises:
        PortalError: If the accession is not an experiment accession,
            ENA cannot be reached, or its answer is not understood.
    """
    if not _EXPERIMENT_RE.fullmatch(accession):
        raise PortalError(f"{accession!r} is not an experiment accession.")
    query = urllib.parse.urlencode(
        {
            "accession": accession,
            "result": "read_run",
            "fields": ",".join(_FIELDS),
        }
    )
    request = urllib.request.Request(  # noqa: S310 - fixed https URL
        f"{FILE_REPORT_URL}?{query}", headers={"User-Agent": _USER_AGENT}
    )
    text = _fetch(request, opener, sleep)
    runs = [_run(record) for record in _records(text)]
    return [run for run in runs if run.experiment == accession]


def _fetch(
    request: urllib.request.Request,
    opener: Callable[..., Any],
    sleep: Callable[[float], None],
) -> str:
    """Get the answer to a request, asking again on temporary failures.

    Args:
        request: The request.
        opener: See :func:`experiment_runs`.
        sleep: See :func:`experiment_runs`.

    Returns:
        The answer's text; empty for "no content".

    Raises:
        PortalError: If ENA cannot be reached or refuses.
    """
    problem = "no answer"
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            with opener(request, timeout=_TIMEOUT) as response:
                status = getattr(response, "status", 200)
                if status == 204:
                    return ""
                if status != 200:
                    raise PortalError(
                        f"ENA's Portal API answered with HTTP {status}."
                    )
                data = response.read(_MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            problem = f"HTTP {exc.code}"
            if exc.code not in _TEMPORARY:
                break
        except (OSError, ValueError) as exc:
            # URLError and timeouts are OSErrors.
            problem = str(getattr(exc, "reason", "") or exc) or repr(exc)
        else:
            if len(data) > _MAX_BYTES:
                raise PortalError("ENA's Portal API sent too long an answer.")
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PortalError(
                    "ENA's Portal API sent an answer that is not text."
                ) from exc
        if attempt < _ATTEMPTS:
            sleep(_WAIT * attempt)
    raise PortalError(f"ENA's Portal API could not be read ({problem}).")


def _records(text: str) -> list[dict[str, str]]:
    """Parse the table ENA sent.

    Args:
        text: The answer's text.

    Returns:
        One mapping of field name to value per run.

    Raises:
        PortalError: If a field that was asked for is missing.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    reader = csv.DictReader(lines, delimiter="\t", quoting=csv.QUOTE_NONE)
    missing = [
        name for name in _FIELDS if name not in (reader.fieldnames or [])
    ]
    if missing:
        raise PortalError(
            "ENA's Portal API answer lacks the field(s) "
            + ", ".join(missing)
            + "."
        )
    records = []
    for record in reader:
        if None in record or any(record[name] is None for name in _FIELDS):
            raise PortalError("ENA's Portal API sent a malformed line.")
        records.append({name: record[name].strip() for name in _FIELDS})
    return records


def _run(record: dict[str, str]) -> ArchivedRun:
    """Build a run from one line of ENA's table.

    Args:
        record: Field values of the line.

    Returns:
        The run.

    Raises:
        PortalError: If the checksums and file names do not pair up,
            or a checksum is not an MD5.
    """
    run = record["run_accession"]
    md5s = [part.strip().lower() for part in _split(record["submitted_md5"])]
    paths = _split(record["submitted_ftp"])
    if not run or len(md5s) != len(paths):
        raise PortalError(
            f"ENA's Portal API lists {len(paths)} submitted file(s) but "
            f"{len(md5s)} checksum(s) for run {run or '(unnamed)'}."
        )
    if not all(_MD5_RE.fullmatch(md5) for md5 in md5s):
        raise PortalError(
            f"ENA's Portal API sent a checksum that is not an MD5 for {run}."
        )
    files = tuple(
        ArchivedFile(name=path.strip().rsplit("/", 1)[-1], md5=md5)
        for path, md5 in zip(paths, md5s, strict=True)
    )
    return ArchivedRun(
        run=run,
        experiment=record["experiment_accession"],
        studies=_accessions(
            record["study_accession"], record["secondary_study_accession"]
        ),
        samples=_accessions(
            record["sample_accession"], record["secondary_sample_accession"]
        ),
        files=files,
    )


def _split(value: str) -> list[str]:
    """Split a ``;``-separated field, dropping empty parts.

    Args:
        value: The field's text.

    Returns:
        Its parts.
    """
    return [part for part in value.split(";") if part.strip()]


def _accessions(*values: str) -> frozenset[str]:
    """Collect the non-empty accessions of an object.

    Args:
        *values: Accession fields, possibly empty.

    Returns:
        The accessions.
    """
    return frozenset(
        part.strip() for value in values for part in _split(value)
    )
