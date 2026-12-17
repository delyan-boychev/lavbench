"""Security and correctness regressions for the evaluation pipeline."""

from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from services.evaluation import (
    EvaluationError,
    derive_task_split_key,
    evaluate_predictions,
    evaluator_env_sha256,
    prepare_labels,
    read_parquet_bounded,
    split_evaluation_frames,
)
from services.scoring import calculate_weighted_score


def _split(
    tmp_path: Path, submission: pd.DataFrame, labels: pd.DataFrame, percentage: int, key: str
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    prepared = prepare_labels(labels, key, str(tmp_path / f"{uuid.uuid4().hex}.npy"))
    return split_evaluation_frames(submission, prepared, percentage)


def _classification_frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    labels = pd.DataFrame({"id": [1, 2, 3], "label": [0, 1, 0]})
    submission = pd.DataFrame({"id": [3, 1, 2], "prediction": [0, 0, 1]})
    return submission, labels


def test_predictions_are_aligned_one_to_one_by_id() -> None:
    submission, labels = _classification_frames()

    result = evaluate_predictions(submission, labels, {"accuracy": {"weight": 1.0}})

    assert result["accuracy"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("submission", "expected_code"),
    [
        (
            pd.DataFrame({"id": [1, 1, 3], "prediction": [0, 1, 0]}),
            "EVALUATION_DUPLICATE_ID",
        ),
        (
            pd.DataFrame({"id": [1, None, 3], "prediction": [0, 1, 0]}),
            "EVALUATION_NULL_ID",
        ),
        (
            pd.DataFrame({"id": [1, 2, 4], "prediction": [0, 1, 0]}),
            "EVALUATION_ID_SET_MISMATCH",
        ),
        (
            pd.DataFrame({"id": ["1", "2", "3"], "prediction": [0, 1, 0]}),
            "EVALUATION_ID_TYPE_MISMATCH",
        ),
    ],
)
def test_invalid_prediction_identifiers_fail_evaluation(
    submission: pd.DataFrame, expected_code: str
) -> None:
    labels = pd.DataFrame({"id": [1, 2, 3], "label": [0, 1, 0]})

    with pytest.raises(EvaluationError) as exc_info:
        evaluate_predictions(submission, labels, {"accuracy": {"weight": 1.0}})

    assert exc_info.value.code == expected_code


@pytest.mark.parametrize(
    ("submission", "labels", "code", "message"),
    [
        (
            pd.DataFrame({"key": [1], "prediction": [0]}),
            pd.DataFrame({"id": [1], "label": [0]}),
            "EVALUATION_MISSING_ID_COLUMN",
            "Submission parquet is missing required identifier column 'id'.",
        ),
        (
            pd.DataFrame({"id": [1], "prediction": [0]}),
            pd.DataFrame({"id": [None], "label": [0]}),
            "EVALUATION_NULL_ID",
            "Labels parquet contains null values in 'id'.",
        ),
        (
            pd.DataFrame({"id": [[1], [2]], "prediction": [0, 1]}),
            pd.DataFrame({"id": [1, 2], "label": [0, 1]}),
            "EVALUATION_INVALID_ID",
            "Submission parquet contains a non-scalar value in 'id'.",
        ),
        (
            pd.DataFrame({"id": [1, 2], "prediction": [0, 1]}),
            pd.DataFrame({"id": ["a", {"b": 1}], "label": [0, 1]}),
            "EVALUATION_INVALID_ID",
            "Labels parquet contains a non-scalar value in 'id'.",
        ),
        (
            pd.DataFrame({"id": [1, 2], "prediction": [0, 1]}),
            pd.DataFrame({"id": [7, 7], "label": [0, 1]}),
            "EVALUATION_DUPLICATE_ID",
            "Labels parquet contains duplicate identifier values for id.",
        ),
        (
            pd.DataFrame({"id": pd.Series([], dtype="int64"), "prediction": []}),
            pd.DataFrame({"id": [1], "label": [0]}),
            "EVALUATION_ID_SET_MISMATCH",
            "Submission IDs must exactly match the ground-truth IDs.",
        ),
        (
            pd.DataFrame({"query_id": [1], "score": [0.5]}),
            pd.DataFrame({"query_id": [1], "doc_id": ["a"]}),
            "EVALUATION_MISSING_ID_COLUMN",
            "Submission parquet is missing required identifier column 'doc_id'.",
        ),
        (
            pd.DataFrame({"query_id": [None], "doc_id": ["a"], "score": [0.5]}),
            pd.DataFrame({"query_id": [1], "doc_id": ["a"]}),
            "EVALUATION_NULL_ID",
            "Submission parquet contains null values in 'query_id'.",
        ),
        (
            pd.DataFrame({"query_id": [1], "doc_id": ["a"], "score": [0.5]}),
            pd.DataFrame({"query_id": [1], "doc_id": [("a", ["b"])]}),
            "EVALUATION_INVALID_ID",
            "Labels parquet contains a non-scalar value in 'doc_id'.",
        ),
        (
            pd.DataFrame({"query_id": ["1"], "doc_id": ["a"], "score": [0.5]}),
            pd.DataFrame({"query_id": [1], "doc_id": ["a"]}),
            "EVALUATION_ID_TYPE_MISMATCH",
            "Submission and labels use incompatible types for 'query_id'.",
        ),
        (
            pd.DataFrame({"query_id": [1], "doc_id": [1], "score": [0.5]}),
            pd.DataFrame({"query_id": [1], "doc_id": ["a"]}),
            "EVALUATION_ID_TYPE_MISMATCH",
            "Submission and labels use incompatible types for 'doc_id'.",
        ),
        (
            pd.DataFrame({"query_id": [], "doc_id": [], "score": []}),
            pd.DataFrame({"query_id": [1], "doc_id": ["a"]}),
            "EVALUATION_QUERY_SET_MISMATCH",
            "Submission query IDs must exactly match the ground-truth query IDs.",
        ),
    ],
)
def test_each_identifier_rejection_keeps_its_code_and_message(
    submission: pd.DataFrame, labels: pd.DataFrame, code: str, message: str
) -> None:
    with pytest.raises(EvaluationError) as exc_info:
        evaluate_predictions(submission, labels, {"accuracy": {"weight": 1.0}})

    assert (exc_info.value.code, str(exc_info.value)) == (code, message)


FLAGS = [[True, False], pd.array([True, False], dtype="boolean")]


@pytest.mark.parametrize(
    ("sub_ids", "label_ids", "role"),
    [
        *[(flags, flags, "Submission") for flags in FLAGS],
        *[([1, 0], flags, "Labels") for flags in FLAGS],
        *[(flags, [1, 0], "Submission") for flags in FLAGS],
    ],
)
def test_true_false_ids_are_refused_before_the_split(tmp_path, sub_ids, label_ids, role) -> None:
    labels = pd.DataFrame({"id": label_ids, "label": [0, 1]})
    submission = pd.DataFrame({"id": sub_ids, "prediction": [0, 1]})

    with pytest.raises(EvaluationError) as exc_info:
        _split(tmp_path, submission, labels, 50, derive_task_split_key("s", "task-1"))

    assert exc_info.value.code == "EVALUATION_INVALID_ID"
    assert str(exc_info.value) == (
        f"{role} parquet holds true/false values in 'id', which cannot be ids."
    )


@pytest.mark.parametrize(
    ("percentage", "split_key", "code"),
    [
        (101, derive_task_split_key("test-secret", "task-1"), "EVALUATION_INVALID_SPLIT"),
        (50, "not-hex", "EVALUATION_INVALID_SPLIT_KEY"),
        (50, "ab" * 8, "EVALUATION_INVALID_SPLIT_KEY"),
    ],
)
def test_invalid_split_settings_fail_evaluation(
    tmp_path: Path, percentage: int, split_key: str, code: str
) -> None:
    submission, labels = _classification_frames()

    with pytest.raises(EvaluationError) as exc_info:
        _split(tmp_path, submission, labels, percentage, split_key)

    assert exc_info.value.code == code


def test_split_membership_is_unchanged(tmp_path: Path) -> None:
    # Pinned from the set-based split this mask-based one replaced
    rng = np.random.default_rng(8)
    ids = [f"row-{i}" for i in rng.permutation(1000)]
    labels = pd.DataFrame({"id": ids, "label": rng.integers(0, 3, 1000)})
    submission = labels.sample(frac=1, random_state=3).rename(columns={"label": "prediction"})
    key = derive_task_split_key("golden-secret", "golden-task")

    sub_public, labels_public, sub_private, labels_private = _split(
        tmp_path, submission, labels, 30, key
    )

    assert len(labels_public) == 300
    assert labels_public["id"].tolist()[:5] == [
        "row-584",
        "row-63",
        "row-262",
        "row-847",
        "row-424",
    ]
    assert labels_private["id"].tolist()[:3] == ["row-328", "row-99", "row-266"]
    assert sub_public["id"].tolist() == labels_public["id"].tolist()
    assert sub_private["id"].tolist() == labels_private["id"].tolist()

    queries = pd.DataFrame({"query_id": np.repeat(np.arange(50), 3), "doc_id": [1, 2, 3] * 50})
    ranked = queries.assign(score=rng.random(150)).sample(frac=1, random_state=4)
    sub_public, labels_public, sub_private, _ = _split(tmp_path, ranked, queries, 40, key)
    public = [0, 1, 2, 5, 6, 9, 11, 13, 15, 16, 18, 21, 22, 23, 26, 28, 29, 31, 34, 38]
    assert sorted(set(labels_public["query_id"])) == public
    assert sorted(set(sub_public["query_id"])) == public
    assert (len(sub_public), len(sub_private)) == (60, 90)


def test_retrieval_duplicate_pairs_fail_evaluation() -> None:
    labels = pd.DataFrame({"query_id": [1, 1], "doc_id": ["a", "b"]})
    submission = pd.DataFrame({"query_id": [1, 1], "doc_id": ["a", "a"], "score": [0.9, 0.8]})

    with pytest.raises(EvaluationError) as exc_info:
        evaluate_predictions(submission, labels, {"mrr": {"weight": 1.0}})

    assert exc_info.value.code == "EVALUATION_DUPLICATE_ID"


def test_retrieval_query_sets_must_match() -> None:
    labels = pd.DataFrame({"query_id": [1, 2], "doc_id": ["a", "b"]})
    submission = pd.DataFrame({"query_id": [1, 3], "doc_id": ["a", "c"], "score": [0.9, 0.8]})

    with pytest.raises(EvaluationError) as exc_info:
        evaluate_predictions(submission, labels, {"mrr": {"weight": 1.0}})

    assert exc_info.value.code == "EVALUATION_QUERY_SET_MISMATCH"


def test_secret_split_is_stable_and_keeps_query_groups_whole(tmp_path: Path) -> None:
    labels = pd.DataFrame({"query_id": [1, 1, 2, 2, 3, 3, 4, 4], "doc_id": list("abcdefgh")})
    submission = labels.assign(score=list(range(8, 0, -1)))
    split_key = derive_task_split_key("test-secret", "task-1")

    first = _split(tmp_path, submission, labels, 50, split_key)
    second = _split(tmp_path, submission.sample(frac=1), labels.sample(frac=1), 50, split_key)

    first_public_queries = set(first[1]["query_id"])
    assert first_public_queries == set(second[1]["query_id"])
    assert set(first[0]["query_id"]) == first_public_queries
    assert set(first[2]["query_id"]).isdisjoint(first_public_queries)


def test_different_split_secrets_change_membership(tmp_path: Path) -> None:
    submission, labels = _classification_frames()
    first_key = derive_task_split_key("first-secret", "task-1")
    second_key = derive_task_split_key("second-secret", "task-1")

    first = _split(tmp_path, submission, labels, 34, first_key)
    second = _split(tmp_path, submission, labels, 34, second_key)

    assert set(first[1]["id"]) != set(second[1]["id"])


def test_datetime_identifiers_can_be_split(tmp_path: Path) -> None:
    identifiers = pd.date_range("2026-01-01", periods=4, tz="UTC")
    labels = pd.DataFrame({"id": identifiers, "label": [0, 1, 0, 1]})
    submission = pd.DataFrame({"id": identifiers, "prediction": [0, 1, 0, 1]})

    split = _split(
        tmp_path, submission, labels, 50, derive_task_split_key("test-secret", "datetime-task")
    )

    assert len(split[1]) == 2
    assert len(split[3]) == 2


def test_custom_evaluator_missing_metric_fails() -> None:
    submission, labels = _classification_frames()
    code = "def evaluate(df_sub, df_labels, options):\n    return {'other': 1.0}\n"

    with pytest.raises(EvaluationError) as exc_info:
        evaluate_predictions(
            submission,
            labels,
            {"required": {"weight": 1.0}},
            custom_eval_code=code,
        )

    assert exc_info.value.code == "EVALUATOR_METRIC_MISSING"


def test_custom_evaluator_crash_fails() -> None:
    submission, labels = _classification_frames()
    code = "def evaluate(df_sub, df_labels, options):\n    raise RuntimeError('boom')\n"

    with pytest.raises(EvaluationError) as exc_info:
        evaluate_predictions(
            submission,
            labels,
            {"required": {"weight": 1.0}},
            custom_eval_code=code,
        )

    assert exc_info.value.code == "EVALUATOR_EXECUTION_FAILED"


def test_a_participant_visible_error_carries_its_message() -> None:
    submission, labels = _classification_frames()
    code = (
        "def evaluate(df_sub, df_labels, options):\n"
        "    raise ParticipantVisibleError('bad   ids\\nin row 3')\n"
    )

    with pytest.raises(EvaluationError) as exc_info:
        evaluate_predictions(submission, labels, {"required": {"weight": 1.0}}, code)

    assert exc_info.value.code == "EVALUATOR_PARTICIPANT_ERROR"
    # The student sees the message on one line
    assert str(exc_info.value) == "bad ids in row 3"


def test_a_custom_metric_named_like_no_built_in_one_keeps_its_value() -> None:
    labels = pd.DataFrame({"id": [1, 2], "label": ["the cat sat", "hello world"]})
    submission = pd.DataFrame({"id": [1, 2], "prediction": ["the cat sat", "hello world"]})
    code = "def evaluate(df_sub, df_labels, options):\n    return {'rouge_l': 0.25}\n"

    result = evaluate_predictions(submission, labels, {"rouge_l": {"weight": 1.0}}, code)

    assert result == {"rouge_l": 0.25}


def test_custom_evaluator_never_falls_back_to_the_server_interpreter(tmp_path) -> None:
    submission, labels = _classification_frames()
    code = "def evaluate(df_sub, df_labels, options):\n    return {'required': 1.0}\n"

    with (
        patch("config.Config.CUSTOM_EVALUATOR_PYTHON", str(tmp_path / "bin" / "python")),
        pytest.raises(EvaluationError) as exc_info,
    ):
        evaluate_predictions(submission, labels, {"required": {"weight": 1.0}}, code)

    assert exc_info.value.code == "EVALUATOR_ENV_MISSING"


@pytest.mark.parametrize(("content", "expected"), [("d" * 64 + "\n", "d" * 64), ("junk", None)])
def test_evaluator_environment_hash_is_read_next_to_the_interpreter(
    tmp_path, content: str, expected: str | None
) -> None:
    (tmp_path / "requirements.sha256").write_text(content)
    with patch("config.Config.CUSTOM_EVALUATOR_PYTHON", str(tmp_path / "bin" / "python")):
        assert evaluator_env_sha256() == expected


def test_failed_required_metric_is_not_renormalized() -> None:
    config = {
        "accuracy": {"weight": 0.5},
        "required_metric": {"weight": 0.5},
    }

    with pytest.raises(EvaluationError):
        calculate_weighted_score({"accuracy": 1.0, "required_metric": None}, config)


def test_map_50_95_includes_point_95() -> None:
    labels = pd.DataFrame({"id": [1], "label": [[{"label": "x"}]]})
    submission = pd.DataFrame({"id": [1], "prediction": [[{"label": "x"}]]})
    thresholds: list[float] = []

    def _capture_thresholds(_true, _pred, iou_thresholds):
        thresholds.extend(iou_thresholds)
        return 1.0

    with patch("services.evaluation.engine.compute_map_detection", side_effect=_capture_thresholds):
        evaluate_predictions(submission, labels, {"map_50_95": {"weight": 1.0}})

    assert thresholds[-1] == pytest.approx(0.95)
    assert len(thresholds) == 10


def test_detection_recall_matches_each_prediction_once() -> None:
    box = {"label": "x", "x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10}
    labels = pd.DataFrame({"id": [1], "label": [[box, box.copy()]]})
    submission = pd.DataFrame({"id": [1], "prediction": [[box.copy()]]})

    result = evaluate_predictions(submission, labels, {"recall": {"weight": 1.0}})

    assert result["recall"] == pytest.approx(0.5)


def test_parquet_metadata_limits_are_checked_before_read(tmp_path) -> None:
    parquet_path = tmp_path / "submission.parquet"
    pd.DataFrame({"id": [1, 2], "prediction": [0, 1]}).to_parquet(parquet_path)

    with pytest.raises(EvaluationError) as exc_info:
        read_parquet_bounded(
            parquet_path,
            max_file_bytes=parquet_path.stat().st_size,
            max_uncompressed_bytes=1024 * 1024,
            max_rows=1,
            max_columns=10,
        )

    assert exc_info.value.code == "EVALUATION_PARQUET_LIMIT_EXCEEDED"
