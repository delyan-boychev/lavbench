"""Response models for custom environments."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from schemas.responses._base import RESPONSE_CONFIG
from schemas.responses.environment import WorkspaceImageResponse, WorkspacePackageResponse


class EnvironmentPackageResponse(BaseModel):
    name: str
    version: str | None = None


class EnvironmentBuildResponse(BaseModel):
    id: UUID
    scope: str
    stage_id: UUID | None = None
    base_image_id: str
    packages: list[EnvironmentPackageResponse]
    apt_packages: list[str]
    image_id: str
    accelerator: str
    build_state: str
    digest: str | None = None
    resolved_packages: list[WorkspacePackageResponse]
    error_code: str | None = None
    error_message: str | None = None
    updated_at: str | None = None
    locked: bool = False

    model_config = RESPONSE_CONFIG


class PackageSuggestionResponse(BaseModel):
    name: str
    version: str | None = None
    tasks: list[str]


class StageEnvironmentBuildResponse(BaseModel):
    stage_id: UUID
    title: str
    build: EnvironmentBuildResponse | None = None
    locked: bool


class EnvironmentBuildsResponse(BaseModel):
    bases: list[WorkspaceImageResponse]
    competition: EnvironmentBuildResponse | None = None
    competition_locked: bool
    stages: list[StageEnvironmentBuildResponse]
    suggestions: list[PackageSuggestionResponse]

    model_config = RESPONSE_CONFIG


class PackageLookupResponse(BaseModel):
    name: str
    summary: str
    latest: str
    versions: list[str]
    requires_python: str | None = None

    model_config = RESPONSE_CONFIG
