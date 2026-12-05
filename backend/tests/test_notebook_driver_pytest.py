"""Tests for the notebook driver against a real IPython kernel, and for its output cap."""

import json
import os
import subprocess
import sys

import pytest

from tasks.task_modules.submission_runner import (
    RunLayout,
    run_failure,
    sandbox_environment,
)
from utils import notebook_driver as nd

pytestmark = pytest.mark.xdist_group(name="notebook_kernel")

MAX_BYTES = 5 * 1024 * 1024


def _layout(tmp_path, cells, files=None):
    """A staged run directory, as the worker builds it, with the public *files*."""
    layout = RunLayout(str(tmp_path / "run"), "my-task")
    for name, text in (files or {}).items():
        with open(os.path.join(layout.public_dir, name), "w") as handle:
            handle.write(text)
    layout.stage(cells, with_hf=False)
    return layout


def _paths(layout):
    notebook = os.path.join(layout.task_dir, "solution.ipynb")
    executed = os.path.join(layout.seed_dir, ".lavbench", "executed.ipynb")
    return notebook, executed


def _run_driver(layout, tmp_path, cpus=2):
    """Run the driver as the sandbox does: its own process, in the task folder."""
    notebook, executed = _paths(layout)
    environment = {
        **sandbox_environment(cpus),
        "PATH": os.environ.get("PATH", ""),
        "HOME": layout.seed_dir,
        "TMPDIR": str(tmp_path),
        "JUPYTER_RUNTIME_DIR": str(tmp_path / "runtime"),
    }
    driver = os.path.join(layout.driver_dir, "notebook_driver.py")
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", driver, notebook, executed, str(MAX_BYTES)],
        cwd=layout.task_dir,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _executed(layout):
    with open(_paths(layout)[1]) as handle:
        return json.load(handle)


def test_the_ticked_cells_run_in_order_in_the_task_folder_and_stream(tmp_path):
    cells = [
        "import os, json\nprint('cwd', os.getcwd())\nprint(open('train.csv').read().strip())",
        "%time total = sum(range(1000))\n!echo shell-works\ntotal",
        (
            "import os, json\n"
            "from ipykernel import get_connection_file\n"
            "print('transport', json.load(open(get_connection_file()))['transport'])\n"
            "print('threads', os.environ['OMP_NUM_THREADS'], os.environ['OPENBLAS_NUM_THREADS'],"
            " os.environ['PYTHON_CPU_COUNT'])"
        ),
        "from IPython.display import display\ndisplay({'image/png': 'aGk='}, raw=True)",
        "import pandas as pd\npd.DataFrame({'id': [1]}).to_parquet('submission.parquet')",
    ]
    layout = _layout(tmp_path, cells, {"train.csv": "a,b"})
    result = _run_driver(layout, tmp_path, cpus=3)
    assert result.returncode == nd.EXIT_OK, result.stdout + result.stderr
    out = result.stdout
    markers = [f"--- Cell {n} of 5 ---" for n in range(1, 6)]
    positions = [out.index(marker) for marker in markers]
    assert positions == sorted(positions)
    # Each cell's output follows its own marker, as the log streams it
    assert positions[0] < out.index(f"cwd {layout.task_dir}") < positions[1]
    assert positions[1] < out.index("shell-works") < positions[2]
    assert "Wall time" in out
    assert "transport ipc" in out
    assert "threads 3 3 3" in out
    assert "[image/png output]" in out
    assert os.path.isfile(os.path.join(layout.task_dir, "submission.parquet"))
    executed = _executed(layout)
    assert [cell["execution_count"] for cell in executed["cells"]] == [1, 2, 3, 4, 5]
    assert "shell.execute_reply" in executed["cells"][0]["metadata"]["execution"]


def test_a_failing_cell_is_named_with_a_hint_and_the_notebook_is_kept(tmp_path):
    cells = ["print('first')", "x = 1\nopen('data/train.csv')", "print('never')"]
    layout = _layout(tmp_path, cells, {"train.csv": "a", "test.csv": "b"})
    result = _run_driver(layout, tmp_path)
    assert result.returncode == nd.EXIT_CELL_ERROR
    out = result.stdout
    assert "\x1b[" not in out
    assert "Error in cell 2 of 3 (line 2): FileNotFoundError:" in out
    assert (
        "Hint: the run sees only solution.ipynb and the task files in my-task/: "
        "test.csv, train.csv." in out
    )
    assert "'data/train.csv' is not one of them." in out
    assert "never" not in out
    # Saved in the finally block, outputs up to the failing cell
    executed = _executed(layout)
    assert executed["cells"][0]["outputs"][0]["text"] == "first\n"
    assert executed["cells"][1]["outputs"][0]["ename"] == "FileNotFoundError"
    assert executed["cells"][2]["outputs"] == []


