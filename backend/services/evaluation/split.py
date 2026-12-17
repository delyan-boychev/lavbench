"""Secret-keyed public/private evaluation splitting."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd
from pandas.api.types import infer_dtype

from services.evaluation.exceptions import EvaluationError
from services.evaluation.validation import (
    matched_order,
    validate_evaluation_frames,
    validate_label_ids,
)
from utils.split_key import derive_task_split_key as derive_task_split_key

logger = logging.getLogger(__name__)

# What json.dumps with these options builds on every call, built once
_JSON = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _identifier_bytes(value: Any) -> bytes:
    """Serialize scalar identifiers with a type tag for stable HMAC ordering."""
    if isinstance(value, np.datetime64):
        canonical = pd.Timestamp(value).isoformat()
        return f"datetime:{canonical}".encode()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, (pd.Timestamp, datetime, date)):
        canonical = pd.Timestamp(value).isoformat()
        return f"datetime:{canonical}".encode()
    try:
        serialized = _JSON.encode(value)
    except (TypeError, ValueError) as exc:
        raise EvaluationError(
            "EVALUATION_INVALID_ID",
            f"Evaluation identifier {value!r} is not a supported scalar value.",
        ) from exc
    return f"{type(value).__name__}:{serialized}".encode()


def split_ranks(values: list[Any], task_split_key: str) -> np.ndarray[Any, Any]:
    """Each identifier's place in the HMAC order of all of them."""
    try:
        key = bytes.fromhex(task_split_key)
    except ValueError as exc:
        raise EvaluationError(
            "EVALUATION_INVALID_SPLIT_KEY",
            "Task evaluation split key is invalid.",
        ) from exc
    if len(key) != hashlib.sha256().digest_size:
        raise EvaluationError(
            "EVALUATION_INVALID_SPLIT_KEY",
            "Task evaluation split key is invalid.",
        )
    digests = [hmac.digest(key, _identifier_bytes(value), "sha256") for value in values]
    ordered = sorted(range(len(values)), key=digests.__getitem__)
    ranks = np.empty(len(values), dtype=np.min_scalar_type(len(values)))
    ranks[ordered] = np.arange(len(values))
    return ranks


def public_mask(ranks: np.ndarray[Any, Any], percentage: int) -> np.ndarray[Any, Any]:
    """Which identifiers are public: the first *percentage* of them in HMAC order."""
    if not 0 <= percentage <= 100:
        raise EvaluationError(
            "EVALUATION_INVALID_SPLIT",
            "Public evaluation percentage must be between 0 and 100.",
        )
    count = int(len(ranks) * (percentage / 100.0))
    count = max(0, min(count, len(ranks)))
    if count == 0 and len(ranks) and percentage > 0:
        count = 1
    return np.asarray(ranks < count)


def _stored_ranks(values: list[Any], task_split_key: str, path: str) -> np.ndarray[Any, Any]:
    """The ranks any scoring process saved at *path*, else computed and saved there."""
    with contextlib.suppress(OSError, ValueError):
        stored: np.ndarray[Any, Any] = np.load(path, allow_pickle=False)
        if stored.shape == (len(values),) and stored.dtype.kind == "u":
            return stored
    ranks = split_ranks(values, task_split_key)
    staged = None
    try:
        handle, staged = tempfile.mkstemp(
            prefix=f"{os.path.basename(path)}.", suffix=".part", dir=os.path.dirname(path)
        )
        with os.fdopen(handle, "wb") as target:
            np.save(target, ranks, allow_pickle=False)
        os.replace(staged, path)
    except OSError as exc:
        # The ranks still serve this process; the next one computes them again
        logger.warning("Could not save the split ranks to %s: %s", path, exc)
        if staged is not None:
            with contextlib.suppress(OSError):
                os.remove(staged)
    return ranks


@dataclass(frozen=True)
class PreparedLabels:
    """A labels frame with what every score of it under one split key reuses."""

    frame: pd.DataFrame
    # The unique split ids (query ids for retrieval) in label order, and their HMAC ranks
    ids: pd.Series
    ranks: np.ndarray[Any, Any]
    # The id lookup and id kind of the one-to-one match; None sends every score to validation
    index: pd.Index | None
    kind: str
    # Why the labels cannot be split, raised once the submission passed validation
    problem: EvaluationError | None

    def nbytes(self) -> int:
        """The memory the entry holds, the id lookup's hash table included."""
        index = self.index.memory_usage() if self.index is not None else 0
        return int(self.frame.memory_usage(deep=True).sum()) + index + self.ranks.nbytes


def prepare_labels(frame: pd.DataFrame, task_split_key: str, ranks_path: str) -> PreparedLabels:
    """Validate the labels' own ids once and rank them, keeping the ranks at *ranks_path*."""
    no_ranks = np.zeros(0, dtype=np.uint8)
    try:
        validate_label_ids(frame)
    except EvaluationError as exc:
        return PreparedLabels(frame, pd.Series(dtype=object), no_ranks, None, "", exc)
    index = None
    if "query_id" in frame.columns:
        ids = frame["query_id"].drop_duplicates()
    else:
        # Validation hands out the labels on a fresh RangeIndex; so does the match
        if not frame.index.equals(pd.RangeIndex(len(frame))):
            frame = frame.reset_index(drop=True)
        ids = frame["id"]
        # A float16 id column has no pandas index, so its scores take the full validation
        with contextlib.suppress(NotImplementedError):
            index = pd.Index(ids)
            # Builds the hash table now, so the cache counts its memory
            index.get_indexer(index[:0])
    try:
        ranks = _stored_ranks(ids.tolist(), task_split_key, ranks_path)
    except EvaluationError as exc:
        return PreparedLabels(frame, ids, no_ranks, None, "", exc)
    return PreparedLabels(frame, ids, ranks, index, infer_dtype(ids, skipna=True), None)


def split_evaluation_frames(
    df_sub: pd.DataFrame, labels: PreparedLabels, public_percentage: int
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Validate and align inputs once, and split them using an unpredictable stable ordering."""
    order = None
    if labels.index is not None:
        order = matched_order(df_sub, labels.index, labels.kind)
    if order is None:
        df_sub, df_labels = validate_evaluation_frames(df_sub, labels.frame)
    else:
        df_sub, df_labels = df_sub.take(order), labels.frame
        df_sub.index = pd.RangeIndex(len(df_sub))
    if labels.problem is not None:
        raise labels.problem
    public = public_mask(labels.ranks, public_percentage)
    if "query_id" in df_labels.columns:
        public_ids = labels.ids[public].tolist()
        labels_public = df_labels["query_id"].isin(public_ids).to_numpy()
        sub_public = df_sub["query_id"].isin(public_ids).to_numpy()
    else:
        # The frames are aligned row for row, on unique ids in the labels' order
        labels_public = sub_public = public
    return (
        df_sub[sub_public],
        df_labels[labels_public],
        df_sub[~sub_public],
        df_labels[~labels_public],
    )
