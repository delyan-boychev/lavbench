"""Robust metric computations for the Parquet evaluation engine.

Decompression helpers, the available-metrics registry, and every standard
metric function (classification, regression, image, audio, NLP, detection,
retrieval).
"""

from __future__ import annotations

import functools
import logging
import math
import os
from typing import Any

import numpy as np
import pandas as pd

from services.evaluation.exceptions import EvaluationError

logger = logging.getLogger(__name__)

# Caps for every image decoded host-side (masks, psnr, ssim). PIL's own default
# DecompressionBombWarning threshold is ~89M pixels; enforce explicit,
# configurable caps before any pixel data is decoded
MAX_MASK_IMAGE_PIXELS = int(os.environ.get("MAX_MASK_IMAGE_PIXELS", 50 * 1024 * 1024))
MAX_MASK_IMAGE_DIM = int(os.environ.get("MAX_MASK_IMAGE_DIM", 16384))

# ── 0. DECOMPRESSION HELPERS ──


def _open_bounded_image(data: bytes) -> Any:
    """The image in *data*, opened without decoding, or None when it exceeds the caps."""
    import io

    from PIL import Image

    image = Image.open(io.BytesIO(data))
    # Guard against decompression bombs: cap total pixels and per-axis dimensions before
    # the image is ever decoded
    if (
        0 < image.width <= MAX_MASK_IMAGE_DIM
        and 0 < image.height <= MAX_MASK_IMAGE_DIM
        and image.width * image.height <= MAX_MASK_IMAGE_PIXELS
    ):
        return image
    logger.warning(
        "Rejecting oversized image (%dx%d) exceeding caps %dx%d / %d pixels",
        image.width,
        image.height,
        MAX_MASK_IMAGE_DIM,
        MAX_MASK_IMAGE_DIM,
        MAX_MASK_IMAGE_PIXELS,
    )
    image.close()
    return None


def decode_mask_bytes(b: bytes) -> Any:
    """Decode mask bytes to raw pixel array, handling compressed image formats."""
    if not b:
        return np.array([], dtype=np.uint8)
    if b[:4] == b"\x89PNG" or b[:2] == b"\xff\xd8":
        try:
            image = _open_bounded_image(b)
            if image is None:
                return np.array([], dtype=np.uint8)
            with image:
                return np.array(image.convert("L"), dtype=np.uint8)
        except Exception:
            logger.debug("Failed to decode image with PIL, falling back to raw bytes")
    return np.frombuffer(b, dtype=np.uint8)


def _bounded_pair(ref: bytes, hyp: bytes, mode: str) -> tuple[Any, Any] | None:
    """Both images decoded in *mode*, the prediction resized to the reference's size, or None
    when either exceeds the pixel caps."""
    ref_image = _open_bounded_image(ref)
    hyp_image = _open_bounded_image(hyp)
    if ref_image is None or hyp_image is None:
        return None
    if hyp_image.size != ref_image.size:
        hyp_image = hyp_image.resize(ref_image.size)
    return np.array(ref_image.convert(mode)), np.array(hyp_image.convert(mode))


# ── 1. TASK TYPE SCHEMAS & METRICS CONFIG ──


AVAILABLE_METRICS = {
    "accuracy": {"balanced": ["false", "true"]},
    "f1": {"average": ["macro", "micro", "weighted", "binary"]},
    "precision": {"average": ["macro", "micro", "weighted", "binary"]},
    "recall": {"average": ["macro", "micro", "weighted", "binary"]},
    "cohen_kappa": {},
    "matthews_corrcoef": {},
    "auc_roc": {
        "average": ["macro", "micro", "weighted"],
        "multi_class": ["raise", "ovr", "ovo"],
    },
    "logloss": {},
    "brier_score": {},
    "rmse": {"shape": "string", "multioutput": ["uniform_average", "raw_values"]},
    "mse": {"shape": "string", "multioutput": ["uniform_average", "raw_values"]},
    "mae": {"shape": "string", "multioutput": ["uniform_average", "raw_values"]},
    "r_squared": {},
    "mape": {},
    "median_ae": {},
    "seqeval_f1": {},
    "seqeval_precision": {},
    "seqeval_recall": {},
    "bleu": {},
    "rouge": {"rouge_type": ["rouge1", "rouge2", "rougeL"]},
    "meteor": {},
    "chrf": {"beta": ["1", "2", "3"]},
    "wer": {},
    "exact_match": {},
    "map_50": {},
    "map_75": {},
    "map_50_95": {},
    "mean_iou": {},
    "dice": {},
    "pixel_accuracy": {},
    "oks": {},
    "pck": {"threshold": ["0.01", "0.02", "0.05", "0.1", "0.15", "0.2"]},
    "psnr": {},
    "ssim": {},
    "snr": {},
    "mel_lsd": {},
    "si_sdr": {},
    "ndcg_k": {"k": ["5", "10", "20", "50", "100"]},
    "mrr": {},
    "recall_k": {"k": ["5", "10", "20", "50", "100"]},
    "adjusted_rand_index": {},
    "normalized_mutual_info": {},
    "adjusted_mutual_info": {},
    "v_measure": {},
}

