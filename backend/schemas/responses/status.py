"""Status response models: public status, admin system status and the jury's projection."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from schemas.responses._base import RESPONSE_CONFIG

# Statuspage component status words, ordered from best to worst
StatusWord = Literal[
    "operational",
    "degraded_performance",
    "partial_outage",
    "major_outage",
    "under_maintenance",
]
CheckStatus = Literal["ok", "warning", "error", "unknown"]
ParamValue = str | int | float | None


class StatusComponents(BaseModel):
    api: StatusWord = Field(..., description="Database and broker reachable")
    scoring: StatusWord = Field(
        ..., description="Live consumers on the evaluation queues and queue age"
    )
    workspaces: StatusWord | None = Field(
        None, description="nanoColab workspaces; null when no workspace window is open"
    )

    model_config = RESPONSE_CONFIG


class PublicStatusResponse(BaseModel):
    status: StatusWord = Field(..., description="Worst status across components")
    components: StatusComponents
    updated_at: str = Field(..., description="RFC 3339 UTC time the status was computed")
    server_time: str = Field(
        ..., description="RFC 3339 UTC server clock with milliseconds, read per request"
    )

    model_config = RESPONSE_CONFIG


class StatusCheck(BaseModel):
    status: CheckStatus
    observed: dict[str, ParamValue] = Field(
        default_factory=dict, description="Named readings, such as age_seconds or free_bytes"
    )
    at: str | None = Field(None, description="RFC 3339 UTC time of the reading")

    model_config = RESPONSE_CONFIG


class StatusChecks(BaseModel):
    database: StatusCheck
    broker_redis: StatusCheck
    cache_redis: StatusCheck
    scheduler: StatusCheck
    backups: StatusCheck
    server_disk: StatusCheck
    workers: StatusCheck
    nanocolab: StatusCheck | None = Field(None, description="Null when nanoColab is off")

    model_config = RESPONSE_CONFIG


class AlertLink(BaseModel):
    section: Literal["system-status", "submission-queue", "backups", "competition-mgmt"]
    challenge_id: str | None = None
    task_id: str | None = None

    model_config = RESPONSE_CONFIG


class StatusAlert(BaseModel):
    key: str = Field(..., description="Stable identity of the alert across snapshots")
    severity: Literal["error", "warning"]
    code: str = Field(..., description="Text key status.alert.<code> in the frontend")
    params: dict[str, ParamValue]
    since: str | None = Field(None, description="RFC 3339 UTC time the alert started")
    link: AlertLink

    model_config = RESPONSE_CONFIG


class QueueStatus(BaseModel):
    name: str
    consumers: int = Field(..., description="Workers with a fresh heartbeat consuming this queue")
    queued: int | None = Field(
        ..., description="Messages pending on the broker queue; null when the broker is down"
    )

    model_config = RESPONSE_CONFIG


class WorkerProblem(BaseModel):
    code: str = Field(
        ...,
        description="hf_cache, environment_image, sync, sandbox, worker_capacity or platform",
    )
    at: str | None

    model_config = RESPONSE_CONFIG


class SandboxSize(BaseModel):
    memory_gib: int = Field(..., description="Memory one run gets on the worker")
    cpu_cores: int = Field(..., description="CPU cores one run gets on the worker")

    model_config = RESPONSE_CONFIG


class WorkerHeartbeat(BaseModel):
    name: str
    type: str = Field(..., description="'cpu' or 'gpu'")
    queues: list[str]
    online: bool = Field(..., description="Heartbeat younger than WORKER_HEARTBEAT_STALE_SECONDS")
    last_seen: str | None = Field(None, description="RFC 3339 UTC time of the last heartbeat")
    concurrency: int | None = None
    cpu_cores: int | None = None
    ram_gb: float | None = None
    gpu_type: str | None = Field(
        None, description="WORKER_GPU_TYPE: the nanoColab GPU type this worker's runs get"
    )
    vram_gb: float | None = None
    cpu_sandbox: SandboxSize | None = Field(None, description="What one CPU run gets")
    gpu_sandbox: SandboxSize | None = Field(None, description="What one GPU run gets")
    priority_steps_match: bool = Field(
        True,
        description="False when the worker reports other queue priority steps than the server "
        "(another LavBench version): it does not take every priority's runs",
    )
    version: str | None = Field(None, description="Package version and build id of the worker")
    version_match: bool = Field(..., description="The worker runs the server's version")
    disk_free_bytes: int | None = None
    last_problem: WorkerProblem | None = Field(
        None, description="The last platform failure on this worker within the hour"
    )

    model_config = RESPONSE_CONFIG


class SubmissionCounts(BaseModel):
    queued: int
    running: int
    oldest_queued_seconds: int | None = Field(
        None, description="Age of the oldest queued submission, or null when none is queued"
    )
    received: int = Field(0, description="Workspace submissions waiting for their files")
    oldest_received_seconds: int | None = Field(
        None, description="Age of the oldest received submission, or null when none waits"
    )
    completed_last_15m: int
    failed_last_15m: int
    failed_infra_last_15m: int = Field(..., description="Platform failures, part of failed")
    slots: int = Field(
        ..., description="Concurrency of the online workers on cpu_queue or the score queue"
    )

    model_config = RESPONSE_CONFIG


class WorkspaceStatusRow(BaseModel):
    challenge_id: str
    challenge_title: str
    stage_id: str | None
    stage_title: str | None
    phase: str = Field(..., description="unpublished, overdue, published or open")
    state: str = Field(..., description="uploading, preparing, ready, problem or unknown")
    fetched_at: str | None = Field(None, description="When nanoColab readiness was read")
    alert: bool = Field(..., description="Published and preparing for too long")

    model_config = RESPONSE_CONFIG


class SystemStatusResponse(BaseModel):
    status: StatusWord
    components: StatusComponents
    reasons: dict[str, list[str]] = Field(..., description="Reason codes per component")
    checks: StatusChecks
    alerts: list[StatusAlert]
    queues: list[QueueStatus]
    workers: list[WorkerHeartbeat]
    submissions: SubmissionCounts
    workspaces: list[WorkspaceStatusRow]
    server_version: str
    updated_at: str

    model_config = RESPONSE_CONFIG


class JurySystemStatusResponse(BaseModel):
    status: StatusWord
    components: StatusComponents
    reasons: dict[str, list[str]]
    alerts: list[StatusAlert] = Field(
        ..., description="Scoring alerts plus those of the jury's own competitions"
    )
    submissions: SubmissionCounts
    workspaces: list[WorkspaceStatusRow] = Field(
        ..., description="Workspaces of the jury's own competitions"
    )
    updated_at: str

    model_config = RESPONSE_CONFIG
