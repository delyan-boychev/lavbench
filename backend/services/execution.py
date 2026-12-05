"""The execute step of notebook submissions, behind one interface chosen by NOTEBOOK_RUNNER.

A runner runs a submission's notebook and hands the Parquet it produced to
``services.scoring.accept_executed_output`` (or ends the run as failed). Scoring never
depends on which runner ran the notebook, so another runner is one more entry in
``_RUNNERS``.
"""

from __future__ import annotations

from typing import Any, Protocol

from config import Config
from models import Submission


class NotebookRunner(Protocol):
    """Runs the notebook of a queued submission and hands its Parquet to the server."""

    def queue_for(self, gpu_required: bool) -> str:
        """The queue name recorded on the submission, for queue positions and the ceiling."""
        ...

    def dispatch(self, submission: Submission, metadata: dict[str, Any], priority: int) -> None:
        """Send the run; raises when it could not be sent."""
        ...


class WorkerRunner:
    """Evaluation workers take the run from the broker and run it in their Docker sandbox."""

    def queue_for(self, gpu_required: bool) -> str:
        return "gpu_queue" if gpu_required else "cpu_queue"

    def dispatch(self, submission: Submission, metadata: dict[str, Any], priority: int) -> None:
        from tasks import execute_submission
        from utils.metadata import hf_prep_seconds

        # Fetching and extracting HF data happens before the sandbox's own time limit starts
        hf_extra = hf_prep_seconds(metadata.get("hf_zip_size"))
        execute_submission.apply_async(
            args=[submission.id, metadata],
            soft_time_limit=Config.CELERY_TASK_SOFT_TIME_LIMIT + hf_extra,
            time_limit=Config.CELERY_TASK_TIME_LIMIT + hf_extra,
            priority=priority,
            queue=submission.queue_name,
            task_id=submission.celery_task_id,
        )


# NOTEBOOK_RUNNER=none has no entry: that platform runs no notebooks, only file tasks
_RUNNERS: dict[str, NotebookRunner] = {"workers": WorkerRunner()}


def notebook_runner() -> NotebookRunner | None:
    """The configured runner, or None when this platform runs no notebooks."""
    return _RUNNERS.get(Config.NOTEBOOK_RUNNER)


def notebook_runs_available() -> bool:
    return notebook_runner() is not None