# ── 3. METRIC COMPUTATIONS ──
# Text metrics call their libraries directly: a missing package or NLTK corpus raises and
# fails the score step as a platform error instead of scoring a different metric

# Distinct words whose stems and WordNet synsets a scoring process remembers
_WORD_CACHE_SIZE = 1 << 16


class _CachedStemmer:
    """NLTK's Porter stemmer, as ROUGE and METEOR use it, remembering stems as words repeat."""

    def __init__(self) -> None:
        from nltk.stem.porter import PorterStemmer

        self.stem = functools.lru_cache(maxsize=_WORD_CACHE_SIZE)(PorterStemmer().stem)


class _CachedWordNet:
    """The WordNet lookups METEOR makes, remembered per word."""

    def __init__(self) -> None:
        from nltk.corpus import wordnet

        self.synsets = functools.lru_cache(maxsize=_WORD_CACHE_SIZE)(wordnet.synsets)


@functools.cache
def _stemmer() -> _CachedStemmer:
    return _CachedStemmer()


@functools.cache
def _wordnet() -> _CachedWordNet:
    return _CachedWordNet()


class _RougeTokenizer:
    """rouge-score's own tokenizer with the remembered stems."""

    def tokenize(self, text: str) -> list[str]:
        from rouge_score.tokenize import tokenize

        return tokenize(text, _stemmer())


@functools.cache
def _bleu() -> Any:
    from sacrebleu.metrics.bleu import BLEU

    # The settings of sacrebleu.sentence_bleu
    return BLEU(effective_order=True)


@functools.cache
def _chrf(beta: int) -> Any:
    from sacrebleu.metrics.chrf import CHRF

    return CHRF(beta=beta)


@functools.cache
def _rouge_scorer(rouge_type: str) -> Any:
    from rouge_score import rouge_scorer

    return rouge_scorer.RougeScorer([rouge_type], tokenizer=_RougeTokenizer())


def compute_bleu(ref: str, hyp: str) -> float:
    """Sentence BLEU (sacreBLEU, 13a tokenisation, exponential smoothing), from 0 to 1."""
    return float(_bleu().sentence_score(hyp, [ref]).score / 100)


def compute_rouge(ref: str, hyp: str, rouge_type: str = "rougeL") -> float:
    """ROUGE F-measure as rouge-score computes it, with stemming."""
    if rouge_type != "rougeL":
        return float(_rouge_scorer(rouge_type).score(ref, hyp)[rouge_type].fmeasure)
    from rapidfuzz.distance import LCSseq
    from rouge_score.scoring import fmeasure

    tokenizer = _RougeTokenizer()
    ref_tokens, hyp_tokens = tokenizer.tokenize(ref), tokenizer.tokenize(hyp)
    if not ref_tokens or not hyp_tokens:
        return 0.0
    # The LCS table of rouge-score is pure Python and quadratic in the words
    lcs = LCSseq.similarity(ref_tokens, hyp_tokens)
    return float(fmeasure(lcs / len(hyp_tokens), lcs / len(ref_tokens)))


def compute_meteor(ref: str, hyp: str) -> float:
    """Compute METEOR score for machine translation evaluation; needs NLTK's WordNet."""
    from nltk.translate.meteor_score import meteor_score

    return float(meteor_score([ref.split()], hyp.split(), stemmer=_stemmer(), wordnet=_wordnet()))


# The standard chrF of sacreBLEU weighs recall twice as much as precision (Popović, 2016)
CHRF_BETA = 2


