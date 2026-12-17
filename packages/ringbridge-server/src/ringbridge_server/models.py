"""Core tables (docs/architecture.md section 9).

Every tenant table carries `project_id`. Row-level security on top of it arrives with
multi-tenancy (#46); until then the server runs in single-tenant mode with one default project.
Enumerations are text columns with CHECK constraints, so adding a value is a one-line migration.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

DEFAULT_PROJECT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
DEFAULT_PROJECT_SLUG = "default"

SLUG_PATTERN = r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$"
E164_PATTERN = r"^\+[1-9][0-9]{6,14}$"

TRUNK_DIRECTIONS = ("inbound", "outbound", "both")
SYNC_STATUSES = ("pending", "synced", "error", "not_applicable")
CALL_DIRECTIONS = ("inbound", "outbound", "web")
CALL_STATUSES = (
    "queued",
    "ringing",
    "in_progress",
    "completed",
    "no_answer",
    "busy",
    "failed",
    "canceled",
)
# Outgoing webhook events (#31). Mirrors ringbridge_core.webhooks.WEBHOOK_EVENT_TYPES.
WEBHOOK_EVENT_TYPES = (
    "call.started",
    "call.ended",
    "call.analyzed",
    "booking.created",
    "callback.requested",
)
OUTBOX_STATUSES = ("pending", "delivered", "dead")
POST_CALL_STATUSES = ("pending", "done", "failed", "skipped")
RECORDING_STATUSES = ("starting", "recording", "ready", "failed", "deleted")
CALLBACK_STATUSES = ("open", "done")
CALLBACK_REASONS = ("no_answer", "declined", "failed", "after_hours")

# Tables whose rows may never change once written (enforced by trigger in the migrations).
IMMUTABLE_TABLES = ("agent_versions", "call_events")

# Stable constraint names, so Alembic migrations can refer to them on every database.
NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _in(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


def _project_fk(*, index: bool = True) -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), index=index
    )


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (CheckConstraint(f"slug ~ '{SLUG_PATTERN}'", name="slug_format"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    slug: Mapped[str] = mapped_column(String(63), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    # Days a call recording is kept; None: the deployment's RINGBRIDGE_RECORDING_RETENTION_DAYS.
    recording_retention_days: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _created_at()


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (
        UniqueConstraint("project_id", "name"),
        CheckConstraint(f"name ~ '{SLUG_PATTERN}'", name="name_format"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # The (project_id, name) unique index serves project lookups too.
    project_id: Mapped[uuid.UUID] = _project_fk(index=False)
    name: Mapped[str] = mapped_column(String(63))
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AgentVersion(Base):
    """A published spec. Immutable: a database trigger rejects every UPDATE."""

    __tablename__ = "agent_versions"
    __table_args__ = (
        UniqueConstraint("agent_id", "version"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("char_length(spec_sha256) = 64", name="sha256_length"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = _project_fk()
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="RESTRICT")
    )
    version: Mapped[int] = mapped_column(Integer)
    api_version: Mapped[str] = mapped_column(String(100))
    # The validated spec with defaults filled in: exactly what a worker will run.
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # The document as submitted (YAML comments included), for editors and diffs.
    source: Mapped[str] = mapped_column(Text)
    spec_sha256: Mapped[str] = mapped_column(String(64))
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SipTrunk(Base):
    __tablename__ = "sip_trunks"
    __table_args__ = (
        UniqueConstraint("project_id", "name"),
        CheckConstraint(_in("direction", TRUNK_DIRECTIONS), name="direction"),
        CheckConstraint(_in("sync_status", SYNC_STATUSES), name="sync_status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = _project_fk(index=False)
    name: Mapped[str] = mapped_column(String(100))
    direction: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str | None] = mapped_column(String(50))
    sip_address: Mapped[str | None] = mapped_column(String(255))
    livekit_trunk_id: Mapped[str | None] = mapped_column(String(100), unique=True)
    # Inbound only: who may send calls (IPs or CIDRs) and optional digest auth username.
    # The password goes straight to LiveKit and is never stored here.
    allowed_addresses: Mapped[list[str]] = mapped_column(
        ARRAY(String(64)), server_default=text("'{}'")
    )
    auth_username: Mapped[str | None] = mapped_column(String(100))
    livekit_dispatch_rule_id: Mapped[str | None] = mapped_column(String(100), unique=True)
    # Outbound (and "both") trunks with a sip_address: the LiveKit outbound trunk used to dial.
    livekit_outbound_trunk_id: Mapped[str | None] = mapped_column(String(100), unique=True)
    sync_status: Mapped[str] = mapped_column(String(16), server_default="pending")
    sync_error: Mapped[str | None] = mapped_column(Text)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class PhoneNumber(Base):
    """A number on a trunk. Inbound calls route to `agent_id`, pinned to a version if set."""

    __tablename__ = "phone_numbers"
    __table_args__ = (CheckConstraint(f"e164 ~ '{E164_PATTERN}'", name="e164_format"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = _project_fk()
    e164: Mapped[str] = mapped_column(String(16), unique=True)
    label: Mapped[str | None] = mapped_column(String(100))
    sip_trunk_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sip_trunks.id", ondelete="SET NULL")
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL")
    )
    agent_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_versions.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()


class Call(Base):
    __tablename__ = "calls"
    __table_args__ = (
        CheckConstraint(_in("direction", CALL_DIRECTIONS), name="direction"),
        CheckConstraint(_in("status", CALL_STATUSES), name="status"),
        Index("ix_calls_project_id_created_at", "project_id", text("created_at DESC")),
        # One call per LiveKit room: makes call creation by workers idempotent.
        Index(
            "uq_calls_livekit_room",
            "livekit_room",
            unique=True,
            postgresql_where=text("livekit_room IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = _project_fk(index=False)
    direction: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), server_default="queued")
    agent_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_versions.id", ondelete="SET NULL")
    )
    phone_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("phone_numbers.id", ondelete="SET NULL")
    )
    from_number: Mapped[str | None] = mapped_column(String(32))
    to_number: Mapped[str | None] = mapped_column(String(32))
    livekit_room: Mapped[str | None] = mapped_column(String(128))
    trace_id: Mapped[str | None] = mapped_column(String(32))
    end_reason: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class CallEvent(Base):
    """Append-only call history. `event_id` makes ingestion idempotent; UPDATE is rejected."""

    __tablename__ = "call_events"
    __table_args__ = (
        UniqueConstraint("call_id", "event_id"),
        Index("ix_call_events_call_id_seq", "call_id", "seq"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    project_id: Mapped[uuid.UUID] = _project_fk()
    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE")
    )
    event_id: Mapped[str] = mapped_column(String(64))
    seq: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(64))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _created_at()


class WebhookEndpoint(Base):
    """Where outgoing webhooks go (#31). `events` empty means every event type.

    The signing secret is stored so deliveries can be signed; it is write-only through the API
    (never returned). Encrypting it at rest arrives with connector credentials (#46).
    """

    __tablename__ = "webhook_endpoints"
    __table_args__ = (CheckConstraint("url ~ '^https?://'", name="url_scheme"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = _project_fk()
    url: Mapped[str] = mapped_column(String(2048))
    signing_secret: Mapped[str] = mapped_column(String(255))
    events: Mapped[list[str]] = mapped_column(ARRAY(String(64)), server_default=text("'{}'"))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = _created_at()


class OutboxEvent(Base):
    """One side effect to deliver after the fact behind it (ADR-0010, `outbox.py`).

    `connector` says how: `webhook` (payload: the envelope; the destination URL and signing
    secret are snapshotted onto the row, so later endpoint edits don't change a delivery in
    flight) or `connector` (payload: the agent version and the arguments of a CRM or messaging
    call named by `event_type`). `idem_key` names the effect; providers get it, so a retry is
    never done twice.
    """

    __tablename__ = "outbox"
    __table_args__ = (
        CheckConstraint(_in("status", OUTBOX_STATUSES), name="status"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint(
            "connector <> 'webhook' OR (url IS NOT NULL AND signing_secret IS NOT NULL)",
            name="webhook_target",
        ),
        Index("ix_outbox_status_next_attempt_at", "status", "next_attempt_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = _project_fk()
    aggregate_type: Mapped[str] = mapped_column(String(64))
    aggregate_id: Mapped[str | None] = mapped_column(String(128))
    connector: Mapped[str] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    url: Mapped[str | None] = mapped_column(String(2048))
    signing_secret: Mapped[str | None] = mapped_column(String(255))
    idem_key: Mapped[str] = mapped_column(String(255), unique=True)
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    # What the destination answered: a webhook's HTTP status, a connector's result (for a
    # message, the provider's id and status).
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class PostCallRun(Base):
    """A call's post-call work (#23): reading its outcome from the transcript.

    Written when the call ends, in the same transaction, and run by `postcall.py`. The row is
    also the job: `next_attempt_at` is when it is due, and while a run holds it, the end of that
    run's lease. `done` keeps the validated `outcome`; `failed` keeps the `problems` instead, so a
    wrong answer is flagged, never stored as if it were right. `skipped`: nothing to read.
    """

    __tablename__ = "post_call_runs"
    __table_args__ = (
        CheckConstraint(_in("status", POST_CALL_STATUSES), name="status"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_post_call_runs_status_next_attempt_at", "status", "next_attempt_at"),
    )

    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), primary_key=True
    )
    project_id: Mapped[uuid.UUID] = _project_fk()
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    problems: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    # What each post_call.follow_ups rule did: queued (with its outbox idem_key), skipped and
    # why, not matched, or not supported yet.
    follow_ups: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    model: Mapped[str | None] = mapped_column(String(200))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class Recording(Base):
    """A call's recording (#27): both sides mixed, written to S3 by LiveKit Egress.

    `starting` when the call starts and the agent records; `recording` once Egress runs; `ready`
    with the file's key, size and duration when Egress finishes; `failed` with `error`; and
    `deleted` once the retention period has passed (or someone deleted it), with the file gone.
    """

    __tablename__ = "recordings"
    __table_args__ = (
        CheckConstraint(_in("status", RECORDING_STATUSES), name="status"),
        Index("ix_recordings_status_ended_at", "status", "ended_at"),
    )

    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), primary_key=True
    )
    project_id: Mapped[uuid.UUID] = _project_fk()
    status: Mapped[str] = mapped_column(String(16), server_default="starting")
    egress_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    storage_key: Mapped[str] = mapped_column(String(512))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class Callback(Base):
    """A person should call the caller back: the handoff didn't connect (#26). One per call."""

    __tablename__ = "callbacks"
    __table_args__ = (
        CheckConstraint(_in("status", CALLBACK_STATUSES), name="status"),
        CheckConstraint(_in("reason", CALLBACK_REASONS), name="reason"),
        Index("ix_callbacks_status_created_at", "status", "created_at"),
    )

    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), primary_key=True
    )
    project_id: Mapped[uuid.UUID] = _project_fk()
    status: Mapped[str] = mapped_column(String(8), server_default="open")
    reason: Mapped[str] = mapped_column(String(16))
    name: Mapped[str | None] = mapped_column(String(200))
    callback_number: Mapped[str | None] = mapped_column(String(32))
    message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
