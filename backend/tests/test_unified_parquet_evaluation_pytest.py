"""Tests for the unified Parquet evaluation."""

import io
import json
import os
import sys
import tempfile
import time
from datetime import timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from tests.helpers.environment import TEST_ENVIRONMENT_IMAGE
from tests.helpers.worker_server import WorkerServer
from utils.dates import utcnow

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from config import Config
from models import Challenge, Environment, Submission, Task, User, db
from services.evaluation import EvaluationError, evaluate_predictions, validate_parquet_schema
from services.notebook_mode import ExecutionEnvironment
from utils.auth_utils import generate_token


class TestUnifiedParquetEvaluation:
    @pytest.fixture(autouse=True)
    def setup(self, db_session, app_ctx, app, monkeypatch, tmp_path):
        self.app = app
        # Runs go through the worker routes, as on a deployed worker
        WorkerServer(app, monkeypatch)
        monkeypatch.setattr(Config, "TASK_CACHE_DIR", str(tmp_path / "task-cache"))
        self.app.config["TESTING"] = True
        self.app.config["UPLOAD_FOLDER"] = tempfile.mkdtemp()
        self.client = self.app.test_client()
        self.seed_basic_data()
        self.temp_test_dir = tempfile.mkdtemp()
        self._upload_dir = self.app.config["UPLOAD_FOLDER"]
        self._temp_test_dir = self.temp_test_dir

    def seed_basic_data(self):
        self.admin = User(
            username="test_admin",
            password_hash="pbkdf2:sha256:...",
            role="admin",
            alias_id="Admin-001",
        )
        db.session.add(self.admin)

        self.challenge = Challenge(
            title="IMDB Sentiment Classification",
            description="Predict sentiment of reviews.",
            max_eval_requests=5,
            start_time=utcnow() - timedelta(hours=2),
            end_time=utcnow() + timedelta(hours=2),
            is_frozen=False,
        )
        db.session.add(self.challenge)
        db.session.commit()
        # A run gets its environment's compute; a run without one fails as a platform error
        db.session.add(Environment(challenge_id=self.challenge.id, cpu_cores=1, memory_gib=4))
        db.session.commit()

        self.competitor = User(
            username="test_comp",
            password_hash="pbkdf2:sha256:...",
            role="competitor",
            alias_id="Stellar-Voyager-101",
            challenge_id=self.challenge.id,
        )
        db.session.add(self.competitor)
        db.session.commit()

        self.admin_token = generate_token(self.admin.id, self.admin.role)
        self.competitor_token = generate_token(self.competitor.id, self.competitor.role)

    def get_auth_header(self, token):
        return {"Authorization": f"Bearer {token}"}

    def get_default_task_data(self):
        return {
            "title": "Unified Task 1",
            "description": "Modality test",
            "metrics_config": json.dumps(
                {
                    "accuracy": {"weight": 0.5, "higher_is_better": True},
                    "f1_macro": {"weight": 0.5, "higher_is_better": True},
                }
            ),
            "baseline_notebook": (io.BytesIO(b"# Baseline"), "baseline.ipynb"),
            "solution_notebook": (io.BytesIO(b"# Solution"), "solution.ipynb"),
        }

    def test_a_run_copies_only_public_files_into_the_sandbox(self):
        task = Task(challenge_id=self.challenge.id, title="Local Task")
        db.session.add(task)
        db.session.commit()
        task_dir = os.path.join(self._upload_dir, f"task_{task.id}")
        os.makedirs(task_dir, exist_ok=True)
        entries = []
        for name, visibility in (
            ("train.csv", "public"),
            ("answers.csv", "hidden"),
            ("baseline_submission.parquet", None),
            ("labels.parquet", None),
        ):
            with open(os.path.join(task_dir, name), "wb") as handle:
                handle.write(b"x")
            entries.append({"filename": name, "saved_name": name, "visibility": visibility})
        task.files = json.dumps(entries)
        sub = Submission(
            user_id=self.competitor.id,
            challenge_id=self.challenge.id,
            task_id=task.id,
            status="queued",
            celery_task_id="attempt-public-files",
        )
        sub.code_cells = json.dumps(["print(1)"])
        db.session.add(sub)
        db.session.commit()
        seen = []

        def sandbox(*_args, **kwargs):
            folder = os.path.basename(kwargs["working_dir"])
            run_dir = os.path.dirname(kwargs["seed_dir"])
            seen.append(sorted(os.listdir(os.path.join(kwargs["seed_dir"], folder))))
            seen.append(sorted(os.listdir(os.path.join(run_dir, "competition", folder))))
            return (0, "", "", False)

        with (
            patch(
                "tasks.task_modules.submission_runner.check_docker_available",
                return_value=True,
            ),
            patch("tasks.task_modules.submission_runner._get_client", return_value=MagicMock()),
            patch(
                "tasks.task_modules.submission_runner.ensure_environment_image",
                return_value=TEST_ENVIRONMENT_IMAGE,
            ),
            patch("tasks.task_modules.submission_runner.note_use"),
            patch("tasks.task_modules.submission_runner.run_sandbox", side_effect=sandbox),
        ):
            self._dispatch(sub)
        # The writable task folder and the read-only /competition copy hold public files only
        assert seen == [["solution.ipynb", "train.csv"], ["train.csv"]]

    def _dispatch(self, sub):
        from tasks import execute_submission

        # The compute of the seeded environment, as dispatch sends it
        execution = ExecutionEnvironment(
            TEST_ENVIRONMENT_IMAGE, cpu_cores=1, memory_gib=4, gpu_type=None
        )
        metadata = WorkerServer.metadata(sub, execution)
        return execute_submission.apply(args=[sub.id, metadata], task_id=sub.celery_task_id).get()

    def _execute(self, sub, frame):
        """Run a submission's notebook on a worker; its sandbox writes *frame* as its Parquet."""

        def sandbox(*_args, **kwargs):
            run_dir = os.path.dirname(kwargs["seed_dir"])
            frame.to_parquet(os.path.join(run_dir, "submission.parquet"))
            return (0, "", "", False)

        with (
            patch(
                "tasks.task_modules.submission_runner.check_docker_available",
                return_value=True,
            ),
            patch("tasks.task_modules.submission_runner._get_client", return_value=MagicMock()),
            patch(
                "tasks.task_modules.submission_runner.ensure_environment_image",
                return_value=TEST_ENVIRONMENT_IMAGE,
            ),
            patch("tasks.task_modules.submission_runner.note_use"),
            patch("tasks.task_modules.submission_runner.run_sandbox", side_effect=sandbox),
            patch("tasks.score_submission.apply_async") as score_job,
        ):
            result = self._dispatch(sub)
        db.session.expire_all()
        return result, score_job, db.session.get(Submission, sub.id)

    def _labelled_task(self, **fields):
        task = Task(challenge_id=self.challenge.id, title="Class Task", **fields)
        db.session.add(task)
        db.session.commit()
        task_dir = os.path.join(self._upload_dir, f"task_{task.id}")
        os.makedirs(task_dir, exist_ok=True)
        df_labels = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 1, 0, 1]})
        df_labels.to_parquet(os.path.join(task_dir, "labels.parquet"))
        task.files = json.dumps(
            [{"filename": "labels.parquet", "saved_name": "labels.parquet", "size_bytes": 1000}]
        )
        db.session.commit()
        return task

    def _queued(self, task, attempt):
        sub = Submission(
            user_id=self.competitor.id,
            challenge_id=self.challenge.id,
            task_id=task.id,
            status="queued",
            celery_task_id=attempt,
        )
        sub.code_cells = json.dumps(["# Write output\nprint('Done!')"])
        db.session.add(sub)
        db.session.commit()
        return sub

    def test_celery_execute_submission_unified_parquet(self):
        from services.scoring import run_score_step

        task = self._labelled_task(
            id="00000000-0000-0000-0000-00003ade68b1",
            metrics_config=json.dumps({"accuracy": {"weight": 1.0, "higher_is_better": True}}),
            public_eval_percentage=50,
        )
        sub = self._queued(task, "execute-attempt-1")
        frame = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 1, 0, 0]})
        res, score_job, sub = self._execute(sub, frame)
        assert "evaluated with status evaluating" in res
        # The worker part ends with the Parquet stored on the server and a score job sent
        assert (sub.status, sub.detailed_status, sub.queue_name) == (
            "running",
            "evaluating",
            "score",
        )
        assert sub.celery_task_id.startswith("score_")
        assert os.path.isfile(sub.artifact_path)
        assert sub.public_score is None
        score_job.assert_called_once()
        assert score_job.call_args.kwargs["task_id"] == sub.celery_task_id

        with patch("config.Config.EVALUATION_SPLIT_SECRET", "lavbench-test-split"):
            assert run_score_step(sub.id, sub.celery_task_id) == "completed"
        db.session.expire_all()
        sub = db.session.get(Submission, sub.id)
        assert sub.status == "completed"
        assert sub.public_score == pytest.approx(0.5)
        assert sub.private_score == pytest.approx(1.0)
        assert sub.metrics_payload_public == {"accuracy": 0.5}
        assert sub.metrics_payload_private == {"accuracy": 1.0}

        broken = self._queued(task, "execute-attempt-2")
        _res, _job, broken = self._execute(
            broken, pd.DataFrame({"not_id": [1, 2], "value": [0, 1]})
        )
        assert run_score_step(broken.id, broken.celery_task_id) == "failed"
        db.session.expire_all()
        broken = db.session.get(Submission, broken.id)
        assert (broken.status, broken.failure_code) == ("failed", "invalid_output")
        assert "cannot be scored" in broken.logs

    def test_a_file_task_sent_to_the_executor_is_a_platform_failure(self):
        task = self._labelled_task(evaluation_mode="file")
        sub = self._queued(task, "execute-attempt-3")
        res, score_job, sub = self._execute(sub, pd.DataFrame({"id": [1], "label": [0]}))
        assert res is None
        assert (sub.status, sub.detailed_status) == ("failed", "failed_infra")
        assert "scored on the server" in sub.logs
        score_job.assert_not_called()


