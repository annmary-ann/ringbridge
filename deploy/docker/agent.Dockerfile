# Ringbridge agent worker. Build from the repo root:
#   docker build -f deploy/docker/agent.Dockerfile -t ringbridge-agent .
FROM ghcr.io/astral-sh/uv:0.10.12-python3.12-trixie-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
COPY packages/ringbridge-core/pyproject.toml packages/ringbridge-core/README.md packages/ringbridge-core/
COPY packages/ringbridge-agent/pyproject.toml packages/ringbridge-agent/README.md packages/ringbridge-agent/
COPY packages/ringbridge-server/pyproject.toml packages/ringbridge-server/README.md packages/ringbridge-server/
COPY packages/ringbridge-connectors/pyproject.toml packages/ringbridge-connectors/README.md packages/ringbridge-connectors/
COPY packages/ringbridge-sim/pyproject.toml packages/ringbridge-sim/README.md packages/ringbridge-sim/
COPY packages/ringbridge-cli/pyproject.toml packages/ringbridge-cli/README.md packages/ringbridge-cli/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-workspace --package ringbridge-agent

COPY packages/ringbridge-core packages/ringbridge-core
COPY packages/ringbridge-connectors packages/ringbridge-connectors
COPY packages/ringbridge-agent packages/ringbridge-agent
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --package ringbridge-agent

# Model files the worker needs at runtime (Silero VAD), baked in so calls don't wait for them.
RUN python -m ringbridge_agent download-files

USER nobody
CMD ["python", "-m", "ringbridge_agent", "start"]
