"""Challenge / Stage / Submission endpoint response models."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from schemas.responses._base import RESPONSE_CONFIG
from schemas.responses.common import CellResponse, WindowState
from schemas.responses.environment import WorkspaceSettingResponse
from schemas.responses.task import TaskAdminResponse

# ── Stage ───────────────────────────────────────────────────────────────


class StageResponse(BaseModel):
    id: UUID
    challenge_id: UUID
    stage_number: int
    title: str
    start_time: str | None = None
    end_time: str | None = None
    is_finalized: bool | None = None
    reveal_results: bool | None = None
    window: WindowState | None = None
    times_locked: bool | None = Field(
        None, description="Staff only: started or published, so only Extend moves the end"
    )
    can_extend: bool | None = Field(
        None, description="Staff only: the times are fixed and the end plus grace is still ahead"
    )

    model_config = RESPONSE_CONFIG


# ── Challenge ────────────────────────────────────────────────────────────


class ChallengeResponse(BaseModel):
    id: UUID
    title: str
    description: str | None = None
    max_eval_requests: int | None = None
    time_limit_sec: int | None = None
    is_active: bool | None = None
    is_archived: bool | None = None
    scores_finalized: bool | None = None
    reveal_results: bool | None = None
    start_time: str | None = None
    end_time: str | None = None
    is_frozen: bool | None = None
    double_blind: bool | None = None
    timezone: str = "UTC"
    tasks: list[TaskAdminResponse] = Field(
        default_factory=list, description="The staff-only task fields are null for competitors"
    )
    stages: list[StageResponse] = []
    num_tasks: int = 0
    deadline_grace_period_seconds: int = 180
    workspace: WorkspaceSettingResponse | None = None
    default_public_eval_percentage: int | None = Field(
        None, description="Staff only: the public split a new task starts with"
    )
    notebook_runs_available: bool = Field(
        default=True,
        description="Notebook tasks can run; without evaluation workers or nanoColab, file only",
    )
    window: WindowState | None = None
    times_locked: bool | None = Field(
        None, description="Staff only: started or published, so only Extend moves the end"
    )
    can_extend: bool | None = Field(
        None, description="Staff only: the times are fixed and the end plus grace is still ahead"
    )

    model_config = RESPONSE_CONFIG


# ── Challenge operations ─────────────────────────────────────────────────


class FinalizeReadiness(BaseModel):
    ready: bool
    reason: str | None = Field(
        None, description="not_ended, runs_pending or selection_open while not ready"
    )
    available_at: str | None = Field(
        None, description="RFC 3339 UTC time from which finalising is possible, when known"
    )
    pending_runs: int = Field(0, description="Competitor runs still waiting or running")

    model_config = RESPONSE_CONFIG


class StageFinalizeReadiness(FinalizeReadiness):
    stage_id: UUID


class FinalizeStatusResponse(BaseModel):
    challenge: FinalizeReadiness
    stages: list[StageFinalizeReadiness]

    model_config = RESPONSE_CONFIG


class FinalizeChallengeResponse(BaseModel):
    message: str
    challenge: ChallengeResponse

    model_config = RESPONSE_CONFIG


class RevealResultsResponse(BaseModel):
    reveal_results: bool
    challenge: ChallengeResponse

    model_config = RESPONSE_CONFIG


class ArchiveResponse(BaseModel):
    message: str
    challenge: ChallengeResponse

    model_config = RESPONSE_CONFIG


# ── Stage operations ────────────────────────────────────────────────────


# ── Notebook parse ──────────────────────────────────────────────────────


class ParseNotebookResponse(BaseModel):
    filename: str
    cells: list[CellResponse]
    run_id: str | None = Field(
        None, description="Workspace notebooks: send it back to submit the reviewed run"
    )
    prepared_at: str | None = Field(
        None, description="Workspace notebooks: when the Run and submit button prepared it"
    )

    model_config = RESPONSE_CONFIG


# ── Submit ──────────────────────────────────────────────────────────────


class SubmitResponse(BaseModel):
    message: str
    submission_id: UUID
    status: str = "queued"
    runs_left: int | None = Field(
        None, description="Workspace submits by a competitor: runs left under the tighter limit"
    )
    runs_limit: int | None = None
    resets_at: str | None = None

    model_config = RESPONSE_CONFIG


# ── Final selection (model lives in submission.py to avoid circular refs) ──


class SubmitBlock(BaseModel):
    """The quota a new run would exceed: the error code a submit would get, and its fields."""

    code: Literal["ERR_DAILY_LIMIT_REACHED", "ERR_TASK_LIMIT_REACHED", "ERR_TOO_MANY_ACTIVE_RUNS"]
    limit: int
    resets_at: str | None = Field(None, description="When the quota frees; null for active runs")

    model_config = RESPONSE_CONFIG


class MyTaskStatus(BaseModel):
    task_id: UUID
    runs_used_today: int
    daily_limit: int
    runs_left_today: int
    resets_at: str = Field(..., description="Next local midnight in the competition's timezone")
    period_limit: int | None = None
    period_used: int | None = None
    period_resets_at: str | None = Field(
        None, description="When the oldest run in the rolling window stops counting"
    )
    can_submit: bool = Field(..., description="Whether the quotas allow a new run now")
    blocked: SubmitBlock | None = None
    scored_runs: int
    submit_paths: list[Literal["workspace", "upload"]]
    ready: bool = Field(
        ..., description="False while the task refuses submissions with ERR_TASK_NOT_READY"
    )

    model_config = RESPONSE_CONFIG


class MyQueuedRun(BaseModel):
    submission_id: UUID
    task_id: UUID | None = None
    queue_position: int | None = Field(None, description="Approximate place in the queue, 1 = next")

    model_config = RESPONSE_CONFIG


class MyStatusResponse(BaseModel):
    """A competitor's own limits and runs in one competition."""

    server_time: str
    active_runs: int
    max_active_runs: int
    final_selection_window_seconds: int
    grace_seconds: int
    tasks: list[MyTaskStatus]
    queued: list[MyQueuedRun]

    model_config = RESPONSE_CONFIG
