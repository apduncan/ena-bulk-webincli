# syntax=docker/dockerfile:1
#
# ena-bulk-webincli: Python 3.12, a headless Java runtime and a pinned
# Webin-CLI jar in one image. Credentials are passed at run time:
#
#   docker run --rm -v "$PWD:/data" -e WEBIN_USERNAME -e WEBIN_PASSWORD \
#       ghcr.io/apduncan/ena-bulk-webincli validate sheet.tsv --test
#
# Nothing writes inside the image at run time, so it also works with
# --user "$(id -u):$(id -g)", --read-only and under Apptainer.

# uv's versioned images are built on Debian trixie. Webin-CLI needs Java
# 17 or newer; trixie ships OpenJDK 21 (17 is not packaged there).
FROM ghcr.io/astral-sh/uv:0.13.10-python3.12-trixie-slim

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install --yes \
        --no-install-recommends openjdk-21-jre-headless \
    && rm -rf /var/lib/apt/lists/*

# Pinned Webin-CLI release (CI smoke-tests that `-version` prints this)
ARG WEBIN_CLI_VERSION=11.0.0
ARG WEBIN_CLI_SHA256=2202cd76cda299c05ee831811c210c574f2fe7f53b28a2824ff2c3532aea48b8

# Downloaded and checked against the pinned SHA-256 in one step: the
# build fails if the checksum does not match. The directory is made
# first because ADD --chmod would also apply 0644 to a directory it
# creates, leaving it unreadable to non-root users.
RUN install -d -m 0755 /opt/webin-cli
ADD --checksum=sha256:${WEBIN_CLI_SHA256} --chmod=0644 \
    https://github.com/enasequence/webin-cli/releases/download/${WEBIN_CLI_VERSION}/webin-cli-${WEBIN_CLI_VERSION}.jar \
    /opt/webin-cli/webin-cli.jar

# Byte-compile at build time (the image is read-only at run time), copy
# rather than hard-link out of the cache mount, and only ever use the
# image's own Python.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /src

# Dependencies first, so code changes do not reinstall them
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --locked --no-dev --no-install-project

# Then the project itself, installed as a regular (non-editable) package
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WEBIN_CLI_VERSION=${WEBIN_CLI_VERSION} \
    WEBIN_CLI_JAR=/opt/webin-cli/webin-cli.jar

LABEL org.opencontainers.image.title="ena-bulk-webincli" \
    org.opencontainers.image.description="Bulk validation and submission of sequencing reads to ENA using Webin-CLI" \
    org.opencontainers.image.source="https://github.com/apduncan/ena-bulk-webincli" \
    org.opencontainers.image.licenses="Apache-2.0" \
    io.github.enasequence.webin-cli.version="${WEBIN_CLI_VERSION}"

# Mount the directory holding the sheet and read files here
WORKDIR /data

ENTRYPOINT ["bulk-webincli"]
CMD ["--help"]
