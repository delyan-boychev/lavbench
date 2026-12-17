"""Tests for the score step on the server: metrics, the custom evaluator and failure verdicts."""

import hashlib
import json
import os
import sys
from unittest.mock import patch

import pandas as pd
import pytest
from celery.exceptions import SoftTimeLimitExceeded

from config import Config
from models import Submission, Task, db
from models.submission import submission_files_dir
from services import file_submission, scoring, status_service
from services.evaluation import (
    derive_task_split_key,
    evaluate_predictions,
    prepare_labels,
    split_evaluation_frames,
)
from services.submission_service import quota_counted
from services.submission_status import (
    COMPLETED,
    EVALUATING,
    FAILED,
    INFRA_FAILURE,
    QUEUED,
    REFUSED,
    RUNNING,
    RUNNING_INFERENCE,
    failure_code,
)
from utils.cache_utils import SCORE_QUEUE
from utils.dates import utcnow

IDS = list(range(1, 21))
LABELS = pd.DataFrame({"id": IDS, "label": [i % 2 for i in IDS]})
# Every fourth prediction is wrong, so both halves get a score below 1
PREDICTIONS = pd.DataFrame({"id": IDS, "prediction": [(i + (i % 4 == 0)) % 2 for i in IDS]})
EVALUATOR = "def evaluate(submission, labels, options):\n    return {'score': 0.5}\n"
NOTEBOOK = {
    "nbformat": 4,
    "nbformat_minor": 5,
    "metadata": {},
    "cells": [{"cell_type": "code", "source": "print(1)", "metadata": {}, "outputs": []}],
}


@pytest.fixture(autouse=True)
def _clean_redis(redis_flush):
    return None


@pytest.fixture(autouse=True)
def _uploads(monkeypatch, tmp_path, app):
    root = str(tmp_path / "uploads")
    monkeypatch.setattr(Config, "UPLOAD_FOLDER", root)
    monkeypatch.setitem(app.config, "UPLOAD_FOLDER", root)
    return root


@pytest.fixture
def make_task(db_session, sample_challenge):
    def _make(*, mode="file", labels=True, metrics=None, evaluator=None):
        task = Task(
            challenge_id=sample_challenge.id,
            title="Scored Task",
            evaluation_mode=mode,
            metrics_config=metrics or {"accuracy": {"weight": 1.0}},
            public_eval_percentage=50,
            custom_eval_code=evaluator,
        )
        db_session.add(task)
        db_session.flush()
        entries = []
        if labels:
            folder = os.path.join(Config.UPLOAD_FOLDER, f"task_{task.id}")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, "labels.parquet")
            LABELS.to_parquet(path, index=False)
            with open(path, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            entries.append(
                {
                    "filename": "labels.parquet",
                    "saved_name": "labels.parquet",
                    "sha256": digest,
                    "visibility": "hidden",
                }
            )
        task.files = json.dumps(entries)
        db_session.commit()
        return task

    return _make


@pytest.fixture
def make_row(db_session, sample_competitor):
    def _make(task, frame=PREDICTIONS):
        # A file row waits in the score queue; a notebook row arrives there after its run
        executed = not task.is_file_mode
        sub = Submission(
            user_id=sample_competitor.id,
            challenge_id=task.challenge_id,
            task_id=task.id,
            status=RUNNING if executed else QUEUED,
            detailed_status=EVALUATING if executed else QUEUED,
            queue_name=SCORE_QUEUE,
        )
        db_session.add(sub)
        db_session.flush()
        folder = submission_files_dir(sub.id)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "submission.parquet")
        frame.to_parquet(path, index=False)
        with open(path, "rb") as f:
            sub.artifact_sha256 = hashlib.sha256(f.read()).hexdigest()
        sub.artifact_path = path
        sub.artifact_size = os.path.getsize(path)
        if not executed:
            # A file submission keeps the notebook that made it, checked by the score step
            sub.notebook_path = os.path.join(folder, "solution.ipynb")
            with open(sub.notebook_path, "w", encoding="utf-8") as f:
                json.dump(NOTEBOOK, f)
        sub.celery_task_id = scoring.new_attempt_id("score" if executed else "submission", sub.id)
        db_session.commit()
        return sub

    return _make


def _score(sub, attempt_id=None):
    outcome = scoring.run_score_step(sub.id, attempt_id or sub.celery_task_id)
    db.session.expire_all()
    return outcome, db.session.get(Submission, sub.id)


