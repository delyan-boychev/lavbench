"""Shared response models — error, pagination, small reusable shapes."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from schemas.responses._base import RESPONSE_CONFIG


class ErrorResponse(BaseModel):
    code: str = Field(..., description="Machine-readable error code, e.g. ERR_INVALID_CREDENTIALS")
    error: str = Field(..., description="Human-readable error message")
    field: str | None = Field(default=None, description="Request field the error is about")

    # Errors carry values the message names, such as limit, resets_at, reason or detail
    model_config = ConfigDict(from_attributes=True, extra="allow")


class MessageResponse(BaseModel):
    message: str

    model_config = RESPONSE_CONFIG


class PaginatedResponse[T](BaseModel):
    items: list[T]
    total: int
    page: int
    pages: int

    model_config = RESPONSE_CONFIG


class HealthResponse(BaseModel):
    status: str
    version: str
    checks: dict[str, str] = Field(
        ...,
        description=(
            "Per-dependency probe results: 'ok' or 'degraded' for database, cache Redis, "
            "broker Redis and disk."
        ),
    )

    model_config = RESPONSE_CONFIG


class CellResponse(BaseModel):
    id: int
    type: str = Field(..., pattern=r"^(code|markdown)$")
    source: str
    output: str | None = Field(None, description="Prepared notebooks: the saved output's text")

    model_config = RESPONSE_CONFIG


class FileInfo(BaseModel):
    filename: str
    saved_name: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    type: str | None = None
    visibility: str | None = None

    model_config = RESPONSE_CONFIG


class DeleteResponse(BaseModel):
    message: str

    model_config = RESPONSE_CONFIG


class TokenResponse(BaseModel):
    csrf_token: str

    model_config = RESPONSE_CONFIG


class WindowState(BaseModel):
    """Where a competition, stage or task stands for submissions, computed by the server."""

    state: Literal["not_started", "open", "grace", "frozen", "closed"]
    opens_at: str | None = None
    ends_at: str | None = Field(None, description="The published end, without the grace")
    closes_at: str | None = Field(
        None, description="ends_at plus the grace; submissions are accepted until then"
    )
    grace_seconds: int
    results: Literal["pending", "final", "published"] = Field(
        ..., description="Competitors get pending or published only"
    )
    changes_at: str | None = Field(
        None, description="The next time the state changes; clients refetch then"
    )

    model_config = RESPONSE_CONFIG
