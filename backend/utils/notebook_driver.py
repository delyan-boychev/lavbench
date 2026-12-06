"""Run a notebook's cells in a fresh IPython kernel, as JupyterLab does, for one sandboxed run.

The worker mounts this file read-only into the sandbox and runs it with the environment
image's own Python: ``python -I notebook_driver.py NOTEBOOK EXECUTED MAX_BYTES``. It needs
only the standard library and nbclient, which every image has through JupyterLab. The worker
imports it only for the exit statuses, so nbclient is imported where it is used.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

# Exit statuses the runner maps to verdicts; 137 (SIGKILL) also means memory
EXIT_OK = 0
EXIT_CELL_ERROR = 1
EXIT_USAGE = 2
EXIT_OUT_OF_MEMORY = 3
EXIT_KERNEL_START = 4

MEMORY_EVENTS = "/sys/fs/cgroup/memory.events"
MEMORY_MAX = "/sys/fs/cgroup/memory.max"
# Log lines per cell before the rest is cut; nbgrader's LimitOutput keeps 1,000
MAX_CELL_LINES = 2000
# Stream text per cell kept in the executed notebook, which also bounds this process
MAX_CELL_STREAM_CHARS = 1024 * 1024
LISTED_FILES = 20
HINT_ERRORS = ("FileNotFoundError", "IsADirectoryError")
SOLUTION = "solution.ipynb"

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_QUOTED_NAME = re.compile(r"'([^']+)'\s*$")
_CELL_LINE = re.compile(r"Cell In\[(\d+)\], line (\d+)")


def write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def oom_kills(path: str = MEMORY_EVENTS) -> int | None:
    """The cgroup's ``oom_kill`` count, which rises when the kernel kills any of its processes."""
    try:
        with open(path, encoding="ascii") as events:
            for line in events:
                key, _, value = line.partition(" ")
                if key == "oom_kill":
                    return int(value)
    except (OSError, ValueError):
        return None
    return None


def memory_limit_text(path: str = MEMORY_MAX) -> str:
    try:
        with open(path, encoding="ascii") as limit:
            value = limit.read().strip()
    except OSError:
        return ""
    return f" (limit {int(value) // (1024 * 1024)} MiB)" if value.isdigit() else ""


def visible_files(folder: str) -> list[str]:
    """The task folder's files as the run starts, as the hint names them."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    shown = []
    for name in names:
        if name == SOLUTION or name.startswith("."):
            continue
        shown.append(f"{name}/" if os.path.isdir(os.path.join(folder, name)) else name)
    return shown


def missing_file_hint(evalue: str, folder: str, files: list[str]) -> str:
    match = _QUOTED_NAME.search(evalue)
    name = match.group(1) if match else ""
    listed = ", ".join(files[:LISTED_FILES]) or "no other files"
    if len(files) > LISTED_FILES:
        listed += f" and {len(files) - LISTED_FILES} more"
    hint = (
        f"Hint: the run sees only {SOLUTION} and the task files in {folder}/: {listed}. "
        f"The originals are also read-only in /competition/{folder}/."
    )
    if name and name.rstrip("/") not in {f.rstrip("/") for f in files}:
        hint += f" '{name}' is not one of them."
    return hint


def error_line(traceback_text: str, execution_count: Any) -> str:
    """The line of the failing cell, from IPython's ``Cell In[n], line m`` frame."""
    for count, line in _CELL_LINE.findall(traceback_text):
        if str(count) == str(execution_count):
            return f" (line {line})"
    return ""


def output_size(output: dict[str, Any]) -> int:
    return len(json.dumps(output, ensure_ascii=False).encode("utf-8"))


def capped_notebook(notebook: dict[str, Any], max_bytes: int) -> bytes | None:
    """The notebook as JSON within *max_bytes*, its largest outputs replaced by a note first."""
    data = json.dumps(notebook, ensure_ascii=False, indent=1).encode("utf-8")
    if len(data) <= max_bytes:
        return data
    outputs = [
        (output_size(output), cell_index, output_index)
        for cell_index, cell in enumerate(notebook.get("cells", []))
        for output_index, output in enumerate(cell.get("outputs") or [])
    ]
    excess = len(data) - max_bytes
    for size, cell_index, output_index in sorted(outputs, reverse=True):
        note = {
            "output_type": "stream",
            "name": "stdout",
            "text": f"[output removed: {size} bytes, over the executed notebook's cap]\n",
        }
        notebook["cells"][cell_index]["outputs"][output_index] = note
        excess -= size - output_size(note)
        if excess <= 0:
            break
    data = json.dumps(notebook, ensure_ascii=False, indent=1).encode("utf-8")
    return data if len(data) <= max_bytes else None


def save_notebook(notebook: Any, path: str, max_bytes: int) -> None:
    data = capped_notebook(json.loads(json.dumps(notebook)), max_bytes)
    if data is None:
        write("The executed notebook is too large to keep, even without its outputs.\n")
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    partial = f"{path}.partial"
    with open(partial, "wb") as target:
        target.write(data)
    os.replace(partial, path)


