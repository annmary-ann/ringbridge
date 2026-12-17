"""The quickstart with only the CLI, against a real control plane (Postgres) and a fake LiveKit."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.engine import make_url
from typer.testing import CliRunner

from ringbridge_cli import main as cli
from ringbridge_cli.client import Client
from ringbridge_server import migrate, worker_auth
from ringbridge_server.app import create_app
from ringbridge_server.settings import Settings
from ringbridge_server.testing import InMemorySip

pytestmark = pytest.mark.integration
DB = "ringbridge_cli_test"
WORKER_SECRET = "cli-test-worker-secret"
run = CliRunner().invoke


@pytest.fixture(scope="module")
def database_url() -> str:
    admin = make_url(
        os.environ.get(
            "RINGBRIDGE_TEST_DATABASE_URL",
            "postgresql://ringbridge:ringbridge@localhost:5435/ringbridge",
        )
    )

    async def recreate() -> None:
        conn = await asyncpg.connect(
            admin.set(drivername="postgresql").render_as_string(hide_password=False), timeout=3
        )
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{DB}" WITH (FORCE)')
            await conn.execute(f'CREATE DATABASE "{DB}"')
        finally:
            await conn.close()

    try:
        asyncio.run(recreate())
    except (OSError, TimeoutError, asyncpg.PostgresError) as e:
        if os.environ.get("RINGBRIDGE_REQUIRE_DB") == "1":
            pytest.fail(f"Postgres not reachable: {e!r}")
        pytest.skip(f"Postgres not reachable: {e!r}")
    url = admin.set(drivername="postgresql", database=DB).render_as_string(hide_password=False)
    migrate.upgrade(url)
    return url


@pytest.fixture
def sip() -> InMemorySip:
    return InMemorySip()


TABLES = (
    "post_call_runs, outbox, call_events, calls, phone_numbers, sip_trunks, agent_versions, agents"
)


@pytest.fixture
def server(
    database_url: str, sip: InMemorySip, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    async def empty() -> None:
        conn = await asyncpg.connect(database_url, timeout=3)
        try:
            await conn.execute(f"TRUNCATE {TABLES} CASCADE")
        finally:
            await conn.close()

    asyncio.run(empty())
    settings = Settings(
        database_url=database_url,
        log_json=False,
        sip_reconcile_interval_s=0,
        outbox_dispatch_interval_s=0,  # the outbox test dispatches nothing itself
        postcall_interval_s=0,
        worker_token=SecretStr(WORKER_SECRET),
    )
    app = create_app(settings, sip=sip)
    with TestClient(app, base_url="http://cp") as http:
        monkeypatch.setattr(
            cli, "connect", lambda server: Client(server, http=cast(httpx.Client, http))
        )
        yield http


def ok(*args: str) -> str:
    r = run(cli.app, [*args])
    assert r.exit_code == 0, r.output
    return r.output


def as_json(*args: str) -> Any:
    return json.loads(ok(*args, "--json"))


def test_quickstart_with_only_the_cli(server: TestClient, sip: InMemorySip, tmp_path: Path) -> None:
    folder = tmp_path / "front-desk"
    ok("init", str(folder), "--business", "Smile Dental")
    spec = str(folder / "agent.yaml")

    assert "published front-desk v1" in ok("agent", "publish", spec)
    assert "unchanged, still front-desk v1" in ok("agent", "publish", spec)
    assert "front-desk" in ok("agent", "list")

    out = ok("trunks", "add", "main", "--allow", "10.0.0.0/8", "--address", "sip.example.com:5060")
    assert "added trunk main (both, LiveKit: pending)" in out  # outbound waits for a number

    assert "+914842000123 -> front-desk (latest: v1)" in ok(
        "numbers", "attach", "+91 484 200 0123", "front-desk"
    )
    assert "pinned to v1" in ok("numbers", "attach", "+914842000123", "front-desk@1")
    assert "front-desk v1 (pinned)" in ok("numbers", "list")
    trunk = as_json("trunks", "list")[0]
    assert trunk["sync_status"] == "synced"
    assert sip.numbers(trunk["livekit_trunk_id"]) == ["+914842000123"]
    assert sip.outbound[trunk["livekit_outbound_trunk_id"]].numbers == ["+914842000123"]

    call = as_json("call", "test", "+919800000001", "--as", "+914842000123", "--no-wait")
    assert (call["direction"], call["status"]) == ("outbound", "ringing")
    [dial] = sip.dials
    assert dial["to"] == "+919800000001"
    assert dial["trunk"] == trunk["livekit_outbound_trunk_id"]
    assert json.loads(dial["metadata"]) == {"call_id": call["id"], "direction": "outbound"}

    assert call["id"][:8] in ok("calls", "list")
    assert "outbound ringing (in progress)" in ok("calls", "show", call["id"][:8])


def test_helpful_errors(server: TestClient, tmp_path: Path) -> None:
    folder = tmp_path / "a"
    ok("init", str(folder))
    r = run(cli.app, ["numbers", "attach", "+914842000123", "nobody"])
    assert r.exit_code == 1
    assert "no agent named 'nobody'" in r.output
    ok("agent", "publish", str(folder / "agent.yaml"))
    r = run(cli.app, ["numbers", "attach", "+914842000123", "a"])
    assert "say which trunk the number is on with --trunk (inbound trunks: none yet" in r.output
    r = run(cli.app, ["numbers", "attach", "+914842000123", "a@latest"])
    assert "the version after @ must be a number" in r.output
    ok("trunks", "add", "in-only", "--direction", "inbound", "--allow", "10.0.0.0/8")
    ok("numbers", "attach", "+914842000123", "a")
    r = run(cli.app, ["call", "test", "+919800000001", "--as", "+914842000123"])
    assert r.exit_code == 1
    assert "trunk can't place calls" in r.output
    broken = folder / "broken.yaml"
    broken.write_text("kind: Agent\n", encoding="utf-8")
    r = run(cli.app, ["agent", "publish", str(broken)])
    assert r.exit_code == 1
    assert "has errors; nothing published" in r.output


def test_call_test_waits_for_the_end(
    server: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "b"
    ok("init", str(folder))
    ok("agent", "publish", str(folder / "agent.yaml"))
    ok("trunks", "add", "t", "--allow", "10.0.0.0/8", "--address", "sip.example.com")
    ok("numbers", "attach", "+914842000124", "b")
    worker = {"authorization": f"Bearer {worker_auth.issue(WORKER_SECRET, 60).token}"}
    events = [
        {"type": "call.started", "event_id": "s", "seq": 0, "occurred_at": "2026-12-04T10:00:00Z"},
        {"type": "turn", "event_id": "t", "seq": 1, "occurred_at": "2026-12-04T10:00:02Z",
         "speaker": "agent", "text": "Hello from the test call."},
        {"type": "call.ended", "event_id": "e", "seq": 2, "occurred_at": "2026-12-04T10:00:09Z",
         "reason": "agent_ended"},
    ]  # fmt: skip

    def worker_talks_while_cli_waits(_: float) -> None:
        call_id = server.get("/v1/calls").json()[0]["id"]
        r = server.post(
            f"/internal/calls/{call_id}/events", json={"events": events}, headers=worker
        )
        assert r.status_code == 200, r.text

    monkeypatch.setattr("ringbridge_cli.main.time.sleep", worker_talks_while_cli_waits)
    out = ok("call", "test", "+919800000001", "--as", "+914842000124")
    assert "completed (agent_ended)" in out
    assert "Agent: Hello from the test call." in out


def test_dead_outbox_rows_are_listed_and_replayed(server: TestClient, database_url: str) -> None:
    async def seed() -> None:
        conn = await asyncpg.connect(database_url, timeout=3)
        try:
            for key in ("a", "b"):
                await conn.execute(
                    "INSERT INTO outbox (project_id, aggregate_type, connector, event_type, "
                    "idem_key, status, attempts, last_error) VALUES ("
                    "'00000000-0000-0000-0000-000000000001', 'call', 'connector', "
                    "'messaging.send', $1, 'dead', 5, 'UnavailableError: down')",
                    key,
                )
        finally:
            await conn.close()

    assert "the outbox is empty" in ok("outbox", "list")
    asyncio.run(seed())
    rows = as_json("outbox", "list", "--dead")
    assert [r["status"] for r in rows] == ["dead", "dead"]
    assert "messaging.send" in ok("outbox", "list", "--dead")
    assert "UnavailableError: down" in ok("outbox", "list", "--dead")

    assert "requeued 1 row(s)" in ok("outbox", "replay", rows[0]["id"][:8])
    bad = run(cli.app, ["outbox", "replay", "ffffffff"])
    assert bad.exit_code != 0
    assert "no dead row with an id starting 'ffffffff'" in bad.output
    assert "requeued 1 row(s)" in ok("outbox", "replay")
    assert "nothing dead" in ok("outbox", "list", "--dead")


def test_recording_retention_is_set_per_project(server: TestClient) -> None:
    assert "recordings kept 30 days (the deployment default)" in ok("project", "show")
    assert "recordings kept 1 day" in ok("project", "retention", "1")
    assert as_json("project", "show")["recording_retention_days"] == 1
    assert "recordings kept 30 days" in ok("project", "retention", "default")
    bad = run(cli.app, ["project", "retention", "forever"])
    assert bad.exit_code != 0
    assert "give a number of days, or 'default'" in bad.output


def test_a_call_without_a_recording_says_so(server: TestClient) -> None:
    r = server.post(
        "/internal/calls",
        json={"direction": "inbound", "livekit_room": "cli-rec"},
        headers={"authorization": f"Bearer {worker_auth.issue(WORKER_SECRET, 60).token}"},
    )
    out = run(cli.app, ["calls", "recording", r.json()["id"]])
    assert out.exit_code != 0
    assert "this call has no recording" in out.output


def test_callbacks_are_listed_and_closed(server: TestClient) -> None:
    worker = {"authorization": f"Bearer {worker_auth.issue(WORKER_SECRET, 60).token}"}
    r = server.post(
        "/internal/calls",
        json={"direction": "inbound", "livekit_room": "cli-cb", "from_number": "+919866667777"},
        headers=worker,
    )
    call_id = r.json()["id"]
    events = [
        {"event_id": "h", "seq": 0, "occurred_at": "2027-01-04T09:30:00Z", "type": "handoff",
         "mode": "warm", "to": "+15555550100", "outcome": "no_answer"},
        {"event_id": "m", "seq": 1, "occurred_at": "2027-01-04T09:31:00Z", "type": "message.taken",
         "name": "Lakshmi", "message": "About my bill"},
    ]  # fmt: skip
    r = server.post(f"/internal/calls/{call_id}/events", json={"events": events}, headers=worker)
    assert r.status_code == 200, r.text
    listed = ok("callbacks", "list")
    assert "Lakshmi +919866667777  no_answer: About my bill" in listed
    assert f"callback {call_id[:8]} done" in ok("callbacks", "done", call_id[:8])
    assert "no open callbacks" in ok("callbacks", "list")
    assert "[done]" in ok("callbacks", "list", "--all")
