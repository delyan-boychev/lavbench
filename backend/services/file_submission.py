"""File-mode submissions: keep a Parquet with its notebook, and the checks the score step runs."""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import Exists

from config import Config
from models import Submission, Task, db
from models.submission import SUBMISSION_FILES_DIR, submission_files_dir
from services.environment_package import SOLUTION_NOTEBOOK, SUBMISSION_PARQUET
from services.evaluator_script import evaluator_submission_columns
from utils.error_utils import ErrorResult, err, with_retry_after
from utils.files import (
    BASELINE_SUBMISSION_FILE,
    LABELS_FILE,
    file_sha256,
    upload_root,
)
from utils.json_utils import safe_json_loads
from utils.limited_process import Sandbox, run_limited
from utils.threadpool import run_blocking

logger = logging.getLogger(__name__)


@dataclass
class SubmissionFiles:
    """A checked Parquet (and its notebook) waiting to become part of a submission."""

    artifact_path: str
    artifact_sha256: str
    artifact_size: int
    notebook_path: str | None = None
    notebook_sha256: str | None = None
    workspace_meta: dict[str, Any] | None = None
    # False for a baseline, whose Parquet is the task's own hidden file
    owned: bool = True
    directory: str | None = field(default=None, repr=False)

    def attach(self, submission: Submission) -> None:
        """Move owned files into the submission's folder and record them on the row."""
        artifact, notebook = self.artifact_path, self.notebook_path
        if self.owned:
            target = submission_files_dir(submission.id)
            os.makedirs(target, exist_ok=True)
            artifact = os.path.join(target, SUBMISSION_PARQUET)
            os.replace(self.artifact_path, artifact)
            if self.notebook_path:
                notebook = os.path.join(target, SOLUTION_NOTEBOOK)
                os.replace(self.notebook_path, notebook)
            self.discard()
        submission.artifact_path = artifact
        submission.artifact_sha256 = self.artifact_sha256
        submission.artifact_size = self.artifact_size
        submission.notebook_path = notebook
        submission.notebook_sha256 = self.notebook_sha256
        submission.workspace_meta = self.workspace_meta

    def discard(self) -> None:
        if self.owned and self.directory:
            shutil.rmtree(self.directory, ignore_errors=True)


@dataclass(frozen=True)
class Commitment:
    """The hashes and sizes of a prepared run's two files, which bind what the fetch collects."""

    parquet_sha256: str
    parquet_size: int
    notebook_sha256: str
    notebook_size: int


@dataclass(frozen=True)
class Pending:
    """A workspace submission whose files the fetch collects after the accept.

    JupyterLab's call commits the run's hashes; LavBench's button commits nothing, and the
    fetch reads the run and its hashes from ``latest.json``.
    """

    commitment: Commitment | None = None

    def record(self, submission: Submission) -> None:
        """Store the commitment on the row; the paths stay empty until the fetch."""
        if self.commitment is None:
            return
        submission.artifact_sha256 = self.commitment.parquet_sha256
        submission.artifact_size = self.commitment.parquet_size
        submission.notebook_sha256 = self.commitment.notebook_sha256
        submission.workspace_meta = {"notebook_size": self.commitment.notebook_size}


def incoming_dir() -> str:
    """A private folder on the upload volume, so files move into place without a copy."""
    parent = os.path.join(upload_root(), SUBMISSION_FILES_DIR, ".incoming")
    os.makedirs(parent, exist_ok=True)
    return tempfile.mkdtemp(dir=parent)


def task_file_path(task: Task, filename: str) -> str | None:
    """The stored path of one of the task's files, when it exists on disk."""
    for entry in safe_json_loads(task.files, []):
        if isinstance(entry, dict) and entry.get("filename") == filename:
            saved = os.path.basename(str(entry.get("saved_name") or ""))
            path = os.path.join(upload_root(), f"task_{task.id}", saved)
            return path if saved and os.path.isfile(path) else None
    return None


