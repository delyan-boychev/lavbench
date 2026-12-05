"""Tests for the submission runner."""

import math
import os
import shutil
import time
from unittest.mock import patch

import pytest

from config import Config
from services.evaluation import (
    AVAILABLE_METRICS,
    EvaluationError,
    evaluate_predictions,
    validate_parquet_schema,
)
from services.scoring import calculate_weighted_score
from services.submission_status import WORKER_FAILURE_CODES
from tasks.task_modules.submission_runner import THREAD_VARIABLES
from tests.helpers.environment import TEST_ENVIRONMENT_IMAGE
from tests.helpers.run_content import fake_run_content


@pytest.fixture(autouse=True)
def _mock_worker_callbacks(mocker):
    mocker.patch("tasks.task_modules.submission_runner.fetch_submission_capabilities")
    mocker.patch(
        "utils.worker_utils.fetch_submission_run_content",
        side_effect=fake_run_content,
    )


class TestSubmissionRunnerMetrics:
    def test_calculate_weighted_score_no_cfg_higher_better(self):
        payload = {"accuracy": 0.85}
        score = calculate_weighted_score(payload, None)
        assert score == 0.85

    def test_calculate_weighted_score_no_cfg_lower_better(self):
        payload = {"mse": 0.25}
        score = calculate_weighted_score(payload, None)
        assert score == 1.0 / (1.0 + 0.25)

    def test_calculate_weighted_score_no_cfg_brier(self):
        payload = {"brier_score": 0.1}
        score = calculate_weighted_score(payload, None)
        assert score == 0.9

    def test_calculate_weighted_score_with_cfg_higher_better(self):
        payload = {"accuracy": 0.9, "f1": 0.8}
        cfg = {"accuracy": {"weight": 2.0}, "f1": {"weight": 1.0}}
        score = calculate_weighted_score(payload, cfg)
        assert round(score, 10) == round(0.8666666666666667, 10)

    def test_calculate_weighted_score_with_cfg_lower_better(self):
        payload = {"mse": 0.5, "accuracy": 0.8}
        cfg = {"mse": {"weight": 1.0}, "accuracy": {"weight": 1.0}}
        score = calculate_weighted_score(payload, cfg)
        assert round(score, 10) == round(0.7333333333333333, 10)

    def test_calculate_weighted_score_nan_inf(self):
        payload = {"accuracy": math.nan, "f1": math.inf}
        cfg = {"accuracy": {"weight": 1.0}, "f1": {"weight": 1.0}}
        with pytest.raises(EvaluationError, match="non-finite") as exc_info:
            calculate_weighted_score(payload, cfg)
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_calculate_weighted_score_negative_one(self):
        payload = {"mse": -1.0}
        cfg = {"mse": {"weight": 1.0}}
        score = calculate_weighted_score(payload, cfg)
        assert score == 0.0

    def test_weighted_score_mse_lower_better(self):
        payload = {"mse": 5.0, "mae": 3.0}
        cfg = {"mse": {"weight": 1.0}, "mae": {"weight": 1.0}}
        score = calculate_weighted_score(payload, cfg)
        expected = (1.0 / 6.0 + 1.0 / 4.0) / 2.0
        assert abs(score - expected) < 1e-6

    def test_weighted_score_default_higher_better(self):
        payload = {"accuracy": 0.95, "f1_score": 0.85}
        cfg = {"accuracy": {"weight": 1.0}, "f1_score": {"weight": 1.0}}
        score = calculate_weighted_score(payload, cfg)
        assert abs(score - (0.95 + 0.85) / 2.0) < 1e-6

    def test_custom_metric_config_lower_better_normalizes(self):
        payload = {"contamination_rate": 0.05}
        cfg = {"contamination_rate": {"weight": 1.0, "higher_is_better": False}}
        score = calculate_weighted_score(payload, cfg)
        assert abs(score - 1.0 / (1.0 + 0.05)) < 1e-9

    def test_custom_metric_config_higher_better_not_normalized(self):
        payload = {"coverage": 0.5}
        cfg = {"coverage": {"weight": 1.0, "higher_is_better": True}}
        score = calculate_weighted_score(payload, cfg)
        assert abs(score - 0.5) < 1e-9

    def test_static_map_metric_explicit_flag_wins(self):
        payload = {"mse": 4.0}
        cfg = {"mse": {"weight": 1.0, "higher_is_better": True}}
        score = calculate_weighted_score(payload, cfg)
        assert abs(score - 4.0) < 1e-9

    def test_metric_direction_from_config_falls_back_to_static_map(self):
        from models.naming import metric_direction_from_config

        assert metric_direction_from_config("mse", None) is True
        assert metric_direction_from_config("accuracy", None) is False
        assert metric_direction_from_config("coverage", {}) is False
        assert (
            metric_direction_from_config("contamination_rate", {"higher_is_better": False}) is True
        )
        assert metric_direction_from_config("mse", {"higher_is_better": True}) is False

    def test_failed_metric_fails_closed(self):
        payload = {"accuracy": 0.8, "contamination_rate": None}
        cfg = {
            "accuracy": {"weight": 1.0},
            "contamination_rate": {"weight": 1.0, "higher_is_better": False},
        }
        with pytest.raises(EvaluationError, match="contamination_rate") as exc_info:
            calculate_weighted_score(payload, cfg)
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_missing_metric_fails_closed(self):
        payload = {"accuracy": 0.9}
        cfg = {"accuracy": {"weight": 1.0}, "f1": {"weight": 3.0}}
        with pytest.raises(EvaluationError, match="f1") as exc_info:
            calculate_weighted_score(payload, cfg)
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_all_metrics_failed_fails_closed(self):
        payload = {"accuracy": None, "f1": None}
        cfg = {"accuracy": {"weight": 1.0}, "f1": {"weight": 1.0}}
        with pytest.raises(EvaluationError, match="accuracy, f1") as exc_info:
            calculate_weighted_score(payload, cfg)
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"


