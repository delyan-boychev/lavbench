"""Worker endpoint response models."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from schemas.responses._base import RESPONSE_CONFIG


class WorkerActiveTasksResponse(BaseModel):
    tasks: list[dict[str, Any]]

    model_config = RESPONSE_CONFIG


class WorkerReportResponse(BaseModel):
    message: str

    model_config = RESPONSE_CONFIG


class WorkerLogsResponse(BaseModel):
    status: str

    model_config = RESPONSE_CONFIG


class WorkerRunContentResponse(BaseModel):
    cells: list[str] = Field(
        default_factory=list, description="The code cells the run executes, in order."
    )
    folder: str = Field(description="The task folder the run executes in, /workspace/<folder>.")

    model_config = RESPONSE_CONFIG
