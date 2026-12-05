"""Notebook mode: whether this deployment runs notebooks, and the environment a run uses."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from flask import Response

from config import Config
from models import Task
from utils.error_utils import err

ErrorResult = tuple[Response, int]


def notebook_mode_available() -> bool:
    """The single rule: a notebook run needs a notebook runner and a nanoColab-built image."""
    from services.execution import notebook_runs_available

    return notebook_runs_available() and bool(Config.NANOCOLAB_API_URL)


def notebook_mode_unavailable(status: int = 409) -> ErrorResult:
    """The refusal that names what this platform lacks for notebook tasks."""
    from services.execution import notebook_runs_available

    if not notebook_runs_available():
        return err("ERR_NOTEBOOK_RUNS_UNAVAILABLE", status)
    return err("ERR_NOTEBOOK_MODE_UNAVAILABLE", status)


@dataclass(frozen=True)
class ExecutionEnvironment:
    """The image, pinned by digest, and the compute a notebook run gets."""

    image: str
    cpu_cores: int
    memory_gib: int
    gpu_type: str | None

    def metadata(self) -> dict[str, Any]:
        return {
            "environment_image": self.image,
            "cpu_cores": self.cpu_cores,
            "memory_gib": self.memory_gib,
            "gpu_type": self.gpu_type,
        }


def execution_environment(task: Task) -> ExecutionEnvironment | ErrorResult:
    """The environment of the task's stage, or of its competition, once its image is built."""
    from services.environment_service import environment_for_task, image_ready

    if not notebook_mode_available():
        return notebook_mode_unavailable()
    env = environment_for_task(task)
    if env is None or not image_ready(env):
        return err("ERR_ENVIRONMENT_NOT_READY", 409)
    return ExecutionEnvironment(
        image=str(env.image_digest),
        cpu_cores=int(env.cpu_cores),
        memory_gib=int(env.memory_gib),
        gpu_type=env.gpu_type or None,
    )