captured_run_kwargs = {}


class CommandInterruptedError(Exception):
    pass


class TestSubmissionRunnerDocker:
    @pytest.fixture(autouse=True)
    def setup_mocks(self, mocker):
        captured_run_kwargs.clear()

        mock_docker_client = mocker.MagicMock()

        mocker.patch(
            "tasks.task_modules.submission_runner.check_docker_available",
            return_value=True,
        )
        mocker.patch(
            "tasks.task_modules.submission_runner._get_client",
            return_value=mock_docker_client,
        )
        mocker.patch(
            "tasks.task_modules.submission_runner.ensure_environment_image",
            return_value=TEST_ENVIRONMENT_IMAGE,
        )
        mocker.patch("tasks.task_modules.submission_runner.note_use")
        mocker.patch.object(Config, "WORKER_GPU_TYPE", "nvidia-l4")
        mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server",
            return_value=True,
        )
        mocker.patch(
            "tasks.task_modules.submission_runner.get_coordination_client",
            return_value=mocker.MagicMock(),
        )

        def mock_stream(docker_client, image_tag, command, logs_list, **kwargs):
            captured_run_kwargs.update(kwargs)
            captured_run_kwargs["image_tag"] = image_tag
            captured_run_kwargs["command"] = command
            raise CommandInterruptedError("docker run")

        mocker.patch(
            "tasks.task_modules.submission_runner.run_sandbox",
            side_effect=mock_stream,
        )

    def test_unconditional_sandbox_args(self):
        from tasks.task_modules.submission_runner import run_notebook_submission

        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "memory_gib": 4,
            "cpu_cores": 1,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "challenge_id": 789,
            "user_code": "print('user code')",
            "submission_id": "sub_123",
            "main_server_url": "http://localhost:5000",
        }

        with pytest.raises(CommandInterruptedError):
            run_notebook_submission(
                self_task=None,
                submission_id="sub_123",
                metadata=metadata,
                app=None,
                db=None,
                submission_cls=None,
            )

        # Hardened policy flags are applied inside run_sandbox (asserted in
        # test_worker_utils_pytest.TestRunCommandStreaming); the runner only
        # passes the per-submission contract
        assert captured_run_kwargs.get("mem_limit") == "4096m"
        assert captured_run_kwargs.get("gpu_id") is None
        # The workspace's layout: the seed fills /workspace, the kernel starts in the folder
        assert captured_run_kwargs.get("working_dir") == "/workspace/my-task"
        assert captured_run_kwargs.get("seed_target") == "/workspace"
        assert captured_run_kwargs.get("command") == [
            "python",
            "-I",
            "/opt/lavbench/notebook_driver.py",
            "/workspace/my-task/solution.ipynb",
            "/workspace/.lavbench/executed.ipynb",
            str(Config.EXECUTED_NOTEBOOK_MAX_BYTES),
        ]
        seed_dir = captured_run_kwargs["seed_dir"]
        run_dir = os.path.dirname(seed_dir)
        assert sorted(captured_run_kwargs["collect_files"]) == [
            ("/workspace/.lavbench/executed.ipynb", os.path.join(run_dir, "executed.ipynb")),
            ("/workspace/my-task/submission.parquet", os.path.join(run_dir, "submission.parquet")),
        ]
        # The task data and the driver are mounted read-only; nothing else without HF data
        mounts = {m["Target"]: m for m in captured_run_kwargs["mounts"]}
        assert sorted(mounts) == ["/competition", "/opt/lavbench"]
        assert all(m["ReadOnly"] for m in mounts.values())
        assert mounts["/competition"]["Source"] == os.path.join(run_dir, "competition")
        environment = captured_run_kwargs["environment"]
        assert environment["HOME"] == "/workspace"
        assert environment["TMPDIR"] == environment["JOBLIB_TEMP_FOLDER"] == "/workspace/.tmp"
        assert environment["JUPYTER_RUNTIME_DIR"] == "/tmp/jupyter-runtime"
        assert environment["HF_HUB_CACHE"] == "/competition/models"
        assert "RESULTS_KEY" not in environment
        cpus = str(captured_run_kwargs["cpu_count"])
        assert {name: environment[name] for name in THREAD_VARIABLES} == dict.fromkeys(
            THREAD_VARIABLES, cpus
        )

    def test_the_thread_variables_follow_the_stage_cpus(self, mocker):
        from tasks.task_modules.submission_runner import run_notebook_submission

        mocker.patch.object(Config, "CPU_CORES_PER_TASK", 8)
        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "cpu_cores": 2,
            "memory_gib": 4,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "user_code": "print('user code')",
            "submission_id": "sub_threads",
            "main_server_url": "http://localhost:5000",
        }
        with pytest.raises(CommandInterruptedError):
            run_notebook_submission(None, "sub_threads", metadata, None, None, None)
        assert captured_run_kwargs["cpu_count"] == 2
        environment = captured_run_kwargs["environment"]
        assert [environment[name] for name in THREAD_VARIABLES] == ["2"] * 6
        assert set(THREAD_VARIABLES) == {
            "OMP_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
            "BLIS_NUM_THREADS",
            "NUMEXPR_NUM_THREADS",
            "PYTHON_CPU_COUNT",
        }

    @pytest.mark.parametrize(
        ("outcome", "expected"),
        [
            ((0, "", "", True), "timeout"),
            ((137, "", "", False), "memory"),
            # The driver saw the cgroup's oom_kill rise: the kernel, not the driver, was killed
            ((3, "", "", False), "memory"),
            ((1, "", "Traceback", False), "runtime_error"),
            ((0, "", "", False), "missing_output"),
        ],
    )
    def test_sandbox_outcome_sets_the_failure_code(self, mocker, outcome, expected):
        from tasks.task_modules.submission_runner import run_notebook_submission

        mocker.patch("tasks.task_modules.submission_runner.run_sandbox", return_value=outcome)
        report = mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server", return_value=True
        )
        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "memory_gib": 4,
            "cpu_cores": 1,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "user_code": "print('user code')",
            "submission_id": "sub_fail",
            "main_server_url": "http://localhost:5000",
        }
        run_notebook_submission(
            self_task=None,
            submission_id="sub_fail",
            metadata=metadata,
            app=None,
            db=None,
            submission_cls=None,
        )
        final = report.call_args_list[-1].kwargs
        assert (final["status"], final["failure_code"]) == ("failed", expected)
        # A worker reports only how the notebook run ended, never a scoring verdict
        reported = {c.kwargs.get("failure_code") for c in report.call_args_list} - {None}
        assert reported <= set(WORKER_FAILURE_CODES)

    @pytest.mark.parametrize("retcode", [2, 4])
    def test_a_kernel_that_did_not_start_is_a_platform_failure(self, mocker, retcode):
        from tasks.task_modules.submission_runner import KERNEL_FAILED_LINE, run_notebook_submission

        mocker.patch(
            "tasks.task_modules.submission_runner.run_sandbox",
            return_value=(retcode, "", "", False),
        )
        report = mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server", return_value=True
        )
        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "memory_gib": 4,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "user_code": "print('user code')",
            "submission_id": "sub_kernel",
            "main_server_url": "http://localhost:5000",
        }
        run_notebook_submission(None, "sub_kernel", metadata, None, None, None)
        ends = [
            (c.kwargs.get("status") or c.args[1], c.kwargs.get("detailed_status") or c.args[2])
            for c in report.call_args_list
        ]
        assert ends[-1] == ("failed", "failed_infra")
        assert not any(c.kwargs.get("failure_code") for c in report.call_args_list)
        assert KERNEL_FAILED_LINE in str(report.call_args_list[-1].kwargs["logs"])

    def test_asset_cache_snapshotted_into_sandbox(self, mocker, tmp_path):
        from tasks.task_modules.submission_runner import run_notebook_submission

        mocker.patch.object(Config, "TASK_CACHE_DIR", str(tmp_path))
        copy2_mock = mocker.patch("shutil.copy2", wraps=shutil.copy2)
        data_dir = tmp_path / "task_456" / "data"
        data_dir.mkdir(parents=True)
        (data_dir / "features.csv").write_text("x,y\n1,2\n")

        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "memory_gib": 4,
            "cpu_cores": 1,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "challenge_id": 789,
            "user_code": "print('user code')",
            "submission_id": "sub_mount",
            "main_server_url": "http://localhost:5000",
        }

        with pytest.raises(CommandInterruptedError):
            run_notebook_submission(
                self_task=None,
                submission_id="sub_mount",
                metadata=metadata,
                app=None,
                db=None,
                submission_cls=None,
            )

        # The asset cache must be snapshotted into the sandbox dir, not
        # bind-mounted: a rebuild re-sync can swap cache files mid-run and a
        # live mount would expose the new content to the in-flight container
        seed_dir = captured_run_kwargs["seed_dir"]
        copy_calls = [c for c in copy2_mock.call_args_list if c.args or c.kwargs]
        assert copy_calls, "asset cache files were not snapshotted into the sandbox"
        for call in copy_calls:
            src = call.args[0] if call.args else call.kwargs["src"]
            dst = call.args[1] if len(call.args) > 1 else call.kwargs["dst"]
            assert src == str(data_dir / "features.csv")
            # The snapshot becomes the read-only /competition/<folder>
            assert dst == os.path.join(
                os.path.dirname(seed_dir), "competition", "my-task", "features.csv"
            )

    def test_ram_limit_2048(self):
        from tasks.task_modules.submission_runner import run_notebook_submission

        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "memory_gib": 2,
            "cpu_cores": 1,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "challenge_id": 789,
            "user_code": "print('user code')",
            "submission_id": "sub_123",
            "main_server_url": "http://localhost:5000",
        }

        with pytest.raises(CommandInterruptedError):
            run_notebook_submission(
                self_task=None,
                submission_id="sub_123",
                metadata=metadata,
                app=None,
                db=None,
                submission_cls=None,
            )

        assert captured_run_kwargs.get("mem_limit") == "2048m"

    def _run_with_compute(self, mocker, compute):
        from tasks.task_modules.submission_runner import run_notebook_submission

        mocker.patch.object(Config, "CPU_RAM_PER_TASK_GB", 16)
        mocker.patch.object(Config, "CPU_CORES_PER_TASK", 4)
        mocker.patch.object(Config, "GPU_RAM_PER_TASK_GB", 16)
        mocker.patch.object(Config, "GPU_CORES_PER_TASK", 4)
        # A GPU run needs a device it can lock (#255)
        mocker.patch.object(Config, "WORKER_GPU_ID", "2")
        report = mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server", return_value=True
        )
        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "user_code": "print('user code')",
            "submission_id": "sub_compute",
            "main_server_url": "http://localhost:5000",
            "memory_gib": 8,
            "cpu_cores": 2,
            "gpu_type": None,
            **compute,
        }
        run_notebook_submission(
            self_task=None,
            submission_id="sub_compute",
            metadata=metadata,
            app=None,
            db=None,
            submission_cls=None,
        )
        return report

    @pytest.mark.parametrize(
        ("compute", "expected"),
        [
            ({"memory_gib": 8, "cpu_cores": 2}, ("8192m", 2)),
            ({"memory_gib": 16, "cpu_cores": 4}, ("16384m", 4)),
            ({"memory_gib": 16, "cpu_cores": 4, "gpu_type": "nvidia-l4"}, ("16384m", 4)),
        ],
    )
    def test_the_sandbox_gets_the_stage_compute_exactly(self, mocker, compute, expected):
        with pytest.raises(CommandInterruptedError):
            self._run_with_compute(mocker, compute)
        assert (captured_run_kwargs["mem_limit"], captured_run_kwargs["cpu_count"]) == expected
        assert captured_run_kwargs["image_tag"] == TEST_ENVIRONMENT_IMAGE

    @pytest.mark.parametrize(
        ("compute", "worker_gpu", "line"),
        [
            ({"memory_gib": 64}, "", "64 GiB of memory, 2 CPU cores; the worker"),
            ({"cpu_cores": 16}, "", "8 GiB of memory, 16 CPU cores; the worker"),
            ({"gpu_type": "nvidia-l4"}, "nvidia-t4", "and GPU type nvidia-t4"),
            ({"gpu_type": "nvidia-l4"}, "", "and GPU type none"),
        ],
    )
    def test_a_worker_short_of_the_stage_compute_refuses_the_run(
        self, mocker, compute, worker_gpu, line
    ):
        mocker.patch.object(Config, "WORKER_GPU_TYPE", worker_gpu)
        pull = mocker.patch("tasks.task_modules.submission_runner.ensure_environment_image")
        report = self._run_with_compute(mocker, compute)
        final = report.call_args_list[-1].kwargs
        assert (final["status"], final["detailed_status"], final["failure_code"]) == (
            "failed",
            "failed_infra",
            "worker_capacity",
        )
        assert line in final["logs"]
        # Refused before the image pull and the sandbox, never run on less
        pull.assert_not_called()
        assert captured_run_kwargs == {}

    @pytest.mark.parametrize(
        ("devices", "client"),
        [
            # No devices configured: there is nothing to lock
            ("", "up"),
            # Redis down, whether the client cannot be built or a command fails
            ("0", None),
            ("0", "down"),
        ],
    )
    def test_a_gpu_run_without_a_locked_device_never_starts(self, mocker, devices, client):
        import redis

        from tasks.task_modules.submission_runner import run_notebook_submission

        coordination = mocker.MagicMock()
        if client == "down":
            coordination.set.side_effect = redis.ConnectionError("refused")
        mocker.patch(
            "tasks.task_modules.submission_runner.get_coordination_client",
            return_value=None if client is None else coordination,
        )
        report = mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server", return_value=True
        )
        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "memory_gib": 4,
            "cpu_cores": 1,
            "gpu_type": "nvidia-l4",
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "challenge_id": 789,
            "user_code": "print('user code')",
            "submission_id": "sub_123",
            "main_server_url": "http://localhost:5000",
        }

        with patch.object(Config, "WORKER_GPU_ID", devices):
            run_notebook_submission(
                self_task=None,
                submission_id="sub_123",
                metadata=metadata,
                app=None,
                db=None,
                submission_cls=None,
            )

        # Never a sandbox with every GPU of the host
        assert captured_run_kwargs == {}
        final = report.call_args.kwargs
        assert (final["status"], final["detailed_status"], final["failure_code"]) == (
            "failed",
            "failed_infra",
            "gpu_unavailable",
        )
        assert "No GPU device could be allocated" in final["logs"]

    def test_gpu_routing_specific_device(self):
        from tasks.task_modules.submission_runner import run_notebook_submission

        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "memory_gib": 4,
            "cpu_cores": 1,
            "gpu_type": "nvidia-l4",
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "challenge_id": 789,
            "user_code": "print('user code')",
            "submission_id": "sub_123",
            "main_server_url": "http://localhost:5000",
        }

        with patch.object(Config, "WORKER_GPU_ID", "2"), pytest.raises(CommandInterruptedError):
            run_notebook_submission(
                self_task=None,
                submission_id="sub_123",
                metadata=metadata,
                app=None,
                db=None,
                submission_cls=None,
            )

        assert captured_run_kwargs.get("gpu_id") == "2"
        assert "CUDA_VISIBLE_DEVICES" not in captured_run_kwargs.get("environment", {})

    def test_gpu_routing_none(self):
        from tasks.task_modules.submission_runner import run_notebook_submission

        metadata = {
            "task_id": 456,
            "time_limit": 30,
            "memory_gib": 4,
            "cpu_cores": 1,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "challenge_id": 789,
            "user_code": "print('user code')",
            "submission_id": "sub_123",
            "main_server_url": "http://localhost:5000",
        }

        with pytest.raises(CommandInterruptedError):
            run_notebook_submission(
                self_task=None,
                submission_id="sub_123",
                metadata=metadata,
                app=None,
                db=None,
                submission_cls=None,
            )

        assert captured_run_kwargs.get("gpu_id") is None
        assert "CUDA_VISIBLE_DEVICES" not in captured_run_kwargs.get("environment", {})


