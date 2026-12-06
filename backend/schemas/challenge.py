"""Pydantic schemas for the challenges blueprint."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Self
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from config import Config
from schemas.common import _parse_datetime_strict
from schemas.environment import WorkspaceSettingSchema
from schemas.exceptions import SchemaError
from utils.dates import is_valid_timezone


class _ChallengeLimits(BaseModel):
    max_eval_requests: int | None = Field(default=None, ge=1)
    time_limit_sec: int | None = Field(default=None, ge=1, le=Config.MAX_TASK_TIME_LIMIT_SEC)


def _validate_timezone_name(value: str) -> str:
    if not is_valid_timezone(value):
        raise SchemaError("ERR_INVALID_TIMEZONE")
    return value


class CreateChallengeSchema(_ChallengeLimits):
    title: str = Field(..., min_length=1, max_length=255)
    description: str | None = Field(default=None)
    double_blind: bool = True
    start_time: datetime = Field(...)
    end_time: datetime = Field(...)
    timezone: str = "UTC"
    is_frozen: bool = False
    test_stage_start_time: datetime | None = Field(default=None)
    test_stage_end_time: datetime | None = Field(default=None)
    workspace: WorkspaceSettingSchema | None = Field(default=None)

    @field_validator(
        "start_time", "end_time", "test_stage_start_time", "test_stage_end_time", mode="before"
    )
    @classmethod
    def _parse_dt(cls, v: Any) -> datetime | None:
        return _parse_datetime_strict(v)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        return _validate_timezone_name(value)

    @model_validator(mode="after")
    def check_dates(self) -> Self:
        start = self.start_time
        end = self.end_time
        if start and end:
            tz = ZoneInfo(self.timezone) if self.timezone != "UTC" else UTC
            if start.tzinfo is None:
                start = start.replace(tzinfo=tz)
            if end.tzinfo is None:
                end = end.replace(tzinfo=tz)
            if end <= start:
                raise SchemaError("ERR_INVALID_DATE_RANGE")
        return self


class UpdateChallengeSchema(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None)
    max_eval_requests: int | None = Field(default=None, ge=1)
    time_limit_sec: int | None = Field(default=None, ge=1, le=Config.MAX_TASK_TIME_LIMIT_SEC)
    double_blind: bool | None = Field(default=None)
    start_time: datetime | None = Field(default=None)
    end_time: datetime | None = Field(default=None)
    timezone: str | None = Field(default=None)
    is_frozen: bool | None = Field(default=None)
    test_stage_start_time: datetime | None = Field(default=None)
    test_stage_end_time: datetime | None = Field(default=None)
    workspace: WorkspaceSettingSchema | None = Field(default=None)

    @field_validator(
        "start_time", "end_time", "test_stage_start_time", "test_stage_end_time", mode="before"
    )
    @classmethod
    def _parse_dt(cls, v: Any) -> datetime | None:
        return _parse_datetime_strict(v)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str | None) -> str | None:
        return _validate_timezone_name(value) if value is not None else None

    @model_validator(mode="after")
    def check_dates(self) -> Self:
        if "timezone" in self.model_fields_set and self.timezone is None:
            raise SchemaError("ERR_INVALID_TIMEZONE")
        start = self.start_time
        end = self.end_time
        if start and end:
            tz_str = self.timezone or "UTC"
            tz = ZoneInfo(tz_str) if tz_str != "UTC" else UTC
            if start.tzinfo is None:
                start = start.replace(tzinfo=tz)
            if end.tzinfo is None:
                end = end.replace(tzinfo=tz)
            if end <= start:
                raise SchemaError("ERR_INVALID_DATE_RANGE")
        return self


class ExtendEndSchema(BaseModel):
    """A later end for a started or published stage or competition, with the reason."""

    model_config = ConfigDict(extra="forbid")

    end_time: datetime
    reason: str = ""

    @field_validator("end_time", mode="before")
    @classmethod
    def _parse_end(cls, v: Any) -> datetime | None:
        return _parse_datetime_strict(v)

    @field_validator("reason", mode="after")
    @classmethod
    def _check_reason(cls, v: str) -> str:
        v = v.strip()
        # The reason goes to nanoColab, which needs 8 to 2000 characters
        if not 8 <= len(v) <= 2000:
            raise SchemaError("ERR_REASON_REQUIRED")
        return v