class TestEvalPredictionsAllMetricPaths:
    """
    Comprehensive tests hitting every metric branch inside evaluate_predictions
    to maximise code coverage of evaluation_engine.py.
    """

    def _df(self, ids, labels, preds):
        return (
            pd.DataFrame({"id": ids, "label": labels}),
            pd.DataFrame({"id": ids, "prediction": preds}),
        )

    # ── Classification ────────────────────────────────────────────────────────

    def test_accuracy_balanced_option(self):
        df_l, df_s = self._df([1, 2, 3, 4], [0, 1, 0, 1], [0, 1, 0, 0])
        res = evaluate_predictions(
            df_s, df_l, {"accuracy": {"weight": 1.0, "options": {"balanced": "true"}}}
        )
        assert "accuracy" in res
        assert 0.0 <= res["accuracy"] <= 1.0

    def test_accuracy_invalid_inputs_fail_closed(self):
        """Reject incompatible target shapes for accuracy."""
        df_l = pd.DataFrame({"id": [1, 2], "label": [0, 1]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [[0], [1]]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"accuracy": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_precision_metric(self):
        df_l, df_s = self._df([1, 2, 3, 4], [0, 1, 0, 1], [0, 1, 0, 1])
        res = evaluate_predictions(df_s, df_l, {"precision": {"weight": 1.0}})
        assert "precision" in res

    def test_recall_classification_metric(self):
        df_l, df_s = self._df([1, 2, 3, 4], [0, 1, 0, 1], [0, 1, 0, 1])
        res = evaluate_predictions(df_s, df_l, {"recall": {"weight": 1.0}})
        assert "recall" in res

    def test_cohen_kappa_metric(self):
        df_l, df_s = self._df([1, 2, 3, 4], [0, 1, 0, 1], [0, 1, 0, 0])
        res = evaluate_predictions(df_s, df_l, {"cohen_kappa": {"weight": 1.0}})
        assert "cohen_kappa" in res

    def test_matthews_corrcoef_metric(self):
        df_l, df_s = self._df([1, 2, 3, 4], [0, 1, 0, 1], [0, 1, 0, 0])
        res = evaluate_predictions(df_s, df_l, {"matthews_corrcoef": {"weight": 1.0}})
        assert "matthews_corrcoef" in res

    # ── Probabilistic ─────────────────────────────────────────────────────────

    def test_auc_roc_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 1, 0, 1]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [0.1, 0.9, 0.2, 0.8]})
        res = evaluate_predictions(df_s, df_l, {"auc_roc": {"weight": 1.0}})
        assert "auc_roc" in res
        assert res["auc_roc"] > 0.5

    def test_auc_roc_bad_input_fails_closed(self):
        """Reject multiclass labels paired with one-dimensional probability scores."""
        df_l = pd.DataFrame({"id": [1, 2, 3], "label": [0, 1, 2]})
        df_s = pd.DataFrame({"id": [1, 2, 3], "prediction": [0.1, 0.5, 0.9]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"auc_roc": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_logloss_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 1, 0, 1]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [0.1, 0.9, 0.2, 0.8]})
        res = evaluate_predictions(df_s, df_l, {"logloss": {"weight": 1.0}})
        assert "logloss" in res
        assert res["logloss"] < 5.0

    def test_logloss_invalid_input_fails_closed(self):
        """Reject non-numeric predictions for log loss."""
        df_l = pd.DataFrame({"id": [1, 2], "label": [0, 1]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["a", "b"]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"logloss": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_brier_score_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 1, 0, 1]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [0.1, 0.9, 0.2, 0.8]})
        res = evaluate_predictions(df_s, df_l, {"brier_score": {"weight": 1.0}})
        assert "brier_score" in res
        assert 0.0 <= res["brier_score"] <= 1.0

    def test_brier_score_invalid_fails_closed(self):
        """Reject non-numeric predictions for the Brier score."""
        df_l = pd.DataFrame({"id": [1, 2], "label": ["x", "y"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["a", "b"]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"brier_score": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    # ── Regression ────────────────────────────────────────────────────────────

    def test_rmse_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [1.0, 2.0, 3.0, 4.0]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [1.1, 1.9, 3.1, 3.9]})
        res = evaluate_predictions(df_s, df_l, {"rmse": {"weight": 1.0}})
        assert "rmse" in res
        assert res["rmse"] < 0.5

    def test_mse_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [1.0, 2.0, 3.0, 4.0]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [1.1, 1.9, 3.1, 3.9]})
        res = evaluate_predictions(df_s, df_l, {"mse": {"weight": 1.0}})
        assert "mse" in res

    def test_mae_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [1.0, 2.0, 3.0, 4.0]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [1.1, 1.9, 3.1, 3.9]})
        res = evaluate_predictions(df_s, df_l, {"mae": {"weight": 1.0}})
        assert "mae" in res

    def test_r_squared_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [1.0, 2.0, 3.0, 4.0]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [1.1, 1.9, 3.1, 3.9]})
        res = evaluate_predictions(df_s, df_l, {"r_squared": {"weight": 1.0}})
        assert "r_squared" in res
        assert res["r_squared"] > 0.9

    def test_mape_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [1.0, 2.0, 3.0, 4.0]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [1.1, 1.9, 3.1, 3.9]})
        res = evaluate_predictions(df_s, df_l, {"mape": {"weight": 1.0}})
        assert "mape" in res

    def test_median_ae_metric(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [1.0, 2.0, 3.0, 4.0]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [1.1, 1.9, 3.1, 3.9]})
        res = evaluate_predictions(df_s, df_l, {"median_ae": {"weight": 1.0}})
        assert "median_ae" in res

    def test_rmse_with_shape_option(self):
        """Cover the shape-based RMSE code path."""
        df_l = pd.DataFrame({"id": [1, 2], "label": [[0.0, 1.0, 2.0, 3.0], [4.0, 5.0, 6.0, 7.0]]})
        df_s = pd.DataFrame(
            {"id": [1, 2], "prediction": [[0.1, 1.1, 2.1, 3.1], [4.1, 5.1, 6.1, 7.1]]}
        )
        res = evaluate_predictions(
            df_s, df_l, {"rmse": {"weight": 1.0, "options": {"shape": "2,2"}}}
        )
        assert "rmse" in res

    def test_mse_with_shape_option(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": [[0.0, 1.0, 2.0, 3.0], [4.0, 5.0, 6.0, 7.0]]})
        df_s = pd.DataFrame(
            {"id": [1, 2], "prediction": [[0.1, 1.1, 2.1, 3.1], [4.1, 5.1, 6.1, 7.1]]}
        )
        res = evaluate_predictions(
            df_s, df_l, {"mse": {"weight": 1.0, "options": {"shape": "2,2"}}}
        )
        assert "mse" in res

    def test_mae_with_shape_option(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": [[0.0, 1.0, 2.0, 3.0], [4.0, 5.0, 6.0, 7.0]]})
        df_s = pd.DataFrame(
            {"id": [1, 2], "prediction": [[0.1, 1.1, 2.1, 3.1], [4.1, 5.1, 6.1, 7.1]]}
        )
        res = evaluate_predictions(
            df_s, df_l, {"mae": {"weight": 1.0, "options": {"shape": "2,2"}}}
        )
        assert "mae" in res

    def test_rmse_with_invalid_shape_fails_closed(self):
        """Reject an impossible reshape rather than assigning a fallback score."""
        df_l = pd.DataFrame({"id": [1, 2], "label": [[0.0, 1.0], [2.0, 3.0]]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [[0.1, 1.1], [2.1, 3.1]]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(
                df_s, df_l, {"rmse": {"weight": 1.0, "options": {"shape": "9999,9999"}}}
            )
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_regression_string_inputs_fail_closed(self):
        """Reject string inputs passed to MSE."""
        df_l = pd.DataFrame({"id": [1, 2], "label": ["cat", "dog"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["cat", "mouse"]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"mse": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_r_squared_invalid_inputs_fail_closed(self):
        """Reject non-numeric inputs to R-squared."""
        df_l = pd.DataFrame({"id": [1, 2], "label": ["a", "b"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["a", "c"]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"r_squared": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_mape_invalid_inputs_fail_closed(self):
        """Reject non-numeric MAPE inputs."""
        df_l = pd.DataFrame({"id": [1, 2], "label": ["x", "y"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["x", "y"]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"mape": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_median_ae_invalid_inputs_fail_closed(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": ["x", "y"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["a", "b"]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"median_ae": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_empty_prediction_bytes_regression_fails_closed(self):
        """Empty byte-array predictions must fail rather than receive a score."""
        data = np.array([10, 20, 30, 40], dtype=np.uint8).tobytes()
        df_l = pd.DataFrame({"id": [1], "label": [data]})
        df_s = pd.DataFrame({"id": [1], "prediction": [b""]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"mse": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_partial_empty_prediction_bytes_regression(self):
        """Reject a byte submission that omits any selected prediction."""
        d1 = np.array([10, 20, 30, 40], dtype=np.uint8).tobytes()
        d2 = np.array([10, 20, 30, 44], dtype=np.uint8).tobytes()
        df_l = pd.DataFrame({"id": [1, 2], "label": [d1, d1]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [b"", d2]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_s, df_l, {"mse": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    # ── NER / Tagging (seqeval fallback) ────────────────────────────────────

    def test_seqeval_f1_with_nested_lists(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": [["B-PER", "O"], ["O", "B-ORG"]]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [["B-PER", "O"], ["O", "B-LOC"]]})
        res = evaluate_predictions(df_s, df_l, {"seqeval_f1": {"weight": 1.0}})
        assert "seqeval_f1" in res

    def test_seqeval_precision_with_nested_lists(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": [["B-PER", "O"], ["O", "B-ORG"]]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [["B-PER", "O"], ["O", "B-ORG"]]})
        res = evaluate_predictions(df_s, df_l, {"seqeval_precision": {"weight": 1.0}})
        assert "seqeval_precision" in res

    def test_seqeval_recall_with_nested_lists(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": [["B-PER", "O"], ["O", "B-ORG"]]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [["B-PER", "O"], ["O", "B-ORG"]]})
        res = evaluate_predictions(df_s, df_l, {"seqeval_recall": {"weight": 1.0}})
        assert "seqeval_recall" in res

    def test_seqeval_f1_empty_sequences_returns_zero(self):
        """Empty sequence lists → min_len == 0 → val = 0.0."""
        df_l = pd.DataFrame({"id": [1], "label": [[]]})
        df_s = pd.DataFrame({"id": [1], "prediction": [[]]})
        res = evaluate_predictions(df_s, df_l, {"seqeval_f1": {"weight": 1.0}})
        assert res["seqeval_f1"] == 0.0

    def test_seqeval_flat_scalars_are_wrapped(self):
        """Non-list scalars should be wrapped as [x] and still work."""
        df_l = pd.DataFrame({"id": [1, 2], "label": ["B-PER", "O"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["B-PER", "O"]})
        res = evaluate_predictions(df_s, df_l, {"seqeval_f1": {"weight": 1.0}})
        assert "seqeval_f1" in res

    # ── Generative NLP ────────────────────────────────────────────────────────

    def test_bleu_metric(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": ["the cat sat on the mat", "hello world"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["the cat sat on the mat", "hello earth"]})
        res = evaluate_predictions(df_s, df_l, {"bleu": {"weight": 1.0}})
        assert "bleu" in res
        assert 0.0 <= res["bleu"] <= 1.0

    def test_rouge_metric(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": ["the cat sat on the mat", "hello world"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["the cat sat on the mat", "hello world"]})
        res = evaluate_predictions(df_s, df_l, {"rouge": {"weight": 1.0}})
        assert "rouge" in res

    def test_rouge_l_metric(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": ["the cat sat on the mat", "hello world"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["the cat sat on the mat", "hello earth"]})
        res = evaluate_predictions(df_s, df_l, {"rouge_l": {"weight": 1.0}})
        assert "rouge_l" in res

    def test_meteor_metric(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": ["the cat sat on the mat", "hello world"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["the cat sat on the mat", "hello earth"]})
        res = evaluate_predictions(df_s, df_l, {"meteor": {"weight": 1.0}})
        assert "meteor" in res

    def test_chrf_metric(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": ["hello world", "foo bar"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["hello world", "foo baz"]})
        res = evaluate_predictions(df_s, df_l, {"chrf": {"weight": 1.0}})
        assert "chrf" in res

    def test_wer_metric(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": ["hello world", "foo bar"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["hello world", "foo baz"]})
        res = evaluate_predictions(df_s, df_l, {"wer": {"weight": 1.0}})
        assert res["wer"] == 0.25

    # ── QA Extractive ─────────────────────────────────────────────────────────

    def test_exact_match_partial(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": ["Paris", "London"]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": ["Paris", "Berlin"]})
        res = evaluate_predictions(df_s, df_l, {"exact_match": {"weight": 1.0}})
        assert res["exact_match"] == pytest.approx(0.5)

    def test_exact_match_case_insensitive(self):
        df_l = pd.DataFrame({"id": [1], "label": ["PARIS"]})
        df_s = pd.DataFrame({"id": [1], "prediction": ["paris"]})
        res = evaluate_predictions(df_s, df_l, {"exact_match": {"weight": 1.0}})
        assert res["exact_match"] == pytest.approx(1.0)

    def test_exact_match_empty_strings(self):
        df_l = pd.DataFrame({"id": [1], "label": [""]})
        df_s = pd.DataFrame({"id": [1], "prediction": [""]})
        res = evaluate_predictions(df_s, df_l, {"exact_match": {"weight": 1.0}})
        assert res["exact_match"] == pytest.approx(1.0)

    # ── CV Object Detection ────────────────────────────────────────────────────

    def _boxes(self):
        return [
            {
                "label": "cat",
                "x_min": 0.1,
                "y_min": 0.1,
                "x_max": 0.3,
                "y_max": 0.3,
                "score": 1.0,
            }
        ]

    def test_map_50_perfect_detection(self):
        boxes = self._boxes()
        df_l = pd.DataFrame({"id": [1, 2], "label": [boxes, boxes]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [boxes, boxes]})
        res = evaluate_predictions(df_s, df_l, {"map_50": {"weight": 1.0}})
        assert "map_50" in res
        assert res["map_50"] >= 0.0

    def test_map_75_metric(self):
        boxes = self._boxes()
        df_l = pd.DataFrame({"id": [1], "label": [boxes]})
        df_s = pd.DataFrame({"id": [1], "prediction": [boxes]})
        res = evaluate_predictions(df_s, df_l, {"map_75": {"weight": 1.0}})
        assert "map_75" in res

    def test_map_50_95_metric(self):
        boxes = self._boxes()
        df_l = pd.DataFrame({"id": [1], "label": [boxes]})
        df_s = pd.DataFrame({"id": [1], "prediction": [boxes]})
        res = evaluate_predictions(df_s, df_l, {"map_50_95": {"weight": 1.0}})
        assert "map_50_95" in res

    def test_recall_with_box_dict_inputs_dispatches_to_detection(self):
        """After the fix, list-of-dict inputs correctly reach the box-recall branch
        and return 1.0 when prediction boxes match ground-truth boxes."""
        boxes = [{"label": "cat", "x_min": 0.1, "y_min": 0.1, "x_max": 0.3, "y_max": 0.3}]
        df_l = pd.DataFrame({"id": [1], "label": [boxes]})
        df_s = pd.DataFrame({"id": [1], "prediction": [boxes]})
        res = evaluate_predictions(df_s, df_l, {"recall": {"weight": 1.0}})
        assert "recall" in res
        # Box recall: perfect match at IoU>=0.5 → 1.0
        assert res["recall"] == pytest.approx(1.0)

    def test_recall_with_empty_ground_truth_list_is_perfect(self):
        """Box recall: empty ground truth → recall 1.0 (nothing to miss)."""
        df_l = pd.DataFrame({"id": [1], "label": [[]]})
        df_s = pd.DataFrame({"id": [1], "prediction": [[]]})
        res = evaluate_predictions(df_s, df_l, {"recall": {"weight": 1.0}})
        assert res["recall"] == pytest.approx(1.0)

    def test_recall_with_no_predictions_is_zero(self):
        """Box recall: non-empty ground truth, empty predictions → recall 0.0."""
        boxes = [{"label": "cat", "x_min": 0.1, "y_min": 0.1, "x_max": 0.3, "y_max": 0.3}]
        df_l = pd.DataFrame({"id": [1], "label": [boxes]})
        df_s = pd.DataFrame({"id": [1], "prediction": [[]]})
        res = evaluate_predictions(df_s, df_l, {"recall": {"weight": 1.0}})
        assert res["recall"] == pytest.approx(0.0)

    # ── CV Segmentation ────────────────────────────────────────────────────────

    def test_mean_iou_perfect(self):
        mask = bytes([0, 255, 0, 255])
        df_l = pd.DataFrame({"id": [1, 2], "label": [mask, mask]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [mask, mask]})
        res = evaluate_predictions(df_s, df_l, {"mean_iou": {"weight": 1.0}})
        assert res["mean_iou"] == pytest.approx(1.0)

    def test_mean_iou_empty_mask(self):
        df_l = pd.DataFrame({"id": [1], "label": [b""]})
        df_s = pd.DataFrame({"id": [1], "prediction": [b""]})
        res = evaluate_predictions(df_s, df_l, {"mean_iou": {"weight": 1.0}})
        assert res["mean_iou"] == pytest.approx(0.0)

    def test_dice_perfect(self):
        mask = bytes([0, 255, 0, 255])
        df_l = pd.DataFrame({"id": [1], "label": [mask]})
        df_s = pd.DataFrame({"id": [1], "prediction": [mask]})
        res = evaluate_predictions(df_s, df_l, {"dice": {"weight": 1.0}})
        assert res["dice"] == pytest.approx(1.0)

    def test_dice_empty_mask(self):
        df_l = pd.DataFrame({"id": [1], "label": [b""]})
        df_s = pd.DataFrame({"id": [1], "prediction": [b""]})
        res = evaluate_predictions(df_s, df_l, {"dice": {"weight": 1.0}})
        assert res["dice"] == pytest.approx(0.0)

    def test_pixel_accuracy_perfect(self):
        mask = bytes([0, 255, 0, 255])
        df_l = pd.DataFrame({"id": [1], "label": [mask]})
        df_s = pd.DataFrame({"id": [1], "prediction": [mask]})
        res = evaluate_predictions(df_s, df_l, {"pixel_accuracy": {"weight": 1.0}})
        assert res["pixel_accuracy"] == pytest.approx(1.0)

    def test_pixel_accuracy_empty_returns_zero(self):
        df_l = pd.DataFrame({"id": [1], "label": [b""]})
        df_s = pd.DataFrame({"id": [1], "prediction": [b""]})
        res = evaluate_predictions(df_s, df_l, {"pixel_accuracy": {"weight": 1.0}})
        assert res["pixel_accuracy"] == pytest.approx(0.0)

    def _make_png_mask(self, width: int, height: int, pixel_value: int) -> bytes:
        """Create a small PNG image with uniform pixel value."""
        from PIL import Image

        img = Image.new("L", (width, height), pixel_value)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def test_decode_mask_rejects_oversized_image(self):
        """masks exceeding per-axis/pixel caps must be rejected rather
        than decoded (which would risk a decompression-bomb allocation)."""
        from services.evaluation import (
            MAX_MASK_IMAGE_DIM,
            decode_mask_bytes,
        )

        assert MAX_MASK_IMAGE_DIM < 5_000_000  # Sanity: cap is tight
        oversized = self._make_png_mask(128, 128, 1)
        # A 128x128 image is fine; only assert dimension logic via a cap that
        # is provably below the fixture dimensions
        # Patch the metrics module directly — the package re-export is by-value
        import services.evaluation.metrics as eval_metrics

        saved_pixels = eval_metrics.MAX_MASK_IMAGE_PIXELS
        saved_dim = eval_metrics.MAX_MASK_IMAGE_DIM
        try:
            eval_metrics.MAX_MASK_IMAGE_PIXELS = 100  # Below 128*128
            assert decode_mask_bytes(oversized).size == 0
            eval_metrics.MAX_MASK_IMAGE_PIXELS = saved_pixels
            eval_metrics.MAX_MASK_IMAGE_DIM = 16  # Below 128
            assert decode_mask_bytes(oversized).size == 0
        finally:
            eval_metrics.MAX_MASK_IMAGE_PIXELS = saved_pixels
            eval_metrics.MAX_MASK_IMAGE_DIM = saved_dim
        # Normal decode still works under default caps
        restored = decode_mask_bytes(oversized)
        assert restored.size == 128 * 128

    def test_mean_iou_with_compressed_png(self):
        """mean_iou must decode compressed PNG masks correctly."""
        png_white = self._make_png_mask(4, 4, 255)
        png_black = self._make_png_mask(4, 4, 0)
        df_l = pd.DataFrame({"id": [1, 2], "label": [png_white, png_white]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [png_white, png_black]})
        res = evaluate_predictions(df_s, df_l, {"mean_iou": {"weight": 1.0}})
        assert res["mean_iou"] == pytest.approx(0.5, abs=1e-2)

    def test_dice_with_compressed_png(self):
        """dice must decode compressed PNG masks correctly."""
        png_white = self._make_png_mask(4, 4, 255)
        df_l = pd.DataFrame({"id": [1], "label": [png_white]})
        df_s = pd.DataFrame({"id": [1], "prediction": [png_white]})
        res = evaluate_predictions(df_s, df_l, {"dice": {"weight": 1.0}})
        assert res["dice"] == pytest.approx(1.0)

    # ── Keypoints ──────────────────────────────────────────────────────────────

    def test_oks_perfect_keypoints(self):
        kps = [[0.5, 0.5], [0.3, 0.3]]
        df_l = pd.DataFrame({"id": [1, 2], "label": [kps, kps]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [kps, kps]})
        res = evaluate_predictions(df_s, df_l, {"oks": {"weight": 1.0}})
        assert "oks" in res
        assert res["oks"] == pytest.approx(1.0)

    def test_oks_mismatched_keypoint_count(self):
        """Keypoint count mismatch → 0.0 per sample."""
        kps_true = [[0.5, 0.5], [0.3, 0.3]]
        kps_pred = [[0.5, 0.5]]
        df_l = pd.DataFrame({"id": [1], "label": [kps_true]})
        df_s = pd.DataFrame({"id": [1], "prediction": [kps_pred]})
        res = evaluate_predictions(df_s, df_l, {"oks": {"weight": 1.0}})
        assert res["oks"] == pytest.approx(0.0)

    def test_pck_perfect_keypoints(self):
        kps = [[0.5, 0.5], [0.3, 0.3]]
        df_l = pd.DataFrame({"id": [1], "label": [kps]})
        df_s = pd.DataFrame({"id": [1], "prediction": [kps]})
        res = evaluate_predictions(df_s, df_l, {"pck": {"weight": 1.0}})
        assert res["pck"] == pytest.approx(1.0)

    def test_pck_custom_threshold(self):
        """Very tight threshold → distant keypoints fail."""
        kps_true = [[0.5, 0.5]]
        kps_pred = [[0.9, 0.9]]  # Far from true
        df_l = pd.DataFrame({"id": [1], "label": [kps_true]})
        df_s = pd.DataFrame({"id": [1], "prediction": [kps_pred]})
        res = evaluate_predictions(
            df_s, df_l, {"pck": {"weight": 1.0, "options": {"threshold": 0.001}}}
        )
        assert "pck" in res
        assert res["pck"] == pytest.approx(0.0)

    # ── Image Quality ──────────────────────────────────────────────────────────

    def test_psnr_identical_arrays(self):
        """Identical bytes → MSE == 0 → PSNR 100.0."""
        raw = bytes([100] * 16)
        df_l = pd.DataFrame({"id": [1], "label": [raw]})
        df_s = pd.DataFrame({"id": [1], "prediction": [raw]})
        res = evaluate_predictions(df_s, df_l, {"psnr": {"weight": 1.0}})
        assert "psnr" in res
        assert res["psnr"] == pytest.approx(100.0)

    def test_ssim_byte_arrays(self):
        """SSIM with raw bytes (PIL unavailable) uses NCC fallback."""
        raw = bytes([100] * 4)
        df_l = pd.DataFrame({"id": [1], "label": [raw]})
        df_s = pd.DataFrame({"id": [1], "prediction": [raw]})
        res = evaluate_predictions(df_s, df_l, {"ssim": {"weight": 1.0}})
        assert "ssim" in res

    # ── Audio Quality ──────────────────────────────────────────────────────────

    def test_snr_identical_signal(self):
        """Identical signal → noise power == 0 → SNR 100.0."""
        data = np.array([1000, 2000, 1000, 2000], dtype=np.int16).tobytes()
        df_l = pd.DataFrame({"id": [1], "label": [data]})
        df_s = pd.DataFrame({"id": [1], "prediction": [data]})
        res = evaluate_predictions(df_s, df_l, {"snr": {"weight": 1.0}})
        assert "snr" in res
        assert res["snr"] == pytest.approx(100.0)

    def test_snr_empty_signal_returns_zero(self):
        df_l = pd.DataFrame({"id": [1], "label": [b""]})
        df_s = pd.DataFrame({"id": [1], "prediction": [b""]})
        res = evaluate_predictions(df_s, df_l, {"snr": {"weight": 1.0}})
        assert res["snr"] == pytest.approx(0.0)

    def test_mel_lsd_identical_signal(self):
        data = np.array([1000, 2000, 1000, 2000], dtype=np.int16).tobytes()
        df_l = pd.DataFrame({"id": [1], "label": [data]})
        df_s = pd.DataFrame({"id": [1], "prediction": [data]})
        res = evaluate_predictions(df_s, df_l, {"mel_lsd": {"weight": 1.0}})
        assert "mel_lsd" in res

    def test_si_sdr_metric(self):
        """si_sdr uses true scale-invariant SDR."""
        data = np.array([1000, 2000, 1000, 2000], dtype=np.int16).tobytes()
        df_l = pd.DataFrame({"id": [1], "label": [data]})
        df_s = pd.DataFrame({"id": [1], "prediction": [data]})
        res = evaluate_predictions(df_s, df_l, {"si_sdr": {"weight": 1.0}})
        assert "si_sdr" in res
        assert res["si_sdr"] == pytest.approx(100.0)  # Identical -> no residual

    def test_si_sdr_scale_invariant(self):
        """A constant-scaled estimate is a perfect SI-SDR score."""
        data = np.array([1000, 2000, 1000, 2000], dtype=np.int16).tobytes()
        doubled = np.array([2000, 4000, 2000, 4000], dtype=np.int16).tobytes()
        df_l = pd.DataFrame({"id": [1], "label": [data]})
        df_s = pd.DataFrame({"id": [1], "prediction": [doubled]})
        res = evaluate_predictions(df_s, df_l, {"si_sdr": {"weight": 1.0}})
        assert res["si_sdr"] == pytest.approx(100.0)

    def test_si_sdr_imperfect_estimate_bounded(self):
        """A noisy estimate yields a finite, better-than-silence SI-SDR."""
        noise = np.random.default_rng(0).normal(scale=50, size=200)
        data = np.array([1000, 2000] * 100, dtype=np.int16)
        noisy = np.array(data, dtype=np.int64) + noise.astype(np.int64)
        df_l = pd.DataFrame({"id": [1], "label": [data.astype(np.int16).tobytes()]})
        df_s = pd.DataFrame({"id": [1], "prediction": [noisy.astype(np.int16).tobytes()]})
        res = evaluate_predictions(df_s, df_l, {"si_sdr": {"weight": 1.0}})
        assert 0.0 < res["si_sdr"] < 100.0

    # ── Clustering ─────────────────────────────────────────────────────────────

    def test_adjusted_rand_index_perfect(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4, 5, 6], "label": [0, 0, 1, 1, 2, 2]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4, 5, 6], "prediction": [0, 0, 1, 1, 2, 2]})
        res = evaluate_predictions(df_s, df_l, {"adjusted_rand_index": {"weight": 1.0}})
        assert res["adjusted_rand_index"] == pytest.approx(1.0)

    def test_clustering_inverted_labels_still_perfect_ari(self):
        """Cluster assignment is symmetric — inverted labels still yield ARI=1."""
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 0, 1, 1]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [1, 1, 0, 0]})
        res = evaluate_predictions(df_s, df_l, {"adjusted_rand_index": {"weight": 1.0}})
        assert res["adjusted_rand_index"] == pytest.approx(1.0)

    def test_normalized_mutual_info_perfect(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 0, 1, 1]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [0, 0, 1, 1]})
        res = evaluate_predictions(df_s, df_l, {"normalized_mutual_info": {"weight": 1.0}})
        assert res["normalized_mutual_info"] == pytest.approx(1.0)

    def test_adjusted_mutual_info_perfect(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 0, 1, 1]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [0, 0, 1, 1]})
        res = evaluate_predictions(df_s, df_l, {"adjusted_mutual_info": {"weight": 1.0}})
        assert res["adjusted_mutual_info"] == pytest.approx(1.0)

    def test_v_measure_perfect(self):
        df_l = pd.DataFrame({"id": [1, 2, 3, 4], "label": [0, 0, 1, 1]})
        df_s = pd.DataFrame({"id": [1, 2, 3, 4], "prediction": [0, 0, 1, 1]})
        res = evaluate_predictions(df_s, df_l, {"v_measure": {"weight": 1.0}})
        assert res["v_measure"] == pytest.approx(1.0)

    # ── Retrieval (query_id path) ─────────────────────────────────────────────

    def test_retrieval_ndcg_k_explicit_k(self):
        df_l = pd.DataFrame({"query_id": [1, 1, 2, 2], "doc_id": ["a", "b", "c", "d"]})
        df_s = pd.DataFrame(
            {
                "query_id": [1, 1, 2, 2],
                "doc_id": ["a", "b", "c", "d"],
                "score": [1.0, 0.8, 0.9, 0.7],
            }
        )
        res = evaluate_predictions(df_s, df_l, {"ndcg_k": {"weight": 1.0, "options": {"k": 5}}})
        assert "ndcg_k" in res
        assert res["ndcg_k"] == pytest.approx(1.0)

    def test_retrieval_recall_k_explicit_k(self):
        df_l = pd.DataFrame({"query_id": [1, 1], "doc_id": ["a", "b"]})
        df_s = pd.DataFrame({"query_id": [1, 1], "doc_id": ["a", "b"], "score": [1.0, 0.8]})
        res = evaluate_predictions(df_s, df_l, {"recall_k": {"weight": 1.0, "options": {"k": 5}}})
        assert "recall_k" in res
        assert res["recall_k"] == pytest.approx(1.0)

    def test_retrieval_mrr(self):
        df_l = pd.DataFrame({"query_id": [1, 1], "doc_id": ["a", "b"]})
        df_s = pd.DataFrame({"query_id": [1, 1], "doc_id": ["a", "b"], "score": [1.0, 0.8]})
        res = evaluate_predictions(df_s, df_l, {"mrr": {"weight": 1.0}})
        assert "mrr" in res
        assert res["mrr"] == pytest.approx(1.0)

    def test_retrieval_ndcg_k_parsed_from_metric_name(self):
        """ndcg_10 as metric name parses k=10 automatically."""
        df_l = pd.DataFrame({"query_id": [1], "doc_id": ["a"]})
        df_s = pd.DataFrame({"query_id": [1], "doc_id": ["a"], "score": [1.0]})
        res = evaluate_predictions(df_s, df_l, {"ndcg_10": {"weight": 1.0}})
        assert "ndcg_10" in res

    def test_retrieval_recall_k_parsed_from_metric_name(self):
        """recall_5 as metric name parses k=5 automatically."""
        df_l = pd.DataFrame({"query_id": [1], "doc_id": ["a"]})
        df_s = pd.DataFrame({"query_id": [1], "doc_id": ["a"], "score": [1.0]})
        res = evaluate_predictions(df_s, df_l, {"recall_5": {"weight": 1.0}})
        assert "recall_5" in res

    def test_retrieval_k_option_invalid_string_falls_back(self):
        """Non-integer k option string falls back to default k=10 gracefully."""
        df_l = pd.DataFrame({"query_id": [1], "doc_id": ["a"]})
        df_s = pd.DataFrame({"query_id": [1], "doc_id": ["a"], "score": [1.0]})
        res = evaluate_predictions(
            df_s, df_l, {"ndcg_k": {"weight": 1.0, "options": {"k": "not_a_number"}}}
        )
        assert "ndcg_k" in res

    # ── Custom column logic ────────────────────────────────────────────────────

    def test_custom_column_missing_from_submission_fails_closed(self):
        """Reject a configured metric column missing from the submission."""
        df_l = pd.DataFrame({"id": [1, 2], "target_col": [0, 1]})
        df_s = pd.DataFrame({"id": [1, 2], "other_col": [0, 1]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(
                df_s,
                df_l,
                {"accuracy": {"weight": 1.0, "options": {"column": "target_col"}}},
            )
        assert exc_info.value.code == "EVALUATION_MISSING_METRIC_COLUMN"

    def test_custom_column_missing_from_labels_fails_closed(self):
        """Reject a configured metric column missing from the labels."""
        df_l = pd.DataFrame({"id": [1, 2], "other_col": [0, 1]})
        df_s = pd.DataFrame({"id": [1, 2], "target_col": [0, 1]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(
                df_s,
                df_l,
                {"accuracy": {"weight": 1.0, "options": {"column": "target_col"}}},
            )
        assert exc_info.value.code == "EVALUATION_MISSING_METRIC_COLUMN"

    def test_custom_column_correctly_selected(self):
        df_l = pd.DataFrame({"id": [1, 2], "special_col": [0, 1]})
        df_s = pd.DataFrame({"id": [1, 2], "special_col": [0, 1]})
        res = evaluate_predictions(
            df_s,
            df_l,
            {"accuracy": {"weight": 1.0, "options": {"column": "special_col"}}},
        )
        assert res["accuracy"] == pytest.approx(1.0)

    # ── No-config path ─────────────────────────────────────────────────────────

    def test_no_config_defaults_to_accuracy(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": [0, 1]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [0, 1]})
        res = evaluate_predictions(df_s, df_l, None)
        assert "accuracy" in res
        assert res["accuracy"] == pytest.approx(1.0)

    def test_empty_dict_config_defaults_to_accuracy(self):
        df_l = pd.DataFrame({"id": [1, 2], "label": [0, 1]})
        df_s = pd.DataFrame({"id": [1, 2], "prediction": [0, 1]})
        res = evaluate_predictions(df_s, df_l, {})
        assert "accuracy" in res


class TestUnifiedParquetEvaluationExtensions(TestUnifiedParquetEvaluation):
    """
    Additional integration tests for evaluate_predictions and Task model helpers.
    Inherits the setup fixture from TestUnifiedParquetEvaluation so that
    self.challenge, self.app, etc. are available.
    """

    def test_multi_column_evaluation(self):
        df_labels = pd.DataFrame({"id": [1, 2], "label_1": [1.0, 2.0], "label_2": [3.0, 4.0]})
        df_sub = pd.DataFrame({"id": [1, 2], "label_1": [1.1, 1.9], "label_2": [3.2, 4.2]})

        metrics_cfg = {
            "mse": {
                "weight": 1.0,
                "options": {"column": "label_1", "multioutput": "raw_values"},
            },
            "mae": {"weight": 1.0, "options": {"column": "label_2"}},
        }

        res = evaluate_predictions(df_sub, df_labels, metrics_cfg)

        assert "mse" in res
        assert res["mse"] == pytest.approx(0.01)

        assert "mae" in res
        assert res["mae"] == pytest.approx(0.2)

    def test_empty_dataframe_returns_empty_dict(self):
        df_empty = pd.DataFrame(columns=["id", "label"])
        metrics_cfg = {"accuracy": {"weight": 1.0}}
        res = evaluate_predictions(df_empty, df_empty, metrics_cfg)
        assert res == {}

    def test_empty_labels_only_rejects_nonempty_submission(self):
        df_sub = pd.DataFrame({"id": [1], "label": [0]})
        df_labels = pd.DataFrame(columns=["id", "label"])
        metrics_cfg = {"accuracy": {"weight": 1.0}}
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_sub, df_labels, metrics_cfg)
        assert exc_info.value.code == "EVALUATION_ID_SET_MISMATCH"

    def test_column_auto_selection_prefers_prediction_label(self):
        df_labels = pd.DataFrame({"id": [1, 2], "label": [0, 1], "extra": [1, 2]})
        df_sub = pd.DataFrame({"id": [1, 2], "prediction": [1, 0], "extra": [3, 4]})
        metrics_cfg = {"accuracy": {"weight": 1.0}}
        res = evaluate_predictions(df_sub, df_labels, metrics_cfg)
        assert "accuracy" in res
        assert res["accuracy"] == pytest.approx(0.0)

    def test_column_falls_back_when_no_prediction_label(self):
        df_labels = pd.DataFrame({"id": [1, 2], "score": [0.0, 1.0]})
        df_sub = pd.DataFrame({"id": [1, 2], "score": [1.0, 0.0]})
        metrics_cfg = {"mse": {"weight": 1.0, "options": {"column": "score"}}}
        res = evaluate_predictions(df_sub, df_labels, metrics_cfg)
        assert "mse" in res


class TestMetricsCalculationEdgeCases:
    def test_validate_parquet_schema_missing_id(self):
        df = pd.DataFrame({"value": [1.0, 2.0]})
        is_valid, err = validate_parquet_schema(df)
        assert is_valid is False
        assert "missing required column: ['id']" in err

    def test_evaluate_predictions_alignment_mismatch(self):
        df_labels = pd.DataFrame({"id": [1, 2, 3], "label": [0, 1, 0]})
        df_sub = pd.DataFrame({"id": [1, 2], "prediction": [0, 1]})

        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_sub, df_labels, {"accuracy": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_ID_SET_MISMATCH"

    def test_evaluate_predictions_missing_columns(self):
        df_labels = pd.DataFrame({"id": [1, 2], "label": [0, 1]})
        df_sub = pd.DataFrame({"id": [1, 2]})

        with pytest.raises(ValueError) as exc_info:
            evaluate_predictions(df_sub, df_labels, {"accuracy": {"weight": 1.0}})
        assert "contains no prediction columns" in str(exc_info.value)

    def test_metrics_empty_nlp_inputs(self):
        from services.evaluation import compute_rouge, compute_wer

        assert compute_rouge("", "") == 0.0
        assert compute_rouge("hello", "") == 0.0
        assert compute_rouge("", "world") == 0.0

        assert compute_wer("", "") == 0.0
        assert compute_wer("hello", "") == 1.0
        assert compute_wer("", "world") == 1.0

    def test_evaluate_predictions_nan_inputs(self):
        df_labels = pd.DataFrame({"id": [1, 2], "label": [1.0, 2.0]})
        df_sub = pd.DataFrame({"id": [1, 2], "prediction": [np.nan, 2.0]})

        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_sub, df_labels, {"mse": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

    def test_evaluate_predictions_type_mismatch_resilience(self):
        # Classification metric receiving continuous values
        # (raises ValueError in sklearn f1_score with average='binary')

        df_labels = pd.DataFrame({"id": [1, 2], "label": [0.5, 1.5]})
        df_sub = pd.DataFrame({"id": [1, 2], "prediction": [0.2, 1.8]})

        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(
                df_sub, df_labels, {"f1": {"weight": 1.0, "options": {"average": "binary"}}}
            )
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"

        # String targets passed to regression metrics
        df_labels_reg = pd.DataFrame({"id": [1, 2], "label": ["cat", "dog"]})
        df_sub_reg = pd.DataFrame({"id": [1, 2], "prediction": ["cat", "mouse"]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(df_sub_reg, df_labels_reg, {"mse": {"weight": 1.0}})
        assert exc_info.value.code == "EVALUATION_METRIC_FAILED"


class TestCustomEvaluator:
    """Tests for the custom evaluator script integration."""

    EVAL_SCRIPT = """\
METRIC_NAME = "custom_f1"

def evaluate(df_sub, df_labels, options=None):
    import pandas as pd
    merged = df_sub.merge(df_labels, on="id", suffixes=("_sub", "_label"))
    correct = (merged["pred"] == merged["label"]).sum()
    total = len(merged)
    return {"custom_f1": correct / total if total > 0 else 0.0}
"""

    def test_custom_evaluator_basic(self):
        df_s = pd.DataFrame({"id": [1, 2, 3], "pred": ["a", "b", "c"]})
        df_l = pd.DataFrame({"id": [1, 2, 3], "label": ["a", "b", "c"]})
        res = evaluate_predictions(
            df_s,
            df_l,
            {"custom_f1": {"weight": 1.0}},
            custom_eval_code=self.EVAL_SCRIPT,
        )
        assert res["custom_f1"] == pytest.approx(1.0)

    def test_custom_evaluator_partial(self):
        df_s = pd.DataFrame({"id": [1, 2, 3], "pred": ["a", "x", "c"]})
        df_l = pd.DataFrame({"id": [1, 2, 3], "label": ["a", "b", "c"]})
        res = evaluate_predictions(
            df_s,
            df_l,
            {"custom_f1": {"weight": 1.0}},
            custom_eval_code=self.EVAL_SCRIPT,
        )
        assert res["custom_f1"] == pytest.approx(2 / 3)

    def test_custom_evaluator_with_options(self):
        script = """\
METRIC_NAME = "weighted_acc"

def evaluate(df_sub, df_labels, options=None):
    if options is None:
        options = {}
    import pandas as pd
    merged = df_sub.merge(df_labels, on="id")
    correct = (merged["pred"] == merged["label"]).sum()
    total = len(merged)
    threshold = float(options.get("threshold", 0.0))
    score = correct / total if total > 0 else 0.0
    return {"weighted_acc": score + threshold}
"""
        df_s = pd.DataFrame({"id": [1, 2], "pred": ["a", "b"]})
        df_l = pd.DataFrame({"id": [1, 2], "label": ["a", "b"]})
        opts = {"threshold": "0.5"}
        res = evaluate_predictions(
            df_s,
            df_l,
            {"weighted_acc": {"weight": 1.0, "options": opts}},
            custom_eval_code=script,
        )
        assert res["weighted_acc"] == pytest.approx(1.5)

    def test_custom_evaluator_empty_dataframes(self):
        df_s = pd.DataFrame({"id": pd.Series(dtype="int"), "pred": pd.Series(dtype="str")})
        df_l = pd.DataFrame({"id": pd.Series(dtype="int"), "label": pd.Series(dtype="str")})
        res = evaluate_predictions(
            df_s,
            df_l,
            {"custom_f1": {"weight": 1.0}},
            custom_eval_code=self.EVAL_SCRIPT,
        )
        assert res == {}

    def test_custom_evaluator_no_custom_code_fails_closed(self):
        df_s = pd.DataFrame({"id": [1], "pred": ["a"]})
        df_l = pd.DataFrame({"id": [1], "label": ["a"]})
        with pytest.raises(EvaluationError) as exc_info:
            evaluate_predictions(
                df_s,
                df_l,
                {"custom_f1": {"weight": 1.0}},
            )
        assert exc_info.value.code == "EVALUATION_UNKNOWN_METRIC"

    def test_custom_evaluator_returns_multiple_metrics(self):
        script = """\
METRIC_NAME = "multi_eval"

def evaluate(df_sub, df_labels, options=None):
    return {"my_acc": 0.9, "my_f1": 0.85, "my_loss": 0.1}
"""
        df_s = pd.DataFrame({"id": [1], "pred": ["a"]})
        df_l = pd.DataFrame({"id": [1], "label": ["a"]})
        res = evaluate_predictions(
            df_s,
            df_l,
            {"my_acc": {"weight": 1.0}, "my_f1": {"weight": 1.0}, "my_loss": {"weight": 1.0}},
            custom_eval_code=script,
        )
        assert res["my_acc"] == pytest.approx(0.9)
        assert res["my_f1"] == pytest.approx(0.85)
        assert res["my_loss"] == pytest.approx(0.1)


class TestCustomEvaluatorSubprocess:
    """Custom evaluators run as a limited subprocess with a clean environment."""

    DF_SUB = pd.DataFrame({"id": [1, 2], "pred": ["a", "b"]})
    DF_LABELS = pd.DataFrame({"id": [1, 2], "label": ["a", "b"]})

    def _evaluate(self, code: str, metric: str = "custom_f1") -> dict:
        return evaluate_predictions(
            self.DF_SUB, self.DF_LABELS, {metric: {"weight": 1.0}}, custom_eval_code=code
        )

    def _error_code(self, code: str) -> str:
        with pytest.raises(EvaluationError) as exc_info:
            self._evaluate(code)
        return exc_info.value.code

    def test_success(self):
        code = (
            "def evaluate(df_sub, df_labels, options):\n"
            "    merged = df_sub.merge(df_labels, on='id')\n"
            "    return {'custom_f1': float((merged['pred'] == merged['label']).mean())}\n"
        )
        assert self._evaluate(code)["custom_f1"] == pytest.approx(1.0)

    def test_non_dict_output(self):
        code = "def evaluate(df_sub, df_labels, options):\n    return [1.0]\n"
        assert self._error_code(code) == "EVALUATOR_INVALID_OUTPUT"

    def test_non_numeric_metric(self):
        code = "def evaluate(df_sub, df_labels, options):\n    return {'custom_f1': 'x'}\n"
        assert self._error_code(code) == "EVALUATOR_INVALID_OUTPUT"

    def test_non_finite_metric(self):
        code = "def evaluate(df_sub, df_labels, options):\n    return {'custom_f1': float('nan')}\n"
        assert self._error_code(code) == "EVALUATOR_INVALID_OUTPUT"

    def test_missing_evaluate(self):
        assert self._error_code("METRIC_NAME = 'custom_f1'\n") == "EVALUATOR_INVALID_SCRIPT"

    def test_syntax_error(self):
        assert self._error_code("def evaluate(:\n") == "EVALUATOR_INVALID_SCRIPT"

    def test_exception_in_evaluate(self, caplog):
        code = "def evaluate(df_sub, df_labels, options):\n    raise RuntimeError('boom')\n"
        with pytest.raises(EvaluationError) as exc_info:
            self._evaluate(code)
        assert exc_info.value.code == "EVALUATOR_EXECUTION_FAILED"
        # The admin's upload self-test shows the evaluator's last line
        assert str(exc_info.value).endswith("RuntimeError: boom")
        assert "Traceback" in caplog.text

    def test_timeout_kills_evaluator(self, monkeypatch):
        monkeypatch.setattr("config.Config.CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS", 2)
        code = "import time\ndef evaluate(df_sub, df_labels, options):\n    time.sleep(30)\n"
        assert self._error_code(code) == "EVALUATOR_TIMEOUT"

    def test_timeout_also_kills_processes_the_child_started(self, tmp_path):
        from utils.limited_process import run_limited

        # Evaluators cannot start processes; an unsandboxed limited child still can
        marker = tmp_path / "child.pid"
        script = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(marker)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(30)\n"
        )
        workdir = tmp_path / "run"
        workdir.mkdir()
        run = run_limited(
            script,
            [],
            str(workdir),
            python=sys.executable,
            memory_mb=512,
            time_limit=2,
            max_file_bytes=1024 * 1024,
        )
        assert run.timed_out
        pid = int(marker.read_text())
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            pytest.fail("the limited child's own process survived the timeout")

    def test_memory_limit(self, monkeypatch, caplog):
        monkeypatch.setattr("config.Config.CUSTOM_EVALUATOR_MEMORY_MB", 768)
        code = (
            "def evaluate(df_sub, df_labels, options):\n"
            "    data = bytearray(options.get('size', 2 * 1024 ** 3))\n"
            "    return {'custom_f1': float(len(data))}\n"
        )
        small = evaluate_predictions(
            self.DF_SUB,
            self.DF_LABELS,
            {"custom_f1": {"weight": 1.0, "options": {"size": 1024}}},
            custom_eval_code=code,
        )
        assert small["custom_f1"] == 1024.0
        assert self._error_code(code) == "EVALUATOR_EXECUTION_FAILED"
        assert "MemoryError" in caplog.text

    def test_result_size_limit(self, monkeypatch):
        monkeypatch.setattr("config.Config.MAX_EVALUATOR_RESULT_BYTES", 64)
        code = (
            "def evaluate(df_sub, df_labels, options):\n"
            "    return {f'metric_{i}': 1.0 for i in range(100)}\n"
        )
        assert self._error_code(code) == "EVALUATOR_INVALID_OUTPUT"

    def test_environment_has_no_secrets(self, monkeypatch):
        monkeypatch.setenv("WORKER_SECRET_KEY", "worker-secret")
        monkeypatch.setenv("WORKER_ID", "worker-1")
        monkeypatch.setenv("SOME_API_KEY", "key")
        monkeypatch.setenv("SOME_SECRET", "secret")
        code = (
            "import os\n"
            "def evaluate(df_sub, df_labels, options):\n"
            "    leaked = [k for k in os.environ if k.startswith('WORKER_')\n"
            "              or k.endswith(('_KEY', '_SECRET', '_URL'))\n"
            "              or k in ('SECRET_KEY', 'ENCRYPTION_KEY')]\n"
            "    return {'custom_f1': float(len(leaked))}\n"
        )
        assert self._evaluate(code)["custom_f1"] == 0.0

    def test_runs_in_private_temporary_folder(self):
        code = (
            "import os\n"
            "def evaluate(df_sub, df_labels, options):\n"
            "    files = set(os.listdir('.')) - {'output.log'}\n"
            "    expected = {'launcher.py', 'script.py', 'evaluator.py', 'options.json',\n"
            "                'result.json', 'predictions_0.parquet', 'labels_0.parquet'}\n"
            "    private = files == expected and os.environ['HOME'] == os.getcwd()\n"
            "    return {'custom_f1': float(private)}\n"
        )
        assert self._evaluate(code)["custom_f1"] == 1.0


class TestSplitsAndDecodedLimits:
    def test_one_evaluator_process_scores_both_splits(self, monkeypatch):
        from services.evaluation import custom_evaluator, evaluate_splits

        runs = []
        original = custom_evaluator.run_limited

        def counting(*args, **kwargs):
            runs.append(args)
            return original(*args, **kwargs)

        monkeypatch.setattr(custom_evaluator, "run_limited", counting)
        code = (
            "def evaluate(df_sub, df_labels, options):\n"
            "    return {'custom_rows': float(len(df_labels))}\n"
        )
        sub = pd.DataFrame({"id": [1, 2, 3], "prediction": [0, 1, 0]})
        labels = pd.DataFrame({"id": [1, 2, 3], "label": [0, 1, 1]})
        results, ran = evaluate_splits(
            [(sub.iloc[:1], labels.iloc[:1]), (sub.iloc[1:], labels.iloc[1:])],
            {"custom_rows": {"weight": 1.0}},
            code,
        )
        assert [r["custom_rows"] for r in results] == [1.0, 2.0]
        assert len(runs) == 1
        assert ran is True

    def test_built_in_metrics_do_not_count_as_a_custom_run(self):
        from services.evaluation import evaluate_splits

        sub = pd.DataFrame({"id": [1, 2], "prediction": [0, 1]})
        labels = pd.DataFrame({"id": [1, 2], "label": [0, 1]})
        _, ran = evaluate_splits(
            [(sub, labels)], {"accuracy": {"weight": 1.0}}, "def evaluate(*a):\n    return {}\n"
        )
        assert ran is False

    def test_the_worker_read_caps_decoded_bytes(self, tmp_path):
        from services.evaluation import read_parquet_bounded

        path = tmp_path / "bomb.parquet"
        pd.DataFrame({"id": ["x" * 10_000] * 1_000}).to_parquet(path)
        with pytest.raises(EvaluationError) as raised:
            read_parquet_bounded(
                path,
                max_file_bytes=10**9,
                max_uncompressed_bytes=10**9,
                max_rows=10**6,
                max_columns=10,
                max_decoded_bytes=1024 * 1024,
            )
        assert raised.value.code == "EVALUATION_PARQUET_LIMIT_EXCEEDED"