class TestGpuLock:
    @pytest.fixture
    def coordination(self, redis_flush):
        from utils.cache_utils import get_coordination_client

        r = get_coordination_client()
        if r is None:
            pytest.skip("Redis unavailable")
        return r

    def test_releasing_an_expired_lock_leaves_the_next_runs_lock(self, coordination):
        from tasks.task_modules.submission_runner import (
            _acquire_gpu,
            _gpu_lock_key,
            _release_gpu,
        )

        key = _gpu_lock_key("0")
        with patch.object(Config, "WORKER_GPU_ID", "0"):
            assert _acquire_gpu("run-a", time.monotonic() + 60) == "0"
            # Run A outlives its lock, and run B locks the same device
            coordination.delete(key)
            assert _acquire_gpu("run-b", time.monotonic() + 60) == "0"
            _release_gpu("0", "run-a")
            assert coordination.get(key) == b"run-b"
            _release_gpu("0", "run-b")
        assert coordination.get(key) is None

    def test_the_lock_expires_with_the_dispatched_hard_limit_and_the_orphan_grace(
        self, coordination
    ):
        from tasks.task_modules.submission_runner import (
            _acquire_gpu,
            _gpu_lock_key,
            gpu_lock_expiry,
        )
        from utils.worker_utils import SANDBOX_ORPHAN_GRACE_SECONDS

        # The HF budget is part of the hard limit the run was dispatched with
        request = type("R", (), {"timelimit": [1500 + 400, 1200 + 400]})()
        self_task = type("T", (), {"request": request})()
        started = time.monotonic() - 100
        expires_at = gpu_lock_expiry(self_task, started)
        assert expires_at == started + 1900 + SANDBOX_ORPHAN_GRACE_SECONDS
        assert gpu_lock_expiry(None, started) == (
            started + Config.CELERY_TASK_TIME_LIMIT + SANDBOX_ORPHAN_GRACE_SECONDS
        )

        with patch.object(Config, "WORKER_GPU_ID", "0"):
            _acquire_gpu("run-a", expires_at)
        # The lock lives for what is left of the run, not from its start
        remaining = 1900 - 100 + SANDBOX_ORPHAN_GRACE_SECONDS
        assert remaining - 5 <= coordination.ttl(_gpu_lock_key("0")) <= remaining


