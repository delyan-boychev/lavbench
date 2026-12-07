"""Flask application factory and Swagger/OpenAPI configuration."""

from __future__ import annotations

import logging
import os
from typing import Any

# Attempt to raise file descriptor limit for high concurrency (fallback when
# entrypoint.sh ulimit or docker-compose ulimits are not in effect, e.g. in
# dev/debug mode). Safe to call even if already raised by the parent process.
try:
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = int(os.environ.get("GUNICORN_ULIMIT_NOFILE", 65536))
    if soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
except (ImportError, ValueError, OSError):
    pass

# Load .env before any module that reads environment variables
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))
logger = logging.getLogger(__name__)

from flask import Flask, request  # noqa: E402
from flask import Response as FlaskResponse  # noqa: E402
from flask.json.provider import DefaultJSONProvider  # noqa: E402
from flask_cors import CORS  # noqa: E402
from spectree import Response  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from sqlalchemy.exc import TimeoutError as PoolTimeoutError  # noqa: E402
from werkzeug.datastructures import FileStorage  # noqa: E402
from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402
from werkzeug.wsgi import LimitedStream  # noqa: E402

from config import Config  # noqa: E402
from config.log_config import setup_logging  # noqa: E402
from models import db  # noqa: E402
from schemas.responses import HealthResponse  # noqa: E402
from utils.error_utils import err, format_size, service_busy  # noqa: E402
from utils.migrations import verify_database_revision  # noqa: E402
from utils.spec import api  # noqa: E402
from utils.version import __version__  # noqa: E402


def _is_file_upload() -> bool:
    return request.method == "POST" and request.path.endswith("/submit-file")


# The PostgreSQL errors a lock or statement timeout raises, by SQLSTATE
_BUSY_PGCODES = {"55P03": "lock_timeout", "57014": "statement_timeout"}


def _database_busy(reason: str) -> tuple[FlaskResponse, int]:
    """A pool, lock or statement wait ran out: nothing was done, the client retries soon."""
    db.session.rollback()
    logger.warning("Database busy on %s %s: %s", request.method, request.path, reason)
    return service_busy()


def _file_too_large() -> tuple[FlaskResponse, int]:
    """An upload over its body limit: two files plus framing, so one file is over its own."""
    limit = format_size(Config.NANOCOLAB_EXPORT_MAX_BYTES)
    return err(
        "ERR_WORKSPACE_FILE_TOO_LARGE",
        413,
        message=f"The file exceeds the {limit} limit.",
        limit=limit,
    )


def _stopped_at_body_limit() -> bool:
    """Whether Werkzeug stopped a body without Content-Length at the limit, not a form limit."""
    stream = request.stream
    return (
        request.content_length is None and isinstance(stream, LimitedStream) and stream.is_exhausted
    )


class _LavBenchJSONProvider(DefaultJSONProvider):
    """Handles FileStorage in Pydantic validation errors for file-upload forms."""

    def default(self, obj: object) -> Any:
        if isinstance(obj, FileStorage):
            return {
                "filename": obj.filename,
                "mimetype": obj.content_type,
                "size": obj.content_length,
            }
        return super().default(obj)


def _warn_insecure_cookie_deployment() -> None:
    """Surface an insecure deployment loudly at startup.

    When SECURE_COOKIES=false the 24h JWT auth cookie + CSRF cookie are sent in
    cleartext and can be sniffed on shared networks (a real risk for the
    school-LAN audience). This is a loud warning, not a hard failure —
    operators may legitimately run HTTP on an isolated LAN — but it must not be
    silent. nginx terminates TLS in front of this container; the compose
    default is SECURE_COOKIES=true.
    """
    if Config.IS_EVAL_WORKER or Config.SECURE_COOKIES:
        return
    main_host = Config.MAIN_SERVER_URL.split("://")[-1].split("/")[0].split(":")[0]
    if main_host in ("localhost", "127.0.0.1", "::1"):
        return
    logger.warning(
        "SECURE_COOKIES is disabled while MAIN_SERVER_URL=%s is not localhost. "
        "Auth cookies are transmitted in cleartext. Set SECURE_COOKIES=true and "
        "terminate TLS at nginx for production deployments.",
        Config.MAIN_SERVER_URL,
    )


def _verify_database_schema(app: Flask) -> None:
    """Refuse to start an application role against an outdated PostgreSQL schema."""
    if not Config.HAS_APP:
        return
    with app.app_context():
        verify_database_revision(db.engine)


