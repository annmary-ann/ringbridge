#!/usr/bin/env bash
# Everything CI runs (lint, types, tests), in Linux, on the dev stack's network.
# For machines that can't run the project's Python natively (Windows Smart App Control).
#   bash scripts/check-in-docker.sh            # lint + mypy + tests
#   bash scripts/check-in-docker.sh pytest -k graph   # any command in the same environment
set -euo pipefail
export MSYS_NO_PATHCONV=1
ROOT="$(cd "$(dirname "$0")/.." && pwd -W 2>/dev/null || pwd)"
CMD="${*:-ruff check . && ruff format --check . && python -m mypy && python -m pytest}"
docker run --rm --network ringbridge_default \
  -v "$ROOT:/src" -v ringbridge-uv-cache:/root/.cache/uv -w /src \
  -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_LINK_MODE=copy \
  -e RINGBRIDGE_TEST_DATABASE_URL=postgresql://ringbridge:ringbridge@postgres:5432/ringbridge \
  -e RINGBRIDGE_REQUIRE_DB=1 -e LIVEKIT_URL=ws://livekit:7880 \
  -e RINGBRIDGE_TEST_MAILPIT=mailpit -e RINGBRIDGE_REQUIRE_MAILPIT=1 \
  -e RINGBRIDGE_TEST_S3=http://s3:8333 -e RINGBRIDGE_REQUIRE_S3=1 \
  ghcr.io/astral-sh/uv:0.10.12-python3.12-trixie-slim \
  sh -c "uv sync --locked -q && . /tmp/venv/bin/activate && $CMD"
