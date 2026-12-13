"""Webhook endpoints: where signed outgoing webhooks go, and which events they want (#31).

The signing secret is write-only: it is accepted on create and update and never returned, so
the only copy outside the database is the receiver's own configuration.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select

from ringbridge_core.webhooks import WebhookEventType
from ringbridge_server import egress
from ringbridge_server.api.deps import ProjectDep, SessionDep, SettingsDep
from ringbridge_server.models import WebhookEndpoint

router = APIRouter(prefix="/v1/webhook-endpoints", tags=["webhooks"])


def _check_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("url must be an http(s) URL")
    return value


Url = Annotated[str, AfterValidator(_check_url)]


class WebhookEndpointCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: Url = Field(min_length=1, max_length=2048, description="Where deliveries are POSTed")
    secret: SecretStr = Field(
        min_length=8, max_length=255, description="HMAC-SHA256 signing secret (write-only)"
    )
    events: list[WebhookEventType] = Field(
        default_factory=list,
        description="Event types to receive; empty means all of them",
    )
    enabled: bool = True


class WebhookEndpointUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: Url | None = Field(default=None, min_length=1, max_length=2048)
    secret: SecretStr | None = Field(default=None, min_length=8, max_length=255)
    events: list[WebhookEventType] | None = None
    enabled: bool | None = None


class WebhookEndpointOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    url: str
    events: list[str]
    enabled: bool
    created_at: datetime


async def _endpoint_or_404(
    session: SessionDep, project_id: uuid.UUID, endpoint_id: uuid.UUID
) -> WebhookEndpoint:
    endpoint = await session.scalar(
        select(WebhookEndpoint).where(
            WebhookEndpoint.id == endpoint_id, WebhookEndpoint.project_id == project_id
        )
    )
    if endpoint is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "webhook endpoint not found")
    return endpoint


def _refuse_local(url: str, settings: SettingsDep) -> None:
    """Fail fast on `localhost` and non-public IP literals; names are checked on delivery."""
    if settings.webhook_allow_private:
        return
    if (problem := egress.literal_problem(url)) is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"url refused: {problem} (set RINGBRIDGE_WEBHOOK_ALLOW_PRIVATE=true for local use)",
        )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_endpoint(
    body: WebhookEndpointCreate,
    session: SessionDep,
    project_id: ProjectDep,
    settings: SettingsDep,
) -> WebhookEndpointOut:
    """Register a destination for outgoing webhooks. The secret is stored, never returned."""
    _refuse_local(body.url, settings)
    endpoint = WebhookEndpoint(
        project_id=project_id,
        url=body.url,
        signing_secret=body.secret.get_secret_value(),
        events=list(body.events),
        enabled=body.enabled,
    )
    session.add(endpoint)
    await session.flush()
    await session.refresh(endpoint)
    return WebhookEndpointOut.model_validate(endpoint)


@router.get("")
async def list_endpoints(session: SessionDep, project_id: ProjectDep) -> list[WebhookEndpointOut]:
    """Most recently created first."""
    rows = await session.scalars(
        select(WebhookEndpoint)
        .where(WebhookEndpoint.project_id == project_id)
        .order_by(WebhookEndpoint.created_at.desc(), WebhookEndpoint.id)
        .limit(200)
    )
    return [WebhookEndpointOut.model_validate(e) for e in rows]


@router.get("/{endpoint_id}", responses={404: {"description": "Not found"}})
async def get_endpoint(
    endpoint_id: uuid.UUID, session: SessionDep, project_id: ProjectDep
) -> WebhookEndpointOut:
    return WebhookEndpointOut.model_validate(
        await _endpoint_or_404(session, project_id, endpoint_id)
    )


@router.patch("/{endpoint_id}", responses={404: {"description": "Not found"}})
async def update_endpoint(
    endpoint_id: uuid.UUID,
    body: WebhookEndpointUpdate,
    session: SessionDep,
    project_id: ProjectDep,
    settings: SettingsDep,
) -> WebhookEndpointOut:
    """Change the URL, secret, subscriptions or enabled flag. Unset fields stay as they are."""
    endpoint = await _endpoint_or_404(session, project_id, endpoint_id)
    if body.url is not None:
        _refuse_local(body.url, settings)
        endpoint.url = body.url
    if body.secret is not None:
        endpoint.signing_secret = body.secret.get_secret_value()
    if body.events is not None:
        endpoint.events = list(body.events)
    if body.enabled is not None:
        endpoint.enabled = body.enabled
    await session.flush()
    await session.refresh(endpoint)
    return WebhookEndpointOut.model_validate(endpoint)


@router.delete(
    "/{endpoint_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Not found"}},
)
async def delete_endpoint(
    endpoint_id: uuid.UUID, session: SessionDep, project_id: ProjectDep
) -> Response:
    """Remove an endpoint. Deliveries already queued for it stay in the outbox and are sent."""
    endpoint = await _endpoint_or_404(session, project_id, endpoint_id)
    await session.delete(endpoint)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
