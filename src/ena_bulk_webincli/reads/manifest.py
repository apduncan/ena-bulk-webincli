"""Webin-CLI manifest files for read submissions.

A manifest is a plain text file with one ``FIELD<TAB>value`` line per
field; ``FASTQ`` is repeated once per file.
"""

import re
from pathlib import Path

from ena_bulk_webincli.reads.model import ReadRow

# Webin-CLI 11 replaces every character matching [^a-zA-Z0-9-_\.] in the
# manifest NAME with "_" to name its output directory.
_UNSAFE = re.compile(r"[^a-zA-Z0-9\-_.]")


def safe_name(name: str) -> str:
    """Make a name safe for a file name, exactly as Webin-CLI does.

    Webin-CLI uses the same rule to name the directory it writes the
    submission's reports into, so this also predicts that directory.

    Args:
        name: Manifest ``NAME``.

    Returns:
        The name with every character other than ASCII letters, digits,
        ``-``, ``_`` and ``.`` replaced by ``_``.
    """
    return _UNSAFE.sub("_", name)


def _check_value(label: str, value: str) -> None:
    """Refuse a value that would corrupt the manifest.

    Args:
        label: What the value is, for the error message.
        value: Value to check.

    Raises:
        ValueError: If the value contains a tab or line break.
    """
    if re.search(r"[\t\r\n]", value):
        msg = f"{label} {value!r} contains a tab or line break"
        raise ValueError(msg)


def render_manifest(
    row: ReadRow, *, study: str | None = None, sample: str | None = None
) -> str:
    """Render the manifest text for one row.

    Args:
        row: The read submission.
        study: Study accession to write instead of ``row.study``, e.g.
            after resolving an alias.
        sample: Sample accession to write instead of ``row.sample``.

    Returns:
        ``NAME``, ``STUDY`` and ``SAMPLE`` lines, then the other fields,
        then one line per data file with its path exactly as written in
        the sheet. Every line ends with a newline.

    Raises:
        ValueError: If an override contains a tab or line break.
    """
    if study is not None:
        _check_value("STUDY", study)
    if sample is not None:
        _check_value("SAMPLE", sample)
    lines = [
        ("NAME", row.name),
        ("STUDY", row.study if study is None else study),
        ("SAMPLE", row.sample if sample is None else sample),
        *row.fields.items(),
        *((str(file.kind), file.path) for file in row.files),
    ]
    return "".join(f"{field}\t{value}\n" for field, value in lines)


def write_manifest(
    row: ReadRow,
    directory: Path,
    *,
    study: str | None = None,
    sample: str | None = None,
) -> Path:
    """Write the manifest for one row.

    Args:
        row: The read submission.
        directory: Directory to write into; created if missing.
        study: Study accession override, see :func:`render_manifest`.
        sample: Sample accession override, see :func:`render_manifest`.

    Returns:
        Path of the written file, ``<directory>/<safe_name>.txt``.

    Raises:
        ValueError: If an override contains a tab or line break.
    """
    text = render_manifest(row, study=study, sample=sample)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{safe_name(row.name)}.txt"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path
