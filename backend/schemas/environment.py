"""Pydantic schemas for the competition workspace setting and nanoColab environments."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from config import Config
from schemas.common import _parse_datetime_strict
from schemas.exceptions import SchemaError
from services.nanocolab_limits import cpu_profiles, current_limits, workspace_gib_range

PYTHON_VERSION_PATTERN = re.compile(r"^3\.[0-9]{1,2}$")
PROFILE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
GIB = 1024**3
WORKSPACE_DEFAULT_GIB = 10


def workspace_size_error() -> SchemaError:
    low, high = workspace_gib_range()
    return SchemaError(
        "ERR_INVALID_WORKSPACE_SIZE",
        f"Storage per student must be between {low} and {high} GiB.",
        min=low,
        max=high,
    )


def _check_profile_id(v: str) -> str:
    if v and not PROFILE_ID_PATTERN.fullmatch(v):
        names = ", ".join(str(profile["name"]) for profile in cpu_profiles())
        raise SchemaError(
            "ERR_INVALID_WORKSPACE_PROFILE",
            f"Machine must be one of: {names}.",
            allowed=names,
        )
    return v


def _check_python_version(v: str) -> str:
    if v and not PYTHON_VERSION_PATTERN.fullmatch(v):
        raise SchemaError(
            "ERR_INVALID_PYTHON_VERSION", "Choose one of the offered Python versions."
        )
    return v


class EnvironmentChoiceSchema(BaseModel):
    """A Python version, exact pins and the compute; empty values take the default."""

    model_config = ConfigDict(extra="forbid")

    python_version: str = ""
    requirements: str = ""
    profile_id: str = ""
    gpu_type: str | None = Field(default=None, max_length=100)

    @field_validator("python_version", mode="after")
    @classmethod
    def _check_python(cls, v: str) -> str:
        return _check_python_version(v)

    @field_validator("profile_id", mode="after")
    @classmethod
    def _check_profile(cls, v: str) -> str:
        return _check_profile_id(v)


class WorkspaceSettingSchema(EnvironmentChoiceSchema):
    """The competition's environment, compute and student workspaces; stages start from it."""

    enabled: bool = False
    workspace_gib: int = WORKSPACE_DEFAULT_GIB
    auto_publish: bool = False
    archive_until: datetime | None = None

    @field_validator("workspace_gib", mode="before")
    @classmethod
    def _check_size(cls, v: Any) -> int:
        if isinstance(v, bool) or not isinstance(v, int):
            raise workspace_size_error()
        low, high = workspace_gib_range()
        if not low <= v <= high:
            raise workspace_size_error()
        return v

    @field_validator("archive_until", mode="before")
    @classmethod
    def _parse_archive_until(cls, v: Any) -> datetime | None:
        return _parse_datetime_strict(v)


class StageEnvironmentSchema(EnvironmentChoiceSchema):
    """A stage's own environment and compute, or the competition's when use_default is set."""

    use_default: bool = True


class ExtendEnvironmentSchema(BaseModel):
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


class IdleShutdownSchema(BaseModel):
    """A test stage's idle shutdown; null never stops idle servers."""

    model_config = ConfigDict(extra="forbid")

    idle_shutdown_seconds: int | None

    @field_validator("idle_shutdown_seconds", mode="before")
    @classmethod
    def _check_seconds(cls, v: Any) -> int | None:
        if v is None:
            return None
        events = current_limits()["events"]
        low, high = events["idle_shutdown_seconds_min"], events["idle_shutdown_seconds_max"]
        if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
            raise SchemaError(
                "ERR_INVALID_IDLE_SHUTDOWN",
                f"Idle shutdown must be between {low // 60} and {high // 60} minutes, or off.",
                min=low // 60,
                max=high // 60,
            )
        return v


def _reason(v: Any, required: bool) -> str | None:
    """A staff reason for nanoColab's audit log: 8 to 500 characters when given or required."""
    text = v.strip() if isinstance(v, str) else ""
    if not text and not required:
        return None
    if not 8 <= len(text) <= 500:
        raise SchemaError("ERR_REASON_REQUIRED")
    return text


class WorkspaceReasonSchema(BaseModel):
    """An optional reason, for actions nanoColab audits without asking for one."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = None

    @field_validator("reason", mode="before")
    @classmethod
    def _check_reason(cls, v: Any) -> str | None:
        return _reason(v, required=False)


class StopWorkspaceSchema(WorkspaceReasonSchema):
    """Keeping a workspace closed needs a reason; a plain stop does not."""

    keep_closed: bool = False

    @model_validator(mode="after")
    def _reason_to_keep_closed(self) -> StopWorkspaceSchema:
        if self.keep_closed and not self.reason:
            raise SchemaError("ERR_REASON_REQUIRED", field="reason")
        return self


class StaffAccessSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str

    @field_validator("reason", mode="before")
    @classmethod
    def _check_reason(cls, v: Any) -> str | None:
        return _reason(v, required=True)


class EndStaffAccessSchema(WorkspaceReasonSchema):
    session_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$")


class BulkWorkspaceSchema(WorkspaceReasonSchema):
    """Stop or restart many workspaces; the admin types how many to confirm."""

    action: Literal["stop", "restart"]
    user_ids: list[UUID] = Field(min_length=1, max_length=Config.NANOCOLAB_BULK_MAX_USERS)
    confirm_count: int

    @model_validator(mode="after")
    def _confirmed(self) -> BulkWorkspaceSchema:
        self.user_ids = list(dict.fromkeys(self.user_ids))
        count = len(self.user_ids)
        if self.confirm_count != count:
            raise SchemaError(
                "ERR_BULK_CONFIRM_MISMATCH",
                f"Type the number of selected workspaces ({count}) to confirm.",
                field="confirm_count",
                count=count,
            )
        return self