def _counted(sub):
    return quota_counted(Submission.query.filter(Submission.id == sub.id)).count() == 1


@pytest.fixture
def evaluator_env(monkeypatch, tmp_path):
    """A fixed evaluator environment whose interpreter is this test's own."""
    bin_dir = tmp_path / "evaluator" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.symlink_to(sys.executable)
    (tmp_path / "evaluator" / "requirements.sha256").write_text("b" * 64 + "\n")
    monkeypatch.setattr(Config, "CUSTOM_EVALUATOR_PYTHON", str(python))


# ── Scored runs ──


def test_a_file_submission_is_scored_on_both_splits(make_task, make_row):
    task = make_task()
    sub = make_row(task)
    with patch.object(scoring, "check_parquet", wraps=file_submission.check_parquet) as spy:
        outcome, sub = _score(sub)
    assert outcome == COMPLETED
    assert (sub.status, sub.detailed_status, sub.failure_code) == (COMPLETED, COMPLETED, None)
    key = derive_task_split_key(Config.EVALUATION_SPLIT_SECRET, task.id)
    labels = prepare_labels(LABELS, key, os.path.join(Config.UPLOAD_FOLDER, "ranks.npy"))
    sub_pub, labels_pub, sub_priv, labels_priv = split_evaluation_frames(PREDICTIONS, labels, 50)
    expected_pub = evaluate_predictions(sub_pub, labels_pub, {"accuracy": {"weight": 1.0}})
    expected_priv = evaluate_predictions(sub_priv, labels_priv, {"accuracy": {"weight": 1.0}})
    assert sub.metrics_payload_public == pytest.approx(expected_pub)
    assert sub.metrics_payload_private == pytest.approx(expected_priv)
    assert sub.public_score == pytest.approx(expected_pub["accuracy"])
    assert sub.private_score == pytest.approx(expected_priv["accuracy"])
    assert sub.final_weighted_score_public == sub.public_score
    assert sub.final_weighted_score_private == sub.private_score
    assert isinstance(sub.evaluation_time_ms, int) and sub.evaluation_time_ms >= 0
    assert (sub.evaluator_sha256, sub.evaluator_env_sha256) == (None, None)
    assert "Evaluation completed successfully." in sub.logs
    # The score step checks a file submission's content first and keeps its notebook's cells
    spy.assert_called_once()
    assert [cell["source"] for cell in json.loads(sub.code_cells)] == ["print(1)"]


def test_a_file_that_fails_its_check_is_refused_and_uses_no_run(make_task, make_row):
    outcome, sub = _score(make_row(make_task(), frame=PREDICTIONS.iloc[:5]))
    assert outcome == FAILED
    assert (sub.status, sub.detailed_status, sub.failure_code) == (FAILED, REFUSED, "invalid_file")
    assert sub.workspace_meta["refusal"] == {"reason": "row_count", "rows": 5, "ids": 20}
    assert failure_code(sub.status, sub.detailed_status, sub.failure_code) == "invalid_file"
    assert "does not count" in sub.logs
    assert not _counted(sub)


RUN_ID = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(("recorded", "applies"), [("other", False), ("own", True)])
def test_a_workspace_notebook_must_record_the_run_of_its_parquet(
    make_task, make_row, db_session, recorded, applies
):
    sub = make_row(make_task())
    sub.origin, sub.workspace_run_id = "workspace", RUN_ID
    sha = sub.artifact_sha256 if recorded == "own" else "0" * 64
    record = {"run_id": RUN_ID, "parquet_sha256": sha, "prepared_at": None}
    with open(sub.notebook_path, "w", encoding="utf-8") as f:
        json.dump({**NOTEBOOK, "metadata": {"lavbench_submission": record}}, f)
    db_session.commit()
    outcome, sub = _score(sub)
    if applies:
        assert outcome == COMPLETED
    else:
        assert (sub.detailed_status, sub.failure_code) == (REFUSED, "not_prepared")
        assert not _counted(sub)


def test_a_notebook_output_gets_the_upload_check_before_scoring(make_task, make_row):
    sub = make_row(make_task(mode="notebook"))
    with patch.object(scoring, "check_parquet", wraps=file_submission.check_parquet) as spy:
        outcome, sub = _score(sub)
    assert outcome == COMPLETED
    assert sub.public_score is not None and sub.private_score is not None
    spy.assert_called_once()
    assert spy.call_args.args[0] == sub.artifact_path


