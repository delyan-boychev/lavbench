"""Golden values: the rewritten metrics give the values of the implementations they replaced."""

from __future__ import annotations

import io

import numpy as np
import pandas as pd
import pytest
from PIL import Image

from services.evaluation import (
    EvaluationError,
    compute_map_detection,
    compute_meteor,
    compute_oks,
    compute_pck,
    compute_pixel_accuracy,
    compute_retrieval_metrics,
    compute_rouge,
    compute_segmentation_dice,
    compute_segmentation_iou,
    compute_wer,
    evaluate_predictions,
)
from services.scoring import classify

MAP_50_95 = [float(x) for x in np.arange(0.5, 0.951, 0.05)]
_TEXT = (
    "The cat cats sat sitting on a mat mats, dog dogs ran running quickly. Quick brown fox",
    "foxes jumped jumping over lazy laziness! Players played playing better best good goods",
    "nation national nationality connect connected connection; analysis analyses happily",
    "happiness generous generously run ran runner study studies studied 2024 A1 x",
)
WORDS = [word for line in _TEXT for word in line.split()]


def boxes(seed: int, images: int, max_boxes: int) -> tuple[list[list[dict]], list[list[dict]]]:
    """Ground truth and jittered predictions, with duplicates, misses and wrong labels."""
    rng = np.random.default_rng(seed)
    truth, pred = [], []
    for _ in range(images):
        k = int(rng.integers(0, max_boxes + 1))
        xy = rng.uniform(0, 200, (k, 2))
        wh = rng.uniform(5, 60, (k, 2))
        labels = rng.integers(0, 3, k)
        t = [
            {"x_min": a, "y_min": b, "x_max": a + w, "y_max": b + h, "label": int(c)}
            for (a, b), (w, h), c in zip(xy.tolist(), wh.tolist(), labels, strict=True)
        ]
        p = []
        for box in t:
            for _ in range(int(rng.integers(0, 3))):
                j = rng.normal(0, 6, 4).tolist()
                p.append(
                    {
                        "x_min": box["x_min"] + j[0],
                        "y_min": box["y_min"] + j[1],
                        "x_max": box["x_max"] + j[2],
                        "y_max": box["y_max"] + j[3],
                        "label": box["label"] if rng.random() < 0.85 else int(rng.integers(0, 3)),
                        "score": round(float(rng.random()), 1),
                    }
                )
        for _ in range(int(rng.integers(0, 3))):
            a, b = rng.uniform(0, 200, 2).tolist()
            p.append({"x_min": a, "y_min": b, "x_max": a + 20, "y_max": b + 20, "label": 0})
        truth.append(t)
        pred.append(p)
    return truth, pred


