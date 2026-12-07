# syntax=docker/dockerfile:1

# One image for the whole runtime side (decision 012): flow runs in Kubernetes
# Jobs, the Kubernetes worker, and (later) the miroir server. Nothing is
# installed at run time; uv.lock is the source of truth for every dependency,
# and the image digest identifies the exact code a flow run executed.

# --- dependency + project build ---
# Pinned to the build platform: the venv is copied into the runtime stage, so
# each target platform gets a native build (no QEMU).
FROM --platform=$BUILDPLATFORM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1
# Dependencies first: the lockfile layer only rebuilds when it changes.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
# The project itself (src/ is the package, dbt/ is the transform project).
COPY src/ src/
COPY dbt/ dbt/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

# --- runtime ---
FROM python:3.12-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 miroir \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/miroir miroir
WORKDIR /app
COPY --from=build /app /app
# dbt would otherwise write its usage-tracking id into /app/dbt, which is not
# the runtime user's.
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    DBT_SEND_ANONYMOUS_USAGE_STATS=false \
    MIROIR_PREFECT_CONFIG_PATH=/miroir/data/miroir/miroir.json
# Set by CI to the commit the image was built from, recorded on every attempt.
# The image it is published as, which flow runs run by default, is empty
# without one, so a local build plans nothing on an image that does not exist.
ARG MIROIR_CODE_REVISION
ENV MIROIR_CODE_REVISION=${MIROIR_CODE_REVISION:-unknown} \
    MIROIR_BUILD_IMAGE=${MIROIR_CODE_REVISION:+ghcr.io/h-wb/miroir:sha-${MIROIR_CODE_REVISION}}
# Numeric, so a pod's runAsNonRoot can verify it. dlt and Prefect keep their
# state under the home directory; dbt writes to a temporary directory.
USER 1000:1000
RUN test "$(id -u):$(id -g)" = "1000:1000" \
    && touch "$HOME/.probe" && rm "$HOME/.probe" \
    && test ! -w /app
CMD ["python", "-m", "src.cli"]