def test_an_invalid_notebook_output_counts_as_invalid_output(make_task, make_row):
    wrong_ids = PREDICTIONS.assign(id=[i + 100 for i in IDS])
    sub = make_row(make_task(mode="notebook"), wrong_ids)
    outcome, sub = _score(sub)
    assert outcome == FAILED
    assert (sub.status, sub.detailed_status) == (FAILED, FAILED)
    assert sub.failure_code == "invalid_output"
    assert sub.public_score is None and sub.private_score is None
    assert "cannot be scored" in sub.logs
    assert _counted(sub)


# ── The custom evaluator ──


def test_a_custom_evaluator_run_records_its_source_and_environment(
    make_task, make_row, evaluator_env
):
    task = make_task(metrics={"score": {"weight": 1.0}}, evaluator=EVALUATOR)
    outcome, sub = _score(make_row(task))
    assert outcome == COMPLETED
    assert sub.metrics_payload_public == {"score": 0.5}
    assert sub.public_score == pytest.approx(0.5)
    assert sub.evaluator_sha256 == hashlib.sha256(EVALUATOR.encode()).hexdigest()
    assert sub.evaluator_env_sha256 == "b" * 64


def test_a_crashing_evaluator_is_not_the_students_fault(make_task, make_row, evaluator_env):
    code = "def evaluate(submission, labels, options):\n    raise RuntimeError('boom')\n"
    task = make_task(metrics={"score": {"weight": 1.0}}, evaluator=code)
    outcome, sub = _score(make_row(task))
    assert outcome == FAILED
    assert (sub.status, sub.detailed_status) == (FAILED, INFRA_FAILURE)
    assert sub.failure_code == "evaluator_error"
    assert failure_code(sub.status, sub.detailed_status, sub.failure_code) == "evaluator_error"
    assert sub.public_score is None
    assert "does not count toward your submission limit" in sub.logs
    # Only ParticipantVisibleError messages may reach the student; others can quote labels
    assert "boom" not in sub.logs
    assert not _counted(sub)


def test_a_crashed_evaluator_process_is_an_evaluator_error(make_task, make_row, evaluator_env):
    code = "import os\ndef evaluate(submission, labels, options):\n    os.abort()\n"
    task = make_task(metrics={"score": {"weight": 1.0}}, evaluator=code)
    outcome, sub = _score(make_row(task))
    assert outcome == FAILED
    assert (sub.status, sub.detailed_status) == (FAILED, INFRA_FAILURE)
    assert failure_code(sub.status, sub.detailed_status, sub.failure_code) == "evaluator_error"
    assert "The task's evaluator failed (EVALUATOR_PROCESS_CRASHED)." in sub.logs
    assert not _counted(sub)
    # The task's alert counts it; the platform's failure count does not
    now = utcnow()
    failing = status_service._evaluator_failures(now)
    assert [(f.task_id, f.count) for f in failing] == [(str(task.id), 1)]
    assert status_service._submission_counts(now, 6)["failed_infra_last_15m"] == 0


def test_a_participant_visible_error_is_an_invalid_submission(make_task, make_row, evaluator_env):
    code = (
        "def evaluate(submission, labels, options):\n    raise ParticipantVisibleError('bad ids')\n"
    )
    task = make_task(metrics={"score": {"weight": 1.0}}, evaluator=code)
    outcome, sub = _score(make_row(task))
    assert outcome == FAILED
    assert (sub.status, sub.detailed_status) == (FAILED, FAILED)
    assert sub.failure_code == "invalid_output"
    assert "bad ids" in sub.logs
    assert _counted(sub)


def test_a_missing_evaluator_environment_is_a_platform_failure(
    make_task, make_row, monkeypatch, tmp_path
):
    monkeypatch.setattr(Config, "CUSTOM_EVALUATOR_PYTHON", str(tmp_path / "none" / "python"))
    task = make_task(metrics={"score": {"weight": 1.0}}, evaluator=EVALUATOR)
    outcome, sub = _score(make_row(task))
    assert outcome == FAILED
    assert (sub.detailed_status, sub.failure_code) == (INFRA_FAILURE, None)
    assert failure_code(sub.status, sub.detailed_status, sub.failure_code) == "platform"
    assert "does not count" in sub.logs
    assert not _counted(sub)


