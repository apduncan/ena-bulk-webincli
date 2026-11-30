"""Tests for the script behind the Webin-CLI release watch workflow."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from ena_bulk_webincli.backends import webin_cli

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "watch_webin_cli", ROOT / "scripts" / "watch_webin_cli.py"
)
watch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watch)

SHA = "a" * 64


def release(version="11.1.0", sha256=SHA):
    return watch.Release(version, f"https://example/{version}", sha256)


def issue_for(latest, pinned, number=5):
    body = watch.issue_body(release(latest), pinned)
    return watch.Issue(number=number, body=body)


def test_pinned_version_is_the_one_the_package_uses():
    """The script reads the same pin as the code and the Dockerfile."""
    assert watch.pinned_version() == webin_cli.WEBIN_CLI_VERSION


def test_pinned_version_missing(tmp_path):
    """A file without the constant is an error, not a silent pass."""
    path = tmp_path / "x.py"
    path.write_text("WEBIN_CLI_VERSION = 11\n")
    with pytest.raises(ValueError, match="not found"):
        watch.pinned_version(path)


@pytest.mark.parametrize(
    ("older", "newer"),
    [("11.0.0", "11.0.1"), ("9.9.9", "10.0.0"), ("11.0", "11.0.1")],
)
def test_version_key_orders_by_number(older, newer):
    """Versions compare as numbers, not as text."""
    assert watch.version_key(older) < watch.version_key(newer)
    assert watch.version_key("v" + newer) == watch.version_key(newer)


@pytest.mark.parametrize("bad", ["", "latest", "11.x", "1.0; rm -rf", "1..2"])
def test_version_key_refuses_anything_else(bad):
    """Text from upstream that is not a version is never used."""
    with pytest.raises(ValueError, match="Not a version"):
        watch.version_key(bad)


def test_parse_release_reads_tag_and_jar_digest():
    """The version and the matching jar's checksum are taken."""
    payload = {
        "tag_name": "v11.1.0",
        "html_url": "https://evil.example/",
        "assets": [
            {"name": "other.jar", "digest": "sha256:" + "b" * 64},
            {"name": "webin-cli-11.1.0.jar", "digest": "sha256:" + SHA},
        ],
    }
    found = watch.parse_release(payload)
    assert found.version == "11.1.0"
    assert found.sha256 == SHA
    assert found.url == (
        "https://github.com/enasequence/webin-cli/releases/tag/11.1.0"
    )


@pytest.mark.parametrize(
    "assets",
    [None, [], [{"name": "webin-cli-11.1.0.jar", "digest": "sha256:zz"}]],
)
def test_parse_release_without_usable_digest(assets):
    """A missing or odd checksum is left out, not passed on."""
    found = watch.parse_release({"tag_name": "11.1.0", "assets": assets})
    assert found.sha256 is None
    assert "compute it" in watch.issue_body(found, "11.0.0")


def test_parse_release_refuses_odd_tags():
    """A tag that is not a version stops the run."""
    with pytest.raises(ValueError, match="Not a version"):
        watch.parse_release({"tag_name": "nightly"})


def test_decide_up_to_date_without_issue_does_nothing():
    """Nothing to do while the pin is current."""
    assert watch.decide("11.0.0", "11.0.0", None).kind == "none"
    assert watch.decide("11.1.0", "11.0.0", None).kind == "none"


def test_decide_opens_an_issue_when_behind():
    """A newer release with no open issue opens one."""
    assert watch.decide("11.0.0", "11.1.0", None).kind == "create"


def test_decide_leaves_an_unchanged_issue_alone():
    """The weekly run does not touch an issue that is still right."""
    action = watch.decide("11.0.0", "11.1.0", issue_for("11.1.0", "11.0.0"))
    assert action == watch.Action("none")


def test_decide_updates_the_open_issue_for_a_still_newer_release():
    """A second release before the bump rewrites the same issue."""
    action = watch.decide("11.0.0", "11.2.0", issue_for("11.1.0", "11.0.0"))
    assert action.kind == "update"
    assert "Webin-CLI 11.2.0 has been released" in action.comment
    assert "opened for 11.1.0" in action.comment


def test_decide_updates_when_the_pin_moved_but_is_still_behind():
    """A partial bump refreshes the issue's pinned version."""
    action = watch.decide("11.1.0", "11.2.0", issue_for("11.2.0", "11.0.0"))
    assert action.kind == "update"
    assert "now pins 11.1.0; 11.2.0 is still newer" in action.comment


def test_decide_updates_an_issue_without_marker():
    """A hand-edited issue is brought back under management."""
    action = watch.decide("11.0.0", "11.1.0", watch.Issue(3, "edited"))
    assert action.kind == "update"
    assert "an earlier release" in action.comment


def test_decide_closes_the_issue_once_caught_up():
    """The issue closes itself when the pin reaches the release."""
    action = watch.decide("11.1.0", "11.1.0", issue_for("11.1.0", "11.0.0"))
    assert action.kind == "close"
    assert "now pins Webin-CLI 11.1.0" in action.comment


