"""The smtp connector, against Mailpit: nothing leaves the machine (#22)."""

from __future__ import annotations

import secrets
import smtplib
from typing import Any

import pytest

from ringbridge_connectors import mailpit_testing as mailpit
from ringbridge_connectors.smtp import SMTP, SmtpMessaging, message_id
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


def _smtp(**kwargs: Any) -> SmtpMessaging:
    mailpit.require()
    options: dict[str, Any] = {"host": mailpit.HOST, "port": mailpit.SMTP_PORT, "security": "none"}
    options |= kwargs
    return SmtpMessaging(sender="Smile Dental <desk@smile.example>", **options)


class TestContract(MessagingContract):
    @pytest.fixture
    def messaging(self) -> SmtpMessaging:
        return _smtp()


async def test_the_email_arrives_with_subject_body_and_a_stable_message_id() -> None:
    to = f"asha-{secrets.token_hex(4)}@example.com"
    smtp = _smtp(reply_to="frontdesk@smile.example")
    message = Message(
        channel="email", to=to, subject="Your appointment", body="Tue 5 Jan, 10:00 AM"
    )
    result = await smtp.send(message, idem_key="call-1:0")
    assert result.id == message_id("call-1:0", "smile.example")

    [got] = mailpit.received(to)
    assert got["Subject"] == "Your appointment"
    assert got["Text"].strip() == "Tue 5 Jan, 10:00 AM"
    assert got["From"]["Address"] == "desk@smile.example"
    assert got["ReplyTo"][0]["Address"] == "frontdesk@smile.example"
    assert f"<{got['MessageID']}>" == result.id

    # The same key again: answered from memory, not sent twice.
    assert await smtp.send(message, idem_key="call-1:0") == result
    assert len(mailpit.received(to)) == 1


async def test_a_server_that_is_down_is_worth_retrying() -> None:
    smtp = SmtpMessaging(host="127.0.0.1", port=1, security="none", sender="a@b.example")
    with pytest.raises(UnavailableError):
        await smtp.send(Message(channel="email", to="x@y.example", body="hi"), idem_key="k")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (smtplib.SMTPAuthenticationError(535, b"bad"), AuthError),
        (
            smtplib.SMTPRecipientsRefused({"x@y.example": (550, b"no such user")}),
            InvalidRequestError,
        ),
        (smtplib.SMTPRecipientsRefused({"x@y.example": (451, b"try later")}), UnavailableError),
        (smtplib.SMTPSenderRefused(553, b"not allowed", "a@b.example"), InvalidRequestError),
        (smtplib.SMTPDataError(421, b"busy"), UnavailableError),
    ],
)
async def test_smtp_answers_map_to_connector_errors(
    error: Exception, expected: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    smtp = SmtpMessaging(host="mail.example", security="none", sender="a@b.example")

    def refuse(*_: Any, **__: Any) -> Any:
        raise error

    monkeypatch.setattr(smtp, "_connect", refuse)
    with pytest.raises(expected):
        await smtp.send(Message(channel="email", to="x@y.example", body="hi"), idem_key="k")


def test_the_factory_reads_credentials_from_the_environment() -> None:
    ref = ConnectorRef(
        provider="smtp",
        options={
            "host": "smtp.example",
            "from": "a@b.example",
            "username_env": "SMTP_USER",
            "password_env": "SMTP_PASS",
        },
    )
    built = SMTP.create(
        "messaging", ref, ConnectorContext(env={"SMTP_USER": "u", "SMTP_PASS": "p"})
    )
    assert (built.username, built.password, built.port) == ("u", "p", 587)
    with pytest.raises(ConfigError, match="SMTP_PASS"):
        SMTP.create("messaging", ref, ConnectorContext(env={"SMTP_USER": "u"}))
    assert SMTP.problems("messaging", ConnectorRef(provider="smtp", options={"host": "x"})) == [
        "options: 'from' is a required property"
    ]