def baseline_files(task: Task) -> SubmissionFiles | None:
    """The hidden baseline submission of a file task, scored like a student's Parquet."""
    path = task_file_path(task, BASELINE_SUBMISSION_FILE)
    if path is None:
        return None
    entry = next(
        e for e in safe_json_loads(task.files, []) if e.get("filename") == BASELINE_SUBMISSION_FILE
    )
    sha256 = entry.get("sha256") or file_sha256(path)
    return SubmissionFiles(
        artifact_path=path,
        artifact_sha256=str(sha256),
        artifact_size=os.path.getsize(path),
        owned=False,
    )


@dataclass(frozen=True)
class ParquetRules:
    """What a task's Parquet must hold, read on the request thread before the check runs."""

    labels_path: str | None
    labels_sha256: str | None
    required_columns: tuple[str, ...]


def parquet_rules(task: Task) -> ParquetRules:
    metrics = task.metrics_config
    if isinstance(metrics, str):
        metrics = safe_json_loads(metrics, {})
    columns: list[str] = []
    if isinstance(metrics, dict):
        for name, cfg in metrics.items():
            options = cfg.get("options") if isinstance(cfg, dict) else None
            column = options.get("column") if isinstance(options, dict) else None
            if not name.startswith("_") and isinstance(column, str) and column:
                columns.append(column)
    columns.extend(evaluator_submission_columns(task.custom_eval_code))
    labels_path = task_file_path(task, LABELS_FILE)
    entry: dict[str, Any] = next(
        (e for e in safe_json_loads(task.files, []) if e.get("filename") == LABELS_FILE), {}
    )
    return ParquetRules(
        labels_path=labels_path,
        labels_sha256=str(entry.get("sha256") or "") or None,
        required_columns=tuple(dict.fromkeys(columns)),
    )


_CHILD_SCRIPT = os.path.join(os.path.dirname(__file__), "parquet_check_child.py")
_MIB = 1024 * 1024
_MIN_FILE_BYTES = 64 * _MIB
# Labels ids, the submitted ids, Arrow's hash tables and a margin, per id byte
_ID_MEMORY_FACTOR = 4
_BATCH_ROWS = 1024
CHECK_RETRY_SECONDS = 5
TOO_COMPLEX = "The file is too large or too complex to check."
# The English detail, and the reason and values its translated text fills in
Problem = tuple[str, dict[str, Any]]


# Bump when the cached label stats or ids change shape, so old caches are rebuilt
LABEL_CACHE_FORMAT = 2
_STATS_KEYS = frozenset({"format", "retrieval", "ids", "kind", "longest", "id_bytes"})


class CheckFailedError(Exception):
    """The check itself failed (a bug or a broken environment), not the file."""


def label_cache_dir() -> str:
    directory = os.path.join(upload_root(), "label_ids", f"v{LABEL_CACHE_FORMAT}")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    return directory


def label_cache_path(rules: ParquetRules) -> str:
    """The cached label ids, keyed by the labels' sha256 so a new labels file gets new ones."""
    digest = rules.labels_sha256 or file_sha256(str(rules.labels_path))
    return os.path.join(label_cache_dir(), f"{digest}.arrow")


def split_ranks_path(labels_digest: str, split_key: str) -> str:
    """Where the split ranks of a labels file under one task's split key are kept."""
    key_id = hashlib.sha256(split_key.encode()).hexdigest()[:32]
    return os.path.join(label_cache_dir(), f"{labels_digest}.split-{key_id}.npy")


def labels_sha256(files: Any) -> str | None:
    """The sha256 recorded for the labels in a ``Task.files`` value."""
    for entry in safe_json_loads(files, []):
        if isinstance(entry, dict) and entry.get("filename") == LABELS_FILE:
            return str(entry.get("sha256") or "") or None
    return None