def test_issue_text_names_versions_checksum_and_steps():
    """The issue says what changed and what a bump involves."""
    body = watch.issue_body(release(), "11.0.0")
    assert watch.issue_title(release(), "11.0.0") == (
        "Webin-CLI 11.1.0 is available (pinned: 11.0.0)"
    )
    assert "**11.1.0**" in body and "**11.0.0**" in body
    assert SHA in body
    for needle in ("WEBIN_CLI_SHA256", "Dockerfile", "tests/fake_java.py"):
        assert needle in body
    assert body.endswith(watch.marker("11.1.0", "11.0.0"))


class FakeGh:
    """Stands in for the gh CLI: canned answers, recorded calls."""

    def __init__(self, latest, issues, fail=None):
        self.latest = latest
        self.issues = issues
        self.fail = fail
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if self.fail and args[:2] == self.fail:
            raise subprocess.CalledProcessError(
                1, ["gh", *args], stderr="issues are disabled\n"
            )
        if args[0] == "api":
            assert args[1] == "repos/enasequence/webin-cli/releases/latest"
            return json.dumps({"tag_name": self.latest})
        if args[:2] == ("issue", "list"):
            assert args[args.index("--state") + 1] == "open"
            assert args[args.index("--label") + 1] == "webin-cli-update"
            return json.dumps(self.issues)
        return ""

    def writes(self):
        return [c[:2] for c in self.calls if c[:2] not in READS]


READS = [
    ("api", "repos/enasequence/webin-cli/releases/latest"),
    ("issue", "list"),
]
PINNED = webin_cli.WEBIN_CLI_VERSION
NEWER = f"{int(PINNED.split('.')[0]) + 1}.0.0"
NEWEST = f"{int(PINNED.split('.')[0]) + 2}.0.0"


def run_main(monkeypatch, fake, *argv):
    monkeypatch.setattr(watch, "gh", fake)
    return watch.main(list(argv))


def test_main_up_to_date_writes_nothing(monkeypatch, capsys):
    """With the pin current no issue is touched."""
    fake = FakeGh(PINNED, [])
    assert run_main(monkeypatch, fake) == 0
    assert fake.writes() == []
    assert f"pinned {PINNED}, latest {PINNED}: none" in capsys.readouterr().out


def test_main_creates_a_labelled_issue(monkeypatch):
    """A newer release creates the label and one issue."""
    fake = FakeGh(NEWER, [])
    assert run_main(monkeypatch, fake) == 0
    assert fake.writes() == [("label", "create"), ("issue", "create")]
    created = fake.calls[-1]
    assert created[created.index("--label") + 1] == "webin-cli-update"
    assert NEWER in created[created.index("--title") + 1]
    assert watch.marker(NEWER, PINNED) in created[created.index("--body") + 1]


def test_main_updates_the_oldest_open_issue_instead_of_a_new_one(monkeypatch):
    """A still newer release edits the existing issue and comments."""
    old = watch.issue_body(release(NEWER), PINNED)
    fake = FakeGh(
        NEWEST, [{"number": 9, "body": "x"}, {"number": 4, "body": old}]
    )
    assert run_main(monkeypatch, fake) == 0
    assert fake.writes() == [("issue", "edit"), ("issue", "comment")]
    edit, comment = fake.calls[-2:]
    assert edit[2] == comment[2] == "4"
    assert NEWEST in edit[edit.index("--title") + 1]
    assert f"opened for {NEWER}" in comment[comment.index("--body") + 1]


def test_main_second_run_changes_nothing(monkeypatch):
    """Running again with nothing new leaves the issue alone."""
    body = watch.issue_body(release(NEWER, None), PINNED)
    fake = FakeGh(NEWER, [{"number": 4, "body": body}])
    assert run_main(monkeypatch, fake) == 0
    assert fake.writes() == []


def test_main_closes_the_issue_after_the_bump(monkeypatch):
    """Once the pin has caught up the issue is closed with a comment."""
    body = watch.issue_body(release(PINNED), "1.0.0")
    fake = FakeGh(PINNED, [{"number": 4, "body": body}])
    assert run_main(monkeypatch, fake) == 0
    assert fake.writes() == [("issue", "close")]
    assert fake.calls[-1][2] == "4"


def test_main_dry_run_writes_nothing(monkeypatch, capsys):
    """--dry-run only says what would happen."""
    fake = FakeGh(NEWER, [])
    assert run_main(monkeypatch, fake, "--dry-run") == 0
    assert fake.writes() == []
    assert ": create" in capsys.readouterr().out


def test_main_reports_a_failing_gh_call(monkeypatch, capsys):
    """A gh failure (e.g. issues switched off) is explained, exit 1."""
    fake = FakeGh(NEWER, [], fail=("issue", "list"))
    assert run_main(monkeypatch, fake) == 1
    assert "gh issue list failed: issues are disabled" in (
        capsys.readouterr().err
    )
    assert fake.writes() == []
