"""Response models for nanoColab environments, workspaces and launches."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from schemas.responses._base import RESPONSE_CONFIG


class EnvironmentStatusResponse(BaseModel):
    state: str
    published: bool
    progress: int | None = None
    since: str | None = None
    alert: bool = False
    code: str | None = None
    message: str | None = None
    limit: str | None = None
    detail: str | None = None
    folder: str | None = None
    reason: str | None = None
    fetched_at: str | None = None


class StageDifferenceResponse(BaseModel):
    stage_title: str
    differs: list[Literal["python_version", "packages", "compute"]]


class WorkspaceSettingResponse(BaseModel):
    enabled: bool
    auto_publish: bool
    python_version: str
    requirements: str
    profile_id: str | None = Field(description="Null until nanoColab has confirmed the machine")
    cpu_cores: int | None
    memory_gib: int | None
    gpu_type: str | None = None
    workspace_gib: int
    archive_until: str | None = None
    test_stage_differences: list[StageDifferenceResponse] = Field(
        default_factory=list,
        description="Contest stages whose environment or compute differs from the test stage's",
    )


class EnvironmentBuildResponse(BaseModel):
    state: Literal["NONE", "WAITING", "QUEUED", "BUILDING", "TESTING", "READY", "FAILED"]
    error_code: str | None = None
    error: str | None = None
    digest: str | None = Field(None, description="The built image, pinned by digest")


class EnvironmentResponse(BaseModel):
    id: UUID | None = None
    challenge_id: UUID
    stage_id: UUID | None = None
    stage_title: str | None = None
    enabled: bool
    auto_publish: bool
    published_at: str | None = None
    follows_default: bool = Field(
        description="The stage uses the competition's environment and compute"
    )
    locked: bool = Field(
        description="The environment and compute are frozen: published, or the stage started"
    )
    python_version: str
    requirements: str
    profile_id: str | None = Field(description="Null until nanoColab has confirmed the machine")
    compute_kind: str
    cpu_cores: int | None
    memory_gib: int | None
    workspace_gib: int
    data_gib: int
    disk_gib: int
    idle_shutdown_seconds: int | None = Field(
        None, description="Practice rounds only: nanoColab stops servers idle this long"
    )
    gpu_type: str | None = None
    image_id: str
    image_digest: str | None = None
    build: EnvironmentBuildResponse
    archive_until: str
    max_attendance: int | None = Field(description="Unknown until nanoColab sends its limits")
    starts_at: str
    closes_at: str = Field(description="When the workspaces close: the end plus the grace")
    asset_version: str | None = None
    folders: list[str | None]
    status: EnvironmentStatusResponse
    phase: Literal["off", "unpublished", "overdue", "published", "open", "ended"]
    auto_publish_at: str | None = None

    model_config = RESPONSE_CONFIG


class EnvironmentListResponse(BaseModel):
    environments: list[EnvironmentResponse]
    setting_locked: bool = Field(description="Every stage is published")
    environment_locked: bool = Field(description="Every stage's environment and compute are frozen")

    model_config = RESPONSE_CONFIG


class PythonVersionResponse(BaseModel):
    version: str = Field(description="The minor version an environment stores, e.g. 3.12")
    python: str = Field(description="The exact Python of nanoColab's base")
    name: str
    default: bool = False


class WorkspaceProfileResponse(BaseModel):
    id: str
    name: str
    cpu_cores: int
    memory_gib: int
    default: bool = Field(description="The profile an empty choice gets")


class WorkspaceSizeResponse(BaseModel):
    min: int
    max: int
    default: int


class WorkspaceImagesResponse(BaseModel):
    available: bool
    python_versions: list[PythonVersionResponse]
    profiles: list[WorkspaceProfileResponse]
    gpu_types: list[str]
    workspace_gib: WorkspaceSizeResponse | None = Field(
        description="nanoColab's range; null when it is not set up"
    )
    auto_publish_lead_hours: int

    model_config = RESPONSE_CONFIG


WorkspaceState = Literal[
    "closed",
    "kept_closed",
    "restarting",
    "restoring",
    "resetting",
    "problem",
    "starting",
    "stopping",
    "running",
    "stopped",
    "not_opened",
    "unknown",
]
WorkspaceAction = Literal["open", "restart", "stop", "end_access", "release"]


class WorkspaceProblemResponse(BaseModel):
    code: str
    message: str | None = Field(None, description="nanoColab's text, for admins only")
    at: str | None = None


class WorkspaceExitResponse(BaseModel):
    reason: str = Field(description="oom, staff, student, system, window, idle, cancelled or error")
    at: str | None = None


class WorkspaceUsageResponse(BaseModel):
    cpu_cores: float | None = None
    cpu_limit_cores: float | None = None
    memory_bytes: int | None = None
    memory_limit_bytes: int | None = None
    disk_bytes: int | None = Field(None, description="The student's files, without the task data")
    disk_limit_bytes: int | None = None
    sampled_at: str | None = None


class StaffAccessResponse(BaseModel):
    session_id: str | None = Field(None, description="For admins, to end the access")
    by: str | None = Field(None, description="The staff member's name, for admins only")
    since: str | None = None
    until: str | None = None


class KeptClosedResponse(BaseModel):
    by: str | None = None
    reason: str | None = None
    since: str | None = None


class WorkspaceLiveResponse(BaseModel):
    """One workspace as an action left it; the list adds names and submissions."""

    user_id: UUID | None = Field(None, description="Null in the jury's alias views")
    opened: bool
    state: WorkspaceState
    state_since: str | None = None
    waiting_for_capacity: bool = False
    problem: WorkspaceProblemResponse | None = None
    last_exit: WorkspaceExitResponse | None = None
    last_activity_at: str | None = Field(
        None, description="JupyterHub updates it about every five minutes"
    )
    usage: WorkspaceUsageResponse | None = Field(None, description="Only while running")
    staff_access: list[StaffAccessResponse] = Field(
        default_factory=list, description="Open staff access; none for the jury"
    )
    kept_closed: KeptClosedResponse | None = Field(None, description="For admins only")
    actions: list[WorkspaceAction] = Field(
        default_factory=list, description="What this viewer may do now; empty for the jury"
    )

    model_config = RESPONSE_CONFIG


class WorkspaceRowResponse(WorkspaceLiveResponse):
    alias: str | None = Field(None, description="Null for the jury before a blind start")
    name: str | None = Field(None, description="The student's name, for admins only")
    username: str | None = None
    created_at: str | None = None
    last_launched_at: str | None = None
    last_submission_at: str | None = None
    last_submission_status: str | None = None


class WorkspaceListResponse(BaseModel):
    updated_at: str | None = Field(None, description="When nanoColab built the live list")
    stale: bool = Field(
        False, description="nanoColab did not answer, so these are the last known values"
    )
    workspaces: list[WorkspaceRowResponse]

    model_config = RESPONSE_CONFIG


class StudentStaffAccessResponse(BaseModel):
    since: str | None = None
    until: str | None = None


class StudentWorkspaceResponse(BaseModel):
    state: WorkspaceState
    actions: list[Literal["restart"]] = Field(default_factory=list)
    staff_access: StudentStaffAccessResponse | None = Field(
        None, description="Set while an organiser can open the student's workspace"
    )

    model_config = RESPONSE_CONFIG


class TaskEnvironmentResponse(BaseModel):
    status: str
    overdue: bool = False
    folder_name: str
    open_path: str
    starts_at: str
    closes_at: str = Field(description="When the workspace closes: the end plus the grace")
    workspace: StudentWorkspaceResponse | None = Field(
        None, description="The live workspace, inside the window only"
    )

    model_config = RESPONSE_CONFIG


class StaffAccessLaunchResponse(BaseModel):
    """Post launch_token to launch_url in a new tab, as a student launch does."""

    launch_url: str
    launch_token: str
    expires_at: str = Field(description="When the single-use launch token expires")
    session_id: str
    until: str | None = Field(None, description="When the staff access ends")
    authorize_access: bool = Field(
        True,
        description="JupyterHub asks the staff member to authorize access to the student's "
        "server once per session; they click Authorize",
    )
    workspace: WorkspaceLiveResponse

    model_config = RESPONSE_CONFIG


class WorkspaceBulkResultResponse(BaseModel):
    key: str = Field(description="The student's user id")
    ok: bool
    code: str | None = None
    message: str | None = None


class WorkspaceBulkResponse(BaseModel):
    results: list[WorkspaceBulkResultResponse]

    model_config = RESPONSE_CONFIG


class EnvironmentLaunchResponse(BaseModel):
    launch_url: str
    launch_token: str
    expires_at: str
    open_path: str

    model_config = RESPONSE_CONFIG
