"""Pydantic schemas for the stage blueprint."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.common import _parse_datetime_strict
from schemas.environment import StageEnvironmentSchema
from schemas.exceptions import SchemaError


class CreateStageSchema(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    stage_number: int | None = Field(default=None, ge=1)
    start_time: datetime = Field(...)
    end_time: datetime = Field(...)

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _parse_dt(cls, v: Any) -> datetime | None:
        return _parse_datetime_strict(v)

    @model_validator(mode="after")
    def check_dates(self) -> Self:
        if self.end_time and self.start_time and self.end_time <= self.start_time:
            raise SchemaError("ERR_INVALID_DATE_RANGE")
        return self


class UpdateStageSchema(BaseModel):
    # Finalising and revealing go only through their own checked routes
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=255)
    stage_number: int | None = Field(default=None, ge=1)
    start_time: datetime | None = Field(default=None)
    end_time: datetime | None = Field(default=None)
    # Admins only: the stage's own environment and compute, until its workspaces are published
    environment: StageEnvironmentSchema | None = None

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _parse_dt(cls, v: Any) -> datetime | None:
        return _parse_datetime_strict(v)

    @model_validator(mode="after")
    def check_dates(self) -> Self:
        if self.end_time and self.start_time and self.end_time <= self.start_time:
            raise SchemaError("ERR_INVALID_DATE_RANGE")
        return self


class RevealResultsSchema(BaseModel):
    reveal_results: bool | None = Field(default=None)