def test_an_unexpected_scoring_error_is_a_platform_failure(make_task, make_row, caplog):
    sub = make_row(make_task())
    with patch.object(scoring, "score_frames", side_effect=KeyError("label 7 is 1")):
        outcome, sub = _score(sub)
    assert outcome == FAILED
    assert (sub.status, sub.detailed_status, sub.failure_code) == (
        FAILED,
        INFRA_FAILURE,
        "scoring_error",
    )
    assert failure_code(sub.status, sub.detailed_status, sub.failure_code) == "scoring_error"
    assert "does not count toward your submission limit" in sub.logs
    # The exception text stays in the server log, which also keeps the traceback
    assert "label 7" not in sub.logs
    assert any(r.exc_info and "label 7" in str(r.exc_info[1]) for r in caplog.records)
    assert not _counted(sub)
    assert status_service._submission_counts(utcnow(), 6)["failed_infra_last_15m"] == 1


def test_the_soft_time_limit_reaches_the_score_task(make_task, make_row):
    sub = make_row(make_task())
    with (
        patch.object(scoring, "score_frames", side_effect=SoftTimeLimitExceeded()),
        pytest.raises(SoftTimeLimitExceeded),
    ):
        scoring.run_score_step(sub.id, sub.celery_task_id)
    db.session.rollback()
    # Left running for the task's handler, which ends it as a [TIMEOUT] platform failure
    assert db.session.get(Submission, sub.id).status == RUNNING


# ── Platform failures and stale attempts ──


@pytest.mark.parametrize("missing", ["labels", "artifact"])
def test_scoring_without_its_inputs_is_a_platform_failure(make_task, make_row, missing):
    sub = make_row(make_task(labels=missing != "labels"))
    if missing == "artifact":
        os.remove(sub.artifact_path)
    outcome, sub = _score(sub)
    assert outcome == FAILED
    assert (sub.status, sub.detailed_status, sub.failure_code) == (FAILED, INFRA_FAILURE, None)
    assert failure_code(sub.status, sub.detailed_status, sub.failure_code) == "platform"
    assert sub.public_score is None
    assert "was not scored" in sub.logs
    assert "does not count toward your submission limit" in sub.logs
    assert not _counted(sub)


def test_a_stale_attempt_changes_nothing(make_task, make_row):
    sub = make_row(make_task())
    other = scoring.new_attempt_id("submission", "elsewhere")
    outcome, sub = _score(sub, other)
    assert outcome == "stale"
    assert (sub.status, sub.detailed_status) == (QUEUED, QUEUED)
    assert sub.public_score is None and sub.logs == ""


def test_an_ended_run_is_not_scored_again(make_task, make_row):
    sub = make_row(make_task())
    assert _score(sub)[0] == COMPLETED
    logs = db.session.get(Submission, sub.id).logs
    outcome, sub = _score(sub)
    assert outcome == "stale"
    assert sub.status == COMPLETED
    assert sub.logs == logs


# ── Hand-off of a notebook run's output ──


@pytest.fixture
def executing(db_session, make_task, sample_competitor):
    """A notebook run whose sandbox just produced its Parquet."""
    task = make_task(mode="notebook")
    sub = Submission(
        user_id=sample_competitor.id,
        challenge_id=task.challenge_id,
        task_id=task.id,
        status=RUNNING,
        detailed_status=RUNNING_INFERENCE,
        queue_name="cpu_queue",
        celery_task_id="execute-attempt",
    )
    db_session.add(sub)
    db_session.commit()
    path = os.path.join(file_submission.incoming_dir(), "submission.parquet")
    PREDICTIONS.to_parquet(path, index=False)
    with open(path, "rb") as f:
        sha256 = hashlib.sha256(f.read()).hexdigest()
    return sub, path, sha256, os.path.getsize(path)


def _accept(executing, attempt_id="execute-attempt"):
    sub, path, sha256, size = executing
    accepted = scoring.accept_executed_output(sub.id, attempt_id, path, sha256, size)
    db.session.expire_all()
    return accepted, db.session.get(Submission, sub.id)


def test_an_executed_output_is_kept_and_sent_to_the_score_queue(executing):
    path = executing[1]
    with patch("tasks.score_submission.apply_async") as score_job:
        accepted, sub = _accept(executing)
    assert accepted is True
    assert (sub.status, sub.detailed_status) == (RUNNING, EVALUATING)
    assert sub.queue_name == SCORE_QUEUE
    assert sub.celery_task_id.startswith("score_")
    assert sub.celery_task_id.endswith(str(sub.id))
    assert sub.artifact_path == os.path.join(submission_files_dir(sub.id), "submission.parquet")
    assert os.path.isfile(sub.artifact_path) and not os.path.exists(path)
    assert (sub.artifact_sha256, sub.artifact_size) == executing[2:]
    score_job.assert_called_once()
    kwargs = score_job.call_args.kwargs
    assert kwargs["args"] == [str(sub.id)]
    assert (kwargs["queue"], kwargs["task_id"]) == (SCORE_QUEUE, sub.celery_task_id)
    # The stored output then scores like any other run
    assert _score(sub)[0] == COMPLETED


