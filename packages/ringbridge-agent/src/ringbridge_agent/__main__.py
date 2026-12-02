"""`python -m ringbridge_agent start`: run the agent worker (LiveKit Agents CLI).

Needs LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, RINGBRIDGE_SERVER_URL and
RINGBRIDGE_WORKER_TOKEN. `dev` instead of `start` gives verbose logs.
"""

from __future__ import annotations

import logging
import sys

from livekit.agents import cli

from ringbridge_agent.worker import WorkerSettings, create_server


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    # `download-files` only fetches model files; it needs no control plane.
    offline = sys.argv[1:2] == ["download-files"]
    settings = WorkerSettings() if offline else WorkerSettings.from_env()
    cli.run_app(create_server(settings))


if __name__ == "__main__":  # pragma: no cover
    main()
