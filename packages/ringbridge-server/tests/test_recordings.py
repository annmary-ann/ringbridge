"""Call recordings (#27): started on call.started, tracked from Egress webhooks, downloadable by
expiring link, deleted when the project's retention period ends.

LiveKit Egress is faked (it needs a 4 GB image and a real room); the store is real SeaweedFS.
The fake does what Egress does with a finished recording: the test puts the file in the store.
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from google.protobuf.json_format import MessageToJson
from livekit import api
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from ringbridge_server import recordings, worker_auth
from ringbridge_server.app import create_app
from ringbridge_server.db import make_sessionmaker
from ringbridge_server.models import Recording
from ringbridge_server.s3 import S3
from ringbridge_server.settings import Settings
from ringbridge_server.testing import InMemorySip

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

NS = 1_000_000_000
AUTH = {"authorization": f"Bearer {worker_auth.issue('test-worker-token', 3600).token}"}


def signed(event: api.WebhookEvent) -> tuple[str, dict[str, str]]:
    """A LiveKit webhook signed with the dev key, as LiveKit signs them."""
    body = MessageToJson(event)
    digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    token = api.AccessToken("devkey", "devsecret-devsecret-devsecret-devsecret")
    return body, {
        "authorization": token.with_sha256(digest).to_jwt(),
        "content-type": "application/webhook+json",
    }


class FakeEgress:
    def __init__(self) -> None:
        self.started: list[tuple[str, str]] = []
        self.fail: Exception | None = None

    async def start(self, room: str, key: str) -> str:
        if self.fail is not None:
            raise self.fail
        self.started.append((room, key))
        return f"EG_{len(self.started)}"


@pytest.fixture
def egress() -> FakeEgress:
    return FakeEgress()


@pytest.fixture
def rec_settings(settings: Settings, store: S3) -> Settings:
    return settings.model_copy(
        update={
            "s3_endpoint": store.endpoint,
            "s3_bucket": store.bucket,
            "s3_access_key": "ringbridge",
            "s3_secret_key": SecretStr("ringbridge-dev-only"),
            "recording_sweep_interval_s": 0,
        }
    )


@pytest.fixture
async def app_client(
    rec_settings: Settings, egress: FakeEgress, engine: AsyncEngine
) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    del engine  # it empties the tables
    app = create_app(rec_settings, sip=InMemorySip(), egress=egress)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield app, c
    await app.state.engine.dispose()


async def _call(client: httpx.AsyncClient, spec: str) -> tuple[str, str]:
    """A call of an agent deployed from `spec`, answered (call.started). Returns id and room."""
    agent = (await client.post("/v1/agents", json={"name": "smile-dental-receptionist"})).json()
    r = await client.post(
        f"/v1/agents/{agent['id']}/versions",
        content=spec,
        headers={"content-type": "application/yaml"},
    )
    assert r.status_code == 201, r.text
    room = f"room-{uuid.uuid4().hex[:8]}"
    body = {"direction": "inbound", "livekit_room": room, "agent_version_id": r.json()["id"]}
    call_id = str((await client.post("/internal/calls", json=body, headers=AUTH)).json()["id"])
    event = {"type": "call.started", "event_id": "s", "seq": 0, "occurred_at": _iso(_now())}
    r = await client.post(
        f"/internal/calls/{call_id}/events", json={"events": [event]}, headers=AUTH
    )
    assert r.status_code == 200, r.text
    return call_id, room


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def _egress_event(
    name: str, egress_id: str, room: str, status: int, ended: datetime | None = None, **file: Any
) -> api.WebhookEvent:
    info = api.EgressInfo(
        egress_id=egress_id,
        room_name=room,
        status=status,  # type: ignore[arg-type]
        started_at=int((_now() - timedelta(minutes=3)).timestamp() * NS),
    )
    if ended is not None:
        info.ended_at = int(ended.timestamp() * NS)
    if file:
        info.file_results.append(api.FileInfo(**file))
    return api.WebhookEvent(event=name, id=f"EV_{uuid.uuid4().hex[:12]}", egress_info=info)


async def _webhook(client: httpx.AsyncClient, event: api.WebhookEvent) -> str:
    body, headers = signed(event)
    r = await client.post("/internal/livekit/webhook", content=body, headers=headers)
    assert r.status_code == 200, r.text
    return str(r.json()["action"])


async def _finish(
    client: httpx.AsyncClient, store: S3, room: str, key: str, ended: datetime
) -> None:
    """What Egress does at the end of a call: upload the file, then say so."""
    async with httpx.AsyncClient(timeout=10) as http:
        await store.put(http, key, b"OggS two sides of a call", "audio/ogg")
    event = _egress_event(
        "egress_ended",
        "EG_1",
        room,
        api.EgressStatus.EGRESS_COMPLETE,
        ended,
        filename=key,
        size=24,
        duration=185 * NS,
    )
    assert await _webhook(client, event) == "ready"


async def test_recording_lifecycle_through_retention(
    app_client: tuple[Any, httpx.AsyncClient], egress: FakeEgress, store: S3, spec_text: str
) -> None:
    app, client = app_client
    call_id, room = await _call(client, spec_text)

    # call.started asked Egress to record the room, to a key the worker never sees.
    project = (await client.get("/v1/project")).json()
    key = f"recordings/{project['id']}/{call_id}.ogg"
    assert egress.started == [(room, key)]
    assert (await client.get(f"/v1/calls/{call_id}/recording")).json()["status"] == "starting"

    started = _egress_event("egress_started", "EG_1", room, api.EgressStatus.EGRESS_ACTIVE)
    assert await _webhook(client, started) == "recording"

    ended = _now() - timedelta(days=2)
    await _finish(client, store, room, key, ended)
    rec = (await client.get(f"/v1/calls/{call_id}/recording")).json()
    assert (rec["status"], rec["duration_ms"], rec["size_bytes"]) == ("ready", 185_000, 24)
    assert rec["delete_after"].startswith((ended + timedelta(days=30)).date().isoformat())
    async with httpx.AsyncClient(timeout=10) as http:
        download = await http.get(rec["url"])
    assert download.content == b"OggS two sides of a call"

    # Done when: the retention job deletes it after the configured period. Seven days here.
    r = await client.patch("/v1/project", json={"recording_retention_days": 7})
    assert r.json()["recording_retention_days"] == 7
    maker = make_sessionmaker(app.state.engine)
    s3 = recordings.store_of(app.state.settings)
    early = await recordings.sweep(maker, s3, default_days=30, now=ended + timedelta(days=6))
    assert early.deleted == 0
    async with httpx.AsyncClient(timeout=10) as http:
        assert await store.exists(http, key)

    report = await recordings.sweep(maker, s3, default_days=30, now=ended + timedelta(days=7))
    assert report.deleted == 1
    async with httpx.AsyncClient(timeout=10) as http:
        assert not await store.exists(http, key)
    rec = (await client.get(f"/v1/calls/{call_id}/recording")).json()
    assert (rec["status"], rec["url"]) == ("deleted", None)
    assert rec["deleted_at"] is not None

    # Late or repeated Egress webhooks don't bring it back.
    late = _egress_event("egress_ended", "EG_1", room, api.EgressStatus.EGRESS_COMPLETE, ended)
    assert await _webhook(client, late) == "ignored"


async def test_deployment_default_applies_without_a_project_setting(
    app_client: tuple[Any, httpx.AsyncClient], store: S3, spec_text: str
) -> None:
    app, client = app_client
    call_id, room = await _call(client, spec_text)
    project = (await client.get("/v1/project")).json()
    assert (project["recording_retention_days"], project["recording_retention_is_default"]) == (
        30,
        True,
    )
    ended = _now() - timedelta(days=31)
    await _finish(client, store, room, f"recordings/{project['id']}/{call_id}.ogg", ended)
    maker = make_sessionmaker(app.state.engine)
    s3 = recordings.store_of(app.state.settings)
    assert (await recordings.sweep(maker, s3, default_days=30)).deleted == 1


async def test_delete_now(
    app_client: tuple[Any, httpx.AsyncClient], store: S3, spec_text: str
) -> None:
    _, client = app_client
    call_id, room = await _call(client, spec_text)
    project = (await client.get("/v1/project")).json()
    key = f"recordings/{project['id']}/{call_id}.ogg"
    await _finish(client, store, room, key, _now())

    assert (await client.delete(f"/v1/calls/{call_id}/recording")).status_code == 204
    async with httpx.AsyncClient(timeout=10) as http:
        assert not await store.exists(http, key)
    assert (await client.get(f"/v1/calls/{call_id}/recording")).json()["status"] == "deleted"
    assert (await client.delete(f"/v1/calls/{call_id}/recording")).status_code == 204


async def test_egress_that_fails_to_start_is_recorded_as_failed(
    app_client: tuple[Any, httpx.AsyncClient], egress: FakeEgress, spec_text: str
) -> None:
    _, client = app_client
    egress.fail = RuntimeError("no egress workers available")
    call_id, _ = await _call(client, spec_text)
    rec = (await client.get(f"/v1/calls/{call_id}/recording")).json()
    assert rec["status"] == "failed"
    assert "no egress workers available" in rec["error"]


async def test_egress_failure_webhook(
    app_client: tuple[Any, httpx.AsyncClient], spec_text: str
) -> None:
    _, client = app_client
    call_id, room = await _call(client, spec_text)
    failed = _egress_event("egress_ended", "EG_1", room, api.EgressStatus.EGRESS_FAILED, _now())
    failed.egress_info.error = "upload failed: access denied"
    assert await _webhook(client, failed) == "failed"
    rec = (await client.get(f"/v1/calls/{call_id}/recording")).json()
    assert (rec["status"], rec["error"]) == ("failed", "upload failed: access denied")


async def test_webhook_before_the_egress_id_is_stored_finds_the_call_by_room(
    app_client: tuple[Any, httpx.AsyncClient], spec_text: str
) -> None:
    app, client = app_client
    call_id, room = await _call(client, spec_text)
    async with make_sessionmaker(app.state.engine)() as session, session.begin():
        rec = await session.get(Recording, uuid.UUID(call_id))
        assert rec is not None
        rec.egress_id = None  # as if the webhook raced the start's write
    started = _egress_event("egress_started", "EG_9", room, api.EgressStatus.EGRESS_ACTIVE)
    assert await _webhook(client, started) == "recording"
    async with make_sessionmaker(app.state.engine)() as session:
        rec = await session.get(Recording, uuid.UUID(call_id))
    assert rec is not None
    assert rec.egress_id == "EG_9"


async def test_unknown_egress_is_ignored(app_client: tuple[Any, httpx.AsyncClient]) -> None:
    _, client = app_client
    event = _egress_event("egress_ended", "EG_x", "nobody", api.EgressStatus.EGRESS_COMPLETE)
    assert await _webhook(client, event) == "ignored"


async def test_agent_without_recording_is_not_recorded(
    app_client: tuple[Any, httpx.AsyncClient], egress: FakeEgress, spec_text: str
) -> None:
    _, client = app_client
    spec = spec_text.replace("recording: { enabled: true }", "recording: { enabled: false }")
    call_id, _ = await _call(client, spec)
    assert egress.started == []
    assert (await client.get(f"/v1/calls/{call_id}/recording")).status_code == 404


async def test_without_storage_the_recording_says_why(
    settings: Settings, egress: FakeEgress, engine: AsyncEngine, spec_text: str
) -> None:
    del engine  # it empties the tables
    app = create_app(settings, sip=InMemorySip(), egress=egress)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        call_id, _ = await _call(client, spec_text)
        rec = (await client.get(f"/v1/calls/{call_id}/recording")).json()
    await app.state.engine.dispose()
    assert egress.started == []
    assert rec["status"] == "failed"
    assert "RINGBRIDGE_S3_ENDPOINT" in rec["error"]


async def test_sweep_fails_recordings_that_never_started(
    app_client: tuple[Any, httpx.AsyncClient], egress: FakeEgress, spec_text: str
) -> None:
    app, client = app_client
    call_id, _ = await _call(client, spec_text)
    maker = make_sessionmaker(app.state.engine)
    soon = await recordings.sweep(maker, None, default_days=30)
    assert soon.never_started == 0
    later = _now() + timedelta(minutes=11)
    assert (await recordings.sweep(maker, None, default_days=30, now=later)).never_started == 1
    async with maker() as session:
        rec = await session.scalar(select(Recording).where(Recording.call_id == uuid.UUID(call_id)))
    assert rec is not None
    assert rec.status == "failed"


async def test_project_retention_api(app_client: tuple[Any, httpx.AsyncClient]) -> None:
    _, client = app_client
    assert (
        await client.patch("/v1/project", json={"recording_retention_days": 0})
    ).status_code == 422
    r = await client.patch("/v1/project", json={"recording_retention_days": 90})
    assert (r.json()["recording_retention_days"], r.json()["recording_retention_is_default"]) == (
        90,
        False,
    )
    r = await client.patch("/v1/project", json={"recording_retention_days": None})
    assert r.json()["recording_retention_is_default"] is True
