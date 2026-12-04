"""Leaderboard endpoint response models."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from schemas.responses._base import RESPONSE_CONFIG
from schemas.responses.common import WindowState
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

    id: UUID | None = Field(None, description="Null in the jury's alias views")
    alias_id: str | None = None
    is_anonymous: bool = False
    name: str | None = None
    surname: str | None = None
    manual_points: dict[str, float] = {}

    model_config = RESPONSE_CONFIG


class StaffLeaderboardUser(LeaderboardUser):
    username: str | None = None
    email: str | None = None
    middle_name: str | None = None
    birth_date: str | None = None
    grade: str | None = None
    school: str | None = None
    city: str | None = None
    role: str | None = None
    challenge_id: UUID | None = None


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
    task_rows_before: dict[str, int] | None = None

    model_config = RESPONSE_CONFIG


class StaffLeaderboardEntry(CompetitorLeaderboardEntry):
    """A row as admins and the jury get it: adds the counted runs and their times."""

    user: StaffLeaderboardUser | None = None
    task_scores: dict[str, StaffLeaderboardTaskScore] = {}  # type: ignore[assignment]
    total_execution_time_ms: int | None = None
    earliest_submission_time: str | None = None


class LeaderboardResponse(BaseModel):
    challenge_id: UUID | None = None
    challenge_title: str | None = None
    metric_name: str = "Score"
    is_normalized: bool = False
    is_finalized: bool = False
    reveal_results: bool = True
    version: int = Field(0, description="The leaderboard version these bytes were built from")
    window: WindowState | None = None
    tasks: list[TaskResponse]
    leaderboard: list[StaffLeaderboardEntry | CompetitorLeaderboardEntry]

    model_config = RESPONSE_CONFIG


class ManualPointsResponse(BaseModel):
    message: str
    user_id: UUID | None = None
    manual_points: dict[str, Any]

    model_config = RESPONSE_CONFIG
