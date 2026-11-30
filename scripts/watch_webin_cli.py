"""Keep one GitHub issue open while a newer Webin-CLI release exists.

Run by ``.github/workflows/webin-cli-watch.yml``. It reads the pinned
version from ``backends/webin_cli.py``, asks GitHub for the latest
release of ``enasequence/webin-cli`` and then, through the ``gh`` CLI:

* opens an issue if the project is behind and none is open;
* rewrites the open issue (and adds a comment) if a still newer
  release appeared before the project caught up;
* closes the issue once the pin is up to date.

Only github.com is contacted, never ENA. Uses the standard library
only, so it runs with any Python 3.12 without the project installed.
``--dry-run`` prints what would be done.
"""

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parent.parent
PIN_FILE: Path = (
    ROOT / "src" / "ena_bulk_webincli" / "backends" / "webin_cli.py"
)
UPSTREAM: str = "enasequence/webin-cli"
LABEL: str = "webin-cli-update"
"""Label that marks the one issue this script manages."""

_PIN_RE = re.compile(r'^WEBIN_CLI_VERSION: str = "([^"]+)"$', re.MULTILINE)
_VERSION_RE = re.compile(r"\d+(?:\.\d+)*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_MARKER_RE = re.compile(r"<!-- webin-cli-watch latest=(\S+) pinned=(\S+) -->")


@dataclass(frozen=True)
class Release:
    """The latest upstream release.

    Attributes:
        version: Its version, e.g. ``"11.1.0"``.
        url: Its page on GitHub.
        sha256: SHA-256 of its jar as GitHub reports it, or None.
    """

    version: str
    url: str
    sha256: str | None


@dataclass(frozen=True)
class Issue:
    """The open issue managed by this script.

    Attributes:
        number: Its number.
        body: Its text.
    """

    number: int
    body: str


@dataclass(frozen=True)
class Action:
    """What to do about the issue.

    Attributes:
        kind: ``"none"``, ``"create"``, ``"update"`` or ``"close"``.
        comment: Comment to add for ``update`` and ``close``.
    """

    kind: str
    comment: str = ""


def version_key(version: str) -> tuple[int, ...]:
    """Turn a dotted version into something comparable.

    Args:
        version: E.g. ``"11.0.0"`` or ``"v11.1"``.

    Returns:
        Its numbers.

    Raises:
        ValueError: If it is not a dotted number.
    """
    text = version.strip().removeprefix("v")
    if not _VERSION_RE.fullmatch(text):
        raise ValueError(f"Not a version number: {version!r}")
    return tuple(int(part) for part in text.split("."))


def pinned_version(path: Path = PIN_FILE) -> str:
    """Read the Webin-CLI version the project pins.

    Args:
        path: The module holding ``WEBIN_CLI_VERSION``.

    Returns:
        The pinned version.

    Raises:
        ValueError: If the constant is not found.
    """
    match = _PIN_RE.search(path.read_text(encoding="utf-8"))
    if match is None:
        raise ValueError(f"WEBIN_CLI_VERSION not found in {path}")
    version_key(match[1])
    return match[1]


def parse_release(payload: dict) -> Release:
    """Read GitHub's description of the latest release.

    Everything taken from it is checked, since it ends up in an issue.

    Args:
        payload: The JSON of ``GET /repos/<repo>/releases/latest``.

    Returns:
        The release.

    Raises:
        ValueError: If the tag is not a version number.
    """
    version = str(payload.get("tag_name", "")).strip().removeprefix("v")
    version_key(version)
    sha256 = None
    for asset in payload.get("assets") or []:
        digest = str(asset.get("digest") or "").removeprefix("sha256:")
        named = asset.get("name") == f"webin-cli-{version}.jar"
        if named and _SHA256_RE.fullmatch(digest):
            sha256 = digest
    return Release(
        version=version,
        url=f"https://github.com/{UPSTREAM}/releases/tag/{version}",
        sha256=sha256,
    )


def marker(latest: str, pinned: str) -> str:
    """Make the hidden line recording what an issue was written for.

    Args:
        latest: Latest upstream version.
        pinned: Version pinned by the project.

    Returns:
        An HTML comment.
    """
    return f"<!-- webin-cli-watch latest={latest} pinned={pinned} -->"


def decide(pinned: str, latest: str, issue: Issue | None) -> Action:
    """Choose what to do about the issue.

    Args:
        pinned: Version pinned by the project.
        latest: Latest upstream version.
        issue: The open issue, if any.

    Returns:
        The action.
    """
    if version_key(latest) <= version_key(pinned):
        if issue is None:
            return Action("none")
        return Action(
            "close", f"The project now pins Webin-CLI {pinned}; closing."
        )
    if issue is None:
        return Action("create")
    found = _MARKER_RE.search(issue.body)
    if found is not None and found.groups() == (latest, pinned):
        return Action("none")
    before = found[1] if found else "an earlier release"
    if found is not None and found[1] == latest:
        comment = f"The project now pins {pinned}; {latest} is still newer."
    else:
        comment = (
            f"Webin-CLI {latest} has been released. This issue now tracks "
            f"it (it was opened for {before})."
        )
    return Action("update", comment)


def issue_title(release: Release, pinned: str) -> str:
    """Make the issue title.

    Args:
        release: The latest release.
        pinned: Version pinned by the project.

    Returns:
        The title.
    """
    return f"Webin-CLI {release.version} is available (pinned: {pinned})"


def issue_body(release: Release, pinned: str) -> str:
    """Make the issue text, with the steps of a bump.

    Args:
        release: The latest release.
        pinned: Version pinned by the project.

    Returns:
        Markdown ending in the hidden marker.
    """
    checksum = release.sha256 or "(not reported by GitHub; compute it)"
    return "\n".join(
        [
            f"Webin-CLI **{release.version}** has been released; this "
            f"project pins **{pinned}**.",
            "",
            f"- Release notes: {release.url}",
            f"- Jar SHA-256 reported by GitHub: `{checksum}`",
            "",
            "To bump it, in one PR (see `CLAUDE.md`, *Bumping Webin-CLI*):",
            "",
            "- [ ] `WEBIN_CLI_VERSION` and `WEBIN_CLI_SHA256` in "
            "`src/ena_bulk_webincli/backends/webin_cli.py`",
            "- [ ] `ARG WEBIN_CLI_VERSION` and `ARG WEBIN_CLI_SHA256` in "
            "`Dockerfile` (`tests/test_pins.py` checks they agree)",
            "- [ ] `VERSION` in `tests/fake_java.py`, and tests that "
            f"hard-code `{pinned}`",
            "- [ ] Re-check the Webin-CLI facts in the backend's docstring "
            "against the new jar's `-help`, offline",
            "- [ ] Read the release notes for changed options, output "
            "layout or exit codes",
            "",
            "This issue is kept up to date by the *Webin-CLI release "
            "watch* workflow and closes itself once the pin catches up.",
            "",
            marker(release.version, pinned),
        ]
    )


def gh(*args: str) -> str:
    """Run the GitHub CLI.

    Args:
        *args: Its arguments.

    Returns:
        What it printed.

    Raises:
        subprocess.CalledProcessError: If it fails.
    """
    done = subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True
    )
    return done.stdout


