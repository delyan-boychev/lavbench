"""The prepared split gives today's membership, aligned frames and errors, and keeps its ranks."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from services.evaluation import (
    EvaluationError,
    derive_task_split_key,
    prepare_labels,
    split_evaluation_frames,
    validate_evaluation_frames,
)

KEY = derive_task_split_key("split-secret", "split-task")
PERCENTAGES = (0, 1, 30, 50, 99, 100)


# ── The split before prepared labels, kept verbatim as the reference ──


def _reference_bytes(value: Any) -> bytes:
    if isinstance(value, np.datetime64):
        return f"datetime:{pd.Timestamp(value).isoformat()}".encode()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, (pd.Timestamp, dt.datetime, dt.date)):
        return f"datetime:{pd.Timestamp(value).isoformat()}".encode()
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"{type(value).__name__}:{serialized}".encode()


def _reference_mask(values: list[Any], percentage: int, key_hex: str) -> np.ndarray[Any, Any]:
    key = bytes.fromhex(key_hex)
    digests = [hmac.new(key, _reference_bytes(value), hashlib.sha256).digest() for value in values]
    ordered = sorted(range(len(values)), key=digests.__getitem__)
    count = max(0, min(int(len(ordered) * (percentage / 100.0)), len(ordered)))
    if count == 0 and ordered and percentage > 0:
        count = 1
    public = np.zeros(len(values), dtype=bool)
    public[ordered[:count]] = True
    return public


def _reference_split(
    df_sub: pd.DataFrame, df_labels: pd.DataFrame, percentage: int, key: str
) -> tuple[pd.DataFrame, ...]:
    df_sub, df_labels = validate_evaluation_frames(df_sub, df_labels)
    column = "query_id" if "query_id" in df_labels.columns else "id"
    identifiers = df_labels[column].drop_duplicates()
    public = _reference_mask(identifiers.tolist(), percentage, key)
    if column == "query_id":
        public_ids = set(identifiers[public].tolist())
        labels_public = df_labels[column].isin(public_ids).to_numpy()
        sub_public = df_sub[column].isin(public_ids).to_numpy()
    else:
        labels_public = sub_public = public
    return (
        df_sub[sub_public],
        df_labels[labels_public],
        df_sub[~sub_public],
        df_labels[~labels_public],
    )


# ── Cases ──


def _strings(n: int) -> list[str]:
    odd = ["é-1", 'quo"te', "back\\slash", "tab\tid", "😀"]
    return odd + [f"row-{i}" for i in range(n - len(odd))]


ID_COLUMNS = {
    "int": lambda n: np.arange(10_000, 10_000 + n, dtype=np.int64),
    "string": _strings,
    "float": lambda n: np.arange(n) / 4,
    "datetime": lambda n: pd.date_range("2026-01-01", periods=n, freq="min"),
    "datetime_tz": lambda n: pd.date_range("2026-01-01", periods=n, freq="h", tz="Europe/Sofia"),
    "date": lambda n: [dt.date(2026, 1, 1) + dt.timedelta(days=i) for i in range(n)],
}


def _frames(kind: str, n: int = 300, seed: int = 0) -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    ids = pd.Series(ID_COLUMNS[kind](n))
    n = len(ids)
    labels = pd.DataFrame({"id": ids.iloc[rng.permutation(n)].to_numpy(), "label": rng.random(n)})
    submission = labels.sample(frac=1, random_state=seed + 1).rename(
        columns={"label": "prediction"}
    )
    # A submission index that is not the default, which alignment must drop
    submission.index = submission.index + 7
    return submission, labels


def _prepared(tmp_path: Path, labels: pd.DataFrame, key: str = KEY) -> Any:
    return prepare_labels(labels, key, str(tmp_path / "ranks.npy"))


def _assert_same(got: tuple[pd.DataFrame, ...], expected: tuple[pd.DataFrame, ...]) -> None:
    for frame, reference in zip(got, expected, strict=True):
        pd.testing.assert_frame_equal(frame, reference)


@pytest.mark.parametrize("kind", sorted(ID_COLUMNS))
def test_membership_and_aligned_frames_match_the_reference(tmp_path: Path, kind: str) -> None:
    submission, labels = _frames(kind)
    prepared = _prepared(tmp_path, labels)
    for percentage in PERCENTAGES:
        # A matching submission never reaches the full validation
        with patch(
            "services.evaluation.split.validate_evaluation_frames",
            side_effect=AssertionError("the full validation ran"),
        ):
            got = split_evaluation_frames(submission, prepared, percentage)
        _assert_same(got, _reference_split(submission, labels, percentage, KEY))


def test_boolean_ids_align(tmp_path: Path) -> None:
    # The reference's .loc read boolean ids as a row mask and failed on them
    labels = pd.DataFrame({"id": [True, False], "label": [1, 0]})
    submission = pd.DataFrame({"id": [False, True], "prediction": [0, 1]})
    sub_public, labels_public, sub_private, labels_private = split_evaluation_frames(
        submission, _prepared(tmp_path, labels), 50
    )
    assert sub_public["id"].tolist() == labels_public["id"].tolist()
    assert sub_private["prediction"].tolist() == labels_private["label"].tolist()
    assert len(labels_public) == len(labels_private) == 1


def test_retrieval_membership_matches_the_reference(tmp_path: Path) -> None:
    rng = np.random.default_rng(5)
    for queries in (np.arange(80), np.array([f"q-{i}" for i in range(80)], dtype=object)):
        labels = pd.DataFrame(
            {"query_id": np.repeat(rng.permutation(queries), 3), "doc_id": [1, 2, 3] * 80}
        )
        submission = labels.assign(score=rng.random(240)).sample(frac=1, random_state=6)
        prepared = prepare_labels(labels, KEY, str(tmp_path / f"{queries.dtype}.npy"))
        for percentage in PERCENTAGES:
            got = split_evaluation_frames(submission, prepared, percentage)
            _assert_same(got, _reference_split(submission, labels, percentage, KEY))


@pytest.mark.parametrize(
    "submission",
    [
        # Compatible ids of another dtype take the full validation and still align
        pd.DataFrame({"id": np.arange(300, 0, -1, dtype=np.float64), "prediction": 1.0}),
        pd.DataFrame({"id": np.arange(300, 0, -1, dtype=np.int32), "prediction": 1.0}),
    ],
)
def test_ids_of_another_dtype_fall_back_to_the_same_result(
    tmp_path: Path, submission: pd.DataFrame
) -> None:
    labels = pd.DataFrame({"id": np.arange(1, 301), "label": 1.0})
    prepared = _prepared(tmp_path, labels)
    got = split_evaluation_frames(submission, prepared, 30)
    _assert_same(got, _reference_split(submission, labels, 30, KEY))


def _rejections(kind: str) -> list[tuple[str, pd.DataFrame, pd.DataFrame]]:
    submission, labels = _frames(kind, n=40)
    ids = labels["id"]
    other = pd.Series(ID_COLUMNS["string" if kind == "int" else "int"](40))
    with_null = submission.astype({"id": object})
    with_null.iloc[3, 0] = None
    duplicated = submission.copy()
    duplicated.iloc[0, 0] = duplicated.iloc[1, 0]
    unexpected = submission.copy()
    unexpected.iloc[0, 0] = "zz-new" if kind == "string" else 10**9
    labels_null = labels.astype({"id": object})
    labels_null.iloc[0, 0] = None
    labels_duplicated = labels.copy()
    labels_duplicated.iloc[0, 0] = ids.iloc[1]
    return [
        ("duplicate ids", duplicated, labels),
        ("missing ids", submission.iloc[1:], labels),
        ("unexpected ids", unexpected, labels),
        ("extra row", pd.concat([submission, unexpected.iloc[:1]]), labels),
        ("wrong type", submission.assign(id=other.to_numpy()), labels),
        ("null id", with_null, labels),
        ("nan id", submission.assign(id=np.nan), labels),
        ("non-scalar id", submission.assign(id=[[i] for i in range(40)]), labels),
        ("no id column", submission.rename(columns={"id": "key"}), labels),
        ("empty submission", submission.iloc[:0], labels),
        ("null label id", submission, labels_null),
        ("duplicate label id", submission, labels_duplicated),
        ("no labels id column", submission, labels.rename(columns={"id": "key"})),
    ]


@pytest.mark.parametrize("kind", ["int", "string"])
def test_every_rejection_keeps_its_code_and_message(tmp_path: Path, kind: str) -> None:
    for case, submission, labels in _rejections(kind):
        with pytest.raises(EvaluationError) as expected:
            _reference_split(submission, labels, 30, KEY)
        prepared = prepare_labels(labels, KEY, str(tmp_path / f"{case}.npy"))
        with pytest.raises(EvaluationError) as got:
            split_evaluation_frames(submission, prepared, 30)
        assert (got.value.code, str(got.value)) == (expected.value.code, str(expected.value)), case


def test_an_unsupported_label_id_fails_after_the_submission_checks(tmp_path: Path) -> None:
    labels = pd.DataFrame({"id": [b"a", b"b"], "label": [0, 1]})
    prepared = _prepared(tmp_path, labels)
    with pytest.raises(EvaluationError) as exc_info:
        split_evaluation_frames(labels.rename(columns={"label": "prediction"}), prepared, 50)
    assert exc_info.value.code == "EVALUATION_INVALID_ID"
    # A broken submission is still reported first, as before
    with pytest.raises(EvaluationError) as exc_info:
        split_evaluation_frames(pd.DataFrame({"key": [1]}), prepared, 50)
    assert exc_info.value.code == "EVALUATION_MISSING_ID_COLUMN"


def test_ranks_are_saved_once_and_reused(tmp_path: Path) -> None:
    submission, labels = _frames("string")
    first = _prepared(tmp_path, labels)
    assert (tmp_path / "ranks.npy").is_file()
    assert sorted(tmp_path.iterdir()) == [tmp_path / "ranks.npy"]
    # Another scoring process reads them and computes no HMAC
    with patch("services.evaluation.split.split_ranks", side_effect=AssertionError("HMAC ran")):
        second = _prepared(tmp_path, labels)
    np.testing.assert_array_equal(first.ranks, second.ranks)
    _assert_same(
        split_evaluation_frames(submission, second, 30),
        _reference_split(submission, labels, 30, KEY),
    )


def test_ranks_of_other_ids_are_computed_again(tmp_path: Path) -> None:
    _, labels = _frames("int", n=50)
    np.save(tmp_path / "ranks.npy", np.arange(10, dtype=np.uint8))
    prepared = _prepared(tmp_path, labels)
    assert len(prepared.ranks) == 50
    assert len(np.load(tmp_path / "ranks.npy")) == 50


def test_ranks_that_cannot_be_saved_still_split(tmp_path: Path, caplog) -> None:
    submission, labels = _frames("int", n=50)
    prepared = prepare_labels(labels, KEY, str(tmp_path / "missing" / "ranks.npy"))
    _assert_same(
        split_evaluation_frames(submission, prepared, 50),
        _reference_split(submission, labels, 50, KEY),
    )
    assert "Could not save the split ranks" in caplog.text