EDGE_BOXES: tuple[list[list[dict]], list[list[dict]]] = (
    [
        [],
        [],
        [{"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10, "label": "a"}],
        [{"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10, "label": "a"}],
        [{"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10, "label": "a"}],
        [{"x_min": 0, "y_min": 0, "x_max": 0, "y_max": 0, "label": "a"}],
        [{"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10}, {"x_max": 4, "y_max": 4}],
        [
            {"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10, "label": 1},
            {"x_min": 5, "y_min": 0, "x_max": 15, "y_max": 10, "label": 1},
        ],
    ],
    [
        [],
        [{"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10, "label": "a"}],
        [],
        [{"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10, "label": "b"}],
        [
            {"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10, "label": "a", "score": 0.5},
            {"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 9, "label": "a", "score": 0.5},
            {"x_min": 1, "y_min": 1, "x_max": 10, "y_max": 10, "label": "a"},
        ],
        [{"x_min": 0, "y_min": 0, "x_max": 0, "y_max": 0, "label": "a"}],
        [{"x_min": 0, "y_min": 0, "x_max": 10, "y_max": 10}, {"x_min": 0, "x_max": 4, "y_max": 4}],
        [
            {"x_min": 2, "y_min": 0, "x_max": 12, "y_max": 10, "label": 1, "score": 0.9},
            {"x_min": 4, "y_min": 0, "x_max": 14, "y_max": 10, "label": 1, "score": 0.8},
        ],
    ],
)


def sentences(seed: int, rows: int, words: int) -> tuple[list[str], list[str]]:
    """References and edited predictions over inflected English words with punctuation."""
    rng = np.random.default_rng(seed)
    refs, hyps = [], []
    for _ in range(rows):
        ref = [str(w) for w in rng.choice(WORDS, int(rng.integers(0, words + 1)))]
        hyp = [w if rng.random() < 0.7 else str(rng.choice(WORDS)) for w in ref]
        if hyp and rng.random() < 0.5:
            cut = int(rng.integers(0, len(hyp)))
            hyp = hyp[cut:] + hyp[:cut]
        if rng.random() < 0.2:
            hyp = hyp[: len(hyp) // 2]
        refs.append(" ".join(ref))
        hyps.append(" ".join(hyp))
    return refs, hyps


def masks(seed: int, count: int) -> tuple[list[bytes], list[bytes]]:
    """PNG and raw masks, some of them empty, smaller or of another size."""
    rng = np.random.default_rng(seed)
    truth, pred = [], []
    for index in range(count):
        size = int(rng.integers(4, 40))
        a = (rng.random((size, size)) > 0.5).astype(np.uint8) * 255
        b = np.where(rng.random((size, size)) < 0.8, a, 255 - a).astype(np.uint8)
        kind = index % 5
        if kind == 0:
            truth.append(a.tobytes())
            pred.append(b.tobytes())
        elif kind == 1:
            truth.append(a.tobytes())
            pred.append(b.tobytes()[: size * size // 2])
        elif kind == 2:
            truth.append(b"")
            pred.append(b.tobytes())
        else:
            truth.append(_png(a))
            pred.append(_png(b))
    return truth, pred


def _png(pixels: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    Image.fromarray(pixels).save(buffer, format="PNG")
    return buffer.getvalue()


def poses(seed: int, count: int, keypoints: int) -> tuple[list[list[float]], list[list[float]]]:
    rng = np.random.default_rng(seed)
    truth = rng.uniform(0, 1, (count, keypoints * 2))
    pred = truth + rng.normal(0, 0.04, truth.shape)
    return truth.tolist(), pred.tolist()


def retrieval(seed: int, queries: int, docs: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Ranked documents with tied scores, and relevant sets some rankings miss entirely."""
    rng = np.random.default_rng(seed)
    q = np.repeat(np.arange(queries), docs)
    d = np.tile(np.arange(docs), queries)
    predicted = pd.DataFrame({"query_id": q, "doc_id": d, "score": rng.integers(0, 6, q.size)})
    predicted = predicted.sample(frac=1.0, random_state=seed).reset_index(drop=True)
    relevant = [
        (query, int(doc))
        for query in range(queries)
        for doc in rng.choice(docs + 5, int(rng.integers(1, 6)), replace=False)
    ]
    return pd.DataFrame(relevant, columns=["query_id", "doc_id"]), predicted


# ── Values of the replaced implementations on the same inputs ──


def test_map_matches_the_replaced_loop() -> None:
    truth, pred = boxes(1, 300, 8)
    assert compute_map_detection(truth, pred, [0.5]) == 0.16694051323456086
    assert compute_map_detection(truth, pred, [0.75]) == 0.04267823372615039
    assert compute_map_detection(truth, pred, MAP_50_95) == 0.06852316057839866


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (0, (1.0, 1.0, 1.0)),
        (1, (0.0, 0.0, 0.0)),
        (2, (0.0, 0.0, 0.0)),
        (3, (0.0, 0.0, 0.0)),
        (4, (0.3333333333333333, 0.3333333333333333, 0.33333333333333337)),
        (5, (0.0, 0.0, 0.0)),
        (6, (1.0, 1.0, 1.0)),
        (7, (1.0, 0.25, 0.475)),
    ],
)
def test_map_edge_cases(row: int, expected: tuple[float, float, float]) -> None:
    truth, pred = [EDGE_BOXES[0][row]], [EDGE_BOXES[1][row]]
    got = tuple(compute_map_detection(truth, pred, th) for th in ([0.5], [0.75], MAP_50_95))
    assert got == expected


def test_map_edge_cases_together() -> None:
    truth, pred = EDGE_BOXES
    assert compute_map_detection(truth, pred, [0.5]) == 0.4166666666666667
    assert compute_map_detection(truth, pred, [0.75]) == 0.32291666666666663
    assert compute_map_detection(truth, pred, MAP_50_95) == 0.3510416666666666


def test_rouge_matches_rouge_score() -> None:
    refs, hyps = sentences(2, 200, 40)
    expected = {
        "rouge1": 0.677078984259662,
        "rouge2": 0.41150571523987695,
        "rougeL": 0.5756967859301632,
    }
    for rouge_type, value in expected.items():
        got = float(
            np.mean([compute_rouge(a, b, rouge_type) for a, b in zip(refs, hyps, strict=True)])
        )
        assert got == value


def test_meteor_matches_nltk() -> None:
    refs, hyps = sentences(3, 150, 30)
    assert float(np.mean([compute_meteor(a, b) for a, b in zip(refs, hyps, strict=True)])) == (
        0.5614480024206494
    )


def test_binary_masks_keep_their_overlap_scores() -> None:
    truth, pred = masks(4, 60)
    assert compute_segmentation_iou(truth, pred) == 0.523884394835264
    assert compute_segmentation_dice(truth, pred) == 0.6320543275132079
    assert compute_pixel_accuracy(truth, pred) == 0.6329482674896237


# Hand-computed 3x4 masks: pixel values are class labels and 0 is the background
BINARY_TRUTH = [[0, 0, 1, 1], [0, 0, 1, 1], [0, 0, 0, 0]]
BINARY_PRED = [[0, 1, 1, 1], [0, 0, 1, 0], [0, 0, 0, 0]]
CLASS_TRUTH = [[0, 1, 2, 2], [0, 1, 2, 2], [3, 3, 0, 0]]
CLASS_PRED = [[0, 1, 1, 2], [0, 2, 2, 2], [3, 0, 0, 0]]


def _scores(truth: list[list[int]], pred: list[list[int]], scale: int = 1) -> tuple[float, ...]:
    t = [_png((np.array(truth) * scale).astype(np.uint8))]
    p = [_png(np.array(pred, dtype=np.uint8))]
    return (
        compute_pixel_accuracy(t, p),
        compute_segmentation_iou(t, p),
        compute_segmentation_dice(t, p),
    )


def test_two_dimensional_binary_masks_score_pixels() -> None:
    # 10 of 12 pixels agree; the foreground shares 3 pixels of 5, and 4 + 4 are marked
    assert _scores(BINARY_TRUTH, BINARY_PRED) == pytest.approx((10 / 12, 3 / 5, 6 / 8))


def test_multi_level_masks_score_each_class() -> None:
    # Classes 1, 2 and 3 share 1 of 3, 3 of 5 and 1 of 2 pixels; 9 of 12 pixels agree
    iou = (1 / 3 + 3 / 5 + 1 / 2) / 3
    dice = (2 / 4 + 6 / 8 + 2 / 3) / 3
    assert _scores(CLASS_TRUTH, CLASS_PRED) == pytest.approx((9 / 12, iou, dice))


def test_a_prediction_must_use_the_labels_values() -> None:
    # Labels marked 255 and a prediction marked 1 are different classes; 7 background pixels agree
    assert _scores(BINARY_TRUTH, BINARY_PRED, scale=255) == pytest.approx((7 / 12, 0.0, 0.0))


def test_masks_without_foreground() -> None:
    empty = [[0] * 4] * 3
    assert _scores(empty, empty) == (1.0, 0.0, 0.0)


def test_a_missing_mask_scores_zero() -> None:
    truth = [_png(np.array(BINARY_TRUTH, dtype=np.uint8))]
    for metric in (compute_pixel_accuracy, compute_segmentation_iou, compute_segmentation_dice):
        assert metric(truth, [b""]) == 0.0


@pytest.mark.parametrize("metric", ["pixel_accuracy", "mean_iou", "dice"])
def test_a_mask_of_another_shape_fails_as_the_students_file(metric: str) -> None:
    labels = pd.DataFrame({"id": [1], "label": [_png(np.zeros((3, 4), dtype=np.uint8))]})
    submission = pd.DataFrame({"id": [1], "prediction": [_png(np.zeros((3, 5), dtype=np.uint8))]})
    with pytest.raises(EvaluationError) as exc_info:
        evaluate_predictions(submission, labels, {metric: {"weight": 1.0}})
    assert exc_info.value.code == "EVALUATION_MASK_SHAPE_MISMATCH"
    assert str(exc_info.value) == "A predicted mask has shape (3, 5), its label (3, 4)."
    # The student's run fails and counts, as every other defect scoring finds in a file
    outcome = classify(exc_info.value)
    assert (outcome.status, outcome.detailed_status, outcome.fields) == (
        "failed",
        "failed",
        {"failure_code": "invalid_output"},
    )


def test_keypoints_match_the_replaced_loop() -> None:
    truth, pred = poses(5, 500, 17)
    assert compute_oks(truth, pred) == 0.6142287850379944
    assert compute_pck(truth, pred, 0.05) == 0.5490588235294118
    assert compute_pck(truth, pred, 0.1) == 0.9604705882352942


def test_ragged_keypoints_are_scored_row_by_row() -> None:
    truth, pred = poses(5, 500, 17)
    truth, pred = truth[:5], pred[:5]
    truth += [[0.1, 0.2, 0.3], [], [0.5, 0.5]]
    pred += [[0.1, 0.2, 0.3], [], [0.5, 0.6, 0.1, 0.1]]
    assert np.isnan(compute_oks(truth, pred))
    assert compute_pck(truth, pred, 0.05) == 0.2867647058823529


def test_retrieval_matches_the_replaced_loop() -> None:
    truth, pred = retrieval(6, 120, 30)
    assert compute_retrieval_metrics(truth, pred, 5) == {
        "ndcg_5": 0.23641895523579645,
        "mrr": 0.22921210684881568,
        "recall_5": 0.15333333333333332,
    }
    assert compute_retrieval_metrics(truth, pred, 10) == {
        "ndcg_10": 0.2942464418827933,
        "mrr": 0.22921210684881568,
        "recall_10": 0.28138888888888886,
    }


# ── WER against jiwer 4.0 ──


def test_wer_matches_jiwer() -> None:
    refs, hyps = sentences(7, 300, 30)
    rates = [compute_wer(a, b) for a, b in zip(refs, hyps, strict=True) if a]
    assert float(np.mean(rates)) == pytest.approx(0.5455705374169507, abs=1e-15)


@pytest.mark.parametrize(
    ("reference", "prediction", "expected"),
    [
        ("the cat sat", "the cat sat", 0.0),
        ("the cat", "xyz abc def ghi", 2.0),
        ("a b c d", "a x c", 0.5),
        ("one two three", "three two one", 0.6666666666666666),
        ("", "", 0.0),
        ("", "the cat", 1.0),
        ("the cat sat", "", 1.0),
    ],
)
def test_wer_cases(reference: str, prediction: str, expected: float) -> None:
    assert compute_wer(reference, prediction) == expected


def test_wer_is_averaged_over_rows_and_lower_is_better() -> None:
    from models.naming import is_metric_lower_better

    labels = pd.DataFrame({"id": [1, 2], "label": ["a b c d", "a b"]})
    submission = pd.DataFrame({"id": [1, 2], "prediction": ["a x c", "a b c d e f"]})
    result = evaluate_predictions(submission, labels, {"wer": {"weight": 1.0}})
    assert result["wer"] == (0.5 + 2.0) / 2
    assert is_metric_lower_better("wer")
