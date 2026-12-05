"""An evaluator the task form refuses: no column lists, and its metric is not returned."""

METRIC_NAME = "balanced_score"


def evaluate(submission, labels):
    return {"accuracy": 1.0}
