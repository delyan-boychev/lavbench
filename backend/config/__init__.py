"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
import sys
from typing import Any, ClassVar

from dotenv import load_dotenv

# Load environment variables from .env in workspace root
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))


def _worker_role() -> str:
    """Resolve the unified worker role from ``WORKER_ROLE`` (default ``server``).

    Roles:
      - ``server``    main Flask server. Full app, all tasks.
      - ``scheduler`` Celery beat only: schedules tasks, executes nothing.
                      No app, no server secrets.
      - ``internal``  system-tasks worker (backups, leaderboard recalc, watchdog).
                      Boots the app (DB/Redis) for system tasks; never runs
                      submission/evaluation code.
      - ``eval``      remote evaluation worker. No DB access; reports over HTTP;
                      runs only the execute step of notebook submissions.
      - ``score``     server-side scoring worker. Boots the app (DB); runs only the
                      score step of every submission, never student code.
      - ``fetch``     collects workspace file submissions from nanoColab. Boots the app
                      (DB); runs only the fetch step.
    """
    role = os.environ.get("WORKER_ROLE", "").strip().lower()
    roles = ("server", "scheduler", "internal", "eval", "score", "fetch")
    return role if role in roles else "server"


_WORKER_ROLE = _worker_role()


def _role_required_env(role: str) -> set[str]:
    """Env vars a role needs to boot (everything else is left empty).

    - server: full API server — all secrets + the database.
    - internal / score / fetch: app boots for system, scoring or fetch tasks — the database
      only.
    - scheduler / eval: no app — no server secrets.
    """
    if role == "server":
        return {"SECRET_KEY", "DATABASE_URL", "ENCRYPTION_KEY"}
    if role in ("internal", "score", "fetch"):
        return {"DATABASE_URL"}
    return set()


_WORKER_REQUIRED_ENV = _role_required_env(_WORKER_ROLE)


def _warn_insecure_redis(url: str, what: str) -> None:
    """Warn when Redis is reached over plaintext to a non-loopback host.
    Internal compose service names like ``redis`` are intentionally
    loopback-free, so this is a warning, not a fail-fast."""
    if not url:
        return
    try:
        parsed = url.split("://", 1)[1].split("/", 1)[0]
        host = parsed.rsplit("@", 1)[-1]
        if ":" in host and not host.startswith("["):
            host = host.rsplit(":", 1)[0]
        host = host.strip("[]")
        if url.startswith("redis://") and host not in ("localhost", "127.0.0.1", "::1"):
            sys.stderr.write(
                f"WARNING: {what} uses plaintext redis:// to {host!r} over the network. "
                "Prefer rediss:// + TLS when the broker is reachable outside the host.\n"
            )
    except Exception:  # noqa: S110
        pass


def _postgres_engine_options(
    database_uri: str,
    *,
    pool_size: int,
    max_overflow: int,
    statement_timeout_ms: int,
    pool_timeout_seconds: int = 30,
    lock_timeout_ms: int | None = None,
    idle_in_transaction_timeout_ms: int | None = None,
) -> dict[str, Any]:
    """Build the SQLAlchemy engine options for PostgreSQL; empty for other databases."""
    if not database_uri.startswith("postgresql"):
        return {}
    # Abort runaway statements (leaderboard rebuilds, unindexed scans)
    options = f"-c statement_timeout={statement_timeout_ms}"
    if lock_timeout_ms is not None:
        options += f" -c lock_timeout={lock_timeout_ms}"
    if idle_in_transaction_timeout_ms is not None:
        options += f" -c idle_in_transaction_session_timeout={idle_in_transaction_timeout_ms}"
    return {
        "pool_size": pool_size,
        "pool_timeout": pool_timeout_seconds,
        "max_overflow": max_overflow,
        "pool_pre_ping": True,
        "pool_recycle": 600,
        "connect_args": {"options": options},
    }


# The web process's broker timeouts; with one publish retry a hung broker costs about 3 s
WEB_BROKER_TIMEOUT_SECONDS = 1


def _require_env(key: str, message: str | None = None) -> str:
    val = os.environ.get(key)
    if not val:
        msg = message or f"Required environment variable '{key}' is not set."
        sys.stderr.write(f"FATAL: {msg}\n")
        sys.exit(1)
    return val


def _notebook_runner(value: str) -> str:
    """The NOTEBOOK_RUNNER setting; a typo must not silently turn notebook tasks off."""
    runner = value.strip().lower() or "workers"
    if runner not in ("workers", "none"):
        sys.stderr.write(f"FATAL: NOTEBOOK_RUNNER must be 'workers' or 'none', not '{value}'.\n")
        sys.exit(1)
    return runner


