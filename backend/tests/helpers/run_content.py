"""A stand-in for the worker's run-content fetch, built from a test's metadata."""

from __future__ import annotations

from typing import Any

TEST_FOLDER = "my-task"


def fake_run_content(metadata: dict[str, Any]) -> dict[str, Any] | None:
    """The metadata's ``user_code`` as one cell in ``TEST_FOLDER``, or None without it."""
    code = metadata.get("user_code")
    if code is None:
        return None
    return {"cells": [code], "folder": metadata.get("folder", TEST_FOLDER)}