def test_input_is_refused_as_in_a_headless_run(tmp_path):
    layout = _layout(tmp_path, ["input('name? ')"])
    result = _run_driver(layout, tmp_path)
    assert result.returncode == nd.EXIT_CELL_ERROR
    assert "StdinNotImplementedError" in result.stdout


@pytest.mark.parametrize(
    ("kills", "status", "line"),
    [
        ([0, 1], nd.EXIT_OUT_OF_MEMORY, "The run ran out of memory"),
        ([0, 0], nd.EXIT_CELL_ERROR, "The kernel stopped while cell 2 of 2 ran"),
    ],
)
def test_a_dead_kernel_is_memory_only_when_the_cgroup_killed_it(
    tmp_path, monkeypatch, capsys, kills, status, line
):
    layout = _layout(tmp_path, ["print('ok')", "import os\nos._exit(9)"])
    counts = iter(kills)
    monkeypatch.setattr(nd, "oom_kills", lambda path=nd.MEMORY_EVENTS: next(counts))
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    notebook, executed = _paths(layout)
    assert nd.run(notebook, executed, MAX_BYTES) == status
    out = capsys.readouterr().out
    assert line in out
    assert (status == nd.EXIT_OUT_OF_MEMORY) == ("crashed or exited" not in out)
    assert os.path.isfile(executed)
    # The runner's verdict for each exit status
    assert run_failure(status) == ("memory" if status == nd.EXIT_OUT_OF_MEMORY else "runtime_error")


def test_a_kernel_that_cannot_start_is_reported_apart(tmp_path, monkeypatch, capsys):
    layout = _layout(tmp_path, ["print(1)"])
    notebook, executed = _paths(layout)
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    real = nd.streaming_client_class()

    class NoKernel(real):  # type: ignore[misc, valid-type]
        def start_new_kernel(self, **kwargs):
            raise RuntimeError("no kernel")

    monkeypatch.setattr(nd, "streaming_client_class", lambda: NoKernel)
    assert nd.run(notebook, executed, MAX_BYTES) == nd.EXIT_KERNEL_START
    assert "The Python kernel could not start: no kernel" in capsys.readouterr().out


def test_the_usage_is_checked():
    assert nd.main(["driver"]) == nd.EXIT_USAGE
    assert nd.main(["driver", "a", "b", "many"]) == nd.EXIT_USAGE


# ── Output limits ──


def _notebook(*outputs_per_cell):
    return {
        "cells": [
            {"cell_type": "code", "source": "x", "outputs": list(outputs)}
            for outputs in outputs_per_cell
        ]
    }


def _stream(size):
    return {"output_type": "stream", "name": "stdout", "text": "y" * size}


def test_a_notebook_within_the_cap_is_kept_whole():
    notebook = _notebook([_stream(10)])
    data = nd.capped_notebook(notebook, 10_000)
    assert json.loads(data) == notebook


def test_the_largest_outputs_go_first_until_the_notebook_fits():
    notebook = _notebook([_stream(100), _stream(5_000)], [_stream(3_000)])
    data = nd.capped_notebook(notebook, 4_000)
    assert data is not None and len(data) <= 4_000
    kept = json.loads(data)
    texts = [output["text"] for cell in kept["cells"] for output in cell["outputs"]]
    assert texts[0] == "y" * 100
    assert texts[1].startswith("[output removed:")
    # The second largest stays when dropping the largest is enough
    assert texts[2] == "y" * 3_000


def test_a_notebook_too_large_without_outputs_is_not_kept():
    notebook = {"cells": [{"cell_type": "code", "source": "z" * 5_000, "outputs": []}]}
    assert nd.capped_notebook(notebook, 1_000) is None


def test_a_chatty_cell_is_cut_in_the_log(monkeypatch, capsys):
    monkeypatch.setattr(nd, "MAX_CELL_LINES", 3)
    from nbformat.v4 import new_code_cell, new_notebook

    client = nd.streaming_client_class()(new_notebook(cells=[new_code_cell("x")]))
    client.cell_started(None, 0)
    client.echo("1\n2\n")
    client.echo("3\n4\n5\n")
    client.echo("6\n")
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "--- Cell 1 of 1 ---",
        "1",
        "2",
        "3",
        "",
        "[output cut: this cell printed more than 3 lines]",
    ]


def test_the_hint_lists_a_bounded_number_of_files():
    files = [f"f{n}.csv" for n in range(25)]
    hint = nd.missing_file_hint("[Errno 2] No such file or directory: 'f3.csv'", "t", files)
    assert "and 5 more" in hint
    assert "is not one of them" not in hint
