"""Leaderboard endpoint response models."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from schemas.responses._base import RESPONSE_CONFIG
from schemas.responses.common import PaginatedResponse, WindowState
from schemas.responses.task import TaskResponse


class LeaderboardTaskScore(BaseModel):
    public_score: float | None = None
    private_score: float | None = None

    model_config = RESPONSE_CONFIG


class StaffLeaderboardTaskScore(LeaderboardTaskScore):
    submission_id: UUID | None = None
    execution_time_ms: int | None = None
    created_at: str | None = None


class LeaderboardUser(BaseModel):
    """The part of a competitor's record every leaderboard viewer may get."""

    alias_id: str | None = None
    is_anonymous: bool = False
    name: str | None = None
    surname: str | None = None
    manual_points: dict[str, float] = {}

    model_config = RESPONSE_CONFIG


class StaffLeaderboardUser(LeaderboardUser):
    id: UUID | None = Field(None, description="Null in the jury's alias views")
    username: str | None = None
    email: str | None = None
    middle_name: str | None = None
    birth_date: str | None = None
    grade: str | None = None
    school: str | None = None
    city: str | None = None
    role: str | None = None
    challenge_id: UUID | None = None


class LeaderboardViewSums(BaseModel):
    public_score: float | None = None
    private_score: float | None = None
    total_points: float = 0

    model_config = RESPONSE_CONFIG


class CompetitorLeaderboardEntry(BaseModel):
    """A row as competitors get it: no submission ids, no times, no other student's data."""

    rank: int | None = None
    user: LeaderboardUser | None = None
    label: str | None = None
    is_baseline_entry: bool = False
    task_scores: dict[str, LeaderboardTaskScore] = {}
    public_score: float | None = None
    private_score: float | None = None
    total_points: float = 0
    has_submitted: bool = False
    task_ranks: dict[str, int | None] = {}
    stage_ranks: dict[str, int | None] = {}
    stage_scores: dict[str, LeaderboardViewSums] = Field(
        {}, description="Per stage: the row's summed scores and points over the stage's tasks"
    )

    model_config = RESPONSE_CONFIG


class StaffLeaderboardEntry(CompetitorLeaderboardEntry):
    """A row as admins and the jury get it: adds the counted runs and their times."""

    user: StaffLeaderboardUser | None = None
    task_scores: dict[str, StaffLeaderboardTaskScore] = {}  # type: ignore[assignment]
    total_execution_time_ms: int | None = None
    earliest_submission_time: str | None = None


class LeaderboardHeader(BaseModel):
    """What every page of one audience's leaderboard shares, whatever the view."""

    challenge_id: UUID | None = None
    challenge_title: str | None = None
    metric_name: str = "Score"
    is_normalized: bool = False
    is_finalized: bool = False
    reveal_results: bool = True
    version: int = Field(0, description="The leaderboard version these bytes were built from")
    window: WindowState | None = None
    tasks: list[TaskResponse]
    participants: int = Field(0, description="Competitors on the leaderboard, Baseline rows aside")
    editable_task_ids: list[UUID] | None = Field(
        None, description="Staff only: the tasks whose manual points may still change"
    )
    points_reason_required: bool | None = Field(
        None, description="Staff only: whether a change of manual points needs a reason"
    )

    model_config = RESPONSE_CONFIG


class LeaderboardViewColumns(BaseModel):
    """Whether the whole view, not only this page, shows private scores and points."""

    has_private_scores: bool = False
    has_points: bool = False

    model_config = RESPONSE_CONFIG


class OwnLeaderboardRow(BaseModel):
    """The competitor's own row in this view, and the page that lists it."""

    entry: CompetitorLeaderboardEntry
    rank: int | None = None
    page: int

    model_config = RESPONSE_CONFIG


class LeaderboardResponse(
    LeaderboardHeader,
    LeaderboardViewColumns,
    PaginatedResponse[StaffLeaderboardEntry | CompetitorLeaderboardEntry],
):
    """One page of one view (overall, a stage or a task), ranked over every row."""

    per_page: int
    own_row: OwnLeaderboardRow | None = Field(
        None, description="Competitors only: their own row, wherever it is ranked"
    )


class ManualPointsResponse(BaseModel):
    message: str
    user_id: UUID | None = None
    manual_points: dict[str, Any]

    model_config = RESPONSE_CONFIG
