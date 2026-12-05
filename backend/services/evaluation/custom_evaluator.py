"""Run an admin-provided evaluator in a sandboxed, resource-limited Python subprocess."""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import signal
import tempfile
from typing import Any

import pandas as pd

from config import Config
from services.evaluation.exceptions import EvaluationError
from services.hf_zip import SHA256_RE
from utils.limited_process import Sandbox, run_limited

logger = logging.getLogger(__name__)

_EXIT_INVALID_SCRIPT = 3
_EXIT_INVALID_OUTPUT = 4
_EXIT_PARTICIPANT_ERROR = 5
# The part of a participant-visible message a student sees
_PARTICIPANT_MESSAGE_CHARS = 1000
# Written next to the interpreter by scripts/build-evaluator-env.sh
_ENV_HASH_FILE = "requirements.sha256"

# Trusted harness, run under utils.limited_process: loads the evaluator and scores every split.
# An evaluator raises ParticipantVisibleError (Kaggle's convention) for a problem of the
# submission; its message reaches the student and the run counts as an invalid submission
_HARNESS = '''\
"""Trusted harness: load the evaluator, score each split and write the metrics."""
import json
import sys


class ParticipantVisibleError(Exception):
    """Raised by an evaluator for a problem of the submission that the student may see."""


def _write(path, value):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f)


def main() -> int:
    eval_path, opts_path, result_path, *pairs = sys.argv[1:]
    with open(eval_path, encoding="utf-8") as f:
        source = f.read()
    try:
        code = compile(source, "evaluator.py", "exec")
    except SyntaxError as exc:
        sys.stderr.write(f"Evaluator does not compile: {exc}\\n")
        return 3
    namespace = {"__name__": "evaluator", "ParticipantVisibleError": ParticipantVisibleError}
    exec(code, namespace)
    evaluate = namespace.get("evaluate")
    if not callable(evaluate):
        sys.stderr.write("Evaluator does not define a callable evaluate\\n")
        return 3

    import pandas as pd

    with open(opts_path, encoding="utf-8") as f:
        options = json.load(f)
    results = []
    for sub_path, labels_path in zip(pairs[0::2], pairs[1::2], strict=True):
        try:
            result = evaluate(pd.read_parquet(sub_path), pd.read_parquet(labels_path), options)
        except Exception as exc:
            if type(exc).__name__ != "ParticipantVisibleError":
                raise
            _write(result_path, {"participant_error": str(exc)[:2000]})
            return 5
        if not isinstance(result, dict):
            sys.stderr.write(f"evaluate returned {type(result).__name__}, not a dict\\n")
            return 4
        clean = {}
        for key, value in result.items():
            try:
                clean[str(key)] = float(value)
            except (TypeError, ValueError):
                sys.stderr.write(f"Metric {key!r} is not numeric\\n")
                return 4
        results.append(clean)
    _write(result_path, results)
    return 0


sys.exit(main())
'''


def evaluator_env_sha256() -> str | None:
    """The sha256 of the evaluator-requirements.txt the evaluator environment was built from."""
    prefix = os.path.dirname(os.path.dirname(Config.CUSTOM_EVALUATOR_PYTHON))
    try:
        with open(os.path.join(prefix, _ENV_HASH_FILE), encoding="ascii") as f:
            value = f.read().strip()
    except (OSError, ValueError):
        return None
    return value if SHA256_RE.fullmatch(value) else None


def _clean_metrics(result: Any) -> dict[str, float]:
    """Require a mapping of metric names to finite floats."""
    if not isinstance(result, dict):
        raise EvaluationError(
            "EVALUATOR_INVALID_OUTPUT",
            "Custom evaluator output must be a metric mapping.",
        )
    clean: dict[str, float] = {}
    for key, value in result.items():
        try:
            numeric = float(value)
        except (TypeError, ValueError) as exc:
            raise EvaluationError(
                "EVALUATOR_INVALID_OUTPUT",
                f"Custom evaluator metric {key!r} is not numeric.",
            ) from exc
        if not math.isfinite(numeric):
            raise EvaluationError(
                "EVALUATOR_INVALID_OUTPUT",
                f"Custom evaluator metric {key!r} is not finite.",
            )
        clean[str(key)] = numeric
    return clean


def _participant_error(result_path: str) -> str:
    """The message an evaluator raised for the student, cut to a readable length."""
    try:
        with open(result_path, encoding="utf-8") as f:
            message = str(json.load(f).get("participant_error") or "")
    except (OSError, ValueError, AttributeError):
        message = ""
    message = " ".join(message.split())[:_PARTICIPANT_MESSAGE_CHARS]
    return message or "The evaluator could not score this submission."


def _parse_results(result_path: str, count: int) -> list[dict[str, float]]:
    if os.path.getsize(result_path) > Config.MAX_EVALUATOR_RESULT_BYTES:
        raise EvaluationError(
            "EVALUATOR_INVALID_OUTPUT",
            "Custom evaluator output exceeds the configured size limit.",
        )
    with open(result_path, encoding="utf-8") as f:
        results = json.load(f)
    if not isinstance(results, list) or len(results) != count:
        raise EvaluationError(
            "EVALUATOR_INVALID_OUTPUT",
            "Custom evaluator output must be a metric mapping.",
        )
    return [_clean_metrics(result) for result in results]