def compute_chrf(ref: str, hyp: str, beta: int = CHRF_BETA) -> float:
    """chrF (sacreBLEU, character 6-grams, whitespace ignored), from 0 to 1."""
    return float(_chrf(int(beta)).sentence_score(hyp, [ref]).score / 100)


def compute_wer(ref: str, hyp: str) -> float:
    """Word error rate: word substitutions, deletions and insertions per reference word.

    It is not capped, so a prediction longer than its reference can score above 1. An empty
    reference scores 0 against an empty prediction and 1 against any other.
    """
    from rapidfuzz.distance import Levenshtein

    ref_words, hyp_words = ref.split(), hyp.split()
    if not ref_words:
        return 0.0 if not hyp_words else 1.0
    return Levenshtein.distance(ref_words, hyp_words) / len(ref_words)


# Object Detection IoU Matcher
def calculate_box_iou(box1: dict[str, Any], box2: dict[str, Any]) -> float:
    """box = {x_min, y_min, x_max, y_max}"""
    x_min = max(box1.get("x_min", 0), box2.get("x_min", 0))
    y_min = max(box1.get("y_min", 0), box2.get("y_min", 0))
    x_max = min(box1.get("x_max", 0), box2.get("x_max", 0))
    y_max = min(box1.get("y_max", 0), box2.get("y_max", 0))

    inter_area = max(0, x_max - x_min) * max(0, y_max - y_min)
    box1_area = (box1.get("x_max", 0) - box1.get("x_min", 0)) * (
        box1.get("y_max", 0) - box1.get("y_min", 0)
    )
    box2_area = (box2.get("x_max", 0) - box2.get("x_min", 0)) * (
        box2.get("y_max", 0) - box2.get("y_min", 0)
    )

    union_area = box1_area + box2_area - inter_area
    if union_area == 0:
        return 0.0
    return float(inter_area / union_area)


_BOX_KEYS = ("x_min", "y_min", "x_max", "y_max")


