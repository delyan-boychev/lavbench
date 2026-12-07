"""Tests for the settings that keep the server up under load: pools, fail-closed checks,
worker rate keys, the leaderboard response path and the server and proxy configuration."""

import ast
import base64
import contextlib
import glob
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import redis
import yaml
from celery import Celery
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask, jsonify
from kombu.exceptions import OperationalError as BrokerError
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from config import Config
from routes import admin as admin_routes
from services import submission_fetch
from utils import cache_utils

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# The backend size settings the frontend entrypoint renders nginx's upload caps from
_NGINX_SIZE_SETTINGS = (
    "MAX_NOTEBOOK_BYTES",
    "NANOCOLAB_EXPORT_MAX_BYTES",
    "MAX_SUBMISSION_REQUEST_BYTES",
    "CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES",
    "TASK_FILE_MAX_BYTES",
    "HF_ZIP_MAX_BYTES",
    "EXECUTED_NOTEBOOK_MAX_BYTES",
    "MAX_WORKER_REPORT_BYTES",
    "MAX_WORKER_LOG_SHIP_BYTES",
    "MAX_WORKER_AUTH_BODY_BYTES",
)

# Each upload location of the nginx site, by the end of its path pattern
_UPLOAD_LOCATIONS = {
    "parse_notebook": "/parse-notebook$",
    "submit": "/submit$",
    "submit_file": "/submit-file$",
    "admin_upload": "admin/import-competitors-csv)$",
    "task_data": "(files/[^/]+|hf-zip)$",
    "worker": "^/api/(worker/|workers/logs$)",
}

# The entrypoint renders the nginx site with envsubst, which CI's runner has
_needs_envsubst = pytest.mark.skipif(
    shutil.which("envsubst") is None, reason="envsubst (gettext) is not installed"
)


def _read(*parts):
    with open(os.path.join(REPO, *parts)) as handle:
        return handle.read()


def _run_entrypoint(tmp_path, env, check=True):
    """Run the frontend entrypoint with its paths in tmp_path; ``site`` is the rendered body."""
    template = os.path.join(REPO, "frontend", "nginx.site.conf.template")
    rendered = tmp_path / "lavbench-site.conf"
    script = (
        _read("frontend", "docker-entrypoint.sh")
        .replace("/app/logs", str(tmp_path / "logs"))
        .replace("/etc/nginx/lavbench-site.conf.template", template)
        .replace("/etc/nginx/lavbench-site.conf", str(rendered))
        .replace("exec nginx", "echo nginx")
    )
    path = tmp_path / "entrypoint.sh"
    path.write_text(script)
    base = {k: v for k, v in os.environ.items() if k not in _NGINX_SIZE_SETTINGS}
    result = subprocess.run(  # noqa: S603
        ["sh", str(path)],  # noqa: S607
        env={**base, **env},
        capture_output=True,
        text=True,
        check=check,
    )
    result.site = rendered.read_text() if rendered.exists() else ""
    return result


