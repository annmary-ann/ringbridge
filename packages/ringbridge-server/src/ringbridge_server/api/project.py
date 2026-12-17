"""The project's own settings: for now, how long call recordings are kept (#27)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from ringbridge_server.api.deps import ProjectDep, SessionDep, SettingsDep
from ringbridge_server.models import Project

router = APIRouter(prefix="/v1/project", tags=["project"])


class ProjectOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    recording_retention_days: int = Field(description="Days a call recording is kept")
    recording_retention_is_default: bool = Field(
        description="True when the deployment default applies (RINGBRIDGE_RECORDING_RETENTION_DAYS)"
    )


class ProjectPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recording_retention_days: int | None = Field(
        ge=1, le=3650, description="Days to keep recordings; null for the deployment default"
    )


async def _out(project: Project, default_days: int) -> ProjectOut:
    days = project.recording_retention_days
    return ProjectOut(
        id=project.id,
        slug=project.slug,
        name=project.name,
        recording_retention_days=days or default_days,
        recording_retention_is_default=days is None,
    )


async def _project(session: SessionDep, project_id: uuid.UUID) -> Project:
    project = await session.get(Project, project_id)
    if project is None:  # pragma: no cover - the default project always exists
        raise HTTPException(status.HTTP_404_NOT_FOUND, "project not found")
    return project


@router.get("")
async def get_project(
    session: SessionDep, project_id: ProjectDep, settings: SettingsDep
) -> ProjectOut:
    return await _out(await _project(session, project_id), settings.recording_retention_days)


@router.patch("")
async def update_project(
    body: ProjectPatch, session: SessionDep, project_id: ProjectDep, settings: SettingsDep
) -> ProjectOut:
    """Change how long recordings are kept. It applies to existing recordings too: shortening
    it deletes older ones at the next retention sweep."""
    project = await _project(session, project_id)
    project.recording_retention_days = body.recording_retention_days
    return await _out(project, settings.recording_retention_days)
