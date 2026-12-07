"""Tests for the settings that keep the server up under load: pools, fail-closed checks,
worker rate keys, the leaderboard response path and the server and proxy configuration."""

import ast
import base64
import contextlib
import json
import os
import re
import subprocess
from unittest.mock import MagicMock, patch

import pytest
import redis
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask, jsonify

import app as app_module
from config import Config
from routes import admin as admin_routes
from utils import cache_utils

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# The backend size settings the frontend entrypoint renders nginx's upload caps from
_NGINX_SIZE_SETTINGS = (
    "MAX_NOTEBOOK_BYTES",
    "NANOCOLAB_EXPORT_MAX_BYTES",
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
    "submit_file": "/submit-file$",
    "admin_upload": "admin/import-competitors-csv)$",
    "task_data": "(files/[^/]+|hf-zip)$",
    "worker": "^/api/(worker/|workers/logs$)",
}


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
        .replace("/etc/nginx/templates/lavbench-site.conf.template", template)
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


# Settings whose default is the image's own path in every container
_IMAGE_PATH_SETTINGS = {"LOG_DIR", "CUSTOM_EVALUATOR_PYTHON", "ENVIRONMENT_RESOLVER_CACHE_DIR"}

# The code each compose worker runs, as {file: [function, ...]} ("<module>" for import-time
# reads, "*" for the whole file); every setting it reads must be in the worker's allowlist
_APP_WORKER_CODE = {
    "config": [
        "SQLALCHEMY_DATABASE_URI",
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "PG_STATEMENT_TIMEOUT_MS",
        "CELERY_BROKER_URL",
        "CELERY_BROKER_TRANSPORT_OPTIONS",
        "CACHE_REDIS_URL",
    ],
    "utils/cache_utils.py": [
        "_build_ssl_kwargs",
        "_blocking_pool",
        "_get_pool",
        "get_redis_client",
        "get_coordination_client",
    ],
    "models/submission.py": ["Submission.logs"],
    "utils/sse_utils.py": ["publish_submission_status"],
}
_INTERNAL_CODE = {
    **_APP_WORKER_CODE,
    "services/nanocolab_client.py": [
        "<module>",
        "_error_from",
        "backoff_delay",
        "_record",
        "_guarded",
        "NanoColabClient.from_config",
        "NanoColabClient._send",
    ],
    "services/environment_resolver.py": ["resolve_lock"],
    "utils/worker_utils.py": ["run_hf_cache_sweep"],
    "tasks/task_modules/system.py": [
        "backup_dispatch_ttl",
        "_tar_timeout",
        "_record_auto_backup",
        "required_free_bytes",
        "_check_free_space",
        "run_backup",
    ],
    "tasks/__init__.py": ["check_and_backup", "sync_environments"],
}
_WORKER_CODE = {
    "celery_worker": {
        **_INTERNAL_CODE,
        "tasks/__init__.py": [
            "check_and_backup",
            "sync_environments",
            "watchdog_stuck_submissions",
            "_claimed_run_overdue",
            "_score_overdue",
        ],
        "services/execution.py": ["WorkerRunner.dispatch"],
        "utils/metadata.py": [
            "scoring_time_budget",
            "resolved_time_limit",
            "build_submission_metadata",
        ],
        "services/scoring.py": ["score_time_limits"],
    },
    "celery_worker_long": _INTERNAL_CODE,
    "celery_score": {
        **_APP_WORKER_CODE,
        "tasks/__init__.py": ["_start_delivery", "score_submission"],
        "services/scoring.py": ["*"],
        "services/evaluation/custom_evaluator.py": ["*"],
        "services/evaluation/validation.py": ["*"],
        "services/file_submission.py": [
            "_ceiling_mb",
            "required_memory_mb",
            "_run_child",
            "parquet_read_limits",
            "check_parquet",
        ],
    },
}


def _setting_env_names():
    """Config attribute -> the environment variables its value is read from."""
    tree = ast.parse(_read("backend", "config", "__init__.py"))
    config = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Config")
    names = {}
    for node in config.body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        for target in targets:
            if isinstance(target, ast.Name):
                names[target.id] = {
                    call.args[0].value
                    for call in ast.walk(node)
                    if isinstance(call, ast.Call)
                    and ast.unparse(call.func) == "os.environ.get"
                    and isinstance(call.args[0], ast.Constant)
                }
    return names