class TestCalculateWeightedScoreEdgeCases:
    """Edge cases for calculate_weighted_score — no-cfg nan/inf + weighted special paths."""

    def test_no_cfg_nan_payload_fails_closed(self):
        with pytest.raises(EvaluationError, match="non-finite") as exc_info:
            calculate_weighted_score({"accuracy": math.nan}, None)
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_no_cfg_inf_payload_fails_closed(self):
        with pytest.raises(EvaluationError, match="non-finite") as exc_info:
            calculate_weighted_score({"accuracy": math.inf}, None)
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_no_cfg_empty_payload_returns_zero(self):
        score = calculate_weighted_score({}, None)
        assert score == 0.0

    def test_no_cfg_brier_score_inverted(self):
        """brier_score is lower-better → 1 - val normalization."""
        score = calculate_weighted_score({"brier_score": 0.3}, None)
        assert score == pytest.approx(0.7)

    def test_cfg_zero_total_weight_returns_zero(self):
        """All weights zero → total_weight 0 → return 0.0 immediately."""
        score = calculate_weighted_score({"accuracy": 0.9}, {"accuracy": {"weight": 0.0}})
        assert score == 0.0

    def test_cfg_weighted_brier_score(self):
        """In the weighted path, brier_score → 1 - val normalization."""
        score = calculate_weighted_score({"brier_score": 0.2}, {"brier_score": {"weight": 1.0}})
        assert score == pytest.approx(0.8)

    def test_cfg_lower_better_val_negative_one_returns_zero(self):
        """val=-1.0 for lower-better metric triggers the special-case guard."""
        score = calculate_weighted_score({"mse": -1.0}, {"mse": {"weight": 1.0}})
        assert score == pytest.approx(0.0)

    def test_cfg_non_finite_metric_fails_closed(self):
        with pytest.raises(EvaluationError, match="non-finite") as exc_info:
            calculate_weighted_score({"accuracy": math.inf}, {"accuracy": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"


class TestDockerNotAvailable:
    """Test that run_notebook_submission fails gracefully when Docker is unavailable."""

    def _metadata(self):
        return {
            "task_id": 1,
            "time_limit": 30,
            "memory_gib": 4,
            "cpu_cores": 1,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "challenge_id": 1,
            "user_code": "print('hi')",
            "submission_id": "sub_docker_test",
            "main_server_url": "http://localhost:5000",
        }

    def _setup_mocks(self, mocker, docker_available=True):
        mock_docker_client = mocker.MagicMock()

        mocker.patch(
            "tasks.task_modules.submission_runner.check_docker_available",
            return_value=docker_available,
        )
        mocker.patch(
            "tasks.task_modules.submission_runner._get_client",
            return_value=mock_docker_client,
        )
        mocker.patch(
            "tasks.task_modules.submission_runner.ensure_environment_image",
            return_value=TEST_ENVIRONMENT_IMAGE,
        )
        mocker.patch("tasks.task_modules.submission_runner.note_use")
        mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server",
            return_value=True,
        )
        mocker.patch(
            "tasks.task_modules.submission_runner.get_coordination_client",
            return_value=mocker.MagicMock(),
        )
        mocker.patch(
            "tasks.task_modules.submission_runner.sync_task_files_to_assets_cache",
            return_value=True,
        )

    def test_docker_not_available_returns_early(self, mocker):
        from tasks.task_modules.submission_runner import run_notebook_submission

        self._setup_mocks(mocker, docker_available=False)
        report = mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server", return_value=True
        )
        result = run_notebook_submission(
            self_task=None,
            submission_id="sub_docker_test",
            metadata=self._metadata(),
            app=None,
            db=None,
            submission_cls=None,
        )
        assert result is None
        # A worker without Docker is the platform's fault, so the run costs no quota
        reported = [c.args[1:3] for c in report.call_args_list if len(c.args) >= 3]
        assert ("failed", "failed_infra") in reported

    def test_task_file_sync_failure_is_an_infrastructure_failure(self, mocker):
        from tasks.task_modules.submission_runner import run_notebook_submission

        self._setup_mocks(mocker)
        mocker.patch(
            "tasks.task_modules.submission_runner.sync_task_files_to_assets_cache",
            return_value=False,
        )
        report = mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server", return_value=True
        )
        run_notebook_submission(
            self_task=None,
            submission_id="sub_docker_test",
            metadata=self._metadata(),
            app=None,
            db=None,
            submission_cls=None,
        )
        reported = [c.args[1:3] for c in report.call_args_list if len(c.args) >= 3]
        assert ("failed", "failed_infra") in reported


