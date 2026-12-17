"""`http`: SMS or WhatsApp through any provider's HTTP API, described in the spec (#22).

No package per provider: the spec says where to post and what to send. Twilio, for example:

    connectors:
      messaging:
        sms:
          provider: http
          options:
            url: "https://api.twilio.com/2010-04-01/Accounts/{env:TWILIO_ACCOUNT_SID}/Messages.json"
            encoding: form
            auth: { type: basic, username_env: TWILIO_ACCOUNT_SID, password_env: TWILIO_AUTH_TOKEN }
            body: { To: "{to}", From: "+15550100100", Body: "{body}" }
            id_field: sid
            status_field: status

Placeholders, in `url`, `headers` and `body` (nested objects and lists too):

| `{to}` | The recipient, E.164 (`+919800000001`) |
| `{to_digits}` | The same without `+` (some Indian gateways want `919800000001`) |
| `{body}`, `{subject}`, `{channel}` | The message |
| `{idem_key}` | This message's idempotency key |
| `{env:NAME}` | An environment variable: keep account ids and senders out of the spec |

`auth` is `bearer` (`token_env`), `basic` (`username_env`, `password_env`) or `header` (`name`,
`value_env`). Answers: 2xx is sent (the provider's id read from `id_field`, a dotted path, and
its status from `status_field` when given); 401 and 403 are `AuthError`; 408, 429 and 5xx, and
no answer at all, are retried (`UnavailableError`); any other 4xx is `InvalidRequestError`.

Idempotency: set `idem_header` (e.g. `Idempotency-Key`) when the provider supports one, and a
retry after a crash is not sent twice. Otherwise a key this process has sent is answered from
memory, and a crash between the provider accepting a message and the outbox recording it can
send it twice.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from typing import Any

import httpx

from ringbridge_core.connectors import (
    AuthError,
    Channel,
    ConfigError,
    ConnectorContext,
    ConnectorFactory,
    InvalidRequestError,
    Kind,
    Message,
    SendResult,
    UnavailableError,
)
from ringbridge_core.spec.models import ConnectorRef

PHONE = re.compile(r"^\+[1-9][0-9]{6,14}$")
_PLACEHOLDER = re.compile(r"\{(to|to_digits|body|subject|channel|idem_key|env:[A-Z][A-Z0-9_]*)\}")
FAILED = frozenset({"failed", "undelivered", "rejected", "error"})
QUEUED = frozenset({"queued", "accepted", "sending", "scheduled", "pending", "submitted"})


class HttpMessaging:
    def __init__(
        self,
        *,
        url: str,
        channels: frozenset[Channel] = frozenset({"sms"}),
        method: str = "POST",
        encoding: str = "json",
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        auth_header: str | None = None,
        idem_header: str | None = None,
        id_field: str | None = None,
        status_field: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = url
        self._channels = channels
        self.method = method
        self.encoding = encoding
        self.body = dict(body or {"to": "{to}", "body": "{body}"})
        self.headers = dict(headers or {})
        self.auth_header = auth_header
        self.idem_header = idem_header
        self.id_field = id_field
        self.status_field = status_field
        self.env = env or {}
        self._http = httpx.AsyncClient(timeout=timeout_s, transport=transport)
        self._sent: dict[str, SendResult] = {}

    @property
    def channels(self) -> frozenset[Channel]:
        return self._channels

    async def send(self, message: Message, *, idem_key: str) -> SendResult:
        if message.channel not in self._channels:
            can = ", ".join(sorted(self._channels))
            raise InvalidRequestError(f"this connector sends {can}, not {message.channel}")
        if not PHONE.match(message.to):
            raise InvalidRequestError(f"{message.to!r} is not an E.164 phone number")
        if idem_key in self._sent:
            return self._sent[idem_key]
        values = {
            "to": message.to,
            "to_digits": message.to.removeprefix("+"),
            "body": message.body,
            "subject": message.subject or "",
            "channel": message.channel,
            "idem_key": idem_key,
        }
        headers = {k: self._fill(v, values) for k, v in self.headers.items()}
        if self.auth_header:
            headers["Authorization"] = self.auth_header
        if self.idem_header:
            headers[self.idem_header] = idem_key
        payload = self._fill(self.body, values)
        kwargs: dict[str, Any] = (
            {"data": {k: str(v) for k, v in payload.items()}}
            if self.encoding == "form"
            else {"json": payload}
        )
        try:
            r = await self._http.request(
                self.method, self._fill(self.url, values), headers=headers, **kwargs
            )
        except httpx.HTTPError as e:
            raise UnavailableError(f"SMS API unreachable: {type(e).__name__}") from e
        result = self._result(r, idem_key)
        self._sent[idem_key] = result
        return result

    def _result(self, r: httpx.Response, idem_key: str) -> SendResult:
        if r.status_code in (401, 403):
            raise AuthError(f"SMS API refused the credentials: HTTP {r.status_code}")
        if r.status_code in (408, 429) or r.status_code >= 500:
            raise UnavailableError(f"SMS API answered HTTP {r.status_code}")
        if r.status_code >= 400:
            raise InvalidRequestError(f"SMS API answered HTTP {r.status_code}: {r.text[:300]}")
        try:
            data = r.json()
        except ValueError:
            data = None
        provider_id = _dig(data, self.id_field) if self.id_field else None
        status = str(_dig(data, self.status_field) or "").lower() if self.status_field else ""
        return SendResult(
            id=str(provider_id) if provider_id not in (None, "") else idem_key,
            status="failed" if status in FAILED else "queued" if status in QUEUED else "sent",
            detail=status or None,
        )

    def _fill(self, value: Any, values: Mapping[str, str]) -> Any:
        if isinstance(value, str):
            return _PLACEHOLDER.sub(lambda m: self._value(m.group(1), values), value)
        if isinstance(value, Mapping):
            return {k: self._fill(v, values) for k, v in value.items()}
        if isinstance(value, list):
            return [self._fill(v, values) for v in value]
        return value

    def _value(self, name: str, values: Mapping[str, str]) -> str:
        if name.startswith("env:"):
            env = name.removeprefix("env:")
            if not self.env.get(env):
                raise ConfigError(f"environment variable {env} is not set")
            return self.env[env]
        return values[name]

    async def aclose(self) -> None:
        await self._http.aclose()


def _dig(data: Any, path: str | None) -> Any:
    for part in (path or "").split("."):
        if isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        elif isinstance(data, dict):
            data = data.get(part)
        else:
            return None
    return data


_ENV = {"type": "string", "pattern": "^[A-Z][A-Z0-9_]*$"}


class HttpFactory(ConnectorFactory):
    id = "http"
    kinds = frozenset({"messaging"})
    description = "SMS or WhatsApp through any provider's HTTP API, configured in the spec"

    def options_schema(self, kind: Kind) -> dict[str, Any]:  # noqa: ARG002
        return {
            "type": "object",
            "properties": {
                "url": {"type": "string", "pattern": "^https?://"},
                "channels": {
                    "type": "array",
                    "items": {"enum": ["sms", "whatsapp"]},
                    "minItems": 1,
                    "uniqueItems": True,
                },
                "method": {"enum": ["POST", "PUT"]},
                "encoding": {"enum": ["json", "form"]},
                "body": {"type": "object"},
                "headers": {"type": "object", "additionalProperties": {"type": "string"}},
                "auth": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"type": {"const": "bearer"}, "token_env": _ENV},
                            "required": ["type", "token_env"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "type": {"const": "basic"},
                                "username_env": _ENV,
                                "password_env": _ENV,
                            },
                            "required": ["type", "username_env", "password_env"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "type": {"const": "header"},
                                "name": {"type": "string", "minLength": 1},
                                "value_env": _ENV,
                            },
                            "required": ["type", "name", "value_env"],
                            "additionalProperties": False,
                        },
                    ]
                },
                "idem_header": {"type": "string", "minLength": 1},
                "id_field": {"type": "string", "minLength": 1},
                "status_field": {"type": "string", "minLength": 1},
                "timeout_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 120},
            },
            "required": ["url"],
            "additionalProperties": False,
        }

    def create(self, kind: Kind, ref: ConnectorRef, ctx: ConnectorContext) -> HttpMessaging:  # noqa: ARG002
        o: Mapping[str, Any] = ref.options
        headers = dict(o.get("headers") or {})
        auth_header = None
        auth = o.get("auth")
        if isinstance(auth, Mapping):
            if auth["type"] == "bearer":
                auth_header = f"Bearer {ctx.secret(auth['token_env'])}"
            elif auth["type"] == "basic":
                pair = f"{ctx.secret(auth['username_env'])}:{ctx.secret(auth['password_env'])}"
                auth_header = "Basic " + base64.b64encode(pair.encode()).decode()
            else:
                headers[auth["name"]] = ctx.secret(auth["value_env"])
        return HttpMessaging(
            url=str(o["url"]),
            channels=frozenset(o.get("channels") or ["sms"]),
            method=str(o.get("method", "POST")),
            encoding=str(o.get("encoding", "json")),
            body=o.get("body"),
            headers=headers,
            auth_header=auth_header,
            idem_header=o.get("idem_header"),
            id_field=o.get("id_field"),
            status_field=o.get("status_field"),
            env=ctx.env,
            timeout_s=float(o.get("timeout_s", 15)),
        )


HTTP = HttpFactory()
