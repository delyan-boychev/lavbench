"""Secret-keyed public/private evaluation splitting."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections import OrderedDict
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from services.evaluation.exceptions import EvaluationError
from services.evaluation.validation import validate_evaluation_frames
from utils.split_key import derive_task_split_key as derive_task_split_key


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
        serialized = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise EvaluationError(
            "EVALUATION_INVALID_ID",
            f"Evaluation identifier {value!r} is not a supported scalar value.",
        ) from exc
    return f"{type(value).__name__}:{serialized}".encode()


def _public_mask(values: list[Any], percentage: int, task_split_key: str) -> np.ndarray[Any, Any]:
    """Which identifiers are public: the first *percentage* of them in HMAC order."""
    if not 0 <= percentage <= 100:
        raise EvaluationError(
            "EVALUATION_INVALID_SPLIT",
            "Public evaluation percentage must be between 0 and 100.",
        )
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

    digests = [hmac.new(key, _identifier_bytes(value), hashlib.sha256).digest() for value in values]
    ordered = sorted(range(len(values)), key=digests.__getitem__)
    count = int(len(ordered) * (percentage / 100.0))
    count = max(0, min(count, len(ordered)))
    if count == 0 and ordered and percentage > 0:
        count = 1
    public = np.zeros(len(values), dtype=bool)
    public[ordered[:count]] = True
    return public


# The split depends only on the label ids, the key and the percentage, so each task's
# HMAC ordering (most of the scoring time) is computed once per scoring process; a mask
# takes a byte per identifier, so every task of a contest fits
_PUBLIC_MASK_CACHE: OrderedDict[tuple[str, int, str], np.ndarray[Any, Any]] = OrderedDict()
_PUBLIC_MASK_CACHE_SIZE = 32


def _ids_digest(identifiers: pd.Series) -> str:
    hashed = pd.util.hash_pandas_object(identifiers, index=False).to_numpy().tobytes()
    kind = f"{identifiers.dtype}:{pd.api.types.infer_dtype(identifiers, skipna=True)}"
    return hashlib.sha256(kind.encode() + hashed).hexdigest()


def _cached_public_mask(
    identifiers: pd.Series, percentage: int, task_split_key: str
) -> np.ndarray[Any, Any]:
    cache_key = (task_split_key, percentage, _ids_digest(identifiers))
    cached = _PUBLIC_MASK_CACHE.get(cache_key)
    if cached is not None:
        _PUBLIC_MASK_CACHE.move_to_end(cache_key)
        return cached
    public = _public_mask(identifiers.tolist(), percentage, task_split_key)
    _PUBLIC_MASK_CACHE[cache_key] = public
    while len(_PUBLIC_MASK_CACHE) > _PUBLIC_MASK_CACHE_SIZE:
        _PUBLIC_MASK_CACHE.popitem(last=False)
    return public


def split_evaluation_frames(
    df_sub: pd.DataFrame,
    df_labels: pd.DataFrame,
    public_percentage: int,
    task_split_key: str,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Validate and align inputs once, and split them using an unpredictable stable ordering."""
    df_sub, df_labels = validate_evaluation_frames(df_sub, df_labels)
    retrieval = "query_id" in df_labels.columns
    split_column = "query_id" if retrieval else "id"
    identifiers = df_labels[split_column].drop_duplicates()
    public = _cached_public_mask(identifiers, public_percentage, task_split_key)
    if retrieval:
        public_ids = set(identifiers[public].tolist())
        labels_public = df_labels[split_column].isin(public_ids).to_numpy()
        sub_public = df_sub[split_column].isin(public_ids).to_numpy()
    else:
        # Validation aligned the frames row for row, on unique ids in the labels' order
        labels_public = sub_public = public
    return (
        df_sub[sub_public],
        df_labels[labels_public],
        df_sub[~sub_public],
        df_labels[~labels_public],
    )