def prune_label_cache(sha256: str | None) -> None:
    """Drop the cached ids and split ranks of a labels file no task uses any more."""
    if not sha256 or Task.query.filter(Task.files.contains(sha256)).first() is not None:
        return
    for path in glob.glob(os.path.join(label_cache_dir(), f"{glob.escape(sha256)}.*")):
        with contextlib.suppress(OSError):
            os.remove(path)


def _stats_path(cache_path: str) -> str:
    return os.path.splitext(cache_path)[0] + ".json"


def _read_stats(cache_path: str) -> dict[str, Any] | None:
    """Cached stats in the current format, or None so the labels are read again."""
    try:
        with open(_stats_path(cache_path), encoding="utf-8") as f:
            stats = json.load(f)
    except (OSError, ValueError):
        return None
    if (
        not isinstance(stats, dict)
        or not stats.keys() >= _STATS_KEYS
        or stats["format"] != LABEL_CACHE_FORMAT
        or not os.path.isfile(cache_path)
    ):
        return None
    return stats


def _ceiling_mb() -> int:
    return Config.SUBMISSION_CHECK_MAX_MEMORY_MB


def required_memory_mb(stats: dict[str, Any]) -> int:
    """Memory a submission check needs for these labels, before the ceiling applies."""
    need = Config.SUBMISSION_CHECK_MEMORY_MB + math.ceil(
        _ID_MEMORY_FACTOR * int(stats["id_bytes"]) / _MIB
    )
    if stats.get("retrieval"):
        # A run's ids are bounded by the decoded cap, not by the labels
        need += math.ceil(Config.MAX_PARQUET_DECODED_BYTES / _MIB)
    return need


