"""Pydantic schemas for the submissions blueprint."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, StrictInt, field_validator

from config import Config
from schemas.exceptions import SchemaError
from utils.json_utils import compact_json
from utils.text import FOLDER_NAME_MAX_LENGTH, FOLDER_NAME_RE


class SelectedCellsSchema(BaseModel):
    selected_cells: list[dict[str, Any]] = Field(
        ...,
        min_length=1,
        max_length=Config.MAX_SELECTED_CELLS,
    )

    @field_validator("selected_cells", mode="before")
    @classmethod
    def _validate_cells(cls, v: Any) -> Any:
        if isinstance(v, str) or not isinstance(v, (list, tuple)):
            raise SchemaError("ERR_INVALID_SELECTED_CELLS")
        if len(v) > Config.MAX_SELECTED_CELLS:
            raise SchemaError(
                "ERR_PAYLOAD_TOO_LARGE",
                f"A submission may contain at most {Config.MAX_SELECTED_CELLS} cells.",
            )
        total_bytes = 0
        for cell in v:
            if not isinstance(cell, dict):
                raise SchemaError("ERR_INVALID_SELECTED_CELLS")
            if not {"id", "type", "source"}.intersection(cell):
                raise SchemaError("ERR_INVALID_SELECTED_CELLS")
            source = cell.get("source", "")
            if isinstance(source, str) and len(source) > Config.MAX_CODE_CELL_CHARS:
                raise SchemaError(
                    "ERR_PAYLOAD_TOO_LARGE",
                    f"A single cell may contain at most {Config.MAX_CODE_CELL_CHARS} characters.",
                )
            cell_bytes = len(compact_json(cell).encode("utf-8"))
            if cell_bytes > Config.MAX_CODE_CELL_CHARS:
                raise SchemaError(
                    "ERR_PAYLOAD_TOO_LARGE",
                    f"A single cell may contain at most {Config.MAX_CODE_CELL_CHARS} bytes.",
                )
            total_bytes += cell_bytes
            if total_bytes > Config.MAX_CODE_CELLS_CHARS:
                raise SchemaError(
                    "ERR_PAYLOAD_TOO_LARGE",
                    f"Submission code may contain at most {Config.MAX_CODE_CELLS_CHARS} bytes.",
                )
        return v


RUN_ID_PATTERN = r"^[0-9a-f]{32}$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"


class WorkspaceSubmitSchema(BaseModel):
    """Notebook tasks name the reviewed run, whose code cells all run; file tasks need none."""

    run_id: str | None = Field(None, pattern=RUN_ID_PATTERN)


class WorkspaceSubmissionSchema(BaseModel):
    """nanoColab's signed call when a student presses Run and submit in JupyterLab."""

    event_external_id: str = Field(max_length=64)
    external_user_id: UUID
    workspace_id: str = Field(min_length=1, max_length=64)
    folder: str = Field(max_length=FOLDER_NAME_MAX_LENGTH, pattern=FOLDER_NAME_RE.pattern)
    run_id: str = Field(pattern=RUN_ID_PATTERN)
    # The commitment: what the fetch must find in the run's folder, byte for byte
    parquet_sha256: str = Field(pattern=SHA256_PATTERN)
    parquet_size: StrictInt = Field(ge=1)
    notebook_sha256: str = Field(pattern=SHA256_PATTERN)
    notebook_size: StrictInt = Field(ge=1)
