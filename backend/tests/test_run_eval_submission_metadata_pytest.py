"""Tests for run-eval submission metadata."""

import json
import os
import tempfile
from unittest.mock import MagicMock, call

import pandas as pd
import pytest

import utils.worker_utils as wu
from services.submission_status import WORKER_FAILURE_CODES
from tasks.task_modules import submission_runner as sr
from tests.helpers.environment import TEST_ENVIRONMENT_IMAGE
from tests.helpers.run_content import fake_run_content


def _base_metadata(**overrides):
    metadata = {
        "task_id": 456,
        "time_limit": 30,
        "memory_gib": 4,
        "cpu_cores": 1,
        "gpu_type": None,
        "environment_image": TEST_ENVIRONMENT_IMAGE,
        "challenge_id": 789,
        "user_code": "print('hello')",
        "submission_id": "sub_meta_1",
        "attempt_id": "attempt-meta-1",
        "main_server_url": "http://localhost:5000",
    }
    metadata.update(overrides)
    return metadata


@pytest.fixture(autouse=True)
def _mock_run_content_fetch(mocker):
    mocker.patch.object(sr, "fetch_submission_capabilities", return_value=None)
    mocker.patch(
        "utils.worker_utils.fetch_submission_run_content",
        side_effect=fake_run_content,
    )


