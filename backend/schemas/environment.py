"""Pydantic schemas for the competition workspace setting and nanoColab environments."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from schemas.common import _parse_datetime_strict
from schemas.exceptions import SchemaError
from services.nanocolab_limits import cpu_profiles, current_limits, workspace_gib_range

IMAGE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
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


class WorkspaceSettingSchema(BaseModel):
    """The competition's student workspaces; every stage derives its environment from it."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    image_id: str = ""
    profile_id: str = ""
    workspace_gib: int = WORKSPACE_DEFAULT_GIB
    auto_publish: bool = False
    archive_until: datetime | None = None

    @field_validator("image_id", mode="after")
    @classmethod
    def _check_image(cls, v: str) -> str:
        if v and not IMAGE_ID_PATTERN.fullmatch(v):
            raise SchemaError("ERR_INVALID_WORKSPACE_IMAGE")
        return v

    @field_validator("profile_id", mode="after")
    @classmethod
    def _check_profile(cls, v: str) -> str:
        if v and not PROFILE_ID_PATTERN.fullmatch(v):
            names = ", ".join(str(profile["name"]) for profile in cpu_profiles())
            raise SchemaError(
                "ERR_INVALID_WORKSPACE_PROFILE",
                f"Machine must be one of: {names}.",
                allowed=names,
            )
        return v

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