class TestNothingToRun:
    """A run whose content names no cells never starts a sandbox."""

    def test_no_cells_ends_before_the_sandbox(self, mocker):
        from tasks.task_modules.submission_runner import run_notebook_submission

        sandbox = mocker.patch("tasks.task_modules.submission_runner.run_sandbox")
        metadata = {
            "task_id": 1,
            "time_limit": 30,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "submission_id": "sub_empty",
            "main_server_url": "http://localhost:5000",
        }
        result = run_notebook_submission(None, "sub_empty", metadata, None, None, None)
        assert result == "Submission has no code cells to execute."
        sandbox.assert_not_called()


class TestEvaluationEngineImport:
    def test_import_evaluate_predictions_exists(self):
        assert callable(evaluate_predictions)

    def test_import_validate_parquet_schema_exists(self):
        assert callable(validate_parquet_schema)

    def test_available_metrics_has_expected_keys(self):
        assert "accuracy" in AVAILABLE_METRICS
        assert "f1" in AVAILABLE_METRICS
        assert "rmse" in AVAILABLE_METRICS


class TestReportRuntimeSyncFailure:
    def test_noop_without_metadata(self, mocker):
        from tasks.task_modules.submission_runner import _report_runtime_sync_failure

        mock_report = mocker.patch("tasks.task_modules.submission_runner.report_task_problem")
        _report_runtime_sync_failure(1, None, ["ERR_TASK_FILE_SYNC_FAILED"])
        _report_runtime_sync_failure(1, {}, ["ERR_TASK_FILE_SYNC_FAILED"])
        mock_report.assert_not_called()

    def test_reports_problem_codes_to_the_server(self, mocker):
        from tasks.task_modules.submission_runner import _report_runtime_sync_failure

        mock_report = mocker.patch("tasks.task_modules.submission_runner.report_task_problem")
        metadata = {
            "main_server_url": "http://server:5000",
            "submission_id": "sub-9",
            "worker_capabilities": {"report_problem": "scoped-capability"},
        }
        _report_runtime_sync_failure(7, metadata, ["ERR_HF_DATA_SYNC_FAILED"])
        mock_report.assert_called_once_with("7", metadata, ["ERR_HF_DATA_SYNC_FAILED"])

    def test_file_sync_failure_arms_code_through_run(self, mocker):
        from tasks.task_modules.submission_runner import run_notebook_submission

        mocker.patch(
            "tasks.task_modules.submission_runner.check_docker_available", return_value=True
        )
        mocker.patch(
            "tasks.task_modules.submission_runner.sync_task_files_to_assets_cache",
            return_value=False,
        )
        order: list[str] = []

        def _status_report(*args, **kwargs):
            order.append(kwargs.get("status") or args[1])
            return True

        mock_report_status = mocker.patch(
            "tasks.task_modules.submission_runner.report_status_to_server",
            side_effect=_status_report,
        )
        mock_runtime_report = mocker.patch(
            "tasks.task_modules.submission_runner._report_runtime_sync_failure",
            side_effect=lambda *args: order.append("code"),
        )
        mocker.patch(
            "tasks.task_modules.submission_runner.get_coordination_client",
            return_value=mocker.MagicMock(),
        )

        metadata = {
            "task_id": 1,
            "time_limit": 30,
            "memory_gib": 4,
            "cpu_cores": 1,
            "gpu_type": None,
            "environment_image": TEST_ENVIRONMENT_IMAGE,
            "challenge_id": 1,
            "user_code": "print('hi')",
            "submission_id": "sub_sync_fail",
            "main_server_url": "http://localhost:5000",
        }

        result = run_notebook_submission(
            self_task=None,
            submission_id="sub_sync_fail",
            metadata=metadata,
            app=None,
            db=None,
            submission_cls=None,
        )
        assert result is None
        failed_reports = [
            c for c in mock_report_status.call_args_list if c.kwargs.get("status") == "failed"
        ]
        assert failed_reports
        mock_runtime_report.assert_called_once_with(1, metadata, ["ERR_TASK_FILE_SYNC_FAILED"])
        # The server refuses the problem code once the run has a final status
        assert order.index("code") < order.index("failed")


class TestSnapshotAssetCache:
    def test_skips_partial_downloads(self, tmp_path):
        from tasks.task_modules.submission_runner import snapshot_asset_cache

        assets = tmp_path / "task_42" / "data"
        assets.mkdir(parents=True)
        (assets / "data.csv").write_bytes(b"ok")
        (assets / ".download-data.csv.abc.tmp").write_bytes(b"partial")
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        snapshot_asset_cache(str(assets), str(run_dir))
        assert os.listdir(run_dir) == ["data.csv"]

    def test_missing_cache_copies_nothing(self, tmp_path):
        from tasks.task_modules.submission_runner import snapshot_asset_cache

        snapshot_asset_cache(str(tmp_path / "absent"), str(tmp_path))
        assert os.listdir(tmp_path) == []
