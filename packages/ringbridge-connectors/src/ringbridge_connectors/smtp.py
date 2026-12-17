"""`smtp`: email through any SMTP server (#22, ADR-0016).

Works with any provider that offers SMTP (Gmail and Google Workspace, Zoho, Amazon SES,
Brevo, Mailgun, a company mail server), and with Mailpit in the dev stack, which catches every
message and shows it at http://localhost:8025 without sending anything:

    connectors:
      messaging:
        email:
          provider: smtp
          options:
            host: smtp.example.com
            from: "Smile Dental <frontdesk@example.com>"
            username_env: RINGBRIDGE_SMTP_USERNAME
            password_env: RINGBRIDGE_SMTP_PASSWORD

`security` is `starttls` (port 587, the default), `ssl` (port 465) or `none` (Mailpit, port
1025). Credentials come from the environment variables the spec names, never from the spec.

SMTP has no idempotency keys. Each message gets a `Message-ID` derived from its key, so a
resend after a crash is the same message to mail clients that deduplicate by it, and a key
this process has already sent is answered from memory. A crash after the server accepted a
message but before the outbox recorded it can still deliver it twice (at least once).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, parseaddr
from typing import Any, Literal

from ringbridge_core.connectors import (
    AuthError,
    Channel,
    ConnectorContext,
    ConnectorFactory,
    InvalidRequestError,
    Kind,
    Message,
    SendResult,
    UnavailableError,
)
from ringbridge_core.spec.models import ConnectorRef

EMAIL = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
Security = Literal["starttls", "ssl", "none"]
DEFAULT_PORTS: dict[str, int] = {"starttls": 587, "ssl": 465, "none": 25}


def message_id(idem_key: str, domain: str) -> str:
    digest = hashlib.sha256(idem_key.encode()).hexdigest()[:32]
    return f"<{digest}@{domain}>"


class SmtpMessaging:
    def __init__(
        self,
        *,
        host: str,
        sender: str,
        port: int | None = None,
        security: Security = "starttls",
        username: str | None = None,
        password: str | None = None,
        reply_to: str | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.host = host
        self.port = port or DEFAULT_PORTS[security]
        self.security = security
        self.sender = sender
        self.username = username
        self.password = password
        self.reply_to = reply_to
        self.timeout_s = timeout_s
        _, address = parseaddr(sender)
        self.domain = address.rpartition("@")[2] or "ringbridge.local"
        self._sent: dict[str, SendResult] = {}

    @property
    def channels(self) -> frozenset[Channel]:
        return frozenset({"email"})

    async def send(self, message: Message, *, idem_key: str) -> SendResult:
        if message.channel != "email":
            raise InvalidRequestError(f"smtp sends email, not {message.channel}")
        if not EMAIL.match(message.to):
            raise InvalidRequestError(f"{message.to!r} is not an email address")
        if idem_key in self._sent:
            return self._sent[idem_key]
        email = self._compose(message, idem_key)
        await asyncio.to_thread(self._deliver, email)
        result = SendResult(id=str(email["Message-ID"]), status="sent")
        self._sent[idem_key] = result
        return result

    def _compose(self, message: Message, idem_key: str) -> EmailMessage:
        email = EmailMessage()
        email["From"] = self.sender
        email["To"] = message.to
        email["Subject"] = message.subject or ""
        email["Date"] = formatdate(localtime=False, usegmt=True)
        email["Message-ID"] = message_id(idem_key, self.domain)
        if self.reply_to:
            email["Reply-To"] = self.reply_to
        email.set_content(message.body)
        return email

    def _deliver(self, email: EmailMessage) -> None:
        try:
            with self._connect() as server:
                if self.username and self.password:
                    server.login(self.username, self.password)
                server.send_message(email)
        except smtplib.SMTPAuthenticationError as e:
            raise AuthError(f"SMTP login refused: {e.smtp_code}") from e
        except smtplib.SMTPRecipientsRefused as e:
            codes = {code for code, _ in e.recipients.values()}
            if any(400 <= c < 500 for c in codes):
                raise UnavailableError(f"recipient deferred: {sorted(codes)}") from e
            raise InvalidRequestError(f"recipient refused: {sorted(codes)}") from e
        except smtplib.SMTPResponseException as e:  # sender refused, data refused, ...
            if 400 <= e.smtp_code < 500:
                raise UnavailableError(f"SMTP {e.smtp_code}: try later") from e
            raise InvalidRequestError(f"SMTP {e.smtp_code}: {e.smtp_error!r}") from e
        except (smtplib.SMTPException, OSError) as e:  # connection refused, timeout, TLS
            raise UnavailableError(f"SMTP server unreachable: {type(e).__name__}") from e

    def _connect(self) -> smtplib.SMTP:
        if self.security == "ssl":
            return smtplib.SMTP_SSL(
                self.host, self.port, timeout=self.timeout_s, context=ssl.create_default_context()
            )
        server = smtplib.SMTP(self.host, self.port, timeout=self.timeout_s)
        if self.security == "starttls":
            server.starttls(context=ssl.create_default_context())
        return server

    async def aclose(self) -> None:
        pass


_ENV = {"type": "string", "pattern": "^[A-Z][A-Z0-9_]*$"}


class SmtpFactory(ConnectorFactory):
    id = "smtp"
    kinds = frozenset({"messaging"})
    description = "Email through any SMTP server (Mailpit in the dev stack)"

    def options_schema(self, kind: Kind) -> dict[str, Any]:  # noqa: ARG002
        return {
            "type": "object",
            "properties": {
                "host": {"type": "string", "minLength": 1},
                "port": {"type": "integer", "minimum": 1, "maximum": 65535},
                "security": {"enum": ["starttls", "ssl", "none"]},
                "from": {"type": "string", "minLength": 3, "description": "Sender address"},
                "reply_to": {"type": "string", "minLength": 3},
                "username_env": _ENV,
                "password_env": _ENV,
                "timeout_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 120},
            },
            "required": ["host", "from"],
            "additionalProperties": False,
        }

    def create(self, kind: Kind, ref: ConnectorRef, ctx: ConnectorContext) -> SmtpMessaging:  # noqa: ARG002
        o = ref.options
        username_env, password_env = o.get("username_env"), o.get("password_env")
        return SmtpMessaging(
            host=str(o["host"]),
            sender=str(o["from"]),
            port=int(str(o["port"])) if "port" in o else None,
            security=o.get("security", "starttls"),  # type: ignore[arg-type]
            username=ctx.secret(str(username_env)) if username_env else None,
            password=ctx.secret(str(password_env)) if password_env else None,
            reply_to=str(o["reply_to"]) if "reply_to" in o else None,
            timeout_s=float(str(o.get("timeout_s", 20))),
        )


SMTP = SmtpFactory()