def _constant(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        return _constant(node.left) * _constant(node.right)
    raise ValueError(ast.dump(node))


def _config_defaults():
    """Each setting's default as written in backend/config, whatever .env or the shell sets."""
    defaults = {}
    for node in ast.walk(ast.parse(_read("backend", "config", "__init__.py"))):
        if (
            isinstance(node, ast.Call)
            and ast.unparse(node.func) == "os.environ.get"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
        ):
            with contextlib.suppress(ValueError):
                defaults[node.args[0].value] = _constant(node.args[1])
    return defaults


# Settings a worker reads that its allowlist leaves out on purpose
_NOT_FOR_WORKERS = {
    # Image paths whose default is right in every container
    "LOG_DIR",
    "CUSTOM_EVALUATOR_PYTHON",
    "ENVIRONMENT_RESOLVER_CACHE_DIR",
    # Folders on volumes the internal workers mount and set; the score worker has none
    "HF_CACHE_DIR",
    "LAVBENCH_WORKSPACE_DIR",
    # The server's secrets; only the score worker holds the split secret
    "SECRET_KEY",
    "ENCRYPTION_KEY",
    "EVALUATION_SPLIT_SECRET",
    "WORKER_CAPABILITY_SECRET",
    # An evaluation host's own description; the compose workers run no notebooks
    "WORKER_GPU_ID",
    "WORKER_GPU_TYPE",
    "RESERVED_RAM_GB",
    "RESERVED_CPU_CORES",
    "CPU_RAM_PER_TASK_GB",
    "GPU_RAM_PER_TASK_GB",
    "CPU_CORES_PER_TASK",
    "GPU_CORES_PER_TASK",
    "WORKER_LOG_SHIP_URL",
}

_TASKS = "tasks/__init__.py"
_RUNNER = "tasks/task_modules/submission_runner.py"
_SYSTEM = "tasks/task_modules/system.py"
_SHORT, _LONG, _SCORE, _EVAL = "celery_worker", "celery_worker_long", "celery_score", "eval"
_FETCH = "celery_fetch"
_EVERY_WORKER = (_SHORT, _LONG, _SCORE, _FETCH, _EVAL)
# The modules a run dispatch goes through (debounced or fallback baselines)
_DISPATCH = (
    "services/baseline_service.py",
    "services/submission_service.py",
    "services/execution.py",
    "services/notebook_mode.py",
    "services/scoring.py",
    "utils/metadata.py",
)
_NANOCOLAB = (
    "services/environment_service.py",
    "services/nanocolab_client.py",
    "services/nanocolab_problems.py",
    "services/nanocolab_limits.py",
)
# What every app-booting worker reads: the Celery app, the engine options, Redis and the
# submission rows and status events it writes
_BOOT = (
    f"{_TASKS}:<module>",
    "Config.SQLALCHEMY_DATABASE_URI",
    "Config.DB_POOL_SIZE",
    "Config.DB_MAX_OVERFLOW",
    "Config.PG_STATEMENT_TIMEOUT_MS",
    "utils/cache_utils.py",
    "models/submission.py",
    "utils/sse_utils.py",
)
# Every Celery task and worker signal hook: the workers that run it and the code it calls
# beyond its own function (functions it calls in the same file are followed); "eval" is the
# remote evaluation worker, configured by worker.env, not compose
_WORKER_ENTRIES = {
    f"{_TASKS}:_dispose_inherited_db_connections": (_EVERY_WORKER, ()),
    f"{_TASKS}:_reset_inherited_docker_client": (_EVERY_WORKER, ()),
    f"{_TASKS}:_configure_worker_logging": (_EVERY_WORKER, ()),
    f"{_TASKS}:_record_fetch_holder": (_EVERY_WORKER, ()),
    # The score worker has no workspace or Hugging Face cache, so both sweeps end at once there
    f"{_TASKS}:_stale_dir_sweep_on_start": (
        (_SHORT, _LONG, _FETCH, _EVAL),
        ("utils/worker_utils.py:run_stale_dir_sweep",),
    ),
    f"{_TASKS}:_start_sandbox_reaper": ((_EVAL,), ()),
    f"{_TASKS}:_hf_cache_sweep_on_ready": (
        (_SHORT, _LONG, _FETCH, _EVAL),
        ("utils/worker_utils.py:run_hf_cache_sweep",),
    ),
    f"{_RUNNER}:register_worker_specs": (_EVERY_WORKER, ()),
    f"{_RUNNER}:unregister_worker_spec": (_EVERY_WORKER, ()),
    f"{_TASKS}:execute_submission": ((_EVAL,), ()),
    f"{_TASKS}:prune_docker_images": ((_EVAL,), ()),
    f"{_TASKS}:sweep_stale_task_dirs": ((_EVAL,), ()),
    f"{_TASKS}:score_submission": (
        (_SCORE,),
        (
            *_DISPATCH,
            "services/submission_status.py",
            "services/evaluation",
            "services/file_submission.py",
        ),
    ),
    f"{_TASKS}:fetch_submission": (
        (_FETCH,),
        (
            *_NANOCOLAB,
            *_DISPATCH,
            "services/submission_fetch.py",
            "services/submission_status.py",
            "services/file_submission.py:incoming_dir",
            "services/file_submission.py:parse_latest",
            "services/file_submission.py:is_duplicate",
        ),
    ),
    f"{_TASKS}:run_backup": ((_LONG,), (_SYSTEM,)),
    f"{_TASKS}:check_and_backup": ((_SHORT,), (_SYSTEM,)),
    f"{_TASKS}:watchdog_stuck_submissions": (
        (_SHORT,),
        (*_DISPATCH, _SYSTEM, "services/submission_status.py"),
    ),
    f"{_TASKS}:watchdog_stalled_fetches": (
        (_SHORT,),
        ("services/scoring.py", "services/submission_status.py", "services/submission_fetch.py"),
    ),
    f"{_TASKS}:recalculate_dirty_leaderboards": (
        (_SHORT,),
        (_SYSTEM, "services/leaderboard_service.py", "services/contest_rules.py"),
    ),
    f"{_TASKS}:sync_environments": ((_SHORT,), _NANOCOLAB),
    f"{_TASKS}:run_due_baseline": ((_SHORT,), _DISPATCH),
    f"{_TASKS}:reconcile_nanocolab_events": ((_LONG,), _NANOCOLAB),
    f"{_TASKS}:sweep_upload_store": ((_LONG,), ("services/task_data.py",)),
    f"{_TASKS}:sync_environment": (
        (_LONG,),
        (
            *_NANOCOLAB,
            *_DISPATCH,
            "services/environment_build.py",
            "services/environment_resolver.py",
            "services/environment_package.py",
        ),
    ),
}


def _env_names():
    """Config attribute -> the environment variables its value is read from."""
    tree = ast.parse(_read("backend", "config", "__init__.py"))
    config = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Config")
    names = {}
    for node in config.body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        for target in targets:
            if isinstance(target, ast.Name):
                names[target.id] = _environ_reads(node)
    return names


def _environ_reads(tree):
    return {
        call.args[0].value
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and ast.unparse(call.func) == "os.environ.get"
        and isinstance(call.args[0], ast.Constant)
    }


def _functions(path):
    tree = ast.parse(_read("backend", path))
    return tree, {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def _source_nodes(source):
    """The AST nodes a source names: a file or folder, "file:function" or "file:<module>".

    A function brings along the functions of its file it calls, and their calls in turn.
    """
    path, _, name = source.partition(":")
    if not name:
        folder = os.path.join(REPO, "backend", path)
        files = sorted(glob.glob(f"{folder}/*.py")) if os.path.isdir(folder) else [folder]
        return [ast.parse(pathlib.Path(f).read_text()) for f in files]
    tree, functions = _functions(path)
    if name == "<module>":
        return [n for n in tree.body if not isinstance(n, ast.FunctionDef | ast.ClassDef)]
    assert name in functions, f"{path} has no function {name}"
    seen, todo = set(), [name]
    while todo:
        current = todo.pop()
        if current in seen:
            continue
        seen.add(current)
        todo += [
            n.id
            for n in ast.walk(functions[current])
            if isinstance(n, ast.Name) and n.id in functions
        ]
    return [functions[n] for n in seen]


def _settings_read(sources):
    """The environment variables behind every Config attribute the sources read."""
    env_names = _env_names()
    attrs = set()
    for source in sources:
        if source.startswith("Config."):
            attrs.add(source.removeprefix("Config."))
            continue
        for root in _source_nodes(source):
            attrs |= {
                n.attr
                for n in ast.walk(root)
                if isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name)
                and n.value.id == "Config"
            }
    return {name for attr in attrs for name in env_names.get(attr, ())}


def _worker_hooks_and_tasks():
    """Every function in the Celery package that is a task or a worker signal hook."""
    found = set()
    modules = glob.glob(os.path.join(REPO, "backend", "tasks", "task_modules", "*.py"))
    for path in [_TASKS, *(os.path.relpath(m, os.path.join(REPO, "backend")) for m in modules)]:
        for name, node in _functions(path)[1].items():
            decorators = [ast.unparse(d) for d in node.decorator_list]
            if any(d.startswith("celery.task") or d.endswith(".connect") for d in decorators):
                found.add(f"{path}:{name}")
    return found


def _compose_env(service):
    return yaml.safe_load(_read("docker-compose.yml"))["services"][service]["environment"]


@contextlib.contextmanager
def _hung_server():
    """A TCP server that accepts connections and never answers: a hung Redis or broker."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    accepted = []

    def accept():
        with contextlib.suppress(OSError):
            while True:
                accepted.append(server.accept()[0])

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield f"redis://127.0.0.1:{server.getsockname()[1]}/0", accepted
    finally:
        server.close()
        for connection in accepted:
            connection.close()


def _upload_caps(site):
    caps = {}
    for name, marker in _UPLOAD_LOCATIONS.items():
        block = site.split(marker, 1)[1].split("proxy_pass", 1)[0]
        caps[name] = int(re.search(r"client_max_body_size (\d+);", block).group(1))
    return caps


class TestRedisPools:
    def test_pools_wait_for_a_free_connection_instead_of_raising(self, monkeypatch):
        monkeypatch.setattr(cache_utils, "_pools", {})
        monkeypatch.setattr(cache_utils, "_pools_pid", None)
        pool = cache_utils._get_pool(Config.CELERY_BROKER_URL)
        assert isinstance(pool, redis.BlockingConnectionPool)
        assert pool.max_connections == Config.REDIS_POOL_MAX_CONNECTIONS
        assert pool.timeout == Config.REDIS_POOL_TIMEOUT_SECONDS

    def test_the_sse_pool_waits_too(self, monkeypatch):
        monkeypatch.setattr(cache_utils, "_sse_pools", {})
        monkeypatch.setattr(cache_utils, "_sse_pools_pid", None)
        pool = cache_utils._get_sse_pool(Config.CELERY_BROKER_URL)
        assert isinstance(pool, redis.BlockingConnectionPool)
        assert pool.max_connections >= Config.SSE_MAX_GLOBAL

    def test_an_exhausted_pool_waits_then_raises_a_connection_error(self):
        pool = redis.BlockingConnectionPool.from_url(
            Config.CELERY_BROKER_URL, max_connections=1, timeout=0.2
        )
        held = pool.get_connection()
        try:
            with pytest.raises(redis.ConnectionError):
                redis.Redis(connection_pool=pool).ping()
        finally:
            pool.release(held)
            pool.disconnect()

    def test_a_hung_redis_costs_one_socket_timeout_per_command(self, monkeypatch):
        monkeypatch.setattr(Config, "REDIS_SOCKET_TIMEOUT", 0.2)
        with _hung_server() as (url, accepted):
            pool = cache_utils._blocking_pool(url, max_connections=2)
            with pytest.raises(redis.TimeoutError):
                redis.Redis(connection_pool=pool).ping()
            pool.disconnect()
            # A retry after the timeout would have opened a second connection
            assert len(accepted) == 1

    def test_a_strict_lock_tells_an_error_from_a_held_lock(self, monkeypatch, redis_flush):
        broken = MagicMock()
        broken.set.side_effect = redis.ConnectionError("No connection available.")
        monkeypatch.setattr(cache_utils, "get_coordination_client", lambda: broken)
        with (
            pytest.raises(cache_utils.LockUnavailableError),
            cache_utils.cache_lock("k", strict=True),
        ):
            pass
        with cache_utils.cache_lock("k") as got:
            assert got is False


class TestFailClosedChecks:
    """Revocation and rate limits refuse with 503 instead of letting requests through."""

    def test_a_revocation_redis_cannot_check_answers_503(
        self, client, auth_headers, tokens, monkeypatch
    ):
        broken = MagicMock()
        broken.exists.side_effect = redis.ConnectionError("No connection available.")
        monkeypatch.setattr("utils.cache_utils.get_coordination_client", lambda: broken)
        response = client.get("/api/auth/me", headers=auth_headers(tokens.competitor))
        assert response.status_code == 503
        assert response.get_json()["code"] == "ERR_AUTH_UNAVAILABLE"
        assert response.headers["Retry-After"] == "5"

    def test_a_revocation_without_redis_answers_503(
        self, client, auth_headers, tokens, monkeypatch
    ):
        monkeypatch.setattr("utils.cache_utils.get_coordination_client", lambda: None)
        response = client.get("/api/auth/me", headers=auth_headers(tokens.competitor))
        assert response.status_code == 503

    @pytest.mark.parametrize("broker", [None, "error"])
    def test_a_rate_limit_redis_cannot_count_answers_503(self, monkeypatch, broker):
        from utils.auth_utils import rate_limit

        if broker == "error":
            broker = MagicMock()
            broker.eval.side_effect = redis.ConnectionError("No connection available.")
        monkeypatch.setattr("utils.cache_utils.get_coordination_client", lambda: broker)
        app = Flask(__name__)
        calls = []

        @app.route("/limited")
        @rate_limit(max_requests=5, window_seconds=60, per_user=False)
        def limited():
            calls.append(1)
            return jsonify({"ok": True})

        response = app.test_client().get("/limited")
        assert response.status_code == 503
        assert response.get_json()["code"] == "ERR_SERVICE_BUSY"
        assert response.headers["Retry-After"] == "5"
        assert calls == []


class _PostgresError(Exception):
    """A driver error carrying a PostgreSQL SQLSTATE, as psycopg2 raises it."""

    def __init__(self, pgcode):
        super().__init__(pgcode)
        self.pgcode = pgcode


class TestDatabaseWaits:
    """A pool, lock or statement wait that runs out answers 503 with Retry-After, never 500."""

    @staticmethod
    def _submit(client, csrf_headers, tokens, sample_task, monkeypatch, error):
        def raise_error(*_args, **_kwargs):
            raise error

        monkeypatch.setattr("services.workspace_submit.submit_from_workspace", raise_error)
        return client.post(
            f"/api/tasks/{sample_task.id}/submit-workspace",
            headers=csrf_headers(tokens.competitor),
            json={},
        )

    @pytest.mark.parametrize(
        "error",
        [
            PoolTimeoutError("QueuePool limit of size 10 overflow 10 reached"),
            OperationalError("SELECT", {}, _PostgresError("55P03")),
            OperationalError("SELECT", {}, _PostgresError("57014")),
        ],
        ids=["pool_timeout", "lock_timeout", "statement_timeout"],
    )
    def test_a_database_wait_that_runs_out_asks_to_retry(
        self, client, csrf_headers, tokens, sample_task, monkeypatch, caplog, error
    ):
        response = self._submit(client, csrf_headers, tokens, sample_task, monkeypatch, error)
        assert response.status_code == 503
        assert response.get_json()["code"] == "ERR_SERVICE_BUSY"
        assert response.headers["Retry-After"] == "5"
        assert "Database busy on POST" in caplog.text

    def test_another_database_error_is_not_called_busy(
        self, client, csrf_headers, tokens, sample_task, monkeypatch
    ):
        down = OperationalError("SELECT", {}, _PostgresError("57P01"))
        with pytest.raises(OperationalError):
            self._submit(client, csrf_headers, tokens, sample_task, monkeypatch, down)


class TestBoundedBrokerPublish:
    def test_the_web_options_give_up_a_fetch_publish_to_a_hung_broker_in_two_seconds(
        self, monkeypatch
    ):
        monkeypatch.setattr(Config, "SQLALCHEMY_ENGINE_OPTIONS", {})
        monkeypatch.setattr(
            Config, "CELERY_BROKER_TRANSPORT_OPTIONS", dict(Config.CELERY_BROKER_TRANSPORT_OPTIONS)
        )
        Config.use_web_process_options()
        options = Config.CELERY_BROKER_TRANSPORT_OPTIONS
        # Celery prefers this variable to the broker it is given
        monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
        with _hung_server() as (url, accepted):
            web = Celery(broker=url, broker_transport_options=options)
            assert web.conf.broker_url == url
            started = time.monotonic()
            with pytest.raises(BrokerError):
                web.send_task(
                    "tasks.fetch_submission",
                    queue="fetch",
                    retry_policy=submission_fetch._PUBLISH_RETRY_POLICY,
                )
            elapsed = time.monotonic() - started
        # One retry: two connections, each given up after a second
        assert len(accepted) == 2
        assert elapsed < 4


class TestWorkerRateLimitKey:
    @pytest.fixture
    def worker(self, monkeypatch):
        keys = {}
        for worker_id in ("host-a", "host-b"):
            key = Ed25519PrivateKey.generate()
            keys[worker_id] = (
                base64.urlsafe_b64encode(key.private_bytes_raw()).decode(),
                base64.urlsafe_b64encode(key.public_key().public_bytes_raw()).decode(),
            )
        monkeypatch.setenv(
            "WORKER_PUBLIC_KEYS_JSON", json.dumps({wid: pair[1] for wid, pair in keys.items()})
        )

        def token(worker_id):
            from utils.worker_auth import sign_worker_token

            monkeypatch.setenv("WORKER_ID", worker_id)
            monkeypatch.setenv("WORKER_PRIVATE_KEY", keys[worker_id][0])
            return sign_worker_token()

        return token

    def _identity(self, app, headers):
        from routes.tasks import _worker_token_identity

        with app.test_request_context(
            "/api/worker/report/x", headers=headers, environ_base={"REMOTE_ADDR": "10.0.0.7"}
        ):
            return _worker_token_identity()

    def test_workers_behind_one_address_get_separate_limits(self, app, worker):
        assert self._identity(app, {"X-Worker-Token": worker("host-a")}) == "worker:host-a"
        assert self._identity(app, {"X-Worker-Token": worker("host-b")}) == "worker:host-b"

    def test_the_key_never_consumes_the_tokens_nonce(self, app, worker):
        from utils.worker_auth import check_worker_auth

        token = worker("host-a")
        assert self._identity(app, {"X-Worker-Token": token}) == "worker:host-a"
        assert check_worker_auth(token) is not None

    def test_an_unsigned_or_forged_token_falls_back_to_the_address(self, app, worker):
        forged = worker("host-a").rsplit(".", 1)[0] + ".AAAA"
        assert self._identity(app, {"X-Worker-Token": forged}) == "10.0.0.7"
        assert self._identity(app, {}) == "10.0.0.7"


class TestLeaderboardResponse:
    def test_the_route_returns_a_model_so_spectree_skips_its_walk(
        self, client, auth_headers, tokens, sample_task, db_session
    ):
        from spectree.plugins import base

        walked = []
        original = base.is_partial_base_model_instance

        def counting(value):
            walked.append(1)
            return original(value)

        with patch.object(base, "is_partial_base_model_instance", counting):
            response = client.get(
                f"/api/challenges/{sample_task.challenge_id}/leaderboard",
                headers=auth_headers(tokens.admin),
            )
        assert response.status_code == 200
        assert walked == []
        body = response.get_json()
        assert set(body) >= {"challenge_id", "tasks", "items", "metric_name", "total", "pages"}
        assert body["tasks"][0]["id"] == str(sample_task.id)
        assert response.headers["Cache-Control"] == "private, no-cache"


class TestServerAndProxySettings:
    @pytest.mark.skipif(os.geteuid() == 0, reason="as root the entrypoint changes /app")
    def test_gunicorn_workers_come_from_the_environment(self, tmp_path):
        env = {**os.environ, "GUNICORN_WORKERS": "6"}
        script = os.path.join(REPO, "backend", "entrypoint.sh")
        out = subprocess.run(  # noqa: S603
            ["sh", script, "echo", "gunicorn"],  # noqa: S607
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert re.search(r"--workers 6\b", out)

        env["GUNICORN_WORKERS"] = "four"
        refused = subprocess.run(  # noqa: S603
            ["sh", script, "echo", "gunicorn"],  # noqa: S607
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert refused.returncode == 1
        assert "GUNICORN_WORKERS must be a positive integer" in refused.stderr

    def test_the_image_leaves_the_worker_count_to_the_entrypoint(self):
        dockerfile = _read("backend", "Dockerfile")
        assert '"-w"' not in dockerfile
        assert '"--keep-alive", "75"' in dockerfile

    def test_compose_sizes_workers_and_caps_from_settings(self):
        compose = _read("docker-compose.yml")
        assert "GUNICORN_WORKERS=${GUNICORN_WORKERS:-${BACKEND_CPUS:-4}}" in compose
        assert "cpu_quota: ${DB_CPUS:-2}00000" in compose
        assert "mem_limit: ${DB_MEMORY:-2g}" in compose
        assert "cpu_quota: ${FRONTEND_CPUS:-1}00000" in compose
        long_worker = compose.split("celery_worker_long:", 1)[1].split("\n\n", 1)[0]
        assert "-Q internal_long" in long_worker
        assert "<<: *internal-worker" in long_worker
        short_worker = compose.split("  celery_worker:", 1)[1].split("\n\n", 1)[0]
        assert "-Q celery,internal " in short_worker

    def test_nginx_buffers_api_responses_and_keeps_upstream_connections(self):
        assert re.search(
            r"upstream backend_api \{[^}]*keepalive 32;", _read("frontend", "nginx.conf")
        )
        site = _read("frontend", "nginx.site.conf.template")
        api = site.split("location /api {", 1)[1]
        assert "proxy_buffering on;" in api
        assert "proxy_buffering off;" not in site
        assert "proxy_max_temp_file_size 0;" in api
        assert "backend:5001;" not in api
        # SSE streams opt out of buffering per response
        sse = _read("backend", "utils", "sse.py")
        assert '"X-Accel-Buffering": "no"' in sse

    def test_both_nginx_servers_share_one_body(self):
        include = "include /etc/nginx/lavbench-site.conf;"
        for name in ("nginx.conf", "ssl.conf.disabled"):
            server = _read("frontend", name)
            assert include in server
            assert "location" not in server
        dockerfile = _read("frontend", "Dockerfile")
        assert "COPY nginx.site.conf.template /etc/nginx/lavbench-site.conf.template" in dockerfile

    def test_every_nginx_response_keeps_the_security_headers(self):
        include = "include /etc/nginx/lavbench-security-headers.conf;"
        site = _read("frontend", "nginx.site.conf.template")
        assert re.search(rf"^{re.escape(include)}$", site, re.MULTILINE)
        assert "Content-Security-Policy" in _read("frontend", "nginx.security-headers.conf")
        # nginx drops the server's headers in a location that adds its own, as /assets/ does
        own = [
            block
            for block in re.findall(r"location [^{]*\{[^{}]*\}", site)
            if "add_header" in block
        ]
        assert own
        assert all(include in block for block in own), own
        dockerfile = _read("frontend", "Dockerfile")
        assert f"COPY nginx.security-headers.conf {include.split()[1][:-1]}" in dockerfile

    def test_nginx_compresses_responses_behind_a_load_balancer(self):
        # A balancer adds a Via header; without gzip_proxied nginx sends those uncompressed
        assert re.search(r"^gzip_proxied any;$", _read("frontend", "nginx.conf"), re.MULTILINE)

    def test_nginx_buffers_a_file_submission(self):
        site = _read("frontend", "nginx.site.conf.template")
        upload = site.split("/submit-file$", 1)[1].split("proxy_pass", 1)[0]
        # Buffered, so a slow competitor never holds a backend connection or the submit lock
        assert "proxy_request_buffering" not in upload

    @_needs_envsubst
    def test_nginx_caps_each_upload_at_its_limit_plus_framing(self, tmp_path):
        caps = _upload_caps(_run_entrypoint(tmp_path, {}).site)
        mib = 1024 * 1024
        assert caps == {
            "parse_notebook": 17 * mib,
            "submit": 7 * mib,
            "submit_file": 41 * mib,
            "admin_upload": 201 * mib,
            "task_data": 10 * 1024 * mib + mib,
            "worker": 6 * mib,
        }

    @_needs_envsubst
    @pytest.mark.parametrize("factor", [1, 8])
    def test_nginx_upload_caps_follow_the_backend_limits(self, tmp_path, factor):
        """Raising a size setting raises nginx's cap, so the backend still answers the 413."""
        defaults = _config_defaults()
        size = {name: defaults[name] * factor for name in _NGINX_SIZE_SETTINGS}
        caps = _upload_caps(_run_entrypoint(tmp_path, {k: str(v) for k, v in size.items()}).site)
        framing = Config.MULTIPART_FRAMING_BYTES
        admin = max(size["CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES"], 3 * size["MAX_NOTEBOOK_BYTES"])
        worker = max(
            size[name]
            for name in (
                "EXECUTED_NOTEBOOK_MAX_BYTES",
                "MAX_WORKER_REPORT_BYTES",
                "MAX_WORKER_LOG_SHIP_BYTES",
                "MAX_WORKER_AUTH_BODY_BYTES",
            )
        )
        assert caps == {
            "parse_notebook": size["MAX_NOTEBOOK_BYTES"] + framing,
            "submit": size["MAX_SUBMISSION_REQUEST_BYTES"] + framing,
            "submit_file": 2 * size["NANOCOLAB_EXPORT_MAX_BYTES"] + framing,
            "admin_upload": admin + framing,
            "task_data": max(size["TASK_FILE_MAX_BYTES"], size["HF_ZIP_MAX_BYTES"]) + framing,
            "worker": worker + framing,
        }
        assert caps["admin_upload"] > admin_routes.MAX_COMPETITOR_CSV_BYTES

    def test_nginx_reads_the_backend_size_settings_with_their_defaults(self):
        entrypoint = _read("frontend", "docker-entrypoint.sh")
        sizes = entrypoint.split('sizes="', 1)[1].split('"', 1)[0]
        defaults = {name: int(value) for name, value in re.findall(r"([A-Z_]+)=(\d+)", sizes)}
        config = _config_defaults()
        assert defaults == {name: config[name] for name in _NGINX_SIZE_SETTINGS}
        # The frontend container receives each one from .env, like the backend
        assert set(_NGINX_SIZE_SETTINGS) <= set(_compose_env("frontend"))

    @_needs_envsubst
    @pytest.mark.parametrize("value", ["abc", "0", "012", "16m", "1234567890123456"])
    def test_the_nginx_entrypoint_refuses_a_size_that_is_not_bytes(self, tmp_path, value):
        result = _run_entrypoint(tmp_path, {"MAX_NOTEBOOK_BYTES": value}, check=False)
        assert result.returncode == 1
        assert "MAX_NOTEBOOK_BYTES must be a positive number of bytes" in result.stderr

    def test_flask_takes_a_body_as_large_as_any_size_setting(self):
        """Werkzeug's MAX_CONTENT_LENGTH must not cut short an upload a setting allows."""
        script = "from config import Config; print(Config.MAX_CONTENT_LENGTH)"
        for name in (*_NGINX_SIZE_SETTINGS, "MAX_PARQUET_FILE_BYTES"):
            raised = 50 * 1024 * 1024 * 1024
            out = subprocess.run(  # noqa: S603
                [sys.executable, "-c", script],
                env={**os.environ, name: str(raised)},
                cwd=os.path.join(REPO, "backend"),
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            assert int(out.strip().splitlines()[-1]) > raised, name

    def test_nginx_raises_its_descriptor_and_connection_limits(self):
        main = _read("frontend", "nginx.main.conf")
        assert "worker_rlimit_nofile 65536;" in main
        assert re.search(r"worker_connections\s+8192;", main)
        assert "COPY nginx.main.conf /etc/nginx/nginx.conf" in _read("frontend", "Dockerfile")

    def test_nginx_runs_one_worker_per_cpu_of_its_quota(self):
        """``auto`` counts the host's CPUs, not the container's quota."""
        assert not re.search(r"^\s*worker_processes", _read("frontend", "nginx.main.conf"), re.M)
        entrypoint = _read("frontend", "docker-entrypoint.sh")
        assert "worker_processes $workers;" in entrypoint
        assert 'NGINX_WORKER_PROCESSES: "${FRONTEND_CPUS:-1}"' in _read("docker-compose.yml")

    @pytest.mark.parametrize(
        ("value", "ok"), [("2", True), ("auto", True), ("0", False), ("x", False)]
    )
    @_needs_envsubst
    def test_the_nginx_entrypoint_checks_the_worker_count(self, tmp_path, value, ok):
        result = _run_entrypoint(tmp_path, {"NGINX_WORKER_PROCESSES": value}, check=False)
        assert (result.returncode == 0) is ok
        if ok:
            assert f"worker_processes {value};" in result.stdout

    def test_no_compose_worker_gets_a_server_secret(self):
        for worker in (_SHORT, _LONG, _SCORE, _FETCH):
            secrets = {"SECRET_KEY", "ENCRYPTION_KEY", "WORKER_CAPABILITY_SECRET"}
            if worker != _SCORE:
                secrets.add("EVALUATION_SPLIT_SECRET")
            assert not secrets & set(_compose_env(worker)), worker
        assert "EVALUATION_SPLIT_SECRET" in _compose_env(_SCORE)
        compose = yaml.safe_load(_read("docker-compose.yml"))
        assert "-Q score" in compose["services"][_SCORE]["command"]

    def test_the_fetch_worker_consumes_only_the_fetch_queue(self):
        fetch = yaml.safe_load(_read("docker-compose.yml"))["services"][_FETCH]
        assert fetch["environment"]["WORKER_ROLE"] == "fetch"
        assert "-Q fetch " in fetch["command"]
        # A restart outlasts the fetch's hard limit, so no fetch is cut short
        assert fetch["stop_grace_period"] == "330s"

    def test_nginx_streams_a_notebook_output_to_the_backend(self):
        site = _read("frontend", "nginx.site.conf.template")
        output = site.split("/api/worker/submission-output/", 1)[1].split("proxy_pass", 1)[0]
        assert "client_max_body_size 0;" in output
        assert "proxy_request_buffering off;" in output

    def test_proxy_buffers_and_the_dev_worker_queues(self):
        assert "proxy_buffers 16 16k;" in _read("frontend", "nginx.site.conf.template")
        assert "-Q celery,internal,internal_long" in _read("scripts", "deploy-debug.sh")
        for script in ("deploy-debug.sh", "dev-nanocolab.sh"):
            assert "-Q fetch" in _read("scripts", script), script

    def test_the_real_ip_block_is_documented_for_proxies(self):
        site = _read("frontend", "nginx.conf")
        assert "# set_real_ip_from" in site and "# real_ip_header X-Forwarded-For;" in site


class TestSettingsReachEveryProcess:
    def test_env_example_shows_each_number_default_of_the_code(self):
        defaults = _config_defaults()
        documented = re.findall(r"^# ([A-Z][A-Z0-9_]*)=(\S+)", _read(".env.example"), re.M)
        wrong = {
            name: (value, defaults[name])
            for name, value in documented
            if isinstance(defaults.get(name), int | float) and float(value) != defaults[name]
        }
        assert wrong == {}

    def test_every_celery_task_and_worker_hook_is_assigned_to_its_workers(self):
        assert _worker_hooks_and_tasks() == set(_WORKER_ENTRIES)

    @pytest.mark.parametrize("worker", [_SHORT, _LONG, _SCORE, _FETCH])
    def test_every_setting_a_worker_reads_is_in_its_allowlist(self, worker):
        """Compose workers get no env_file: a setting missing here keeps its default there."""
        sources = list(_BOOT)
        for entry, (workers, called) in _WORKER_ENTRIES.items():
            if worker in workers:
                sources += [entry, *called]
        missing = _settings_read(sources) - _NOT_FOR_WORKERS - set(_compose_env(worker))
        assert missing == set()

    @pytest.mark.parametrize("worker", [_SHORT, _LONG, _SCORE, _FETCH, "frontend"])
    def test_every_allowlisted_setting_is_one_the_code_reads(self, worker):
        config = "\n".join(_read("backend", "config", f) for f in ("__init__.py", "log_config.py"))
        known = _environ_reads(ast.parse(config)) | {"OMP_NUM_THREADS", "NGINX_WORKER_PROCESSES"}
        assert set(_compose_env(worker)) - known == set()
