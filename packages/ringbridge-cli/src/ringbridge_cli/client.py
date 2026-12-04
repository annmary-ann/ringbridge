"""A small client for the control plane's public API (docs/control-plane.md)."""

from __future__ import annotations

import re
from typing import Any

import httpx

DEFAULT_SERVER = "http://localhost:8088"


class ApiError(Exception):
    """A request failed; the message is fit to show the user."""

    def __init__(self, message: str, body: Any = None) -> None:
        super().__init__(message)
        self.body = body


def normalize_number(raw: str) -> str:
    """Same rules as the server: `+91 484 200-0123` -> `+914842000123`."""
    digits = re.sub(r"[\s\-().]", "", raw.strip())
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    return digits if digits.startswith("+") else "+" + digits


class Client:
    def __init__(self, server: str, *, http: httpx.Client | None = None) -> None:
        self.server = server.rstrip("/")
        self._owns_http = http is None  # close only what this client opened
        self._http = http or httpx.Client(base_url=self.server, timeout=30)

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            r = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise ApiError(
                f"can't reach the control plane at {self.server} ({type(e).__name__}). "
                "Is it running? (uv run poe serve)"
            ) from e
        if r.status_code == 204:
            return None
        is_json = r.headers.get("content-type", "").startswith("application/json")
        body = (r.json() if is_json else r.text) if r.content else None
        if r.status_code >= 400:
            detail = body.get("detail") if isinstance(body, dict) else body
            raise ApiError(f"{method} {path} failed ({r.status_code}): {detail}", body)
        return body

    # ---------------------------------------------------------------- lookups by name

    def agent_by_name(self, name: str) -> dict[str, Any] | None:
        agents = self.request("GET", "/v1/agents", params={"limit": 200})
        return next((a for a in agents if a["name"] == name), None)

    def trunk_by_name(self, name: str) -> dict[str, Any] | None:
        trunks = self.request("GET", "/v1/sip-trunks")
        return next((t for t in trunks if t["name"] == name), None)

    def number(self, e164: str) -> dict[str, Any] | None:
        numbers = self.request("GET", "/v1/phone-numbers")
        return next((n for n in numbers if n["e164"] == normalize_number(e164)), None)

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