def test_the_output_of_a_stale_execute_attempt_is_dropped(executing):
    path = executing[1]
    with patch("tasks.score_submission.apply_async") as score_job:
        accepted, sub = _accept(executing, attempt_id="older-attempt")
    assert accepted is False
    assert not os.path.exists(path)
    assert (sub.status, sub.detailed_status, sub.queue_name) == (
        RUNNING,
        RUNNING_INFERENCE,
        "cpu_queue",
    )
    assert sub.artifact_path is None
    score_job.assert_not_called()


def test_an_unavailable_score_queue_is_a_platform_failure(executing):
    with patch("tasks.score_submission.apply_async", side_effect=OSError("broker down")):
        accepted, sub = _accept(executing)
    assert accepted is True
    assert (sub.status, sub.detailed_status) == (FAILED, INFRA_FAILURE)
    assert "scoring queue is unavailable" in sub.logs
    assert not _counted(sub)


def test_an_oversized_output_ends_the_run_as_invalid_output(executing):
    sub = executing[0]
    assert scoring.end_as_too_large(sub.id, "execute-attempt") is True
    db.session.expire_all()
    sub = db.session.get(Submission, sub.id)
    assert (sub.status, sub.detailed_status, sub.failure_code) == (
        FAILED,
        FAILED,
        "invalid_output",
    )
    assert "larger than" in sub.logs
    assert _counted(sub)


def test_an_oversized_output_of_a_stale_attempt_changes_nothing(executing):
    sub = executing[0]
    assert scoring.end_as_too_large(sub.id, "older-attempt") is False
    db.session.expire_all()
    assert db.session.get(Submission, sub.id).status == RUNNING


def test_labels_cache_keeps_frames_within_its_byte_budget(tmp_path, monkeypatch):
    frame = pd.DataFrame({"id": range(1000), "label": range(1000)})
    key = derive_task_split_key("secret", "task")
    monkeypatch.setattr(scoring, "_labels_cache", scoring.OrderedDict())
    paths = []
    for index in range(3):
        path = tmp_path / f"labels_{index}.parquet"
        frame.to_parquet(path, index=False)
        paths.append(str(path))
        size = scoring._prepared_labels(str(path), f"sha{index}", key).nbytes()
        monkeypatch.setattr(scoring, "_LABELS_CACHE_BYTES", 2 * size)
    assert [sha for sha, _ in scoring._labels_cache] == ["sha1", "sha2"]

    # An entry over the whole budget still stays, alone, so the next score reuses it
    monkeypatch.setattr(scoring, "_LABELS_CACHE_BYTES", size // 2)
    scoring._prepared_labels(paths[0], "sha0", key)
    assert [sha for sha, _ in scoring._labels_cache] == ["sha0"]


def test_a_new_scoring_process_reuses_the_saved_split(make_task, make_row, monkeypatch):
    task = make_task()
    outcome, first = _score(make_row(task))
    assert outcome == COMPLETED
    # A fresh process has an empty cache; the ranks the first score saved spare it the HMACs
    monkeypatch.setattr(scoring, "_labels_cache", scoring.OrderedDict())
    with patch("services.evaluation.split.split_ranks", side_effect=AssertionError("HMAC ran")):
        outcome, second = _score(make_row(task))
    assert outcome == COMPLETED
    assert second.metrics_payload_public == first.metrics_payload_public
    assert second.metrics_payload_private == first.metrics_payload_private


def test_pruned_labels_take_their_split_ranks_along(make_task, make_row):
    task = make_task()
    assert _score(make_row(task))[0] == COMPLETED
    sha256 = file_submission.labels_sha256(task.files)
    key = derive_task_split_key(Config.EVALUATION_SPLIT_SECRET, task.id)
    ranks = file_submission.split_ranks_path(sha256, key)
    assert os.path.isfile(ranks)
    # Another task's key keeps its own ranks
    assert ranks != file_submission.split_ranks_path(sha256, derive_task_split_key("x", task.id))
    task.files = "[]"
    db.session.commit()
    file_submission.prune_label_cache(sha256)
    assert not os.path.exists(ranks)
