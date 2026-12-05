"""Run a trusted Python script as a short-lived child with resource limits and a clean env."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import shutil
import signal
import subprocess
from dataclasses import dataclass

from utils.limited_launcher import SANDBOX_UNAVAILABLE_EXIT

_OUTPUT_TAIL_BYTES = 4000

# Applies the limits (and the sandbox) before the script's own code runs, then runs it
_LAUNCHER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "limited_launcher.py")
_PR_SET_DUMPABLE = 4


@dataclass(frozen=True)
class Sandbox:
    """What a sandboxed child may touch: read these paths, write these existing files.

    Everything else on the filesystem is out of reach (Landlock), and it cannot open
    sockets, start processes or programs, or trace other processes (seccomp).
    """

    read: tuple[str, ...]
    write: tuple[str, ...] = ()


@dataclass(frozen=True)
class LimitedResult:
    returncode: int
    timed_out: bool
    output_tail: str

    @property
    def sandbox_failed(self) -> bool:
        """The kernel refused the sandbox, so the script never ran."""
        return self.returncode == SANDBOX_UNAVAILABLE_EXIT


def make_non_dumpable() -> bool:
    """Keep other processes of this user from reading this one's memory and /proc/<pid>/environ.

    Inherited by forked children (Celery's pool) but reset by every execve.
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return bool(libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) == 0)
    except (OSError, AttributeError):
        return False


def child_env(workdir: str, python: str) -> dict[str, str]:
    """Build the child environment from scratch so no secret of the parent is inherited."""
    return {
        "PATH": f"{os.path.dirname(python)}:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": workdir,
        "TMPDIR": workdir,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        # Arrow's default allocator and glibc arenas reserve address space that RLIMIT_AS counts
        "ARROW_DEFAULT_MEMORY_POOL": "system",
        "MALLOC_ARENA_MAX": "2",
        # Children start no processes, so joblib need not probe for multiprocessing
        "JOBLIB_MULTIPROCESSING": "0",
    }


def limits(memory_mb: int, seconds: int, max_file_bytes: int) -> dict[str, tuple[int, int]]:
    """The resource limits the launcher applies to the child."""
    memory = memory_mb * 1024 * 1024
    result = {
        "RLIMIT_AS": (memory, memory),
        "RLIMIT_CPU": (seconds, seconds + 1),
        "RLIMIT_CORE": (0, 0),
        "RLIMIT_FSIZE": (max_file_bytes, max_file_bytes),
    }
    # No RLIMIT_NPROC: it counts every thread of the user and so aborted honest children
    return result


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def _read_tail(path: str) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - _OUTPUT_TAIL_BYTES))
            return f.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def run_limited(
    script: str,
    args: list[str],
    workdir: str,
    *,
    python: str,
    memory_mb: int,
    time_limit: int,
    max_file_bytes: int,
    sandbox: Sandbox | None = None,
) -> LimitedResult:
    """Run *script* with the *python* interpreter in *workdir* under the limits.

    With a *sandbox* the child also runs under ``Sandbox``'s rules; a kernel that cannot
    apply them ends the child before the script runs (``sandbox_failed``). The whole
    process group dies at the end, and the child dies with its parent.

    Raises ``OSError`` when the child cannot start.
    """
    launcher = os.path.join(workdir, "launcher.py")
    target = os.path.join(workdir, "script.py")
    output = os.path.join(workdir, "output.log")
    shutil.copyfile(_LAUNCHER_PATH, launcher)
    with open(target, "w", encoding="utf-8") as f:
        f.write(script)
    config: dict[str, object] = {
        "parent": os.getpid(),
        "limits": limits(memory_mb, time_limit, max_file_bytes),
    }
    if sandbox is not None:
        config["sandbox"] = {
            "read": [workdir, *sandbox.read],
            "write": list(sandbox.write),
        }
    command = [python, "-I", "-B", launcher, json.dumps(config), target, *args]
    timed_out = False
    with open(output, "wb") as log_file:
        proc = subprocess.Popen(  # noqa: S603 - fixed interpreter and trusted script
            command,
            cwd=workdir,
            env=child_env(workdir, python),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
        try:
            returncode = proc.wait(timeout=time_limit)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc.pid)
            returncode = proc.wait()
        finally:
            _kill_group(proc.pid)
    timed_out = timed_out or returncode == -signal.SIGXCPU
    return LimitedResult(returncode, timed_out, _read_tail(output))
