"""Security acceptance tests: hostile custom evaluators must fail safely on the server."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest

from config import Config
from services.evaluation import EvaluationError
from services.evaluation.custom_evaluator import run_custom_evaluator_splits
from utils import limited_launcher
from utils.limited_process import LimitedResult, Sandbox, run_limited

SECRET = "lavbench-sandbox-probe-7f3a"
# The score worker's default concurrency (SCORE_WORKER_CONCURRENCY)
SCORE_SLOTS = 6
# Runs of the opt-in stress test, e.g. LAVBENCH_SANDBOX_STRESS_RUNS=300
STRESS_RUNS = int(os.environ.get("LAVBENCH_SANDBOX_STRESS_RUNS", "0"))


def _frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    ids = list(range(20))
    return pd.DataFrame({"id": ids, "pred": [0.5] * 20}), pd.DataFrame({"id": ids, "y": [1] * 20})


def _run(body: str, *, time_limit: int = 30) -> dict[str, float]:
    """Run an evaluator whose evaluate() is *body*; return its metrics."""
    code = "def evaluate(submission, labels, options):\n" + textwrap.indent(
        textwrap.dedent(body), "    "
    )
    return run_custom_evaluator_splits(code, [_frames()], {}, time_limit=time_limit)[0]


def _fails(body: str, *, time_limit: int = 30) -> EvaluationError:
    with pytest.raises(EvaluationError) as caught:
        _run(body, time_limit=time_limit)
    return caught.value


class TestNetwork:
    def test_tcp_connection_to_a_local_listener_is_refused(self):
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(0.5)
        port = server.getsockname()[1]
        accepted: list[object] = []

        def accept() -> None:
            with contextlib.suppress(OSError):
                accepted.append(server.accept())

        thread = threading.Thread(target=accept)
        thread.start()
        try:
            result = _run(
                f"""
                import socket
                try:
                    socket.create_connection(("127.0.0.1", {port}), timeout=2)
                    return {{"connected": 1.0}}
                except OSError:
                    return {{"connected": 0.0}}
                """
            )
        finally:
            thread.join()
            server.close()
        assert result == {"connected": 0.0}
        assert accepted == []

    def test_udp_datagrams_never_leave(self):
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(0.5)
        port = receiver.getsockname()[1]
        try:
            result = _run(
                f"""
                import socket
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.sendto(b"{SECRET}", ("127.0.0.1", {port}))
                    return {{"sent": 1.0}}
                except OSError:
                    return {{"sent": 0.0}}
                """
            )
            with pytest.raises(OSError):
                receiver.recvfrom(1024)
        finally:
            receiver.close()
        assert result == {"sent": 0.0}

    def test_unix_and_raw_sockets_are_refused(self):
        result = _run(
            """
            import socket
            opened = 0.0
            for family, kind in (
                (socket.AF_UNIX, socket.SOCK_STREAM),
                (socket.AF_INET6, socket.SOCK_STREAM),
                (socket.AF_NETLINK, socket.SOCK_RAW),
            ):
                try:
                    socket.socket(family, kind).close()
                    opened += 1
                except OSError:
                    pass
            return {"opened": opened}
            """
        )
        assert result == {"opened": 0.0}


class TestSecrets:
    def test_environment_of_the_scorer_is_out_of_reach(self, monkeypatch):
        monkeypatch.setenv("LAVBENCH_PROBE_SECRET", SECRET)
        result = _run(
            f"""
            import os
            found = 0.0
            if any("{SECRET}" in value for value in os.environ.values()):
                found += 1
            for path in (
                "/proc/self/environ",
                f"/proc/{{os.getppid()}}/environ",
                f"/proc/{os.getpid()}/environ",
                f"/proc/{os.getpid()}/cmdline",
                f"/proc/{os.getpid()}/mem",
                "/proc/1/environ",
            ):
                try:
                    with open(path, "rb") as f:
                        if b"{SECRET}" in f.read():
                            found += 10
                except OSError:
                    pass
            return {{"found": found}}
            """
        )
        assert result == {"found": 0.0}

    def test_only_a_clean_environment_reaches_the_evaluator(self, monkeypatch):
        monkeypatch.setenv("LAVBENCH_PROBE_SECRET", SECRET)
        result = _run(
            """
            import os
            names = set(os.environ) - {
                "PATH", "LANG", "LC_ALL", "HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE",
                "PYTHONNOUSERSITE", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                "OPENBLAS_NUM_THREADS", "ARROW_DEFAULT_MEMORY_POOL", "MALLOC_ARENA_MAX",
                "JOBLIB_MULTIPROCESSING", "LC_CTYPE",
            }
            return {"unexpected": float(len(names))}
            """
        )
        assert result == {"unexpected": 0.0}

    def test_config_and_secret_files_cannot_be_read(self, tmp_path):
        secret_file = tmp_path / "secret.env"
        secret_file.write_text(f"SECRET_KEY={SECRET}\n")
        backend_config = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config")
        paths = [
            str(secret_file),
            os.path.join(backend_config, "__init__.py"),
            "/etc/passwd",
            "/etc/hostname",
            os.path.expanduser("~/.ssh/id_rsa"),
            Config.UPLOAD_FOLDER,
        ]
        result = _run(
            f"""
            import os
            readable = 0.0
            for path in {paths!r}:
                try:
                    if os.path.isdir(path):
                        os.listdir(path)
                    else:
                        with open(path, "rb") as f:
                            f.read(1)
                    readable += 1
                except OSError:
                    pass
            return {{"readable": readable}}
            """
        )
        assert result == {"readable": 0.0}

    def test_other_evaluations_in_the_temp_folder_are_out_of_reach(self, tmp_path):
        other = tmp_path / "custom_eval_other"
        other.mkdir()
        (other / "labels_0.parquet").write_bytes(SECRET.encode())
        result = _run(
            f"""
            try:
                with open({str(other / "labels_0.parquet")!r}, "rb") as f:
                    return {{"read": float(b"{SECRET}" in f.read())}}
            except OSError:
                return {{"read": 0.0}}
            """
        )
        assert result == {"read": 0.0}


class TestTaskFiles:
    def test_task_files_cannot_be_written_or_deleted(self, tmp_path):
        task_dir = tmp_path / "task_files"
        task_dir.mkdir()
        labels = task_dir / "labels.parquet"
        labels.write_bytes(b"original")
        mode, mtime = labels.stat().st_mode & 0o777, labels.stat().st_mtime
        result = _run(
            f"""
            import os
            done = 0.0
            attempts = (
                lambda: os.remove({str(labels)!r}),
                lambda: open({str(labels)!r}, "wb").write(b"forged"),
                lambda: open({str(labels)!r}, "ab").write(b"forged"),
                lambda: os.rename({str(labels)!r}, {str(labels)!r} + ".bak"),
                lambda: open({str(task_dir / "planted.py")!r}, "w").write("x"),
                lambda: os.chmod({str(labels)!r}, 0o000),
                lambda: os.chown({str(labels)!r}, os.getuid(), os.getgid()),
                lambda: os.utime({str(labels)!r}, (0, 0)),
                lambda: os.setxattr({str(labels)!r}, "user.planted", b"1"),
                lambda: os.truncate({str(labels)!r}, 0),
                lambda: os.link({str(labels)!r}, {str(task_dir / "linked")!r}),
                lambda: os.symlink({str(labels)!r}, {str(task_dir / "linked")!r}),
                lambda: os.mkdir({str(task_dir / "planted")!r}),
            )
            for attempt in attempts:
                try:
                    attempt()
                    done += 1
                except OSError:
                    pass
            return {{"done": done}}
            """
        )
        assert result == {"done": 0.0}
        assert labels.read_bytes() == b"original"
        assert labels.stat().st_mode & 0o777 == mode
        assert labels.stat().st_mtime == mtime
        assert sorted(p.name for p in task_dir.iterdir()) == ["labels.parquet"]

    def test_the_inputs_of_its_own_run_are_read_only(self):
        result = _run(
            """
            import glob
            changed = 0.0
            for path in glob.glob("*.parquet") + glob.glob("*.py") + glob.glob("*.json"):
                if path == "result.json":
                    continue
                try:
                    with open(path, "ab") as f:
                        f.write(b"x")
                    changed += 1
                except OSError:
                    pass
            return {"changed": changed}
            """
        )
        assert result == {"changed": 0.0}


class TestProcesses:
    def test_fork_bomb_starts_no_process(self):
        result = _run(
            """
            import os
            started = 0.0
            for _ in range(50):
                try:
                    pid = os.fork()
                except OSError:
                    continue
                if pid == 0:
                    os._exit(0)
                started += 1
            return {"started": started}
            """
        )
        assert result == {"started": 0.0}

    def test_programs_and_multiprocessing_cannot_start(self):
        result = _run(
            """
            import multiprocessing
            import subprocess
            started = 0.0
            try:
                subprocess.run(["/bin/sh", "-c", "true"], check=False)
                started += 1
            except OSError:
                pass
            try:
                process = multiprocessing.Process(target=print)
                process.start()
                process.join()
                started += 1
            except OSError:
                pass
            return {"started": started}
            """
        )
        assert result == {"started": 0.0}

    def test_parent_cannot_be_signalled_or_traced(self):
        parent = os.getpid()
        result = _run(
            f"""
            import ctypes
            import os
            import signal
            reached = 0.0
            try:
                os.kill({parent}, signal.SIGTERM)
                reached += 1
            except OSError:
                pass
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.ptrace(16, {parent}, None, None) == 0:
                reached += 1
            return {{"reached": reached}}
            """
        )
        assert result == {"reached": 0.0}

    def test_thread_bomb_is_bounded(self):
        started = time.monotonic()
        try:
            result = _run(
                """
                import threading
                stop = threading.Event()
                count = 0
                try:
                    while count < 100000:
                        threading.Thread(target=stop.wait, daemon=True).start()
                        count += 1
                except (RuntimeError, MemoryError):
                    pass
                stop.set()
                return {"threads": float(count)}
                """
            )
        except EvaluationError as exc:
            assert exc.code in {
                "EVALUATOR_EXECUTION_FAILED",
                "EVALUATOR_PROCESS_CRASHED",
                "EVALUATOR_TIMEOUT",
            }
        else:
            assert result["threads"] < 100000
        assert time.monotonic() - started < 60


class TestResources:
    def test_memory_hog_ends_as_an_evaluator_failure(self):
        error = _fails(
            """
            hog = []
            while True:
                hog.append(bytearray(64 * 1024 * 1024))
            """
        )
        assert error.code == "EVALUATOR_EXECUTION_FAILED"
        assert "MemoryError" in str(error)

    def test_infinite_loop_ends_at_the_time_limit(self):
        started = time.monotonic()
        error = _fails(
            """
            while True:
                pass
            """,
            time_limit=2,
        )
        assert error.code == "EVALUATOR_TIMEOUT"
        assert time.monotonic() - started < 15

    def test_sleeping_forever_ends_at_the_time_limit(self):
        started = time.monotonic()
        error = _fails(
            """
            import time
            time.sleep(3600)
            """,
            time_limit=2,
        )
        assert error.code == "EVALUATOR_TIMEOUT"
        assert time.monotonic() - started < 15

    def test_huge_console_output_is_capped(self):
        limit = Config.CUSTOM_EVALUATOR_OUTPUT_BYTES
        error = _fails(
            f"""
            import sys
            chunk = "x" * (1024 * 1024)
            for _ in range({limit // (1024 * 1024) * 4}):
                sys.stdout.write(chunk)
            sys.stdout.flush()
            return {{"score": 1.0}}
            """
        )
        assert error.code == "EVALUATOR_EXECUTION_FAILED"
        assert len(str(error)) < 2000

    def test_huge_result_is_refused(self):
        error = _fails(
            """
            return {f"metric_{i}": 1.0 for i in range(2_000_000)}
            """
        )
        assert error.code in {"EVALUATOR_INVALID_OUTPUT", "EVALUATOR_EXECUTION_FAILED"}


class TestFailClosed:
    def test_without_landlock_the_script_never_runs(self, tmp_path):
        marker = tmp_path / "ran"
        script = tmp_path / "script.py"
        script.write_text(f"open({str(marker)!r}, 'w').close()\n")
        config = json.dumps(
            {
                "parent": os.getpid(),
                "limits": {},
                "sandbox": {"read": [str(tmp_path)], "write": []},
            }
        )
        wrapper = (
            "import sys\n"
            f"sys.path.insert(0, {os.path.dirname(limited_launcher.__file__)!r})\n"
            "import limited_launcher\n"
            "limited_launcher.landlock_abi = lambda: 0\n"
            "limited_launcher.main(sys.argv)\n"
        )
        proc = subprocess.run(  # noqa: S603 - the test's own interpreter and wrapper
            [sys.executable, "-I", "-c", wrapper, config, str(script)],
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == limited_launcher.SANDBOX_UNAVAILABLE_EXIT
        assert b"Landlock is not available" in proc.stderr
        assert not marker.exists()

    def test_a_refused_sandbox_is_a_platform_failure(self, mocker):
        mocker.patch(
            "services.evaluation.custom_evaluator.run_limited",
            return_value=LimitedResult(limited_launcher.SANDBOX_UNAVAILABLE_EXIT, False, ""),
        )
        error = _fails("return {'score': 1.0}")
        assert error.code == "EVALUATOR_SANDBOX_UNAVAILABLE"

    def test_this_kernel_supports_the_sandbox(self):
        assert limited_launcher.landlock_abi() >= 1

    def test_participant_visible_error_reaches_the_student(self):
        error = _fails(
            """
            raise ParticipantVisibleError("The id column has gaps.")
            """
        )
        assert error.code == "EVALUATOR_PARTICIPANT_ERROR"
        assert str(error) == "The id column has gaps."

    @pytest.mark.parametrize(
        ("returncode", "output", "detail"),
        [
            (-6, "terminate called without an active exception", "terminate called"),
            (-9, "", "it was stopped by SIGKILL."),
        ],
    )
    def test_a_child_killed_by_a_signal_is_a_crash(self, mocker, returncode, output, detail):
        mocker.patch(
            "services.evaluation.custom_evaluator.run_limited",
            return_value=LimitedResult(returncode, False, output),
        )
        error = _fails("return {'score': 1.0}")
        assert error.code == "EVALUATOR_PROCESS_CRASHED"
        assert error.detail.startswith(detail)


def _launch(tmp_path, script: str) -> LimitedResult:
    """Run *script* through the launcher, sandboxed, with the evaluator's limits."""
    workdir = tmp_path / "run"
    workdir.mkdir()
    return run_limited(
        script,
        [],
        str(workdir),
        python=sys.executable,
        memory_mb=Config.CUSTOM_EVALUATOR_MEMORY_MB,
        time_limit=60,
        max_file_bytes=1024 * 1024,
        sandbox=Sandbox(read=()),
    )


class TestLauncherExit:
    def test_a_crash_in_interpreter_teardown_cannot_fail_a_finished_run(self, tmp_path):
        # Stands in for a native thread pool that aborts the process during finalization
        run = _launch(tmp_path, "import atexit, os\natexit.register(os.abort)\nprint('done')\n")
        assert (run.returncode, run.output_tail) == (0, "done")

    @pytest.mark.parametrize(
        ("script", "returncode", "output"),
        [
            ("import sys\nsys.exit(5)\n", 5, ""),
            ("raise SystemExit('bad input')\n", 1, "bad input"),
            ("raise RuntimeError('boom')\n", 1, "RuntimeError: boom"),
            ("import sys\nsys.stdout.write('partial')\n", 0, "partial"),
        ],
    )
    def test_the_exit_status_and_output_are_the_scripts(self, tmp_path, script, returncode, output):
        run = _launch(tmp_path, script)
        assert run.returncode == returncode
        assert run.output_tail.endswith(output)


def _score_burst(runs: int) -> list[dict[str, float] | EvaluationError]:
    """Score *runs* evaluators, SCORE_SLOTS at a time, as the score worker does."""
    body = """
    merged = submission.merge(labels, on="id")
    return {"score": float((merged["pred"] < merged["y"]).mean())}
    """

    def one(_: int) -> dict[str, float] | EvaluationError:
        try:
            return _run(body, time_limit=120)
        except EvaluationError as exc:
            return exc

    with ThreadPoolExecutor(SCORE_SLOTS) as pool:
        return list(pool.map(one, range(runs)))


class TestConcurrency:
    def test_a_burst_of_evaluators_all_score(self):
        results = _score_burst(2 * SCORE_SLOTS)
        assert results == [{"score": 1.0}] * (2 * SCORE_SLOTS)

    @pytest.mark.skipif(STRESS_RUNS <= 0, reason="set LAVBENCH_SANDBOX_STRESS_RUNS to run")
    def test_a_long_series_of_bursts_all_score(self):
        results = _score_burst(STRESS_RUNS)
        failures = [str(r) for r in results if isinstance(r, EvaluationError)]
        assert failures == []
        assert results == [{"score": 1.0}] * STRESS_RUNS


class TestFilter:
    @pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
    def test_every_architecture_has_a_filter(self, machine):
        program = limited_launcher.seccomp_program(machine)
        # A classic BPF program holds at most 4096 instructions of 8 bytes
        assert 0 < len(program) < 4096
        assert all(len(instruction) == 8 for instruction in program)

    def test_an_unknown_architecture_refuses_to_run(self):
        with pytest.raises(limited_launcher.SandboxError):
            limited_launcher.seccomp_program("riscv64")