def run_custom_evaluator_splits(
    code: str,
    splits: list[tuple[pd.DataFrame, pd.DataFrame]],
    options: dict[str, Any] | None = None,
    *,
    time_limit: int | None = None,
) -> list[dict[str, float]]:
    """Score every split in one evaluator process and return one metric mapping per split.

    The evaluator runs on the server in the fixed evaluator environment
    (CUSTOM_EVALUATOR_PYTHON) with a clean environment and resource limits, in a sandbox
    that lets it read only its inputs and the environment's files, write only its result,
    and open no socket, process or program (``utils.limited_process.Sandbox``). With no
    splits it only loads the evaluator, which the upload self-test uses.
    """
    python = Config.CUSTOM_EVALUATOR_PYTHON
    if not os.access(python, os.X_OK):
        # Never fall back to the server's interpreter: scores come from the fixed environment
        logger.error(
            "Custom evaluator environment %s is missing; rebuild the backend image", python
        )
        raise EvaluationError(
            "EVALUATOR_ENV_MISSING",
            "The custom evaluator environment is missing on this server.",
        )
    time_limit = time_limit or Config.CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS
    workdir = tempfile.mkdtemp(prefix="custom_eval_")
    try:
        eval_path = os.path.join(workdir, "evaluator.py")
        opts_path = os.path.join(workdir, "options.json")
        result_path = os.path.join(workdir, "result.json")
        pairs: list[str] = []
        try:
            with open(eval_path, "w", encoding="utf-8") as f:
                f.write(code)
            with open(opts_path, "w", encoding="utf-8") as f:
                json.dump(options or {}, f)
            # The only file the sandbox lets the evaluator write, so it exists beforehand
            with open(result_path, "w", encoding="utf-8"):
                pass
            for index, (df_sub, df_labels) in enumerate(splits):
                sub_path = os.path.join(workdir, f"predictions_{index}.parquet")
                labels_path = os.path.join(workdir, f"labels_{index}.parquet")
                df_sub.to_parquet(sub_path, index=False)
                df_labels.to_parquet(labels_path, index=False)
                pairs.extend((sub_path, labels_path))
            run = run_limited(
                _HARNESS,
                [eval_path, opts_path, result_path, *pairs],
                workdir,
                python=python,
                memory_mb=Config.CUSTOM_EVALUATOR_MEMORY_MB,
                time_limit=time_limit,
                max_file_bytes=Config.CUSTOM_EVALUATOR_OUTPUT_BYTES,
                sandbox=Sandbox(read=(), write=(result_path,)),
            )
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Custom evaluator could not start: %s", exc)
            raise EvaluationError(
                "EVALUATOR_EXECUTION_FAILED",
                "Custom evaluator did not complete successfully.",
            ) from exc

        if run.sandbox_failed:
            logger.error("Custom evaluator sandbox unavailable: %s", run.output_tail)
            raise EvaluationError(
                "EVALUATOR_SANDBOX_UNAVAILABLE",
                "The server cannot isolate custom evaluators (Linux Landlock is required).",
            )
        if run.timed_out:
            raise EvaluationError(
                "EVALUATOR_TIMEOUT",
                f"Custom evaluator exceeded the {time_limit} second time limit.",
            )
        if run.returncode < 0:
            # Python code ends with a status; a signal means a native crash or the host killed it
            cause = _last_line(run.output_tail, run.returncode)
            logger.error("Custom evaluator process crashed (rc=%s): %s", run.returncode, cause)
            raise EvaluationError(
                "EVALUATOR_PROCESS_CRASHED",
                f"The custom evaluator process crashed: {cause}",
                cause,
            )
        if run.returncode == _EXIT_PARTICIPANT_ERROR:
            message = _participant_error(result_path)
            raise EvaluationError("EVALUATOR_PARTICIPANT_ERROR", message, message)
        if run.returncode != 0 or os.path.getsize(result_path) == 0:
            logger.warning("Custom evaluator failed (rc=%s): %s", run.returncode, run.output_tail)
            if run.returncode == _EXIT_INVALID_SCRIPT:
                raise EvaluationError(
                    "EVALUATOR_INVALID_SCRIPT",
                    "Custom evaluator does not compile or define a callable evaluate function.",
                )
            if run.returncode == _EXIT_INVALID_OUTPUT:
                raise EvaluationError(
                    "EVALUATOR_INVALID_OUTPUT",
                    "Custom evaluator output must map metric names to numbers.",
                )
            cause = _last_line(run.output_tail, run.returncode)
            raise EvaluationError(
                "EVALUATOR_EXECUTION_FAILED",
                f"Custom evaluator did not complete successfully: {cause}",
                cause,
            )
        try:
            return _parse_results(result_path, len(splits))
        except (OSError, ValueError) as exc:
            raise EvaluationError(
                "EVALUATOR_INVALID_OUTPUT",
                "Custom evaluator output is not valid JSON.",
            ) from exc
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _last_line(output: str, returncode: int) -> str:
    """The evaluator's last output line (its exception), or how the process ended."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if lines:
        return lines[-1][:500]
    if returncode < 0:
        try:
            return f"it was stopped by {signal.Signals(-returncode).name}."
        except ValueError:
            return f"it was stopped by signal {-returncode}."
    return f"exit status {returncode}."