def _run_child(
    config: dict[str, Any],
    memory_mb: int,
    max_file_bytes: int,
    *,
    read: tuple[str, ...],
    write: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Run the Parquet check child in the sandbox, with access to *read* and *write* only.

    A limit hit refuses the file; any other failure raises.
    """
    workdir = None
    try:
        workdir = tempfile.mkdtemp(prefix="parquet_check_")
        result_path = os.path.join(workdir, "result.json")
        config_path = os.path.join(workdir, "config.json")
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump({**config, "result_path": result_path, "cache_format": LABEL_CACHE_FORMAT}, f)
        # The sandbox lets the child write only files that exist beforehand
        with open(result_path, "w", encoding="utf-8"):
            pass
        with open(_CHILD_SCRIPT, encoding="utf-8") as f:
            script = f.read()
        run = run_limited(
            script,
            [config_path],
            workdir,
            # Our own trusted check, so it runs with the server's interpreter and packages
            python=sys.executable,
            memory_mb=memory_mb,
            time_limit=Config.SUBMISSION_CHECK_TIME_LIMIT_SECONDS,
            max_file_bytes=max_file_bytes,
            sandbox=Sandbox(read=read, write=(result_path, *write)),
        )
        if run.sandbox_failed:
            logger.error("Parquet check sandbox unavailable: %s", run.output_tail)
            raise CheckFailedError
        if run.timed_out or run.returncode < 0:
            # Killed by a signal: the memory, CPU-time or wall-clock limit
            logger.warning("Parquet check hit a limit (rc=%s)", run.returncode)
            return {"problem": TOO_COMPLEX, "fields": {"reason": "too_complex"}, "crashed": True}
        if run.returncode != 0 or os.path.getsize(result_path) == 0:
            logger.error("Parquet check failed (rc=%s): %s", run.returncode, run.output_tail)
            raise CheckFailedError
        with open(result_path, encoding="utf-8") as f:
            result: dict[str, Any] = json.load(f)
        return result
    except OSError as exc:
        logger.error("Parquet check could not run: %s", exc)
        raise CheckFailedError from exc
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)


def _staged_file(cache_path: str) -> str:
    handle, path = tempfile.mkstemp(dir=os.path.dirname(cache_path), suffix=".part")
    os.close(handle)
    return path


def _install_once(staged: str, final: str) -> None:
    """Link a staged cache file into place unless a concurrent build already did.

    The name is the labels' sha256, so a valid existing file holds the same ids; replacing
    it would cut off a running check, whose sandbox grant is bound to the old file.
    """
    with contextlib.suppress(FileExistsError):
        os.link(staged, final)


def build_label_stats(labels_path: str, cache_path: str) -> dict[str, Any]:
    """Read the labels in the child, at the ceiling: columns, id statistics and cached ids."""
    ceiling = _ceiling_mb()
    if _read_stats(cache_path) is None:
        # A stale or broken cache serves no check, so the new one may take its place
        for stale in (cache_path, _stats_path(cache_path)):
            with contextlib.suppress(FileNotFoundError):
                os.remove(stale)
    ids_path, stats_path = _staged_file(cache_path), _staged_file(cache_path)
    try:
        result = _run_child(
            {
                "mode": "labels",
                "labels_path": labels_path,
                "ids_path": ids_path,
                "stats_path": stats_path,
            },
            ceiling,
            max(_MIN_FILE_BYTES, ceiling * _MIB),
            read=(labels_path,),
            write=(ids_path, stats_path),
        )
        if "stats" in result:
            # The ids go first: a reader trusts the cache once its stats exist
            _install_once(ids_path, cache_path)
            _install_once(stats_path, _stats_path(cache_path))
        return result
    finally:
        for path in (ids_path, stats_path):
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)


def _label_stats(rules: ParquetRules) -> dict[str, Any] | Problem:
    if rules.labels_path is None:
        return "The task has no labels.parquet to check it against.", {"reason": "no_labels"}
    cache = label_cache_path(rules)
    stats = _read_stats(cache)
    if stats is not None:
        return stats
    built = build_label_stats(str(rules.labels_path), cache)
    if built.get("problem"):
        return str(built["problem"]), dict(built.get("fields") or {})
    if "stats" not in built:
        return "labels.parquet has no id column.", {"reason": "labels_no_ids"}
    return dict(built["stats"])


def parquet_read_limits() -> dict[str, int]:
    """The size limits of every read of a submitted Parquet or of a task's labels."""
    return {
        "max_file_bytes": Config.MAX_PARQUET_FILE_BYTES,
        "max_rows": Config.MAX_PARQUET_ROWS,
        "max_columns": Config.MAX_PARQUET_COLUMNS,
        "max_uncompressed_bytes": Config.MAX_PARQUET_UNCOMPRESSED_BYTES,
    }


def check_parquet(path: str, rules: ParquetRules) -> Problem | None:
    """Why *path* cannot be scored, with its reason and values; every read happens in the child."""
    stats = _label_stats(rules)
    if isinstance(stats, tuple):
        return stats
    memory = min(_ceiling_mb(), required_memory_mb(stats))
    cache = label_cache_path(rules)
    result = _run_child(
        {
            "mode": "submission",
            "sub_path": path,
            "cache_path": cache,
            "stats_path": _stats_path(cache),
            "required_columns": list(rules.required_columns),
            "limits": {
                **parquet_read_limits(),
                "max_decoded_bytes": Config.MAX_PARQUET_DECODED_BYTES,
                "batch_rows": _BATCH_ROWS,
            },
        },
        memory,
        _MIN_FILE_BYTES,
        read=(path, cache, _stats_path(cache)),
    )
    if not result.get("problem"):
        return None
    return str(result["problem"]), dict(result.get("fields") or {})


def check_labels(path: str, sha256: str | None) -> ErrorResult | None:
    """Validate an uploaded labels.parquet in the child and refuse one too large to check."""
    rules = ParquetRules(labels_path=path, labels_sha256=sha256, required_columns=())
    try:
        built = build_label_stats(path, label_cache_path(rules))
    except CheckFailedError:
        return _failed()
    ceiling = _ceiling_mb()
    limit = f"{ceiling} MB"
    too_large = err(
        "ERR_LABELS_TOO_LARGE",
        413,
        message=(
            f"labels.parquet holds too many ids to check each submission within {limit} "
            "(SUBMISSION_CHECK_MAX_MEMORY_MB)."
        ),
        limit=limit,
        field="labels.parquet",
    )
    if built.get("crashed"):
        return too_large
    if built.get("problem"):
        return err(
            "ERR_INVALID_LABELS_SCHEMA",
            400,
            message=f"Invalid labels.parquet: {built['problem']}",
        )
    from services.evaluation.validation import validate_parquet_schema_columns

    columns = list(built.get("columns") or [])
    is_valid, schema_err = validate_parquet_schema_columns(columns, is_submission=False)
    if not is_valid:
        return err(
            "ERR_INVALID_LABELS_SCHEMA",
            400,
            message=f"Invalid labels.parquet schema: {schema_err}",
        )
    if required_memory_mb(dict(built.get("stats") or {"id_bytes": 0})) > ceiling:
        return too_large
    return None


def _failed() -> ErrorResult:
    return with_retry_after(err("ERR_SUBMISSION_CHECK_FAILED", 503), CHECK_RETRY_SECONDS)


def check_baseline_parquet(task: Task) -> ErrorResult | None:
    """A file task needs a hidden baseline_submission.parquet that passes the same check.

    Ends the session's transaction first, so the check never holds a database connection.
    """
    path = task_file_path(task, BASELINE_SUBMISSION_FILE)
    rules = parquet_rules(task)
    db.session.commit()
    return check_baseline_file(path, rules)


def baseline_unreadable() -> ErrorResult:
    """The baseline check itself failed; the file is reported as unreadable."""
    detail = "The file could not be read."
    return err(
        "ERR_BASELINE_SUBMISSION_INVALID",
        422,
        message=f"baseline_submission.parquet cannot be scored: {detail}",
        detail=detail,
        reason="unreadable",
    )


def check_baseline_file(path: str | None, rules: ParquetRules) -> ErrorResult | None:
    """The scoring check on a baseline submission file, with no transaction open."""
    try:
        problem = (
            ("The task has no baseline_submission.parquet.", {"reason": "no_baseline"})
            if path is None
            else check_parquet(path, rules)
        )
    except CheckFailedError:
        return _failed()
    if problem is None:
        return None
    detail, fields = problem
    return err(
        "ERR_BASELINE_SUBMISSION_INVALID",
        422,
        message=f"baseline_submission.parquet cannot be scored: {detail}",
        detail=detail,
        **fields,
    )


def parsed_notebook(path: str) -> dict[str, Any] | ErrorResult:
    problem, notebook = read_notebook(path)
    if notebook is None:
        return err("ERR_PARSING_FAILED", 400, message=f"Invalid notebook file: {problem}")
    return notebook


def read_notebook(path: str) -> tuple[str | None, dict[str, Any] | None]:
    """Parse a notebook off the gevent hub: the problem, or the notebook."""
    from services.file_validation import validate_notebook_content

    def parse() -> tuple[bool, str | None, dict[str, Any] | None]:
        with open(path, "rb") as handle:
            return validate_notebook_content(handle.read())

    valid, problem, notebook = run_blocking(parse)
    return (None, notebook) if valid else (problem or "Invalid notebook.", None)


# The Run and submit button records the pair it prepared in the notebook's metadata
PREPARED_KEY = "lavbench_submission"
RUN_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Prepared:
    """What Run and submit recorded: the staged run, the key a submit is made once by."""

    run_id: str
    parquet_sha256: str
    prepared_at: str | None


def prepared_record(notebook: dict[str, Any]) -> Prepared | None:
    """The notebook's Run and submit record, or None when it has no valid one."""
    metadata = notebook.get("metadata")
    record = metadata.get(PREPARED_KEY) if isinstance(metadata, dict) else None
    if not isinstance(record, dict):
        return None
    recorded, staged = record.get("parquet_sha256"), record.get("run_id")
    if not isinstance(recorded, str) or not isinstance(staged, str):
        return None
    if not RUN_ID.fullmatch(staged):
        return None
    return Prepared(staged, recorded, str(record.get("prepared_at") or "") or None)


def prepared_by_run(notebook: dict[str, Any], run_id: str) -> Prepared | ErrorResult:
    """The notebook's Run and submit record; refused if missing or for another run."""
    prepared = prepared_record(notebook)
    if prepared is None:
        return err("ERR_SUBMISSION_NOT_PREPARED", 409)
    if prepared.run_id != run_id:
        return err("ERR_WORKSPACE_NOTEBOOK_CHANGED", 409)
    return prepared


# The add-on names its newest prepared run in <folder>/.submission/latest.json
LATEST_JSON = "latest.json"
# Well under 1 KiB by the contract; anything larger is not a record
LATEST_MAX_BYTES = 4096
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_LATEST_MEMBERS = frozenset(
    {"run_id", "parquet_sha256", "parquet_size", "notebook_sha256", "notebook_size", "prepared_at"}
)
# The smallest valid Parquet: the two "PAR1" magics and the footer length
MIN_PARQUET_BYTES = 12


@dataclass(frozen=True)
class LatestRun:
    """The newest run Run and submit prepared, as latest.json records it."""

    run_id: str
    commitment: Commitment
    prepared_at: str


def _size(value: Any, least: int) -> int | None:
    # A JSON integer, never a boolean or a float
    return value if type(value) is int and value >= least else None


def parse_latest(raw: bytes) -> LatestRun | None:
    """latest.json checked member by member against the contract; None when it is not one."""
    record = safe_json_loads(raw.decode("utf-8", errors="replace"), None)
    if not isinstance(record, dict) or set(record) != _LATEST_MEMBERS:
        return None
    run_id, prepared_at = record["run_id"], record["prepared_at"]
    hashes = (record["parquet_sha256"], record["notebook_sha256"])
    parquet_size = _size(record["parquet_size"], MIN_PARQUET_BYTES)
    notebook_size = _size(record["notebook_size"], 1)
    if not (isinstance(run_id, str) and RUN_ID.fullmatch(run_id)):
        return None
    if not all(isinstance(value, str) and _SHA256_HEX.fullmatch(value) for value in hashes):
        return None
    if parquet_size is None or notebook_size is None or not isinstance(prepared_at, str):
        return None
    commitment = Commitment(hashes[0], parquet_size, hashes[1], notebook_size)
    return LatestRun(run_id, commitment, prepared_at)


def duplicate_probe(user_id: Any, task: Task, sha256: str) -> Exists:
    """Whether the user already sent this Parquet for the task, as an EXISTS another query can
    select.

    Only a platform failure or a refused file lets the same file be sent again; any other
    state, a scoring failure included, blocks it.
    """
    from services.submission_service import quota_counted

    probe = quota_counted(
        db.session.query(Submission.id).filter(
            Submission.user_id == user_id,
            Submission.task_id == task.id,
            Submission.artifact_sha256 == sha256,
        )
    ).exists()
    # Never correlated, so it reads every run even when selected by a query over submissions
    return cast(Exists, probe.correlate(None))


def is_duplicate(user_id: Any, task: Task, sha256: str) -> bool:
    """Whether the user already sent this Parquet for the task (see ``duplicate_probe``)."""
    return bool(db.session.query(duplicate_probe(user_id, task, sha256)).scalar())


# Renewed while the request works, so a crashed worker frees it within a minute
SUBMIT_LOCK_TTL = 60
SUBMIT_RETRY_SECONDS = 10


def submit_lock(user_id: Any, task: Task) -> str:
    """One submit at a time per user and task, so a file or a run is checked and stored once."""
    return f"submit:user_{user_id}:task_{task.id}"


def busy_lock() -> ErrorResult:
    return with_retry_after(err("ERR_SUBMIT_LOCKED", 429), SUBMIT_RETRY_SECONDS)
