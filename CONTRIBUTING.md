# Contributing to ena-bulk-webincli

Thank you for helping. This repository is
[apduncan/ena-bulk-webincli](https://github.com/apduncan/ena-bulk-webincli),
a fork of
[nadimm-rahman/ena-bulk-webincli](https://github.com/nadimm-rahman/ena-bulk-webincli)
by Nadim Rahman and Colman O'Cathail.

**Never contact ENA from development or tests.** Tests replace Webin-CLI
with a fake and have network access disabled. Do not run `bulk-webincli
validate` or `submit` against the real service while developing unless you
mean to, with your own account, and never with the real jar from a test.
The full rules are at the top of [CLAUDE.md](CLAUDE.md).

## Development setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then
from the repository root:

```bash
uv sync                          # create .venv with ena-bulk-webincli and the dev tools
uv run pre-commit install        # install the pre-commit and commit-msg hooks
```

uv installs Python 3.12 if needed. Java is not needed for development: the
tests use a fake Webin-CLI (described in [CLAUDE.md](CLAUDE.md)). Docker is
needed only to build the container image.

### Everyday commands

| Task | Command |
|---|---|
| Run the CLI | `uv run bulk-webincli ...` |
| Run all tests | `uv run pytest` |
| Run the short suite, in parallel | `uv run pytest -m "not slow" -n auto` |
| Tests with coverage | `uv run pytest --cov` (add `--cov-report=html` for a browsable report in `htmlcov/`) |
| Lint (and fix what can be fixed) | `uv run ruff check --fix .` |
| Format | `uv run ruff format .` |
| Run all pre-commit checks | `uv run pre-commit run --all-files` |
| Add a dependency | `uv add <package>` (dev tools: `uv add --group dev <package>`) |
| Build the container image | `docker build -t ena-bulk-webincli .` |

Always change dependencies with `uv add` / `uv remove` so that
`pyproject.toml` and `uv.lock` stay in sync, and commit both. Runtime
dependencies are kept to `typer`, `rich` and `openpyxl`; please ask in an
issue before adding another.

## Code style

Style is enforced by [ruff](https://docs.astral.sh/ruff/), configured in
`pyproject.toml`: PEP 8 with a 79-character line length, double quotes,
sorted imports, modern type hints, pathlib, bandit security checks and
Google-style docstrings, for Python 3.12. The formatter is the final word
on layout, so there is no need to format by hand. More detailed
conventions are written down in [CLAUDE.md](CLAUDE.md), which applies to
people as well as AI agents.

## Pre-commit hooks

On each `git commit` the hooks:

- remove trailing whitespace and fix file endings (`.tsv` and `.csv` files
  are left alone, since sheets may end rows with empty cells), and check
  YAML and TOML files;
- refuse files larger than 200 KB, which keeps synthetic FASTQ files and
  other test data out of the repository;
- run `ruff check --fix` and `ruff format`;
- check that `uv.lock` is in step with `pyproject.toml` (`uv-lock`);
- run the short test suite, `uv run pytest -m "not slow" -x -q --no-cov
  -n auto`, when the commit touches anything under `src/` or `tests/`,
  `pyproject.toml` or `uv.lock`. It runs every test not marked `slow`, in
  parallel with pytest-xdist, and stops at the first failure; it takes
  about 7 seconds. Commits that touch only documentation or CI files skip
  it.

The `commit-msg` hook checks that the commit message follows Conventional
Commits with one of the types listed below; release-please depends on it.

If a hook modifies a file, the commit stops: review the changes, `git add`
them and commit again. In an emergency `git commit --no-verify` skips the
hooks; CI will still check the change.

## Tests

- Tests live under `tests/`, mirroring the package: `tests/core/`,
  `tests/reads/`, `tests/backends/`, and `tests/test_<module>.py` for
  top-level modules such as `cli.py` and `synth.py`.
- Write pytest functions (no classes) named `test_<unit>_<behaviour>`, each
  with a one-line docstring, and write outputs to `tmp_path`.
- Anything that runs Webin-CLI uses the `fake_webin` fixture from
  `tests/conftest.py`, which stands in for `java` and Webin-CLI and lets a
  test choose an outcome per manifest name. Never call the real jar.
- Network access is disabled for every test (`pytest-socket`); a test that
  tries to open a connection fails.
- `tests/test_pins.py` checks that the Webin-CLI version and checksum in
  `backends/webin_cli.py` match the `Dockerfile`, and that the image tag in
  `ena-bulk-webincli.def` matches the package version.
- The whole suite (over 900 tests) takes about 30 seconds run serially and
  well under 10 with `-n auto`.
- Mark tests that take more than a couple of seconds
  `@pytest.mark.slow`. They are skipped by the pre-commit hook and run in
  CI. `slow` is the only marker; unknown markers are an error.
- Tests must be independent of each other, because the short suite runs
  them in parallel.
- CI fails if total coverage drops below the `fail_under` value in
  `pyproject.toml`. Raise it as coverage improves.

## Continuous integration

`.github/workflows/ci.yml` runs on every pull request and on pushes to
`master`. None of it contacts ENA.

- `lint`: `ruff check` and `ruff format --check`, and a check that the
  image tag in `ena-bulk-webincli.def` matches the package version.
- `test`: the full test suite, including `slow` tests, with coverage.
- `docker`: builds the image, then, with networking disabled, runs
  `bulk-webincli --help` and checks that the image's Java runs the pinned
  Webin-CLI jar (`-version`) both as root and as an arbitrary user on a
  read-only file system.

`.github/workflows/pr-title.yml` (`conventional-title`) checks that the PR
title is a Conventional Commit.

### Keeping dependencies current

- **Python packages**: Dependabot (`.github/dependabot.yml`) opens one
  grouped `build:` PR a week updating `pyproject.toml` and `uv.lock`.
- **Webin-CLI**: the jar is pinned by version and checksum, which
  Dependabot cannot track. `.github/workflows/webin-cli-watch.yml` runs
  `scripts/watch_webin_cli.py` every Monday (and on demand from the Actions
  tab). While a newer release of `enasequence/webin-cli` exists it keeps
  one open issue labelled `webin-cli-update`: opened when the project
  falls behind, rewritten (with a comment) if a still newer release
  appears first, and closed once the pin catches up. It only talks to
  GitHub. Try it with `python3 scripts/watch_webin_cli.py --dry-run`.

## Branching

We use [GitHub Flow](https://docs.github.com/en/get-started/using-github/github-flow):

1. `master` is always in a working, releasable state. Don't commit to it
   directly.
2. Create a short-lived branch from `master` for each piece of work, named
   by type: `feat/<topic>`, `fix/<topic>`, `docs/<topic>`, `chore/<topic>`.
3. Open a pull request early (a draft PR is fine). CI runs lint, tests and
   the container build on every push.
4. Get one review from another contributor. Leave a comment or approval on
   the PR so there is a record.
5. **Squash and merge**. The PR title becomes the single commit on
   `master`, so it must be a Conventional Commit (checked by CI). Delete the
   branch afterwards.

There are no `develop` or long-lived release branches. Urgent fixes are
just a `fix:` PR.

## Commit messages and PR titles

Follow [Conventional Commits](https://www.conventionalcommits.org/):
`type(scope): summary`. Allowed types: `feat`, `fix`, `docs`, `test`,
`refactor`, `perf`, `build`, `ci`, `chore`, `revert`.

| Type | Use for | Version bump (before 1.0) |
|---|---|---|
| `feat` | New functionality | minor (0.**x**.0) |
| `fix` | Bug fixes | patch (0.0.**x**) |
| `perf` | Performance improvements | patch |
| `docs`, `test`, `refactor`, `build`, `ci`, `chore` | Everything else | none |

`revert` is for reverting an earlier commit; it is listed under "Reverts"
in the changelog.

The scope is usually the command or module, e.g. `feat(cli): ...`,
`fix(backend): ...`, `test(engine): ...`. Mark breaking changes with `!`
(`feat!: ...`) or a `BREAKING CHANGE:` footer. While the version is `0.x`,
a breaking change bumps the minor version.

Because the commit-msg hook checks every commit, commits on feature
branches also need a valid type, but only the squashed PR title lands on
`master`.

## Versioning and releases

ena-bulk-webincli follows [Semantic Versioning](https://semver.org/).
Releases are automated with
[release-please](https://github.com/googleapis/release-please)
(`.github/workflows/release.yml`):

1. After each merge to `master`, release-please updates an open PR titled
   `chore(master): release X.Y.Z`. It contains the next version (from the
   commit types since the last release), the `CHANGELOG.md` entries, and
   the same version in `pyproject.toml`, `uv.lock` and the image tag in
   `ena-bulk-webincli.def`.
2. When you want to release, merge that PR. Several features can be
   batched into one release.
3. Merging tags `vX.Y.Z` and creates a GitHub Release with the changelog.
   The workflow then:
   - builds the wheel and sdist with `uv build` and attaches them to the
     release;
   - builds the Docker image and pushes it to the GitHub Container Registry
     as `ghcr.io/apduncan/ena-bulk-webincli:X.Y.Z` and `:latest`.

The Apptainer definition file pulls the image with the matching tag, so
after a release `apptainer build ena-bulk-webincli.sif
ena-bulk-webincli.def` builds that release.

Never edit the version in `pyproject.toml`, `uv.lock`,
`ena-bulk-webincli.def`, `.release-please-manifest.json` or `CHANGELOG.md`
by hand; release-please owns them. Users install a release with
`uv tool install git+https://github.com/apduncan/ena-bulk-webincli@vX.Y.Z`.

The pinned Webin-CLI version is changed by hand in a normal PR (usually
`build:` or `feat:`): see "Bumping the pinned Webin-CLI" in
[CLAUDE.md](CLAUDE.md).

## Repository settings (admin, one-off)

- **Actions** are disabled on new forks. Enable them on the **Actions** tab
  of the fork.
- **Settings → Actions → General → Workflow permissions**: enable "Allow
  GitHub Actions to create and approve pull requests" (needed by
  release-please).
- **Settings → General → Pull Requests**: allow squash merging only, with
  the default commit message set to "Pull request title"; enable
  "Automatically delete head branches".
- **Settings → Rules → Rulesets** (requires a paid GitHub plan for private
  repositories): protect `master`, require a pull request, and require the
  `lint`, `test`, `docker` and `conventional-title` checks.
- **Settings → General → Features → Issues**: enable (forks have issues
  off); the Webin-CLI release watch needs somewhere to open its issue.
- **Settings → Advanced Security → Dependabot version updates**: enable
  (off by default on forks) so `.github/dependabot.yml` takes effect.
- **Scheduled workflows** are disabled on forks until enabled on the
  **Actions** tab, and GitHub pauses them after 60 days without repository
  activity.
- **Container image visibility**: after the first release has pushed the
  image, open the `ena-bulk-webincli` package (on the repository page under
  **Packages**, or in your profile's **Packages** tab), choose **Package
  settings → Change visibility** and make it **Public**, so users can pull
  it without logging in.
- Release PRs are opened by the Actions bot, so CI does not run on them.
  This is fine, because they only change the version and changelog.
