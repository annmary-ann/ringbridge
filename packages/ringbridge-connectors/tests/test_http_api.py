"""The http messaging connector: any SMS API, described in the spec (#22)."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from ringbridge_connectors.http_api import HTTP, HttpMessaging
from ringbridge_connectors.testing import MessagingContract
from ringbridge_core.connectors import (
    AuthError,
    ConfigError,
    ConnectorContext,
    InvalidRequestError,
    Message,
    UnavailableError,
)
from ringbridge_core.spec.models import ConnectorRef

pytestmark = pytest.mark.anyio

SMS = Message(channel="sms", to="+919800000001", body="Booked for Tue 5 Jan, 10:00 AM")


class Gateway:
    """An SMS API: records requests and answers with `reply`."""

    def __init__(self, reply: httpx.Response | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.reply = reply

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        n = len(self.requests)
        return self.reply or httpx.Response(200, json={"sid": f"SM{n}", "status": "queued"})


def _http(gateway: Gateway, **kwargs: Any) -> HttpMessaging:
    return HttpMessaging(
        url="https://sms.example/send", transport=httpx.MockTransport(gateway), **kwargs
    )


class TestContract(MessagingContract):
    @pytest.fixture
    def messaging(self) -> HttpMessaging:
        return _http(Gateway(), channels=frozenset({"sms", "whatsapp"}), id_field="sid")


async def test_twilio_style_form_post_with_basic_auth() -> None:
    gateway = Gateway()
    ref = ConnectorRef(
        provider="http",
        options={
            "url": "https://api.twilio.example/Accounts/{env:TWILIO_ACCOUNT_SID}/Messages.json",
            "encoding": "form",
            "auth": {
                "type": "basic",
                "username_env": "TWILIO_ACCOUNT_SID",
                "password_env": "TWILIO_AUTH_TOKEN",
            },
            "body": {"To": "{to}", "From": "+15550100100", "Body": "{body}"},
            "id_field": "sid",
            "status_field": "status",
        },
    )
    assert HTTP.problems("messaging", ref) == []
    env = {"TWILIO_ACCOUNT_SID": "AC123", "TWILIO_AUTH_TOKEN": "secret"}
    sms = HTTP.create("messaging", ref, ConnectorContext(env=env))
    sms._http = httpx.AsyncClient(transport=httpx.MockTransport(gateway))

    result = await sms.send(SMS, idem_key="call-1:0")
    assert (result.id, result.status) == ("SM1", "queued")
    [request] = gateway.requests
    assert str(request.url) == "https://api.twilio.example/Accounts/AC123/Messages.json"
    assert request.headers["authorization"] == "Basic " + base64.b64encode(b"AC123:secret").decode()
    form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
    assert form["To"] == "%2B919800000001"
    assert form["From"] == "%2B15550100100"


async def test_json_bodies_nest_and_numbers_can_drop_the_plus() -> None:
    gateway = Gateway(httpx.Response(200, json={"data": {"messages": [{"id": "m-9"}]}}))
    sms = _http(
        gateway,
        body={"sender": "SMILE", "recipients": [{"mobiles": "{to_digits}"}], "text": "{body}"},
        headers={"x-ref": "{idem_key}"},
        idem_header="Idempotency-Key",
        id_field="data.messages.0.id",
    )
    result = await sms.send(SMS, idem_key="call-1:0")
    assert (result.id, result.status) == ("m-9", "sent")
    [request] = gateway.requests
    assert json.loads(request.content) == {
        "sender": "SMILE",
        "recipients": [{"mobiles": "919800000001"}],
        "text": SMS.body,
    }
    assert request.headers["idempotency-key"] == "call-1:0"
    assert request.headers["x-ref"] == "call-1:0"


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (httpx.Response(401), AuthError),
        (httpx.Response(403), AuthError),
        (httpx.Response(429), UnavailableError),
        (httpx.Response(503), UnavailableError),
        (httpx.Response(400, text="bad number"), InvalidRequestError),
    ],
)
async def test_answers_map_to_connector_errors(
    reply: httpx.Response, error: type[Exception]
) -> None:
    with pytest.raises(error):
        await _http(Gateway(reply)).send(SMS, idem_key="k")


async def test_no_answer_is_worth_retrying() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    sms = HttpMessaging(url="https://sms.example/send", transport=httpx.MockTransport(down))
    with pytest.raises(UnavailableError):
        await sms.send(SMS, idem_key="k")


async def test_a_provider_that_says_failed_is_reported_as_failed() -> None:
    gateway = Gateway(httpx.Response(200, json={"status": "Rejected", "reason": "DND"}))
    result = await _http(gateway, status_field="status").send(SMS, idem_key="k")
    assert (result.status, result.detail) == ("failed", "rejected")


async def test_a_missing_environment_variable_is_a_config_error() -> None:
    sms = HttpMessaging(
        url="https://sms.example/{env:NOPE}", transport=httpx.MockTransport(Gateway())
    )
    with pytest.raises(ConfigError, match="NOPE"):
        await sms.send(SMS, idem_key="k")


def test_bad_options_are_refused_at_publish() -> None:
    bad = ConnectorRef(
        provider="http",
        options={"url": "ftp://x", "auth": {"type": "bearer"}, "channels": ["email"]},
    )
    problems = HTTP.problems("messaging", bad)
    assert any(p.startswith("options.url") for p in problems)
    assert any(p.startswith("options.auth") for p in problems)
    assert any(p.startswith("options.channels.0") for p in problems)