def _config_reads(path, functions):
    """Config attributes read in the named functions of one backend file."""
    tree = ast.parse(_read("backend", path))
    scopes = {}

    def collect(body, prefix):
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                scopes[prefix + node.name] = node
                collect(node.body, f"{prefix}{node.name}.")

    collect(tree.body, "")
    module = [n for n in tree.body if not isinstance(n, ast.FunctionDef | ast.ClassDef)]
    if functions == ["*"]:
        nodes = [tree]
    else:
        missing = set(functions) - set(scopes) - {"<module>"}
        assert not missing, f"{path} has no {sorted(missing)}"
        nodes = [scopes[name] for name in functions if name != "<module>"]
        if "<module>" in functions:
            nodes += module
    return {
        node.attr
        for root in nodes
        for node in ast.walk(root)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "Config"
    }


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
        assert (
            "COPY nginx.site.conf.template /etc/nginx/templates/lavbench-site.conf.template"
            in dockerfile
        )

    def test_nginx_buffers_a_file_submission(self):
        site = _read("frontend", "nginx.site.conf.template")
        upload = site.split("/submit-file$", 1)[1].split("proxy_pass", 1)[0]
        # Buffered, so a slow competitor never holds a backend connection or the submit lock
        assert "proxy_request_buffering" not in upload

    def test_nginx_keeps_its_upload_caps_at_the_default_settings(self, tmp_path):
        caps = _upload_caps(_run_entrypoint(tmp_path, {}).site)
        mib = 1024 * 1024
        assert caps == {
            "parse_notebook": 20 * mib,
            "submit_file": 48 * mib,
            "admin_upload": 256 * mib,
            "task_data": 11 * 1024 * mib,
            "worker": 100 * mib,
        }

    @pytest.mark.parametrize("factor", [1, 8])
    def test_nginx_upload_caps_stay_above_the_backend_limits(self, tmp_path, factor):
        """Raising a size setting raises nginx's cap, so the backend still answers the 413."""
        defaults = _config_defaults()
        sizes = {name: str(defaults[name] * factor) for name in _NGINX_SIZE_SETTINGS}
        caps = _upload_caps(_run_entrypoint(tmp_path, sizes).site)
        size = {name: int(value) for name, value in sizes.items()}
        framing = app_module.MULTIPART_FRAMING_BYTES
        assert caps["parse_notebook"] > size["MAX_NOTEBOOK_BYTES"] + framing
        assert caps["submit_file"] > 2 * size["NANOCOLAB_EXPORT_MAX_BYTES"] + framing
        admin = max(
            size["CHALLENGE_ARCHIVE_MAX_COMPRESSED_BYTES"],
            3 * size["MAX_NOTEBOOK_BYTES"],
            admin_routes.MAX_COMPETITOR_CSV_BYTES,
        )
        assert caps["admin_upload"] > admin + framing
        assert caps["task_data"] > max(size["TASK_FILE_MAX_BYTES"], size["HF_ZIP_MAX_BYTES"])
        worker = max(
            size[name]
            for name in (
                "EXECUTED_NOTEBOOK_MAX_BYTES",
                "MAX_WORKER_REPORT_BYTES",
                "MAX_WORKER_LOG_SHIP_BYTES",
                "MAX_WORKER_AUTH_BODY_BYTES",
            )
        )
        assert caps["worker"] > worker + framing

    def test_nginx_reads_the_backend_size_settings_with_their_defaults(self):
        entrypoint = _read("frontend", "docker-entrypoint.sh")
        sizes = entrypoint.split('sizes="', 1)[1].split('"', 1)[0]
        defaults = {name: int(value) for name, value in re.findall(r"([A-Z_]+)=(\d+)", sizes)}
        config = _config_defaults()
        assert defaults == {name: config[name] for name in _NGINX_SIZE_SETTINGS}
        # The frontend container receives each one from .env, like the backend
        frontend = yaml.safe_load(_read("docker-compose.yml"))["services"]["frontend"]
        assert set(_NGINX_SIZE_SETTINGS) <= set(frontend["environment"])

    @pytest.mark.parametrize("value", ["abc", "0", "012", "16m"])
    def test_the_nginx_entrypoint_refuses_a_size_that_is_not_bytes(self, tmp_path, value):
        result = _run_entrypoint(tmp_path, {"MAX_NOTEBOOK_BYTES": value}, check=False)
        assert result.returncode == 1
        assert "MAX_NOTEBOOK_BYTES must be a positive number of bytes" in result.stderr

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
    def test_the_nginx_entrypoint_checks_the_worker_count(self, tmp_path, value, ok):
        result = _run_entrypoint(tmp_path, {"NGINX_WORKER_PROCESSES": value}, check=False)
        assert (result.returncode == 0) is ok
        if ok:
            assert f"worker_processes {value};" in result.stdout

    def test_only_the_score_worker_gets_the_split_secret(self):
        compose = yaml.safe_load(_read("docker-compose.yml"))
        env = {name: compose["services"][name]["environment"] for name in _WORKER_CODE}
        assert "EVALUATION_SPLIT_SECRET" in env["celery_score"]
        assert "EVALUATION_SPLIT_SECRET" not in env["celery_worker"]
        assert "EVALUATION_SPLIT_SECRET" not in env["celery_worker_long"]
        # Only the short-job worker dispatches runs
        assert "NOTEBOOK_RUNNER" in env["celery_worker"]
        assert "NOTEBOOK_RUNNER" not in env["celery_worker_long"]
        assert "-Q score" in compose["services"]["celery_score"]["command"]

    def test_nginx_streams_a_notebook_output_to_the_backend(self):
        site = _read("frontend", "nginx.site.conf.template")
        output = site.split("/api/worker/submission-output/", 1)[1].split("proxy_pass", 1)[0]
        assert "client_max_body_size 0;" in output
        assert "proxy_request_buffering off;" in output

    def test_proxy_buffers_and_the_dev_worker_queues(self):
        assert "proxy_buffers 16 16k;" in _read("frontend", "nginx.site.conf.template")
        assert "-Q celery,internal,internal_long" in _read("scripts", "deploy-debug.sh")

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

    @pytest.mark.parametrize("worker", sorted(_WORKER_CODE))
    def test_every_setting_a_worker_reads_is_in_its_allowlist(self, worker):
        """Workers get no env_file: a setting missing here silently keeps its default."""
        env_names = _setting_env_names()
        read = set()
        for path, functions in _WORKER_CODE[worker].items():
            attrs = functions if path == "config" else _config_reads(path, functions)
            read |= {name for attr in attrs for name in env_names.get(attr, ())}
        allowlist = yaml.safe_load(_read("docker-compose.yml"))["services"][worker]["environment"]
        assert read - _IMAGE_PATH_SETTINGS - set(allowlist) == set()
