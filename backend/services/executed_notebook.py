"""The executed notebook of a notebook run: kept for staff to download, never rendered."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
from typing import IO, Any

from config import Config
from models import Submission, db
from models.submission import submission_files_dir
from services.file_submission import incoming_dir
from services.submission_status import RUNNING
from utils.files import copy_with_digest

logger = logging.getLogger(__name__)

EXECUTED_NOTEBOOK = "executed.ipynb"


def _is_notebook(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as source:
            notebook = json.load(source)
    except (OSError, ValueError):
        return False
    return isinstance(notebook, dict) and isinstance(notebook.get("cells"), list)


def receive_executed_notebook(
    submission_id: Any,
    attempt_id: str | None,
    source: IO[bytes],
    *,
    expected: tuple[int, str] | None = None,
) -> bool | None:
    """Keep a run's executed notebook while *attempt_id* still runs the submission.

    None when the copy failed, exceeded EXECUTED_NOTEBOOK_MAX_BYTES, does not match
    *expected* (size, sha256) or is not a notebook; otherwise whether the attempt owned the run.
    """
    directory = incoming_dir()
    try:
        path = os.path.join(directory, EXECUTED_NOTEBOOK)
        try:
            with open(path, "wb") as target:
                size, sha256 = copy_with_digest(source, target, Config.EXECUTED_NOTEBOOK_MAX_BYTES)
        except (OSError, ValueError):
            logger.warning("Could not receive the executed notebook of %s", submission_id)
            return None
        if (expected is not None and expected != (size, sha256)) or not _is_notebook(path):
            return None
        target_dir = submission_files_dir(submission_id)
        stored = os.path.join(target_dir, EXECUTED_NOTEBOOK)
        owned = (
            db.session.query(Submission)
            .filter(
                Submission.id == submission_id,
                Submission.celery_task_id == attempt_id,
                Submission.status == RUNNING,
            )
            .update({"executed_notebook_path": stored}, synchronize_session=False)
        )
        if not owned:
            db.session.rollback()
            return False
        os.makedirs(target_dir, exist_ok=True)
        os.replace(path, stored)
        db.session.commit()
        return True
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def keep_executed_notebook(submission_id: Any, attempt_id: str | None, path: str) -> bool:
    """A worker-less run's executed notebook, from the run directory; True when kept."""
    with contextlib.suppress(OSError), open(path, "rb") as source:
        return bool(receive_executed_notebook(submission_id, attempt_id, source))
    return False