class Config:
    # JWT signing key. Required for the API server, but NEVER shipped to
    # workers (a compromised eval worker must not be able to mint tokens)
    # Workers run without SECRET_KEY (they authenticate via Ed25519 nonces)
    SECRET_KEY = os.environ.get("SECRET_KEY") or (
        "" if "SECRET_KEY" not in _WORKER_REQUIRED_ENV else _require_env("SECRET_KEY")
    )
    # Root secret used only to derive per-task evaluation split keys on the server
    EVALUATION_SPLIT_SECRET = os.environ.get("EVALUATION_SPLIT_SECRET") or SECRET_KEY

    # Database configuration - PostgreSQL strictly enforced
    SQLALCHEMY_DATABASE_URI = os.environ.get("DATABASE_URL") or (
        "" if "DATABASE_URL" not in _WORKER_REQUIRED_ENV else _require_env("DATABASE_URL")
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Celery configuration
    CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0")
    # Dedicated cache instance (defaults to broker when unset, e.g. dev/tests)
    CACHE_REDIS_URL = os.environ.get("CACHE_REDIS_URL", "")
    _warn_insecure_redis(CELERY_BROKER_URL, "CELERY_BROKER_URL")
    _warn_insecure_redis(CACHE_REDIS_URL, "CACHE_REDIS_URL")
    CELERY_BROKER_TRANSPORT_OPTIONS: ClassVar[dict[str, Any]] = {
        "socket_timeout": int(os.environ.get("CELERY_BROKER_SOCKET_TIMEOUT", 10)),
        "socket_connect_timeout": int(os.environ.get("CELERY_BROKER_SOCKET_CONNECT_TIMEOUT", 3)),
        # Redelivers an unacknowledged message; must exceed CELERY_TASK_TIME_LIMIT
        "visibility_timeout": int(os.environ.get("CELERY_VISIBILITY_TIMEOUT", 7200)),
    }

    # Safety ceiling on pending evaluations per queue: it protects the broker, not a load cap
    EVALUATION_QUEUE_CEILING = int(os.environ.get("EVALUATION_QUEUE_CEILING", 5000))
    # Runs one competitor may have queued or running at once, across all tasks and modes
    MAX_ACTIVE_RUNS_PER_USER = int(os.environ.get("MAX_ACTIVE_RUNS_PER_USER", 2))
    # Deliveries whose worker process died (out of memory) before a run ends as failed_infra
    EVALUATION_MAX_DELIVERIES = int(os.environ.get("EVALUATION_MAX_DELIVERIES", 3))
    # Celery limits for one evaluation (image pull plus sandbox run). A task's time
    # limit stays at least 60 s below the soft limit, so the sandbox's own timeout
    # always ends a run before Celery does (R65)
    CELERY_TASK_SOFT_TIME_LIMIT = int(os.environ.get("CELERY_TASK_SOFT_TIME_LIMIT", 1200))
    CELERY_TASK_TIME_LIMIT = int(os.environ.get("CELERY_TASK_TIME_LIMIT", 1500))
    MAX_TASK_TIME_LIMIT_SEC = CELERY_TASK_SOFT_TIME_LIMIT - 60

    # Redis client connection timeouts
    REDIS_SOCKET_CONNECT_TIMEOUT = int(os.environ.get("REDIS_SOCKET_CONNECT_TIMEOUT", 5))
    REDIS_SOCKET_TIMEOUT = int(os.environ.get("REDIS_SOCKET_TIMEOUT", 5))
    REDIS_HEALTH_MIN_FREE_PERCENT = int(os.environ.get("REDIS_HEALTH_MIN_FREE_PERCENT", 10))
    # Connections per process and Redis instance; a caller waits this long for a free one
    REDIS_POOL_MAX_CONNECTIONS = int(os.environ.get("REDIS_POOL_MAX_CONNECTIONS", 200))
    REDIS_POOL_TIMEOUT_SECONDS = int(os.environ.get("REDIS_POOL_TIMEOUT_SECONDS", 2))

    # PostgreSQL statement timeout (milliseconds) — applied via connect_args
    PG_STATEMENT_TIMEOUT_MS = int(os.environ.get("PG_STATEMENT_TIMEOUT_MS", 30000))
    # Web process only: abort transactions left idle (a backstop for leaked ones); generous
    # because multipart task routes do long file I/O after touching ORM objects
    PG_IDLE_IN_TRANSACTION_TIMEOUT_MS = int(
        os.environ.get("PG_IDLE_IN_TRANSACTION_TIMEOUT_MS", 300000)
    )
    DB_POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", 10))
    DB_MAX_OVERFLOW = int(os.environ.get("DB_MAX_OVERFLOW", 10))
    # Web process only: a request waits this long for a free connection or a row lock, then
    # answers 503 ERR_SERVICE_BUSY; the workers keep 30 s and no lock timeout
    DB_POOL_TIMEOUT_SECONDS = int(os.environ.get("DB_POOL_TIMEOUT_SECONDS", 3))
    PG_LOCK_TIMEOUT_MS = int(os.environ.get("PG_LOCK_TIMEOUT_MS", 2000))
    # nanoColab's submit call not committed this long after LavBench received it gives up with
    # 503 and no row, inside nanoColab's 10 s wait for the call (it bounds its own reads before)
    WORKSPACE_SUBMIT_BUDGET_SECONDS = int(os.environ.get("WORKSPACE_SUBMIT_BUDGET_SECONDS", 8))

    # SSE (Server-Sent Events) connection limits
    SSE_MAX_PER_USER = int(os.environ.get("SSE_MAX_PER_USER", 15))
    SSE_MAX_GLOBAL = int(os.environ.get("SSE_MAX_GLOBAL", 2000))
    SSE_IDLE_TIMEOUT = int(os.environ.get("SSE_IDLE_TIMEOUT", 1800))
    # Reconnect delay sent in the SSE retry field; every stream jitters it by +/-30%
    SSE_RETRY_MS = int(os.environ.get("SSE_RETRY_MS", 5000))
    SSE_LOG_TTL = int(os.environ.get("SSE_LOG_TTL", 3600))
    SSE_LOG_MAX_LINES = int(os.environ.get("SSE_LOG_MAX_LINES", 500))
    # Longer pushed log lines are cut (with a marker): 500 lines stay under ~4 MiB
    SSE_LOG_MAX_LINE_BYTES = int(os.environ.get("SSE_LOG_MAX_LINE_BYTES", 8192))

    # Worker heartbeat and status reporting (GET /api/status, /api/admin/system-status)
    WORKER_HEARTBEAT_SECONDS = int(os.environ.get("WORKER_HEARTBEAT_SECONDS", 30))
    WORKER_HEARTBEAT_STALE_SECONDS = int(os.environ.get("WORKER_HEARTBEAT_STALE_SECONDS", 90))
    STATUS_CACHE_SECONDS = int(os.environ.get("STATUS_CACHE_SECONDS", 30))
    STATUS_QUEUE_DEGRADED_SECONDS = int(os.environ.get("STATUS_QUEUE_DEGRADED_SECONDS", 600))
    # Warning past this age of the scheduler tick, error past five times it
    STATUS_SCHEDULER_STALE_SECONDS = int(os.environ.get("STATUS_SCHEDULER_STALE_SECONDS", 120))
    STATUS_PLATFORM_FAILURE_MIN = int(os.environ.get("STATUS_PLATFORM_FAILURE_MIN", 3))
    STATUS_PLATFORM_FAILURE_RATIO = float(os.environ.get("STATUS_PLATFORM_FAILURE_RATIO", 0.2))
    STATUS_DISK_WARN_GIB = float(os.environ.get("STATUS_DISK_WARN_GIB", 5))
    STATUS_WORKER_DISK_WARN_GIB = float(os.environ.get("STATUS_WORKER_DISK_WARN_GIB", 2))
    # Git commit baked into the image; heartbeats report it next to the package version
    LAVBENCH_BUILD = os.environ.get("LAVBENCH_BUILD", "").strip()

    # Admin search / pagination limits
    USER_SEARCH_LIMIT = int(os.environ.get("USER_SEARCH_LIMIT", 500))
    AUDIT_LOG_YIELD_PER = int(os.environ.get("AUDIT_LOG_YIELD_PER", 500))

    # Backup (Postgres + audit log dump) settings
    MIN_BACKUP_DISK_GB = int(os.environ.get("MIN_BACKUP_DISK_GB", 1))
    BACKUP_TIMEOUT = int(os.environ.get("BACKUP_TIMEOUT", 600))
    # Archiving the uploads folder: task data can reach many GiB
    BACKUP_UPLOADS_TIMEOUT = int(os.environ.get("BACKUP_UPLOADS_TIMEOUT", 3600))
    # Automatic backups kept per kind: full backups, and database-only backups
    # (18 x 20 min covers the 6 h between two full backups)
    BACKUP_RETENTION_COUNT = int(os.environ.get("BACKUP_RETENTION_COUNT", 3))
    BACKUP_DB_RETENTION_COUNT = int(os.environ.get("BACKUP_DB_RETENTION_COUNT", 18))
    # During a contest the database is backed up every 20 min, uploads only this often
    BACKUP_UPLOADS_INTERVAL_SECONDS = int(os.environ.get("BACKUP_UPLOADS_INTERVAL_SECONDS", 21600))

    # Upload folder
    UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER") or os.path.join(
        os.path.abspath(os.path.dirname(__file__)), "uploads"
    )
    CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES = int(
        os.environ.get("CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES", 200 * 1024 * 1024)
    )
    CHALLENGE_ARCHIVE_MAX_UNCOMPRESSED_BYTES = int(
        os.environ.get("CHALLENGE_ARCHIVE_MAX_UNCOMPRESSED_BYTES", 2 * 1024 * 1024 * 1024)
    )
    CHALLENGE_ARCHIVE_MAX_MEMBER_BYTES = int(
        os.environ.get("CHALLENGE_ARCHIVE_MAX_MEMBER_BYTES", 500 * 1024 * 1024)
    )
    CHALLENGE_ARCHIVE_MAX_MEMBERS = int(os.environ.get("CHALLENGE_ARCHIVE_MAX_MEMBERS", 1000))
    CHALLENGE_ARCHIVE_MAX_COMPRESSION_RATIO = int(
        os.environ.get("CHALLENGE_ARCHIVE_MAX_COMPRESSION_RATIO", 100)
    )

    # Hugging Face data: one ZIP per task, extracted by workers into HF_CACHE_DIR/<sha256>/
    HF_CACHE_DIR = os.environ.get(
        "HF_CACHE_DIR",
        os.path.join(os.path.abspath(os.path.dirname(__file__)), "hf_cache"),
    )
    HF_ZIP_MAX_BYTES = int(os.environ.get("HF_ZIP_MAX_BYTES", 10 * 1024 * 1024 * 1024))
    HF_CACHE_UNUSED_DAYS = int(os.environ.get("HF_CACHE_UNUSED_DAYS", 14))

    # SQLAlchemy connection pool settings (only for PostgreSQL)
    SQLALCHEMY_ENGINE_OPTIONS: ClassVar[dict[str, Any]] = _postgres_engine_options(
        SQLALCHEMY_DATABASE_URI,
        pool_size=DB_POOL_SIZE,
        max_overflow=DB_MAX_OVERFLOW,
        statement_timeout_ms=PG_STATEMENT_TIMEOUT_MS,
    )

    @classmethod
    def use_web_process_options(cls) -> None:
        """Switch to the web process's short waits; call before ``create_app``.

        A request waits briefly for a connection, a row lock or the broker and then answers
        503, and an idle transaction is ended. Celery processes never call this: their tasks
        may legitimately keep a transaction open across slow non-SQL work.
        """
        cls.SQLALCHEMY_ENGINE_OPTIONS = _postgres_engine_options(
            cls.SQLALCHEMY_DATABASE_URI,
            pool_size=cls.DB_POOL_SIZE,
            max_overflow=cls.DB_MAX_OVERFLOW,
            statement_timeout_ms=cls.PG_STATEMENT_TIMEOUT_MS,
            pool_timeout_seconds=cls.DB_POOL_TIMEOUT_SECONDS,
            lock_timeout_ms=cls.PG_LOCK_TIMEOUT_MS,
            idle_in_transaction_timeout_ms=cls.PG_IDLE_IN_TRANSACTION_TIMEOUT_MS,
        )
        # The web process only publishes: a hung broker costs about 1 s per attempt
        cls.CELERY_BROKER_TRANSPORT_OPTIONS = {
            **cls.CELERY_BROKER_TRANSPORT_OPTIONS,
            "socket_timeout": WEB_BROKER_TIMEOUT_SECONDS,
            "socket_connect_timeout": WEB_BROKER_TIMEOUT_SECONDS,
        }

    # Pagination defaults
    DEFAULT_PER_PAGE = int(os.environ.get("DEFAULT_PER_PAGE", 10))
    MAX_PER_PAGE = int(os.environ.get("MAX_PER_PAGE", 100))

    # Cache timeout (seconds) for cached_or_compute helpers
    CACHE_TIMEOUT = int(os.environ.get("CACHE_TIMEOUT", 300))

    # Fallback defaults for task/challenge metadata
    DEFAULT_TIME_LIMIT_SEC = int(os.environ.get("DEFAULT_TIME_LIMIT_SEC", 300))

    # Upper bound for a worker-reported execution_time_ms. Generous ceiling for
    # long-running evaluations; anything above is a corrupt/adversarial report
    MAX_EXECUTION_TIME_MS = int(os.environ.get("MAX_EXECUTION_TIME_MS", 30 * 24 * 3600 * 1000))

    # Worker utils
    WORKER_MAX_LOG_LINES = int(os.environ.get("WORKER_MAX_LOG_LINES", 10000))
    WORKER_MAX_STDOUT_CHARS = int(os.environ.get("WORKER_MAX_STDOUT_CHARS", 1024 * 1024))
    # Cumulative size cap for the server-side worker_remote.log; the file is
    # rotated (kept as .1) once it would exceed this bound.
    MAX_WORKER_LOG_BYTES = int(os.environ.get("MAX_WORKER_LOG_BYTES", 10 * 1024 * 1024))
    WORKER_REPORT_MAX_RETRIES = int(os.environ.get("WORKER_REPORT_MAX_RETRIES", 3))
    WORKER_REPORT_TIMEOUT = int(os.environ.get("WORKER_REPORT_TIMEOUT", 10))
    WORKER_DOWNLOAD_TIMEOUT = int(os.environ.get("WORKER_DOWNLOAD_TIMEOUT", 30))
    MAX_WORKER_REPORT_BYTES = int(os.environ.get("MAX_WORKER_REPORT_BYTES", 512 * 1024))
    MAX_WORKER_AUTH_BODY_BYTES = int(os.environ.get("MAX_WORKER_AUTH_BODY_BYTES", 8 * 1024))
    MAX_WORKER_LOG_SHIP_BYTES = int(os.environ.get("MAX_WORKER_LOG_SHIP_BYTES", 1024 * 1024))
    # Caps for sandbox output collection: never buffer
    # more than MAX_COLLECT_BUFFER_BYTES of a tar stream in memory, and never
    # extract a single archive member larger than MAX_EXTRACT_MEMBER_BYTES
    MAX_COLLECT_BUFFER_BYTES = int(os.environ.get("MAX_COLLECT_BUFFER_BYTES", 512 * 1024 * 1024))
    MAX_EXTRACT_MEMBER_BYTES = int(os.environ.get("MAX_EXTRACT_MEMBER_BYTES", 512 * 1024 * 1024))
    MAX_PARQUET_FILE_BYTES = int(os.environ.get("MAX_PARQUET_FILE_BYTES", 512 * 1024 * 1024))
    # A notebook run's executed notebook kept for staff; the largest outputs go first
    EXECUTED_NOTEBOOK_MAX_BYTES = int(
        os.environ.get("EXECUTED_NOTEBOOK_MAX_BYTES", 5 * 1024 * 1024)
    )
    MAX_PARQUET_UNCOMPRESSED_BYTES = int(
        os.environ.get("MAX_PARQUET_UNCOMPRESSED_BYTES", 1024 * 1024 * 1024)
    )
    MAX_PARQUET_ROWS = int(os.environ.get("MAX_PARQUET_ROWS", 10_000_000))
    MAX_PARQUET_COLUMNS = int(os.environ.get("MAX_PARQUET_COLUMNS", 512))
    # Caps what a Parquet may decode to, which its footer cannot bound (dictionary and RLE pages)
    MAX_PARQUET_DECODED_BYTES = int(os.environ.get("MAX_PARQUET_DECODED_BYTES", 1024 * 1024 * 1024))
    SUBMISSION_CHECK_TIME_LIMIT_SECONDS = int(
        os.environ.get("SUBMISSION_CHECK_TIME_LIMIT_SECONDS", 60)
    )
    SUBMISSION_CHECK_MEMORY_MB = int(os.environ.get("SUBMISSION_CHECK_MEMORY_MB", 1024))
    # The check grows its memory with the labels' ids up to this; larger labels are refused
    SUBMISSION_CHECK_MAX_MEMORY_MB = int(os.environ.get("SUBMISSION_CHECK_MAX_MEMORY_MB", 4096))
    MAX_EVALUATOR_RESULT_BYTES = int(os.environ.get("MAX_EVALUATOR_RESULT_BYTES", 64 * 1024))
    CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS = int(
        os.environ.get("CUSTOM_EVALUATOR_TIME_LIMIT_SECONDS", 300)
    )
    CUSTOM_EVALUATOR_MEMORY_MB = int(os.environ.get("CUSTOM_EVALUATOR_MEMORY_MB", 1024))
    # What an evaluator may print; past it, writes fail and the log keeps only the tail
    CUSTOM_EVALUATOR_OUTPUT_BYTES = int(
        os.environ.get("CUSTOM_EVALUATOR_OUTPUT_BYTES", 16 * 1024 * 1024)
    )
    # The upload self-test scores a sample, so it gets a shorter limit than a scoring run
    EVALUATOR_SELF_TEST_TIME_LIMIT_SECONDS = int(
        os.environ.get("EVALUATOR_SELF_TEST_TIME_LIMIT_SECONDS", 60)
    )
    EVALUATOR_SELF_TEST_ROWS = int(os.environ.get("EVALUATOR_SELF_TEST_ROWS", 1000))
    # Interpreter of the fixed evaluator environment built into the backend image
    CUSTOM_EVALUATOR_PYTHON = os.environ.get("CUSTOM_EVALUATOR_PYTHON", "/opt/evaluator/bin/python")

    # Who runs the notebooks of notebook tasks, chosen at platform setup: "workers"
    # (evaluation workers) or "none", where only file tasks are available
    NOTEBOOK_RUNNER = _notebook_runner(os.environ.get("NOTEBOOK_RUNNER", "workers"))
    # Celery limits of one score job; the custom evaluator's own limit fits inside them
    SCORE_SOFT_TIME_LIMIT = int(os.environ.get("SCORE_SOFT_TIME_LIMIT", 900))
    SCORE_TIME_LIMIT = int(os.environ.get("SCORE_TIME_LIMIT", 960))
    # Mandatory --storage-opt size cap for sandbox containers
    WORKER_SANDBOX_STORAGE_OPT = os.environ.get("WORKER_SANDBOX_STORAGE_OPT", "8g")

    # Grace period (seconds) for submissions after the official deadline
    DEADLINE_GRACE_PERIOD_SECONDS = int(os.environ.get("DEADLINE_GRACE_PERIOD_SECONDS", 180))

    # nanoColab /v1; an unset URL disables the integration
    NANOCOLAB_API_URL = os.environ.get("NANOCOLAB_API_URL", "").rstrip("/")
    NANOCOLAB_API_KEY_FILE = os.environ.get("NANOCOLAB_API_KEY_FILE", "")
    # One or two whsec_ secrets nanoColab signs JupyterLab submits with; unset turns them off
    NANOCOLAB_WEBHOOK_SECRET_FILE = os.environ.get("NANOCOLAB_WEBHOOK_SECRET_FILE", "")
    # One call's total deadline, every retry included
    NANOCOLAB_TIMEOUT_SECONDS = float(os.environ.get("NANOCOLAB_TIMEOUT_SECONDS", 10))
    NANOCOLAB_MAX_ATTEMPTS = int(os.environ.get("NANOCOLAB_MAX_ATTEMPTS", 3))
    NANOCOLAB_RETRY_BASE_SECONDS = float(os.environ.get("NANOCOLAB_RETRY_BASE_SECONDS", 0.5))
    NANOCOLAB_MAX_CONCURRENT_CALLS = int(os.environ.get("NANOCOLAB_MAX_CONCURRENT_CALLS", 16))
    NANOCOLAB_BUSY_RETRY_SECONDS = int(os.environ.get("NANOCOLAB_BUSY_RETRY_SECONDS", 5))
    NANOCOLAB_BREAKER_FAILURES = int(os.environ.get("NANOCOLAB_BREAKER_FAILURES", 5))
    NANOCOLAB_BREAKER_WINDOW_SECONDS = int(os.environ.get("NANOCOLAB_BREAKER_WINDOW_SECONDS", 30))
    NANOCOLAB_BREAKER_COOLDOWN_SECONDS = int(
        os.environ.get("NANOCOLAB_BREAKER_COOLDOWN_SECONDS", 30)
    )
    NANOCOLAB_ALLOW_INSECURE_HTTP = os.environ.get(
        "NANOCOLAB_ALLOW_INSECURE_HTTP", "false"
    ).lower() in ("1", "true", "yes")
    NANOCOLAB_SYNC_INTERVAL_SECONDS = int(os.environ.get("NANOCOLAB_SYNC_INTERVAL_SECONDS", 60))
    NANOCOLAB_STATUS_STALE_SECONDS = int(os.environ.get("NANOCOLAB_STATUS_STALE_SECONDS", 180))
    NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS = int(os.environ.get("NANOCOLAB_AUTO_PUBLISH_LEAD_HOURS", 24))
    # Contest workspaces are created this long before the start; 0 leaves it to the first launch
    NANOCOLAB_ROSTER_LEAD_HOURS = int(os.environ.get("NANOCOLAB_ROSTER_LEAD_HOURS", 24))
    NANOCOLAB_ATTENDANCE_HEADROOM_PERCENT = int(
        os.environ.get("NANOCOLAB_ATTENDANCE_HEADROOM_PERCENT", 5)
    )
    # Bulk stop or restart: the most students in one request, and the calls it makes at once
    NANOCOLAB_BULK_MAX_USERS = int(os.environ.get("NANOCOLAB_BULK_MAX_USERS", 2500))
    NANOCOLAB_BULK_CONCURRENCY = int(os.environ.get("NANOCOLAB_BULK_CONCURRENCY", 8))
    NANOCOLAB_PREPARING_ALERT_MINUTES = int(os.environ.get("NANOCOLAB_PREPARING_ALERT_MINUTES", 10))
    NANOCOLAB_EXPORT_MAX_BYTES = int(os.environ.get("NANOCOLAB_EXPORT_MAX_BYTES", 20 * 1024 * 1024))
    NANOCOLAB_EXPORT_TIMEOUT_SECONDS = float(os.environ.get("NANOCOLAB_EXPORT_TIMEOUT_SECONDS", 30))

    # Environment images: nanoColab builds them into this registry, workers pull them by digest
    ENVIRONMENT_REGISTRY = os.environ.get("ENVIRONMENT_REGISTRY", "").strip().rstrip("/")
    # The weekly prune removes environment images a worker has not used for this long
    ENVIRONMENT_IMAGE_KEEP_DAYS = int(os.environ.get("ENVIRONMENT_IMAGE_KEEP_DAYS", 14))
    # Resolving the pinned requirements into a hashed lock, on the server, with uv
    ENVIRONMENT_RESOLVE_TIMEOUT_SECONDS = int(
        os.environ.get("ENVIRONMENT_RESOLVE_TIMEOUT_SECONDS", 120)
    )
    ENVIRONMENT_RESOLVER_CACHE_DIR = os.environ.get(
        "ENVIRONMENT_RESOLVER_CACHE_DIR",
        os.path.join(os.path.abspath(os.path.dirname(__file__)), "uv_cache"),
    )

    # Encryption key for PII fields. Servers use ENCRYPTION_KEY; remote workers
    # use their own independent WORKER_ENCRYPTION_KEY (shipped via worker.env)
    # so the server JWT key never leaves the server host
    WORKER_ENCRYPTION_KEY = os.environ.get("WORKER_ENCRYPTION_KEY", "")
    ENCRYPTION_KEY = (
        os.environ.get("ENCRYPTION_KEY")
        or os.environ.get("WORKER_ENCRYPTION_KEY")
        or ("" if "ENCRYPTION_KEY" not in _WORKER_REQUIRED_ENV else _require_env("ENCRYPTION_KEY"))
    )

    # Secure cookies (set True when behind HTTPS)
    SECURE_COOKIES = os.environ.get("SECURE_COOKIES", "false").lower() in ("1", "true", "yes")
    # Login session lifetime: the JWT expiry and the cookie max-age
    SESSION_LIFETIME_SECONDS = int(os.environ.get("SESSION_LIFETIME_SECONDS", 86400))

    # CORS origins (explicit allow-list; dev defaults, override in production)
    CORS_ORIGINS = os.environ.get(
        "CORS_ORIGINS", "http://localhost:5173,http://localhost:5001,http://127.0.0.1:5173"
    )

    # Directories
    BACKUPS_DIR = os.environ.get("BACKUPS_DIR", "/backups")
    # Workers keep each task's public files and labels here
    TASK_CACHE_DIR = os.environ.get(
        "TASK_CACHE_DIR",
        os.path.join(os.path.abspath(os.path.dirname(__file__)), "task_cache"),
    )
    _default_workspace = os.path.join(os.path.abspath(os.path.dirname(__file__)), "workspace")
    LAVBENCH_WORKSPACE_DIR = os.environ.get("LAVBENCH_WORKSPACE_DIR", "") or (
        _default_workspace if os.path.isdir(_default_workspace) else ""
    )

    # Main server URL (for worker callbacks)
    MAIN_SERVER_URL = os.environ.get("MAIN_SERVER_URL", "http://localhost:5001")

    # Unified worker role + derived capabilities (see _worker_role)
    WORKER_ROLE = _WORKER_ROLE
    HAS_APP = WORKER_ROLE in ("server", "internal", "score", "fetch")
    IS_EVAL_WORKER = WORKER_ROLE == "eval"
    RUNS_EVALUATION = WORKER_ROLE in ("server", "eval")
    RUNS_INTERNAL = WORKER_ROLE in ("server", "internal")
    RUNS_SCORING = WORKER_ROLE in ("server", "score")
    RUNS_FETCH = WORKER_ROLE in ("server", "fetch")
    CELERY_WORKER_CONCURRENCY = int(os.environ.get("CELERY_WORKER_CONCURRENCY", 2))
    WORKER_GPU_ID = os.environ.get("WORKER_GPU_ID", "")
    # The GPU type of this worker's devices, named as nanoColab's gpu_types name it
    WORKER_GPU_TYPE = os.environ.get("WORKER_GPU_TYPE", "").strip()
    GPU_ACQUISITION_TIMEOUT = int(os.environ.get("GPU_ACQUISITION_TIMEOUT", 600))
    WORKER_PUBLIC_KEYS_JSON = os.environ.get("WORKER_PUBLIC_KEYS_JSON", "{}")
    WORKER_PRIVATE_KEY = os.environ.get("WORKER_PRIVATE_KEY", "")
    WORKER_ID = os.environ.get("WORKER_ID", "")
    WORKER_CAPABILITY_SECRET = os.environ.get("WORKER_CAPABILITY_SECRET", SECRET_KEY)
    WORKER_CAPABILITY_TTL = int(os.environ.get("WORKER_CAPABILITY_TTL", 3600))
    WORKER_ATTEMPT_LEASE_TTL = int(os.environ.get("WORKER_ATTEMPT_LEASE_TTL", 1500))

    # Worker sandbox resource allocation
    GPU_RAM_PER_TASK_GB = int(os.environ.get("GPU_RAM_PER_TASK_GB", 8))
    CPU_RAM_PER_TASK_GB = int(os.environ.get("CPU_RAM_PER_TASK_GB", 8))
    RESERVED_RAM_GB = int(os.environ.get("RESERVED_RAM_GB", 4))
    GPU_CORES_PER_TASK = int(os.environ.get("GPU_CORES_PER_TASK", 0))
    CPU_CORES_PER_TASK = int(os.environ.get("CPU_CORES_PER_TASK", 0))
    RESERVED_CPU_CORES = int(os.environ.get("RESERVED_CPU_CORES", 1))

    # Logging directory
    LOG_DIR = os.environ.get("LOG_DIR", "/app/logs")

    # Log shipping endpoint for remote workers
    WORKER_LOG_SHIP_URL = os.environ.get("WORKER_LOG_SHIP_URL", "")

    # Submission file size limits (prevents OOM on property access)
    MAX_LOG_CHARS = int(os.environ.get("MAX_LOG_CHARS", 100 * 1024))  # 100 KB
    MAX_SELECTED_CELLS = int(os.environ.get("MAX_SELECTED_CELLS", 500))
    MAX_CODE_CELL_CHARS = int(os.environ.get("MAX_CODE_CELL_CHARS", 1024 * 1024))
    # One notebook size limit for parsing an uploaded .ipynb (and, from file-mode
    # submissions on, the source notebook); saved outputs such as plots make
    # notebooks much larger than their code (R20)
    MAX_NOTEBOOK_BYTES = int(os.environ.get("MAX_NOTEBOOK_BYTES", 16 * 1024 * 1024))
    # One task data file, streamed through PUT /api/tasks/<id>/files/<name>
    TASK_FILE_MAX_BYTES = int(os.environ.get("TASK_FILE_MAX_BYTES", 10 * 1024 * 1024 * 1024))
    MAX_CODE_CELLS_CHARS = int(
        os.environ.get("MAX_CODE_CELLS_CHARS", 5 * 1024 * 1024)  # 5 MB
    )
    MAX_SUBMISSION_REQUEST_BYTES = int(
        os.environ.get("MAX_SUBMISSION_REQUEST_BYTES", 6 * 1024 * 1024)
    )
    # Room for a multipart body's boundaries and headers around its files
    MULTIPART_FRAMING_BYTES = 1024 * 1024
    # Werkzeug's cap on any request body: the largest size setting, so none is cut short
    MAX_CONTENT_LENGTH = (
        max(
            3 * MAX_NOTEBOOK_BYTES,
            2 * NANOCOLAB_EXPORT_MAX_BYTES,
            MAX_SUBMISSION_REQUEST_BYTES,
            CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES,
            TASK_FILE_MAX_BYTES,
            HF_ZIP_MAX_BYTES,
            MAX_PARQUET_FILE_BYTES,
            EXECUTED_NOTEBOOK_MAX_BYTES,
            MAX_WORKER_REPORT_BYTES,
            MAX_WORKER_LOG_SHIP_BYTES,
            MAX_WORKER_AUTH_BODY_BYTES,
        )
        + MULTIPART_FRAMING_BYTES
    )

    # Redis SSL settings
    REDIS_SSL_CA_CERTS = os.environ.get("REDIS_SSL_CA_CERTS", "")
    REDIS_SSL_CERTFILE = os.environ.get("REDIS_SSL_CERTFILE", "")
    REDIS_SSL_KEYFILE = os.environ.get("REDIS_SSL_KEYFILE", "")
    REDIS_SSL_CERT_REQS = os.environ.get("REDIS_SSL_CERT_REQS", "required")
