#!/usr/bin/env bash
# Run the latency benchmark's scripted caller in a container on the dev LiveKit's network
# (LiveKit advertises 127.0.0.1 for media, which only works from inside that network).
# Needs the dev stack, the control plane on :8088 and an agent worker running.
#   bash scripts/bench.sh examples/bench/fake-agent.yaml --runs 5 --out bench/fake.json
# Any `python -m ringbridge_sim bench` option works; see docs/benchmarks/latency.md.
set -euo pipefail
export MSYS_NO_PATHCONV=1
ROOT="$(cd "$(dirname "$0")/.." && pwd -W 2>/dev/null || pwd)"
docker run --rm --network container:ringbridge-livekit-1 \
  -v "$ROOT:/src" -v ringbridge-uv-cache:/root/.cache/uv -v rb-bench-apt:/var/cache/apt -w /src \
  -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_LINK_MODE=copy \
  -e RINGBRIDGE_SERVER_URL="${RINGBRIDGE_SERVER_URL:-http://host.docker.internal:8088}" \
  -e RINGBRIDGE_SPEECH_URL="${RINGBRIDGE_SPEECH_URL:-http://speech:8000}" \
  -e RINGBRIDGE_BENCH_SPEECH_API_KEY -e DEBIAN_FRONTEND=noninteractive \
  ghcr.io/astral-sh/uv:0.10.12-python3.12-trixie-slim \
  sh -c 'rm -f /etc/apt/apt.conf.d/docker-clean;
    (apt-get update -qq && apt-get install -y -qq --no-install-recommends espeak-ng) >/dev/null &&
    uv sync --locked -q --no-dev --package ringbridge-sim &&
    exec /tmp/venv/bin/python -m ringbridge_sim bench "$@"' bench "$@"