def _python_max(a: np.ndarray[Any, Any], b: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
    """Element-wise ``max(a, b)`` with Python's choice, also when a value is NaN."""
    return np.where(b > a, b, a)


def _python_min(a: np.ndarray[Any, Any], b: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
    return np.where(b < a, b, a)


def _true_positives(
    true_boxes: list[dict[str, Any]], pred_boxes: list[dict[str, Any]], thresholds: Any
) -> list[int]:
    """Per threshold, the boxes found: each prediction claims its best same-label box (the
    first of the highest IoU above 0, as ``calculate_box_iou`` pairs them), and a box counts
    once when some claim reaches the threshold; the order of the claims never matters."""
    t = np.array([[box.get(key, 0) for key in _BOX_KEYS] for box in true_boxes], dtype=float)
    p = np.array([[box.get(key, 0) for key in _BOX_KEYS] for box in pred_boxes], dtype=float)
    width = _python_min(p[:, None, 2], t[None, :, 2]) - _python_max(p[:, None, 0], t[None, :, 0])
    height = _python_min(p[:, None, 3], t[None, :, 3]) - _python_max(p[:, None, 1], t[None, :, 1])
    inter = np.where(width > 0, width, 0.0) * np.where(height > 0, height, 0.0)
    union = ((p[:, 2] - p[:, 0]) * (p[:, 3] - p[:, 1]))[:, None]
    union = union + ((t[:, 2] - t[:, 0]) * (t[:, 3] - t[:, 1]))[None, :] - inter
    with np.errstate(divide="ignore", invalid="ignore"):
        iou = np.where(union == 0, 0.0, inter / np.where(union == 0, 1.0, union))
    true_labels = np.empty(len(true_boxes), dtype=object)
    true_labels[:] = [box.get("label") for box in true_boxes]
    pred_labels = np.empty(len(pred_boxes), dtype=object)
    pred_labels[:] = [box.get("label") for box in pred_boxes]
    same_label = (pred_labels[:, None] == true_labels[None, :]).astype(bool)
    iou = np.where(same_label & (iou > 0), iou, 0.0)
    best = iou.argmax(axis=1)
    claimed = np.zeros(len(true_boxes))
    np.maximum.at(claimed, best, iou[np.arange(len(pred_boxes)), best])
    found: list[int] = (claimed[None, :] >= thresholds[:, None]).sum(axis=1).tolist()
    return found


def compute_map_detection(
    y_true: list[list[dict[str, Any]]],
    y_pred: list[list[dict[str, Any]]],
    iou_thresholds: list[float],
) -> float:
    """Class-agnostic AP per image (precision times recall of greedy IoU matching), averaged
    over the images at each threshold and then over the thresholds."""
    thresholds = np.asarray(iou_thresholds, dtype=float)
    all_ap: list[list[float]] = [[] for _ in iou_thresholds]
    for true_boxes, pred_boxes in zip(y_true, y_pred, strict=False):
        if not true_boxes:
            empty = 1.0 if not pred_boxes else 0.0
            for ap in all_ap:
                ap.append(empty)
            continue
        if not pred_boxes:
            for ap in all_ap:
                ap.append(0.0)
            continue
        found = _true_positives(true_boxes, pred_boxes, thresholds)
        for ap, tp in zip(all_ap, found, strict=True):
            ap.append((tp / len(pred_boxes)) * (tp / len(true_boxes)))
    return float(np.mean([float(np.mean(ap)) for ap in all_ap]))


# CV Signal Quality / Image & Audio Quality Metrics
def compute_psnr(ref_bytes_list: list[bytes], hyp_bytes_list: list[bytes]) -> float:
    """Compute Peak Signal-to-Noise Ratio for image reconstruction quality."""
    psnr_scores = []
    for ref, hyp in zip(ref_bytes_list, hyp_bytes_list, strict=False):
        if not ref or not hyp:
            psnr_scores.append(0.0)
            continue
        try:
            pair = _bounded_pair(ref, hyp, "RGB")
            if pair is None:
                psnr_scores.append(0.0)
                continue
            img_ref, img_hyp = pair
            # Pixels are uint8, whose subtraction wraps around; the error needs real numbers
            mse = np.mean((img_ref.astype(np.float64) - img_hyp.astype(np.float64)) ** 2)
            if mse == 0:
                psnr_scores.append(100.0)
            else:
                psnr_scores.append(20 * math.log10(255.0) - 10 * math.log10(mse))
        except Exception:
            # Fallback to direct byte comparison
            min_len = min(len(ref), len(hyp))
            if min_len == 0:
                psnr_scores.append(0.0)
                continue
            arr_ref = np.frombuffer(ref[:min_len], dtype=np.uint8)
            arr_hyp = np.frombuffer(hyp[:min_len], dtype=np.uint8)
            mse = np.mean((arr_ref.astype(np.float64) - arr_hyp.astype(np.float64)) ** 2)
            if mse == 0:
                psnr_scores.append(100.0)
            else:
                psnr_scores.append(20 * math.log10(255.0) - 10 * math.log10(mse))
    return float(np.mean(psnr_scores))


def compute_ssim(ref_bytes_list: list[bytes], hyp_bytes_list: list[bytes]) -> float:
    """Compute Structural Similarity Index for image quality assessment."""
    ssim_scores = []
    for ref, hyp in zip(ref_bytes_list, hyp_bytes_list, strict=False):
        if not ref or not hyp:
            ssim_scores.append(0.0)
            continue
        try:
            from skimage.metrics import structural_similarity

            pair = _bounded_pair(ref, hyp, "L")
            if pair is None:
                ssim_scores.append(0.0)
                continue
            img_ref, img_hyp = pair
            ssim_val = structural_similarity(img_ref, img_hyp)
            ssim_scores.append(ssim_val)
        except Exception:
            # Fallback to normalized cross-correlation
            min_len = min(len(ref), len(hyp))
            if min_len == 0:
                ssim_scores.append(0.0)
                continue
            arr_ref = np.frombuffer(ref[:min_len], dtype=np.float32)
            arr_hyp = np.frombuffer(hyp[:min_len], dtype=np.float32)
            norm_ref = arr_ref - np.mean(arr_ref)
            norm_hyp = arr_hyp - np.mean(arr_hyp)
            std_ref = np.std(arr_ref)
            std_hyp = np.std(arr_hyp)
            if std_ref * std_hyp == 0:
                ssim_scores.append(0.0)
            else:
                ssim_scores.append(float(np.mean(norm_ref * norm_hyp) / (std_ref * std_hyp)))
    return float(np.mean(ssim_scores))


def compute_audio_snr(ref_bytes_list: list[bytes], hyp_bytes_list: list[bytes]) -> float:
    """Compute Signal-to-Noise Ratio for audio quality assessment."""
    snr_scores = []
    for ref, hyp in zip(ref_bytes_list, hyp_bytes_list, strict=False):
        if not ref or not hyp:
            snr_scores.append(0.0)
            continue
        try:
            # Interpret as audio float arrays
            arr_ref = np.frombuffer(ref, dtype=np.int16).astype(np.float32)
            arr_hyp = np.frombuffer(hyp[: len(ref)], dtype=np.int16).astype(np.float32)
            if len(arr_hyp) < len(arr_ref):
                arr_ref = arr_ref[: len(arr_hyp)]

            signal_power = np.mean(arr_ref**2)
            noise_power = np.mean((arr_ref - arr_hyp) ** 2)
            if noise_power == 0:
                snr_scores.append(100.0)
            else:
                snr_scores.append(10 * np.log10(signal_power / noise_power))
        except Exception:
            snr_scores.append(0.0)
    return float(np.mean(snr_scores))


def compute_si_sdr(ref_bytes_list: list[bytes], hyp_bytes_list: list[bytes]) -> float:
    """Compute true Scale-Invariant Signal-to-Distortion Ratio (SI-SDR).

    Projects the estimate onto the reference: ``alpha = <est, ref> / <ref, ref>``,
    then ``target = alpha * ref`` and ``SI-SDR = 10*log10(||target||^2 /
    ||est - target||^2)``. Scale-invariance means a constant-scaled estimate is a
    perfect score, unlike plain SNR.
    """
    sdr_scores = []
    for ref, hyp in zip(ref_bytes_list, hyp_bytes_list, strict=False):
        if not ref or not hyp:
            sdr_scores.append(0.0)
            continue
        try:
            arr_ref = np.frombuffer(ref, dtype=np.int16).astype(np.float32)
            arr_hyp = np.frombuffer(hyp[: len(ref)], dtype=np.int16).astype(np.float32)
            if len(arr_hyp) < len(arr_ref):
                arr_ref = arr_ref[: len(arr_hyp)]

            ref_power = float(np.dot(arr_ref, arr_ref))
            if ref_power == 0:
                sdr_scores.append(0.0)
                continue
            alpha = float(np.dot(arr_hyp, arr_ref)) / ref_power
            target = alpha * arr_ref
            noise = arr_hyp - target
            target_power = float(np.dot(target, target))
            noise_power = float(np.dot(noise, noise))
            if noise_power == 0:
                sdr_scores.append(100.0)
            elif target_power == 0:
                sdr_scores.append(0.0)
            else:
                sdr_scores.append(10 * np.log10(target_power / noise_power))
        except Exception:
            sdr_scores.append(0.0)
    return float(np.mean(sdr_scores))


def compute_mel_lsd(ref_bytes_list: list[bytes], hyp_bytes_list: list[bytes]) -> float:
    """Compute Mel-scale Log Spectral Distance for audio quality."""
    lsd_scores = []
    for ref, hyp in zip(ref_bytes_list, hyp_bytes_list, strict=False):
        if not ref or not hyp:
            lsd_scores.append(10.0)  # High distance fallback
            continue
        try:
            import scipy.fftpack as fft

            arr_ref = np.frombuffer(ref, dtype=np.int16).astype(np.float32)
            arr_hyp = np.frombuffer(hyp[: len(ref)], dtype=np.int16).astype(np.float32)
            if len(arr_hyp) < len(arr_ref):
                arr_ref = arr_ref[: len(arr_hyp)]

            spec_ref = np.abs(fft.fft(arr_ref))
            spec_hyp = np.abs(fft.fft(arr_hyp))

            # Prevent log(0)
            spec_ref = np.clip(spec_ref, 1e-6, None)
            spec_hyp = np.clip(spec_hyp, 1e-6, None)

            log_ratio = 20 * np.log10(spec_ref / spec_hyp)
            lsd = np.sqrt(np.mean(log_ratio**2))
            lsd_scores.append(lsd)
        except Exception:
            # Fallback distance
            lsd_scores.append(5.0)
    return float(np.mean(lsd_scores))


# Segmentation Helpers
def _mask_pair(truth: bytes, pred: bytes) -> tuple[Any, Any] | None:
    """Both masks decoded, or None when either is missing or over the pixel caps."""
    if not truth or not pred:
        return None
    arr_t = decode_mask_bytes(truth)
    arr_p = decode_mask_bytes(pred)
    if len(arr_p) < len(arr_t):
        arr_t = arr_t[: len(arr_p)]
    if not arr_t.size or not arr_p.size:
        return None
    if arr_t.shape != arr_p.shape:
        raise EvaluationError(
            "EVALUATION_MASK_SHAPE_MISMATCH",
            f"A predicted mask has shape {arr_p.shape}, its label {arr_t.shape}.",
        )
    return arr_t, arr_p


def _class_counts(arr_t: Any, arr_p: Any) -> tuple[Any, Any, Any]:
    """Per foreground class in either mask: shared pixels, label pixels and predicted pixels."""
    # Pixel values are class labels and 0 is the background; masks decode to uint8
    joint = np.bincount(
        arr_t.ravel().astype(np.intp) * 256 + arr_p.ravel(), minlength=256 * 256
    ).reshape(256, 256)
    shared, in_truth, in_pred = np.diagonal(joint), joint.sum(axis=1), joint.sum(axis=0)
    present = (in_truth + in_pred) > 0
    present[0] = False
    return shared[present], in_truth[present], in_pred[present]


def compute_pixel_accuracy(y_true: list[bytes], y_pred: list[bytes]) -> float:
    """The share of pixels whose predicted value equals the label's, averaged over masks."""
    scores = []
    for t, p in zip(y_true, y_pred, strict=False):
        pair = _mask_pair(t, p)
        scores.append(0.0 if pair is None else float(np.mean(pair[0] == pair[1])))
    return float(np.mean(scores))


def compute_segmentation_iou(y_true: list[bytes], y_pred: list[bytes]) -> float:
    """The IoU of each foreground class, averaged over the classes and then over masks."""
    scores = []
    for t, p in zip(y_true, y_pred, strict=False):
        pair = _mask_pair(t, p)
        if pair is None:
            scores.append(0.0)
            continue
        shared, in_truth, in_pred = _class_counts(*pair)
        iou = shared / (in_truth + in_pred - shared)
        scores.append(float(np.mean(iou)) if len(iou) else 0.0)
    return float(np.mean(scores))


def compute_segmentation_dice(y_true: list[bytes], y_pred: list[bytes]) -> float:
    """The Dice of each foreground class, averaged over the classes and then over masks."""
    scores = []
    for t, p in zip(y_true, y_pred, strict=False):
        pair = _mask_pair(t, p)
        if pair is None:
            scores.append(0.0)
            continue
        shared, in_truth, in_pred = _class_counts(*pair)
        dice = 2 * shared / (in_truth + in_pred)
        scores.append(float(np.mean(dice)) if len(dice) else 0.0)
    return float(np.mean(scores))


# Keypoints / OKS
def _pose_arrays(y_true: list[Any], y_pred: list[Any]) -> tuple[Any, Any] | None:
    """All poses as (rows, keypoints, 2) arrays, or None unless every row has the same even
    number of coordinates; the others are scored row by row."""
    try:
        truth = np.array(y_true, dtype=np.float32)
        pred = np.array(y_pred, dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if truth.ndim != 2 or truth.shape != pred.shape or not truth.shape[1] or truth.shape[1] % 2:
        return None
    return truth.reshape(len(truth), -1, 2), pred.reshape(len(pred), -1, 2)


def compute_oks(y_true: list[Any], y_pred: list[Any]) -> float:
    """Compute Object Keypoint Similarity for pose estimation."""
    # Normalised keypoints (scale 1) and the standard constant sigma 0.05
    scale, sigmas = 1.0, 0.05
    poses = _pose_arrays(y_true, y_pred)
    if poses is not None:
        dists_sq = np.sum((poses[0] - poses[1]) ** 2, axis=2)
        return float(np.mean(np.mean(np.exp(-dists_sq / (2 * (scale**2) * (sigmas**2))), axis=1)))
    oks_scores = []
    for t, p in zip(y_true, y_pred, strict=False):
        try:
            # Expected format is list/array of coordinates
            arr_t = np.array(t, dtype=np.float32).reshape(-1, 2)
            arr_p = np.array(p, dtype=np.float32).reshape(-1, 2)
            if arr_t.shape != arr_p.shape:
                oks_scores.append(0.0)
                continue

            dists_sq = np.sum((arr_t - arr_p) ** 2, axis=1)
            oks = np.mean(np.exp(-dists_sq / (2 * (scale**2) * (sigmas**2))))
            oks_scores.append(oks)
        except Exception:
            oks_scores.append(0.0)
    return float(np.mean(oks_scores))


def compute_pck(y_true: list[Any], y_pred: list[Any], threshold: float = 0.05) -> float:
    """Compute Percentage of Correct Keypoints for pose estimation."""
    poses = _pose_arrays(y_true, y_pred) if isinstance(threshold, (int, float)) else None
    if poses is not None:
        dists = np.sqrt(np.sum((poses[0] - poses[1]) ** 2, axis=2))
        return float(np.mean(np.sum(dists <= threshold, axis=1) / poses[0].shape[1]))
    pck_scores = []
    for t, p in zip(y_true, y_pred, strict=False):
        try:
            arr_t = np.array(t, dtype=np.float32).reshape(-1, 2)
            arr_p = np.array(p, dtype=np.float32).reshape(-1, 2)
            if arr_t.shape != arr_p.shape or len(arr_t) == 0:
                pck_scores.append(0.0)
                continue
            dists = np.sqrt(np.sum((arr_t - arr_p) ** 2, axis=1))
            correct = np.sum(dists <= threshold)
            pck_scores.append(correct / len(arr_t))
        except Exception:
            pck_scores.append(0.0)
    return float(np.mean(pck_scores))


# Retrieval NDCG/MRR
def compute_ndcg_at_k(relevance_scores: list[float] | np.ndarray[Any, Any], k: int = 10) -> float:
    """Compute Normalized Discounted Cumulative Gain for ranking quality."""
    relevance_scores = np.asarray(relevance_scores, dtype=np.float64)[:k]
    if relevance_scores.size == 0:
        return 0.0

    # DCG
    dcg = np.sum(relevance_scores / np.log2(np.arange(2, relevance_scores.size + 2)))

    # IDCG (sorted desc)
    idcg_scores = np.sort(relevance_scores)[::-1]
    idcg = np.sum(idcg_scores / np.log2(np.arange(2, idcg_scores.size + 2)))

    if idcg == 0:
        return 0.0
    return float(dcg / idcg)


def compute_retrieval_metrics(
    df_true: pd.DataFrame, df_pred: pd.DataFrame, k: int = 10
) -> dict[str, float]:
    """
    df_true: Columns query_id, doc_id
    df_pred: Columns query_id, doc_id, score
    """
    queries = df_true["query_id"].unique()
    # One pass groups the rows of every query; a group keeps the rows in file order
    true_groups = df_true.groupby("query_id", sort=False)["doc_id"]
    true_docs_by_query = {query: set(docs) for query, docs in true_groups}
    pred_by_query = dict(iter(df_pred.groupby("query_id", sort=False)))
    ndcg_list = []
    mrr_list = []
    recall_list = []

    for q in queries:
        true_docs = true_docs_by_query[q]
        pred_df = pred_by_query.get(q, df_pred.iloc[:0]).sort_values("score", ascending=False)
        pred_docs = list(pred_df["doc_id"])

        # 1. NDCG@K
        relevance = [1.0 if doc in true_docs else 0.0 for doc in pred_docs[:k]]
        ndcg_list.append(compute_ndcg_at_k(relevance, k=k))

        # 2. MRR
        mrr = 0.0
        for rank, doc in enumerate(pred_docs):
            if doc in true_docs:
                mrr = 1.0 / (rank + 1)
                break
        mrr_list.append(mrr)

        # 3. Recall@K
        recall = 0.0
        if len(true_docs) > 0:
            hits = len(set(pred_docs[:k]).intersection(true_docs))
            recall = hits / len(true_docs)
        recall_list.append(recall)

    return {
        f"ndcg_{k}": float(np.mean(ndcg_list)) if ndcg_list else 0.0,
        "mrr": float(np.mean(mrr_list)) if mrr_list else 0.0,
        f"recall_{k}": float(np.mean(recall_list)) if recall_list else 0.0,
    }