def streaming_client_class() -> type[Any]:
    """nbclient's client that also prints each output to stdout as it arrives."""
    from nbclient import NotebookClient

    class StreamingClient(NotebookClient):
        def __init__(self, nb: Any, **kwargs: Any) -> None:
            super().__init__(nb, on_cell_start=self.cell_started, **kwargs)
            self.cell_count = len(nb.cells)
            self.current_index = -1
            self.cell_lines = 0
            self.cell_chars = 0
            self.cut = False

        def cell_started(self, cell: Any, cell_index: int) -> None:
            self.current_index = cell_index
            self.cell_lines = 0
            self.cell_chars = 0
            self.cut = False
            write(f"--- Cell {cell_index + 1} of {self.cell_count} ---\n")

        def echo(self, text: str) -> None:
            if self.cut or not text:
                return
            lines = text.splitlines(keepends=True)
            room = MAX_CELL_LINES - self.cell_lines
            if len(lines) > room:
                write("".join(lines[:room]))
                write(f"\n[output cut: this cell printed more than {MAX_CELL_LINES} lines]\n")
                self.cut = True
                return
            self.cell_lines += len(lines)
            write(text)

        def output(
            self,
            outs: list[Any],
            msg: dict[str, Any],
            display_id: str | None,
            cell_index: int,
        ) -> Any | None:
            msg_type = msg["msg_type"]
            content = msg["content"]
            if msg_type == "stream":
                text = str(content.get("text", ""))
                self.echo(text)
                if self.cell_chars >= MAX_CELL_STREAM_CHARS:
                    return None
                self.cell_chars += len(text)
            elif msg_type in ("display_data", "execute_result"):
                data = content.get("data") or {}
                plain = data.get("text/plain")
                shown = plain if isinstance(plain, str) else f"[{next(iter(data), 'empty')} output]"
                self.echo(f"{shown}\n")
            elif msg_type == "error":
                self.echo(strip_ansi("\n".join(content.get("traceback") or [])) + "\n")
            out: Any | None = super().output(outs, msg, display_id, cell_index)
            return out

        def where(self) -> str:
            return f"cell {self.current_index + 1} of {self.cell_count}"

    return StreamingClient


def kernel_config(runtime_dir: str) -> Any:
    """Talk to the kernel over Unix sockets in the runtime directory, never TCP."""
    from traitlets.config import Config

    config = Config()
    config.KernelManager.transport = "ipc"
    config.KernelManager.connection_file = os.path.join(runtime_dir, "kernel.json")
    config.KernelManager.ip = os.path.join(runtime_dir, "kernel-ipc")
    return config


def run(notebook_path: str, executed_path: str, max_bytes: int) -> int:
    from nbclient.exceptions import CellExecutionError, DeadKernelError
    from nbformat import read as read_notebook

    folder_path = os.path.dirname(os.path.abspath(notebook_path))
    folder = os.path.basename(folder_path)
    files = visible_files(folder_path)
    runtime_dir = os.environ.get("JUPYTER_RUNTIME_DIR") or "/tmp/jupyter-runtime"  # noqa: S108
    os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
    notebook = read_notebook(notebook_path, as_version=4)  # type: ignore[no-untyped-call]
    client = streaming_client_class()(
        notebook,
        timeout=None,
        kernel_name="python3",
        allow_errors=False,
        resources={"metadata": {"path": folder_path}},
        config=kernel_config(runtime_dir),
    )
    oom_before = oom_kills()
    try:
        client.km = client.create_kernel_manager()
        client.start_new_kernel()
        client.start_new_kernel_client()
    except Exception as exc:
        write(f"The Python kernel could not start: {exc}\n")
        if client.km is not None:
            client._cleanup_kernel()
        return EXIT_KERNEL_START

    status = EXIT_OK
    report: list[str] = []
    try:
        client.execute()
    except CellExecutionError as exc:
        status = EXIT_CELL_ERROR
        cell = notebook.cells[client.current_index] if client.current_index >= 0 else None
        line = error_line(strip_ansi(exc.traceback), cell.get("execution_count") if cell else None)
        report.append(f"Error in {client.where()}{line}: {exc.ename}: {exc.evalue}")
        if exc.ename in HINT_ERRORS:
            report.append(missing_file_hint(exc.evalue, folder, files))
    except DeadKernelError:
        status = EXIT_CELL_ERROR
        report.append(f"The kernel stopped while {client.where()} ran: it crashed or exited.")
    finally:
        save_notebook(notebook, executed_path, max_bytes)

    oom_after = oom_kills()
    if status != EXIT_OK and oom_before is not None and oom_after and oom_after > oom_before:
        # The kernel, not this process, was killed, so neither 137 nor Docker's exit shows it
        write(
            f"The run ran out of memory{memory_limit_text()}: the system stopped the kernel "
            f"while {client.where()} ran.\n"
        )
        return EXIT_OUT_OF_MEMORY
    for line_text in report:
        write(f"{line_text}\n")
    return status


def main(argv: list[str]) -> int:
    if len(argv) != 4 or not argv[3].isdigit():
        write("usage: notebook_driver.py NOTEBOOK EXECUTED MAX_BYTES\n")
        return EXIT_USAGE
    return run(argv[1], argv[2], int(argv[3]))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