def create_app() -> Flask:
    setup_logging("backend")
    _warn_insecure_cookie_deployment()
    app = Flask(__name__)
    app.json = _LavBenchJSONProvider(app)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)  # type: ignore[method-assign]
    app.config.from_object(Config)

    # Enable CORS - restrict origins in production
    cors_origins = Config.CORS_ORIGINS.split(",")
    CORS(app, resources={r"/api/*": {"origins": cors_origins}})

    db.init_app(app)
    _verify_database_schema(app)

    # Register Service Blueprints
    from routes.admin import admin_bp
    from routes.auth import auth_bp
    from routes.challenges import challenges_bp
    from routes.docs import docs_bp
    from routes.environment import environment_bp
    from routes.leaderboard import leaderboard_bp
    from routes.nanocolab_hooks import MAX_BODY_BYTES as WEBHOOK_MAX_BODY_BYTES
    from routes.nanocolab_hooks import nanocolab_hooks_bp
    from routes.status import status_bp
    from routes.submissions import submissions_bp
    from routes.task_data import task_data_bp
    from routes.tasks import tasks_bp

    app.register_blueprint(auth_bp, url_prefix="/api/auth")
    app.register_blueprint(admin_bp, url_prefix="/api/admin")
    app.register_blueprint(challenges_bp, url_prefix="/api/challenges")
    app.register_blueprint(submissions_bp, url_prefix="/api")
    app.register_blueprint(leaderboard_bp, url_prefix="/api")
    app.register_blueprint(tasks_bp, url_prefix="/api")
    app.register_blueprint(task_data_bp, url_prefix="/api")
    app.register_blueprint(environment_bp, url_prefix="/api")
    app.register_blueprint(nanocolab_hooks_bp, url_prefix="/api")
    app.register_blueprint(status_bp, url_prefix="/api")
    app.register_blueprint(docs_bp, url_prefix="/api/docs")

    @app.before_request
    def apply_request_body_limits() -> tuple[FlaskResponse, int] | None:
        """Apply endpoint-specific body limits before parsing request data."""
        is_submission = (
            request.method == "POST"
            and request.path.endswith("/submit")
            and (
                request.path.startswith("/api/tasks/")
                or request.path.startswith("/api/challenges/")
            )
        )
        limit = Config.MAX_SUBMISSION_REQUEST_BYTES if is_submission else None
        if request.method == "POST" and request.path.endswith("/submit-file"):
            # Two exported files plus the framing; nginx caps a little above this
            limit = 2 * Config.NANOCOLAB_EXPORT_MAX_BYTES + Config.MULTIPART_FRAMING_BYTES
        elif request.path == "/api/nanocolab/workspace-submissions":
            limit = WEBHOOK_MAX_BODY_BYTES
        elif request.path.startswith("/api/worker/report/"):
            limit = Config.MAX_WORKER_REPORT_BYTES
        elif request.path.startswith("/api/worker/capabilities/"):
            limit = Config.MAX_WORKER_AUTH_BODY_BYTES
        elif request.path == "/api/workers/logs":
            limit = Config.MAX_WORKER_LOG_SHIP_BYTES
        if limit is None:
            return None
        request.max_content_length = limit
        content_length = request.content_length
        if content_length is not None and content_length > limit:
            return _file_too_large() if _is_file_upload() else err("ERR_PAYLOAD_TOO_LARGE", 413)
        return None

    @app.route("/api/health", methods=["GET"])
    @api.validate(resp=Response(HTTP_200=HealthResponse, HTTP_503=HealthResponse), tags=["Health"])
    def health_check() -> tuple[HealthResponse, int]:
        """Health check for Docker and load balancer monitoring.

        Probes the database, both Redis roles and disk space so a
        degraded stack never reports healthy.
        """
        checks: dict[str, str] = {}

        try:
            db.session.execute(db.text("SELECT 1"))
            checks["database"] = "ok"
        except Exception:
            checks["database"] = "degraded"

        try:
            from utils.cache_utils import get_redis_client

            # The cache evicts under memory pressure by design (volatile-lru), so
            # running near maxmemory is normal there: only reachability counts
            cache_client = get_redis_client()
            checks["redis_cache"] = (
                "ok" if cache_client is not None and cache_client.ping() else "degraded"
            )
        except Exception:
            checks["redis_cache"] = "degraded"

        try:
            from utils.cache_utils import get_coordination_client, redis_dependency_is_healthy

            checks["redis_broker"] = (
                "ok"
                if redis_dependency_is_healthy(get_coordination_client(), require_aof=True)
                else "degraded"
            )
        except Exception:
            checks["redis_broker"] = "degraded"

        try:
            import shutil

            probe_dir = Config.BACKUPS_DIR
            if not os.path.isdir(probe_dir):
                probe_dir = Config.LOG_DIR
            if not os.path.isdir(probe_dir):
                probe_dir = os.path.dirname(os.path.abspath(__file__))
            free_bytes = shutil.disk_usage(probe_dir).free
            checks["disk"] = "ok" if free_bytes >= 512 * 1024 * 1024 else "degraded"
        except Exception:
            checks["disk"] = "degraded"

        ok = all(value == "ok" for value in checks.values())
        return HealthResponse(
            status="ok" if ok else "degraded",
            version=__version__,
            checks=checks,
        ), 200 if ok else 503

    # ── spectree / OpenAPI setup ─────────────────────────────────────
    api.register(app)

    @app.errorhandler(500)
    def handle_internal_error(e: Exception) -> tuple[FlaskResponse, int]:
        return err("ERR_INTERNAL", 500)

    @app.errorhandler(PoolTimeoutError)
    def handle_pool_timeout(e: PoolTimeoutError) -> tuple[FlaskResponse, int]:
        return _database_busy("pool_timeout")

    @app.errorhandler(OperationalError)
    def handle_database_timeout(e: OperationalError) -> tuple[FlaskResponse, int]:
        timeout = _BUSY_PGCODES.get(getattr(e.orig, "pgcode", None) or "")
        if timeout is None:
            raise e
        return _database_busy(timeout)

    @app.errorhandler(413)
    def handle_payload_too_large(e: Exception) -> tuple[FlaskResponse, int]:
        # The form's memory and part limits are not the student's file
        if _is_file_upload() and _stopped_at_body_limit():
            return _file_too_large()
        return err("ERR_PAYLOAD_TOO_LARGE", 413)

    return app


app = create_app()


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=5001, debug=debug_mode)  # noqa: S104
