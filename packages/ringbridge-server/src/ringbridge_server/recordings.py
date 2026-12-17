"""Call recordings: started by the control plane, written by LiveKit Egress, deleted on time (#27).

1. **Start.** When a worker reports `call.started` for an agent with `spec.recording.enabled`,
   ingestion writes a `starting` row in its own transaction (`schedule`). After the response,
   `start` asks LiveKit Egress to record the room: both sides mixed, audio only, as Ogg,
   uploaded to the S3 store at `recordings/<project>/<call>.ogg`. The worker never sees
   storage credentials.
2. **Progress.** LiveKit's `egress_started`, `egress_updated` and `egress_ended` webhooks move
   the row to `recording`, then `ready` (with the file's size and duration) or `failed`
   (`on_egress_event`).
3. **Retention.** `sweep` deletes the files of ready recordings older than the project's
   retention period (or the deployment default) and marks them `deleted`. It also fails
   recordings that never started, so none stays `starting` forever.

Downloads are presigned S3 links that expire (`download_url`).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx
from livekit import api
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ringbridge_server.models import Call, Project, Recording
from ringbridge_server.s3 import S3, S3Error
from ringbridge_server.settings import Settings

log = logging.getLogger("ringbridge.recordings")

NEVER_STARTED = timedelta(minutes=10)
_FAILED = {
    api.EgressStatus.EGRESS_FAILED,
    api.EgressStatus.EGRESS_ABORTED,
}


class Egress(Protocol):
    async def start(self, room: str, key: str) -> str:
        """Start recording `room` to `key` in the store; returns the egress id."""
        ...


def storage_key(call: Call) -> str:
    return f"recordings/{call.project_id}/{call.id}.ogg"


def store_of(settings: Settings) -> S3 | None:
    if not settings.s3_endpoint:
        return None
    return S3(
        endpoint=settings.s3_endpoint,
        bucket=settings.s3_bucket,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key.get_secret_value(),
        region=settings.s3_region,
        path_style=settings.s3_path_style,
        public_endpoint=settings.s3_public_endpoint,
    )


@dataclass
class LiveKitEgress:
    """Room-composite, audio-only Egress: every voice in the room mixed into one Ogg file,
    uploaded to the S3 store."""

    settings: Settings

    async def start(self, room: str, key: str) -> str:
        s = self.settings
        upload = api.S3Upload(
            access_key=s.s3_access_key,
            secret=s.s3_secret_key.get_secret_value(),
            region=s.s3_region,
            endpoint=s.s3_egress_endpoint or s.s3_endpoint or "",
            bucket=s.s3_bucket,
            force_path_style=s.s3_path_style,
        )
        request = api.RoomCompositeEgressRequest(
            room_name=room,
            audio_only=True,
            file_outputs=[
                api.EncodedFileOutput(
                    file_type=api.EncodedFileType.OGG,
                    filepath=key,
                    disable_manifest=True,
                    s3=upload,
                )
            ],
        )
        async with api.LiveKitAPI(
            url=s.livekit_url,
            api_key=s.livekit_api_key,
            api_secret=s.livekit_api_secret.get_secret_value(),
        ) as lk:
            info = await lk.egress.start_room_composite_egress(request)
        return str(info.egress_id)


# ------------------------------------------------------------------ start


async def schedule(session: AsyncSession, call: Call, settings: Settings) -> bool:
    """Write the `starting` row, once per call. Without a store, the row says why it can't
    record instead, so the missing recording is explained, not silent."""
    values: dict[str, Any] = {
        "call_id": call.id,
        "project_id": call.project_id,
        "storage_key": storage_key(call),
    }
    if not settings.s3_endpoint:
        values |= {
            "status": "failed",
            "error": "recording storage is not configured (RINGBRIDGE_S3_ENDPOINT)",
        }
    inserted = await session.scalar(
        insert(Recording)
        .values(values)
        .on_conflict_do_nothing(index_elements=["call_id"])
        .returning(Recording.call_id)
    )
    return inserted is not None and bool(settings.s3_endpoint)


async def start(
    maker: async_sessionmaker[AsyncSession], egress: Egress, call_id: uuid.UUID
) -> None:
    """Ask Egress to record. Runs after the ingest response; a failure is stored, not raised."""
    async with maker() as session:
        call = await session.get(Call, call_id)
        rec = await session.get(Recording, call_id)
    if call is None or rec is None or rec.status != "starting" or not call.livekit_room:
        return
    try:
        egress_id = await egress.start(call.livekit_room, rec.storage_key)
    except Exception as e:  # LiveKit down, no Egress service running, bad request
        log.warning("recording did not start", extra={"call_id": str(call_id), "error": repr(e)})
        async with maker() as session, session.begin():
            row = await session.get(Recording, call_id, with_for_update=True)
            if row is not None and row.status == "starting":
                row.status, row.error = "failed", f"Egress did not start: {e}"[:2000]
        return
    async with maker() as session, session.begin():
        row = await session.get(Recording, call_id, with_for_update=True)
        if row is not None and row.egress_id is None:
            row.egress_id = egress_id


# ------------------------------------------------------------------ progress


async def on_egress_event(session: AsyncSession, info: api.EgressInfo) -> str:
    """Apply one Egress webhook. Returns what happened, for the webhook's answer."""
    rec = await session.scalar(
        select(Recording).where(Recording.egress_id == info.egress_id).with_for_update()
    )
    if rec is None and info.room_name:  # the webhook beat `start` storing the egress id
        rec = await session.scalar(
            select(Recording)
            .join(Call, Call.id == Recording.call_id)
            .where(
                Call.livekit_room == info.room_name,
                Recording.status == "starting",
                Recording.egress_id.is_(None),
            )
            .with_for_update()
        )
        if rec is not None:
            rec.egress_id = info.egress_id
    if rec is None or rec.status in ("ready", "deleted"):
        return "ignored"
    if info.started_at and rec.started_at is None:
        rec.started_at = _ns(info.started_at)
    files = list(info.file_results)
    if info.status == api.EgressStatus.EGRESS_ACTIVE:
        rec.status = "recording"
        return "recording"
    if info.status in _FAILED or (
        info.status == api.EgressStatus.EGRESS_LIMIT_REACHED and not files
    ):
        rec.status, rec.error = "failed", (info.error or api.EgressStatus.Name(info.status))[:2000]
        rec.ended_at = _ns(info.ended_at) if info.ended_at else datetime.now(UTC)
        return "failed"
    if info.status in (api.EgressStatus.EGRESS_COMPLETE, api.EgressStatus.EGRESS_LIMIT_REACHED):
        rec.status = "ready"
        rec.ended_at = _ns(info.ended_at) if info.ended_at else datetime.now(UTC)
        if files:
            rec.size_bytes = int(files[0].size) or None
            rec.duration_ms = int(files[0].duration // 1_000_000) or None
        return "ready"
    return "ignored"  # starting or ending: nothing to record yet


def _ns(value: int) -> datetime:
    return datetime.fromtimestamp(value / 1e9, tz=UTC)


# ------------------------------------------------------------------ downloads and deletion


def download_url(store: S3, rec: Recording, ttl_s: int, now: datetime | None = None) -> str:
    return store.presign_get(rec.storage_key, ttl_s, now=now)


async def delete_now(store: S3 | None, http: httpx.AsyncClient, rec: Recording) -> None:
    """Delete the file, then mark the row. A failed delete leaves the row as it was."""
    if rec.status == "ready":
        if store is None:
            raise S3Error("recording storage is not configured")
        await store.delete(http, rec.storage_key)
    rec.status, rec.deleted_at = "deleted", datetime.now(UTC)


@dataclass
class SweepReport:
    deleted: int = 0
    errors: int = 0
    never_started: int = 0


async def sweep(
    maker: async_sessionmaker[AsyncSession],
    store: S3 | None,
    *,
    default_days: int,
    http: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    limit: int = 500,
) -> SweepReport:
    """Delete recordings past their project's retention period, oldest first."""
    at = now or datetime.now(UTC)
    report = SweepReport()
    async with maker() as session, session.begin():
        stuck = await session.scalars(
            select(Recording)
            .where(Recording.status == "starting", Recording.created_at < at - NEVER_STARTED)
            .with_for_update(skip_locked=True)
        )
        for stale in stuck:
            stale.status, stale.error = "failed", "Egress never reported starting"
            report.never_started += 1
    if store is None:
        return report
    days = func.coalesce(Project.recording_retention_days, default_days)
    own_http = http is None
    http = http or httpx.AsyncClient(timeout=30)
    try:
        for _ in range(limit):
            async with maker() as session, session.begin():
                rec = await session.scalar(
                    select(Recording)
                    .join(Project, Project.id == Recording.project_id)
                    .where(
                        Recording.status == "ready",
                        Recording.ended_at + func.make_interval(0, 0, 0, days) <= at,
                    )
                    .order_by(Recording.ended_at)
                    .limit(1)
                    .with_for_update(of=Recording, skip_locked=True)
                )
                if rec is None:
                    break
                try:
                    await store.delete(http, rec.storage_key)
                except S3Error as e:
                    log.warning(
                        "recording not deleted",
                        extra={"call_id": str(rec.call_id), "error": str(e)},
                    )
                    report.errors += 1
                    break  # the store is likely down: try again next sweep
                rec.status, rec.deleted_at = "deleted", at
                report.deleted += 1
    finally:
        if own_http:
            await http.aclose()
    if report.deleted or report.errors or report.never_started:
        log.info(
            "recording retention sweep",
            extra={
                "deleted": report.deleted,
                "errors": report.errors,
                "never_started": report.never_started,
            },
        )
    return report


async def run_forever(
    maker: async_sessionmaker[AsyncSession], settings: Settings, interval_s: float
) -> None:
    store = store_of(settings)
    if store is not None:
        async with httpx.AsyncClient(timeout=30) as http:
            try:
                await store.ensure_bucket(http)
            except S3Error as e:
                log.warning("recording bucket not ready", extra={"error": str(e)})
    while True:
        try:
            await sweep(maker, store, default_days=settings.recording_retention_days)
        except Exception:
            log.exception("recording sweep failed")
        await asyncio.sleep(interval_s)