class TestRunEvalSubmissionMetadataMode:
    def _setup_happy(self, mocker, tmp_path, write_submission_parquet=True):
        if write_submission_parquet:
            original_mkdtemp = tempfile.mkdtemp

            def mock_mkdtemp(*args, **kwargs):
                td = original_mkdtemp(*args, **kwargs)
                pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [0, 1, 0, 1]}).to_parquet(
                    os.path.join(td, "submission.parquet")
                )
                return td

            mocker.patch("tempfile.mkdtemp", side_effect=mock_mkdtemp)

        mocker.patch.object(sr, "check_docker_available", return_value=True)
        mocker.patch.object(sr, "_get_client", return_value=MagicMock())
        mocker.patch.object(sr, "ensure_environment_image", return_value=TEST_ENVIRONMENT_IMAGE)
        mocker.patch.object(sr, "note_use")
        mocker.patch.object(sr, "run_sandbox", return_value=(0, "", "", False))
        mocker.patch.object(sr, "sync_task_files_to_assets_cache", return_value=True)
        self.uploaded = []

        def upload(metadata, path):
            with open(path, "rb") as f:
                self.uploaded.append((metadata["submission_id"], f.read()))
            return True

        self.upload = mocker.patch.object(sr, "upload_submission_output", side_effect=upload)
        mock_report = mocker.patch.object(sr, "report_status_to_server", return_value=True)
        return mock_report

    def _run(self, metadata):
        return sr.run_notebook_submission(
            self_task=None,
            submission_id="sub_meta_1",
            metadata=metadata,
        )

    @staticmethod
    def _status(report):
        """The (status, detailed_status) of a report, passed by position or by keyword."""
        args = report.args
        status = report.kwargs.get("status", args[1] if len(args) > 1 else None)
        detailed = report.kwargs.get("detailed_status", args[2] if len(args) > 2 else None)
        return status, detailed

    def _reports_with_status(self, mock_report, status):
        """The fields of every report of *status*, whether passed by position or keyword."""
        reports = []
        for report in mock_report.call_args_list:
            fields = dict(report.kwargs)
            fields["status"], fields["detailed_status"] = self._status(report)
            logs = fields.get("logs")
            if isinstance(logs, list):
                fields["logs"] = "\n".join(logs)
            if fields["status"] == status:
                reports.append(fields)
        return reports

    def test_metadata_mode_full_flow(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        order = []
        mock_report.side_effect = lambda *a, **k: order.append(self._status(call(*a, **k))) or True
        self.upload.side_effect = lambda metadata, path: order.append("upload") or True
        metadata = _base_metadata()
        result = self._run(metadata)
        assert result == "Submission sub_meta_1 evaluated with status evaluating"
        # The logs and run time reach the server before the file, which ends the attempt
        assert order[-2:] == [("running", "evaluating"), "upload"]
        handoff = self._reports_with_status(mock_report, "running")[-1]
        assert "it is scored on the server" in handoff["logs"]
        assert isinstance(handoff["execution_time_ms"], int)
        self.upload.assert_called_once()
        assert self.upload.call_args.args[0] is metadata
        assert self.upload.call_args.args[1].endswith("submission.parquet")
        # A worker reports progress and run failures, never a result or a score
        for report in mock_report.call_args_list:
            assert self._status(report)[0] in ("running", "failed")
            assert (
                not {"public_score", "private_score", "evaluation_time_ms"} & report.kwargs.keys()
            )

    def test_the_produced_parquet_is_uploaded_unchanged(self, mocker, tmp_path):
        self._setup_happy(mocker, tmp_path)
        self._run(_base_metadata())
        [(submission_id, body)] = self.uploaded
        assert submission_id == "sub_meta_1"
        expected = tmp_path / "expected.parquet"
        pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [0, 1, 0, 1]}).to_parquet(expected)
        assert body == expected.read_bytes()

    def test_an_output_the_server_refuses_ends_without_a_report(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        self.upload.side_effect = None
        self.upload.return_value = True
        result = self._run(_base_metadata())
        # The server already ended the run (stale, too large): the worker adds nothing
        assert result.endswith("evaluating")
        assert self._reports_with_status(mock_report, "failed") == []

    def test_an_output_the_server_never_got_is_a_platform_failure(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        self.upload.side_effect = None
        self.upload.return_value = False
        result = self._run(_base_metadata())
        assert result.endswith("failed")
        final = self._reports_with_status(mock_report, "failed")[-1]
        assert final["detailed_status"] == "failed_infra"
        assert final.get("failure_code") is None
        assert "could not be handed to the server" in final["logs"]

    def test_the_worker_downloads_only_public_task_files(self, mocker, tmp_path):
        from config import Config

        mock_report = self._setup_happy(mocker, tmp_path)
        mocker.patch.object(
            sr, "sync_task_files_to_assets_cache", wu.sync_task_files_to_assets_cache
        )
        mocker.patch.object(Config, "TASK_CACHE_DIR", str(tmp_path / "cache"))
        mocker.patch.object(wu, "worker_request_headers", return_value={})
        urls = []

        def download(url, _headers, dest, **_kwargs):
            urls.append(url)
            with open(dest, "wb") as f:
                f.write(b"id,x\n1,2\n")

        mocker.patch.object(wu, "download_file", side_effect=download)
        get = mocker.patch.object(wu.requests, "get")
        task_files = [
            {"filename": "train.csv", "saved_name": "1_train.csv", "visibility": "public"},
            {"filename": "labels.parquet", "saved_name": "2_labels.parquet"},
        ]
        result = self._run(_base_metadata(task_files=task_files))
        assert result.endswith("evaluating")
        assert urls == ["http://localhost:5000/api/worker/tasks/456/files/train.csv"]
        get.assert_not_called()
        assert self._reports_with_status(mock_report, "failed") == []
        # The label and artifact downloads of the worker are gone for good
        for name in ("sync_labels_parquet_to_cache", "fetch_submission_artifact"):
            assert not hasattr(wu, name) and not hasattr(sr, name)

    def test_hf_data_is_mounted_read_only_with_offline_settings(self, mocker, tmp_path):
        self._setup_happy(mocker, tmp_path)
        ensure = mocker.patch.object(sr, "ensure_hf_cache", return_value="/cache/abc")
        mounts = [{"Target": "/competition/models", "ReadOnly": True}]
        mocker.patch.object(sr, "hf_sandbox_mounts", return_value=mounts)
        sha256 = "d" * 64
        metadata = _base_metadata(hf_zip_sha256=sha256, hf_zip_size=10, hf_unpacked_bytes=20)
        result = self._run(metadata)
        assert result == "Submission sub_meta_1 evaluated with status evaluating"
        assert ensure.call_args.args[:3] == (sha256, 10, 20)
        assert ensure.call_args.kwargs["metadata"] is metadata
        sandbox = sr.run_sandbox.call_args.kwargs
        # The HF mounts come after the task data and the driver
        assert [m["Target"] for m in sandbox["mounts"]] == [
            "/competition",
            "/opt/lavbench",
            "/competition/models",
        ]
        assert sandbox["working_dir"] == "/workspace/my-task"
        environment = sandbox["environment"]
        assert environment["HF_HUB_CACHE"] == "/competition/models"
        for name in ("HF_HUB_OFFLINE", "HF_DATASETS_OFFLINE", "TRANSFORMERS_OFFLINE"):
            assert environment[name] == "1"

    def test_a_failed_hf_fetch_is_a_platform_failure(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        mocker.patch.object(sr, "ensure_hf_cache", side_effect=sr.HfCacheError("HTTP 404"))
        result = self._run(_base_metadata(hf_zip_sha256="d" * 64))
        assert result is None
        failed = self._reports_with_status(mock_report, "failed")
        assert failed and failed[-1]["detailed_status"] == "failed_infra"
        sr.run_sandbox.assert_not_called()

    def test_a_run_without_hf_data_mounts_nothing(self, mocker, tmp_path):
        self._setup_happy(mocker, tmp_path)
        ensure = mocker.patch.object(sr, "ensure_hf_cache")
        self._run(_base_metadata())
        ensure.assert_not_called()
        targets = [m["Target"] for m in sr.run_sandbox.call_args.kwargs["mounts"]]
        assert targets == ["/competition", "/opt/lavbench"]

    def test_metadata_mode_fetches_run_content_unconditionally(self, mocker, tmp_path):
        self._setup_happy(mocker, tmp_path)
        mock_fetch = mocker.patch(
            "utils.worker_utils.fetch_submission_run_content",
            return_value={"cells": ["print('fresh')"], "folder": "fresh-task"},
        )
        metadata = _base_metadata(user_code="print('stale')")
        result = self._run(metadata)
        assert result == "Submission sub_meta_1 evaluated with status evaluating"
        mock_fetch.assert_called_once()
        assert sr.run_sandbox.call_args.kwargs["working_dir"] == "/workspace/fresh-task"
        # Evaluators run only on the server, so a worker never fetches one
        assert "custom_eval_code" not in metadata

    def test_metadata_mode_fails_when_run_content_fetch_fails(self, mocker, tmp_path):
        report = self._setup_happy(mocker, tmp_path)
        mocker.patch(
            "utils.worker_utils.fetch_submission_run_content",
            side_effect=RuntimeError("server unreachable"),
        )
        metadata = _base_metadata()
        del metadata["user_code"]
        result = self._run(metadata)
        assert result.startswith("Failed to fetch submission run content")
        # The claimed run ends now as a platform failure instead of waiting for the watchdog
        final = report.call_args.kwargs
        assert (final["status"], final["detailed_status"]) == ("failed", sr.INFRA_FAILURE)
        sr.run_sandbox.assert_not_called()

    def test_fallback_key_written_when_report_fails(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        mock_report.return_value = False
        mocker.patch.object(sr, "run_sandbox", return_value=(0, "", "", True))
        mock_r = mocker.MagicMock()
        mocker.patch.object(sr, "get_coordination_client", return_value=mock_r)
        result = self._run(_base_metadata())
        assert "failed" in result
        mock_r.set.assert_called_once()
        key, payload = mock_r.set.call_args.args[0], mock_r.set.call_args.args[1]
        assert key == "submission:sub_meta_1:fallback"
        fallback = json.loads(payload)
        assert (fallback["status"], fallback["failure_code"]) == ("failed", "timeout")
        assert fallback["attempt_id"] == "attempt-meta-1"
        assert fallback["execution_time_ms"] is not None
        assert not {"public_score", "private_score"} & fallback.keys()
        assert mock_r.set.call_args.kwargs["ex"] == 7200

    def test_an_unreported_hand_off_writes_no_fallback(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        mock_report.return_value = False
        mock_r = mocker.MagicMock()
        mocker.patch.object(sr, "get_coordination_client", return_value=mock_r)
        result = self._run(_base_metadata())
        # The upload itself carries the run to the server; a fallback holds only failures
        assert result.endswith("evaluating")
        self.upload.assert_called_once()
        mock_r.set.assert_not_called()

    def test_container_run_exception_reraises_and_reports_failed(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        mocker.patch.object(sr, "run_sandbox", side_effect=Exception("docker daemon unreachable"))
        with pytest.raises(Exception, match="docker daemon unreachable"):
            self._run(_base_metadata())
        failed = self._reports_with_status(mock_report, "failed")
        assert len(failed) >= 1

    def test_a_sandbox_that_never_started_is_a_platform_failure(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        mocker.patch.object(sr, "run_sandbox", side_effect=sr.SandboxStartError("Read timed out"))
        result = self._run(_base_metadata())
        assert result is None
        failed = self._reports_with_status(mock_report, "failed")
        assert failed and failed[-1]["detailed_status"] == "failed_infra"
        logs = failed[-1]["logs"]
        assert sr.SANDBOX_FAILED_LINE in logs
        assert "did not generate" not in logs
        # The code never ran, so nothing is handed to the server for scoring
        self.upload.assert_not_called()

    def test_time_limit_exceeded_marks_failed(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        mocker.patch.object(sr, "run_sandbox", return_value=(0, "", "", True))
        result = self._run(_base_metadata())
        assert "evaluated with status failed" in result
        failed = self._reports_with_status(mock_report, "failed")
        assert len(failed) == 1
        assert "TIMEOUT EXPIRED" in failed[0]["logs"]
        assert failed[0]["failure_code"] == "timeout"
        self.upload.assert_not_called()

    def test_missing_submission_parquet_marks_failed(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path, write_submission_parquet=False)
        result = self._run(_base_metadata())
        assert "evaluated with status failed" in result
        failed = self._reports_with_status(mock_report, "failed")
        assert "ended without writing submission.parquet in my-task/" in failed[0]["logs"]
        assert failed[0]["failure_code"] in WORKER_FAILURE_CODES
        self.upload.assert_not_called()

    @pytest.mark.parametrize("write_parquet", [True, False])
    def test_the_executed_notebook_goes_to_the_server_before_the_run_ends(
        self, mocker, tmp_path, write_parquet
    ):
        mock_report = self._setup_happy(mocker, tmp_path, write_submission_parquet=write_parquet)
        original_mkdtemp = tempfile.mkdtemp

        def with_notebook(*args, **kwargs):
            run_dir = original_mkdtemp(*args, **kwargs)
            with open(os.path.join(run_dir, "executed.ipynb"), "w") as handle:
                handle.write('{"cells": []}')
            if write_parquet:
                pd.DataFrame({"id": [1], "prediction": [0]}).to_parquet(
                    os.path.join(run_dir, "submission.parquet")
                )
            return run_dir

        mocker.patch("tempfile.mkdtemp", side_effect=with_notebook)
        order = []
        mock_report.side_effect = lambda *a, **k: order.append(self._status(call(*a, **k))) or True
        self.upload.side_effect = lambda metadata, path: order.append("output") or True
        kept = mocker.patch.object(
            sr,
            "upload_executed_notebook",
            side_effect=lambda metadata, path: order.append(os.path.basename(path)) or True,
        )
        self._run(_base_metadata())
        kept.assert_called_once()
        # While the attempt still owns the run: before the Parquet or the failure report
        end = order.index("output") if write_parquet else order.index(("failed", "failed"))
        assert order.index("executed.ipynb") < end

    def test_an_oversized_executed_notebook_is_not_sent(self, mocker, tmp_path):
        self._setup_happy(mocker, tmp_path)
        mocker.patch.object(sr.Config, "EXECUTED_NOTEBOOK_MAX_BYTES", 4)
        original_mkdtemp = tempfile.mkdtemp

        def with_notebook(*args, **kwargs):
            run_dir = original_mkdtemp(*args, **kwargs)
            with open(os.path.join(run_dir, "executed.ipynb"), "w") as handle:
                handle.write('{"cells": []}')
            return run_dir

        mocker.patch("tempfile.mkdtemp", side_effect=with_notebook)
        kept = mocker.patch.object(sr, "upload_executed_notebook")
        self._run(_base_metadata())
        kept.assert_not_called()

    def test_unavailable_environment_image_is_an_infrastructure_failure(self, mocker, tmp_path):
        mock_report = self._setup_happy(mocker, tmp_path)
        mocker.patch.object(
            sr, "ensure_environment_image", side_effect=sr.EnvironmentImageError("pull failed")
        )
        result = self._run(_base_metadata())
        assert result is None
        failed = self._reports_with_status(mock_report, "failed")
        assert failed and failed[-1]["detailed_status"] == "failed_infra"
        assert "environment image is not available: pull failed" in failed[-1]["logs"]
        sr.run_sandbox.assert_not_called()


class TestFileModeRunner:
    """File submissions are scored on the server; one sent to a worker is a misroute."""

    def _setup(self, mocker):
        self.sandbox = mocker.patch.object(sr, "run_sandbox")
        self.docker = mocker.patch.object(sr, "check_docker_available")
        self.upload = mocker.patch.object(sr, "upload_submission_output")
        self.get = mocker.patch("utils.worker_utils.requests.get")
        return mocker.patch.object(sr, "report_status_to_server", return_value=True)

    def _assert_nothing_ran(self):
        self.sandbox.assert_not_called()
        self.docker.assert_not_called()
        self.upload.assert_not_called()
        self.get.assert_not_called()

    def test_a_file_task_with_code_on_a_worker_is_a_platform_failure(self, mocker):
        report = self._setup(mocker)
        metadata = _base_metadata(evaluation_mode="file")
        assert sr.run_notebook_submission(None, "sub_file_1", metadata) is None
        self._assert_nothing_ran()
        final = report.call_args_list[-1].kwargs
        assert (final["status"], final["detailed_status"]) == ("failed", sr.INFRA_FAILURE)
        assert final["failure_code"] is None

    def test_a_file_task_without_code_on_a_worker_runs_nothing(self, mocker):
        report = self._setup(mocker)
        # A file row has no notebook code, so its run content holds none
        metadata = _base_metadata(evaluation_mode="file", user_code=None)
        result = sr.run_notebook_submission(None, "sub_file_2", metadata)
        assert result == "Submission has no code cells to execute."
        self._assert_nothing_ran()
        # The claimed run ends now as a platform failure instead of waiting for the watchdog
        final = report.call_args.kwargs
        assert (final["status"], final["detailed_status"]) == ("failed", sr.INFRA_FAILURE)