def open_issue() -> Issue | None:
    """Find the open issue this script manages.

    Returns:
        The oldest open issue carrying :data:`LABEL`, or None.
    """
    found = json.loads(
        gh(
            "issue", "list", "--label", LABEL, "--state", "open",
            "--json", "number,body", "--limit", "100",
        )
    )  # fmt: skip
    if not found:
        return None
    oldest = min(found, key=lambda item: item["number"])
    return Issue(number=oldest["number"], body=oldest.get("body") or "")


def apply(
    action: Action, release: Release, pinned: str, issue: Issue | None
) -> None:
    """Carry out an action with the GitHub CLI.

    Args:
        action: What to do.
        release: The latest release.
        pinned: Version pinned by the project.
        issue: The open issue, if any.
    """
    title, body = issue_title(release, pinned), issue_body(release, pinned)
    if action.kind == "create":
        gh(
            "label", "create", LABEL, "--force",
            "--description", "A newer Webin-CLI release is available",
            "--color", "FBCA04",
        )  # fmt: skip
        gh(
            "issue",
            "create",
            "--title",
            title,
            "--body",
            body,
            "--label",
            LABEL,
        )
    elif action.kind == "update" and issue is not None:
        number = str(issue.number)
        gh("issue", "edit", number, "--title", title, "--body", body)
        gh("issue", "comment", number, "--body", action.comment)
    elif action.kind == "close" and issue is not None:
        gh("issue", "close", str(issue.number), "--comment", action.comment)


def main(argv: list[str] | None = None) -> int:
    """Compare the pin with the latest release and tend the issue.

    Args:
        argv: Command-line arguments; defaults to ``sys.argv[1:]``.

    Returns:
        The exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="only say what would be done"
    )
    options = parser.parse_args(argv)
    try:
        pinned = pinned_version()
        release = parse_release(
            json.loads(gh("api", f"repos/{UPSTREAM}/releases/latest"))
        )
        issue = open_issue()
        action = decide(pinned, release.version, issue)
        where = f" issue #{issue.number}" if issue else ""
        sys.stdout.write(
            f"pinned {pinned}, latest {release.version}: "
            f"{action.kind}{where}\n"
        )
        if not options.dry_run:
            apply(action, release, pinned, issue)
    except subprocess.CalledProcessError as exc:
        # Most often: issues are switched off in the repository settings.
        sys.stderr.write(
            f"gh {' '.join(exc.cmd[1:3])} failed: "
            f"{(exc.stderr or '').strip() or exc}\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
