"""Mailpit for tests: it catches what the smtp connector sends (dev stack and CI).

RINGBRIDGE_TEST_MAILPIT names its host (default localhost); RINGBRIDGE_REQUIRE_MAILPIT makes a
missing Mailpit an error instead of a skip.
"""

from __future__ import annotations

import os
import socket
from typing import Any

import httpx
import pytest

HOST = os.environ.get("RINGBRIDGE_TEST_MAILPIT", "localhost")
SMTP_PORT = 1025
API = f"http://{HOST}:8025/api/v1"


def require() -> None:
    """Skip when Mailpit isn't running, unless RINGBRIDGE_REQUIRE_MAILPIT says it must be."""
    try:
        socket.create_connection((HOST, SMTP_PORT), timeout=1).close()
    except OSError:
        if os.environ.get("RINGBRIDGE_REQUIRE_MAILPIT"):
            raise
        pytest.skip("Mailpit is not running (docker compose up -d mailpit)")


def received(to: str) -> list[dict[str, Any]]:
    """Messages to one address, newest first, with their text body."""
    found = httpx.get(f"{API}/search", params={"query": f'to:"{to}"'}, timeout=5).json()
    out = []
    for m in found.get("messages", []):
        full = httpx.get(f"{API}/message/{m['ID']}", timeout=5).json()
        out.append(full)
    return out
