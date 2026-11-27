"""The pinned Webin-CLI release must be the same everywhere it is named."""

import re
from pathlib import Path

from ena_bulk_webincli.backends import webin_cli

ROOT = Path(__file__).resolve().parent.parent


def _docker_arg(name: str) -> str:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(rf"^ARG {name}=(\S+)$", text, flags=re.MULTILINE)
    assert match is not None, f"ARG {name} not found in Dockerfile"
    return match[1]


def test_dockerfile_pins_same_webin_cli_version():
    """The Dockerfile and the Python code pin the same Webin-CLI version."""
    assert _docker_arg("WEBIN_CLI_VERSION") == webin_cli.WEBIN_CLI_VERSION


def test_dockerfile_pins_same_webin_cli_checksum():
    """The Dockerfile and the Python code pin the same jar checksum."""
    assert _docker_arg("WEBIN_CLI_SHA256") == webin_cli.WEBIN_CLI_SHA256


def test_apptainer_definition_matches_package_version():
    """The Apptainer definition wraps the image of this package version."""
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'^version = "([^"]+)"$', pyproject, flags=re.M)
    assert version is not None
    definition = (ROOT / "ena-bulk-webincli.def").read_text(encoding="utf-8")
    assert f"ena-bulk-webincli:{version[1]}" in definition
