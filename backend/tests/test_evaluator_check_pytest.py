"""The upload self-test of custom evaluators (services.evaluator_check)."""

from __future__ import annotations

import pandas as pd
import pytest

from services.evaluator_check import custom_option_sets, read_sample, self_test_problem

GOOD = "def evaluate(submission, labels, options):\n    return {'my_metric': 1.0}\n"


@pytest.fixture
def sample(tmp_path):
    ids = list(range(50))
    labels = tmp_path / "labels.parquet"
    predictions = tmp_path / "baseline_submission.parquet"
    pd.DataFrame({"id": ids, "y": [1] * 50}).to_parquet(labels, index=False)
    pd.DataFrame({"id": ids, "pred": [1] * 50}).to_parquet(predictions, index=False)
    return read_sample((str(labels), str(predictions)))


def test_a_working_evaluator_passes_with_and_without_a_sample(sample):
    config = {"my_metric": {"direction": "max"}}
    assert self_test_problem(GOOD, None, config) is None
    assert self_test_problem(GOOD, sample, config) is None


def test_a_script_without_evaluate_is_refused_before_any_sample():
    reason, message, _cause = self_test_problem("x = 1\n", None, {})
    assert reason == "evaluator_invalid_script"
    assert "evaluate" in message


def test_a_crash_on_the_sample_names_the_exception(sample):
    code = "def evaluate(submission, labels, options):\n    return {'m': 1 / 0}\n"
    reason, _message, cause = self_test_problem(code, sample, {"m": {}})
    assert reason == "evaluator_crashed"
    assert "ZeroDivisionError" in cause


def test_a_configured_metric_it_does_not_return_is_refused(sample):
    config = {"my_metric": {}, "other_metric": {}}
    reason, _message, cause = self_test_problem(GOOD, sample, config)
    assert reason == "evaluator_metric_missing"
    assert cause == "other_metric"


def test_rejecting_the_baseline_is_reported_with_its_message(sample):
    code = (
        "def evaluate(submission, labels, options):\n"
        "    raise ParticipantVisibleError('ids out of order')\n"
    )
    reason, _message, cause = self_test_problem(code, sample, {"m": {}})
    assert reason == "evaluator_rejected_sample"
    assert cause == "ids out of order"


def test_a_slow_evaluator_hits_the_self_test_limit(sample, monkeypatch):
    from config import Config

    monkeypatch.setattr(Config, "EVALUATOR_SELF_TEST_TIME_LIMIT_SECONDS", 2)
    code = "def evaluate(submission, labels, options):\n    while True:\n        pass\n"
    reason, _message, _cause = self_test_problem(code, sample, {"m": {}})
    assert reason == "evaluator_timeout"


def test_each_option_set_runs_once():
    config = {
        "rmse": {"direction": "min"},
        "a": {"options": {"k": 1}},
        "b": {"options": {"k": 1}},
        "c": {"options": {"k": 2}},
        "_private": {},
    }
    groups = custom_option_sets(config)
    assert sorted(groups.values()) == [["a", "b"], ["c"]]
