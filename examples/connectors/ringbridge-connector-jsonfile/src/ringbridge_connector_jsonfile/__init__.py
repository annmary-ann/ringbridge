"""A CRM in a JSON file, and messaging that writes to a JSONL outbox instead of sending.

An example of a third-party connector: it depends only on `ringbridge-core`, registers itself
under the `ringbridge.connectors` entry point, and passes the SDK's contract suite.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ringbridge_core.connectors import (
    CallNote,
    Channel,
    ConnectorContext,
    ConnectorFactory,
    Contact,
    ContactInput,
    InvalidRequestError,
    Kind,
    Message,
    NotFoundError,
    SendResult,
    e164,
)
from ringbridge_core.connectors.protocols import AnyProvider
from ringbridge_core.spec.models import ConnectorRef

CHANNELS: frozenset[Channel] = frozenset({"sms", "email", "whatsapp"})


class _JsonStore:
    """A JSON object on disk with an `idempotency` map, rewritten atomically on every change."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"contacts": {}, "calls": {}, "idempotency": {}}
        data: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
        return data

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)


def _phone(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        return e164(raw)
    except ValueError as e:
        raise InvalidRequestError(str(e)) from None


class JsonFileCRM:
    def __init__(self, path: Path) -> None:
        self.store = _JsonStore(path)

    def _find(self, data: dict[str, Any], phone: str | None, email: str | None) -> str | None:
        number = _phone(phone)
        for cid, c in data["contacts"].items():
            same_email = email and c.get("email") and c["email"].lower() == email.lower()
            if (number and c.get("phone") == number) or same_email:
                return str(cid)
        return None

    async def find_contact(
        self, *, phone: str | None = None, email: str | None = None
    ) -> Contact | None:
        data = self.store.load()
        cid = self._find(data, phone, email)
        return Contact(id=cid, **data["contacts"][cid]) if cid else None

    async def upsert_contact(self, contact: ContactInput, *, idem_key: str) -> Contact:
        data = self.store.load()
        done = data["idempotency"].get(f"upsert:{idem_key}")
        if done:
            return Contact(id=done, **data["contacts"][done])
        cid = self._find(data, contact.phone, contact.email) or f"c_{secrets.token_hex(6)}"
        fields = data["contacts"].get(cid, {}) | contact.model_dump(exclude_none=True)
        data["contacts"][cid] = fields
        data["idempotency"][f"upsert:{idem_key}"] = cid
        self.store.save(data)
        return Contact(id=cid, **fields)

    async def log_call(self, contact_id: str, note: CallNote, *, idem_key: str) -> str:
        data = self.store.load()
        if done := data["idempotency"].get(f"call:{idem_key}"):
            return str(done)
        if contact_id not in data["contacts"]:
            raise NotFoundError(f"no contact {contact_id!r}")
        activity = f"a_{secrets.token_hex(6)}"
        data["calls"][activity] = {"contact_id": contact_id, **note.model_dump(mode="json")}
        data["idempotency"][f"call:{idem_key}"] = activity
        self.store.save(data)
        return activity

    async def aclose(self) -> None:
        pass


class JsonlOutbox:
    """Appends each message as one JSON line. Idempotent: a key already in the file is skipped."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @property
    def channels(self) -> frozenset[Channel]:
        return CHANNELS

    def _sent(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return {r["idem_key"]: r["id"] for r in map(json.loads, lines) if r}

    async def send(self, message: Message, *, idem_key: str) -> SendResult:
        if done := self._sent().get(idem_key):
            return SendResult(id=done, status="sent")
        if message.channel == "email" and "@" not in message.to:
            raise InvalidRequestError(f"{message.to!r} is not an email address")
        if message.channel != "email":
            _phone(message.to)
        record = {
            "id": f"m_{secrets.token_hex(6)}",
            "idem_key": idem_key,
            "at": datetime.now(UTC).isoformat(),
            **message.model_dump(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        return SendResult(id=record["id"], status="sent", detail=f"written to {self.path}")

    async def aclose(self) -> None:
        pass


class JsonFile(ConnectorFactory):
    id = "jsonfile"
    kinds = frozenset({"crm", "messaging"})
    description = "CRM in a JSON file; messages written to a JSONL file instead of sent"

    def options_schema(self, kind: Kind) -> dict[str, Any]:  # noqa: ARG002 - same for both
        return {
            "type": "object",
            "properties": {"path": {"type": "string", "minLength": 1}},
            "required": ["path"],
            "additionalProperties": False,
        }

    def create(
        self,
        kind: Kind,
        ref: ConnectorRef,
        ctx: ConnectorContext,  # noqa: ARG002
    ) -> AnyProvider:
        path = Path(str(ref.options["path"]))
        return JsonFileCRM(path) if kind == "crm" else JsonlOutbox(path)


JSONFILE = JsonFile()
