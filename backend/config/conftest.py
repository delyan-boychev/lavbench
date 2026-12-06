"""pytest configuration: app factory, DB fixtures, auth helpers, and common seed data.

Environment variables are bootstrapped by the root ``conftest.py`` shim before
this module is imported, so that config/ and the models/ package do not crash
at module load time.
"""

import os
import sys
import uuid
from datetime import timedelta

from utils.dates import utcnow

# ── Critical: set these BEFORE any app/model imports ──────────────────────
os.environ.setdefault(
    "SECRET_KEY", "conftest-test-secret-key-2024-abcdefgh"
)  # 32+ chars for HMAC-SHA256
os.environ.setdefault("ENCRYPTION_KEY", "tVG8-i368hyvsKNRoBKqZIXuExByVbQgKrUHKvqNFis=")
os.environ["DATABASE_URL"] = "sqlite:///:memory:"  # Force isolation — never touch the dev DB
os.environ["LOG_DIR"] = "/tmp/nai-test-logs"

_backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

import contextlib  # noqa: E402
from unittest.mock import patch  # noqa: E402

import pytest  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app  # noqa: E402
from models import Challenge, JuryChallenge, Stage, Submission, Task, User, db  # noqa: E402
from tests.helpers.environment import (  # noqa: E402
    TEST_ENVIRONMENT_IMAGE,
    cache_limits,
    fake_lock,
)
from utils.auth_utils import generate_token  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def download_nltk_data():
    """Ensure NLTK datasets are downloaded and available for metrics evaluation."""
    import nltk

    for corpus in ["wordnet", "punkt", "punkt_tab", "omw-1.4"]:
        with contextlib.suppress(Exception):
            nltk.download(corpus, quiet=True)


# ── App & Context ──


@pytest.fixture(autouse=True)
def ready_execution_environment(request, monkeypatch):
    """Notebook runs need nanoColab and a built image; tests of that gate opt out with a marker."""
    if request.node.get_closest_marker("real_execution_environment"):
        return
    from services.notebook_mode import ExecutionEnvironment

    ready = ExecutionEnvironment(
        image=TEST_ENVIRONMENT_IMAGE, cpu_cores=2, memory_gib=8, gpu_type=None
    )
    monkeypatch.setattr("services.submission_service.execution_environment", lambda task: ready)
    monkeypatch.setattr("services.notebook_mode.environment_ready", lambda env: True)
    # NanoColab counts as on; whether workers run notebooks stays NOTEBOOK_RUNNER's answer
    monkeypatch.setattr("services.notebook_mode.nanocolab_enabled", lambda: True)


@pytest.fixture
def workspaces_on(db_session, monkeypatch):
    """Turns workspaces on for a competition's current owners; call it again after adding
    stages. NanoColab counts as on without a client, so nothing calls it."""
    from services import environment_service

    monkeypatch.setattr(environment_service, "nanocolab_enabled", lambda: True)

    def turn_on(challenge):
        challenge.workspace_setting.enabled = True
        for owner in environment_service.workspace_owners(challenge):
            env = owner.environment() or environment_service.new_environment(owner)
            env.enabled = True
        db_session.commit()

    return turn_on


@pytest.fixture
def nanocolab_limits():
    """Cache nanoColab's limits, with overrides such as ``assets={"zip_max_bytes": 10}``;
    nothing reads them before nanoColab sends them."""
    from services.nanocolab_limits import LIMITS_KEY
    from utils.cache_utils import delete_cached

    cache_limits()
    yield cache_limits
    delete_cached(LIMITS_KEY)


@pytest.fixture(autouse=True)
def offline_resolver(monkeypatch):
    """Saving an environment resolves its pins with uv over the network; tests never do."""
    monkeypatch.setattr("services.environment_build.resolve_lock", fake_lock)


@pytest.fixture(scope="session")
def app():
    """Flask application — created once per test session."""
    import shutil
    import tempfile

    # Create temporary directory for uploads isolation
    test_upload_dir = tempfile.mkdtemp()
    os.environ["UPLOAD_FOLDER"] = test_upload_dir

    _app = create_app()
    _app.config["TESTING"] = True
    _app.config["UPLOAD_FOLDER"] = test_upload_dir

    yield _app

    # Cleanup temporary directory
    with contextlib.suppress(Exception):
        shutil.rmtree(test_upload_dir)


@pytest.fixture(scope="function")
def app_ctx(app):
    """Pushed application context — cleaned up after each test."""
    ctx = app.app_context()
    ctx.push()
    yield ctx
    ctx.pop()


@pytest.fixture(scope="function")
def client(app, app_ctx):
    """Test client bound to the current app and active context."""
    # Using app_ctx as a dependency guarantees the application context
    # is active for any worker thread handling this test client
    with app.test_client() as _client:
        yield _client


@pytest.fixture(scope="function")
def db_session(app, app_ctx):
    """Fresh database for every test function.

    Creates all tables before the test and drops them after.
    """
    db.create_all()
    yield db.session
    db.session.remove()
    db.drop_all()


# ── Redis flush (no-op when Redis is unavailable) ──


@pytest.fixture(scope="function")
def baseline_now():
    """Run a debounced baseline at once instead of a minute later (needs ``redis_flush``)."""
    from services.baseline_service import run_due_baseline

    with patch("tasks.run_due_baseline.apply_async") as delayed:
        delayed.side_effect = lambda args, **_options: run_due_baseline(*args)
        yield delayed


@pytest.fixture
def count_queries(app):
    """Return a context manager that collects the SQL statements run inside it."""
    from sqlalchemy import event

    @contextlib.contextmanager
    def _count():
        statements: list[str] = []

        def record(_conn, _cursor, statement, *_args):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record)
        try:
            yield statements
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

    return _count


@pytest.fixture(scope="function")
def redis_flush():
    """Flush Redis data before a test. Safe to call when Redis is down.

    Never flushes Celery infrastructure keys (celery*, _kombu*, unacked*)
    to avoid interfering with a concurrently running dev server.
    Both the cache and coordination clients are flushed.
    """
    try:
        from utils.cache_utils import get_coordination_client, get_redis_client

        clients = [get_redis_client(), get_coordination_client()]
        seen = set()
        for r in clients:
            if not r:
                continue
            for key in r.scan_iter("*"):
                key_str = key.decode() if isinstance(key, bytes) else key
                if key_str.startswith(("celery", "_kombu", "unacked")):
                    continue
                if key_str in seen:
                    continue
                seen.add(key_str)
                r.delete(key)
    except Exception:  # noqa: S110
        pass


# ── Auth helpers ──


@pytest.fixture
def auth_headers():
    """Return a helper that builds ``Authorization: Bearer <token>`` headers."""

    def _make(token):
        return {"Authorization": f"Bearer {token}"}

    return _make


@pytest.fixture
def csrf_headers():
    """Return a helper that builds CSRF + Authorization headers."""

    def _make(token, csrf_token="test-csrf-token"):
        return {
            "Authorization": f"Bearer {token}",
            "X-CSRF-Token": csrf_token,
            "Cookie": "csrf_token=test-csrf-token",
        }

    return _make


@pytest.fixture
def put_task_file(client, csrf_headers):
    """Return a helper that streams one task data file through the raw-body upload route."""

    def _put(token, task_id, filename, data, visibility="public", reason=None):
        query = {"visibility": visibility}
        if reason:
            query["reason"] = reason
        return client.put(
            f"/api/tasks/{task_id}/files/{filename}",
            query_string=query,
            data=data,
            headers={**csrf_headers(token), "Content-Type": "application/octet-stream"},
        )

    return _put


# ── Factory fixture — creates a User with sensible defaults ──


@pytest.fixture
def create_user(db_session):
    """Factory fixture — call ``create_user(username=..., role=...)``."""

    def _make(
        username="testuser",
        password="testpass123",
        role="competitor",
        alias_id=None,
        challenge_id=None,
        jury_challenges=None,
    ):
        if alias_id is None:
            alias_id = f"{role}-{username}-{uuid.uuid4().hex[:6]}"
        pw_hash = generate_password_hash(password, method="pbkdf2:sha256")
        user = User(
            username=username,
            password_hash=pw_hash,
            role=role,
            alias_id=alias_id,
            challenge_id=challenge_id,
        )
        db_session.add(user)
        db_session.flush()
        for challenge in jury_challenges or ():
            db_session.add(JuryChallenge(jury_id=user.id, challenge_id=challenge.id))
        db_session.flush()

        return user

    return _make


@pytest.fixture
def assign_jury(db_session):
    """Assign a jury member to competitions: ``assign_jury(jury, challenge, ...)``."""

    def _assign(jury, *challenges):
        for challenge in challenges:
            db_session.add(JuryChallenge(jury_id=jury.id, challenge_id=challenge.id))
        db_session.flush()

    return _assign


# ── Common seed-data fixtures ──


@pytest.fixture
def sample_challenge(db_session):
    """Active challenge used across many route tests."""
    challenge = Challenge(
        title="Sample Challenge",
        description="A sample challenge for testing",
        max_eval_requests=10,
        start_time=utcnow() - timedelta(hours=2),
        end_time=utcnow() + timedelta(hours=2),
        is_archived=False,
        double_blind=True,
        timezone="UTC",
    )
    db_session.add(challenge)
    db_session.flush()
    return challenge


@pytest.fixture
def sample_future_challenge(db_session):
    """Challenge that hasn't started yet."""
    challenge = Challenge(
        title="Future Challenge",
        description="A challenge that starts in the future",
        max_eval_requests=10,
        start_time=utcnow() + timedelta(days=1),
        end_time=utcnow() + timedelta(days=8),
        is_archived=False,
        double_blind=True,
        timezone="UTC",
    )
    db_session.add(challenge)
    db_session.flush()
    return challenge


@pytest.fixture
def archived_challenge(db_session):
    """Archived (ended) challenge."""
    challenge = Challenge(
        title="Archived Challenge",
        description="An archived competition",
        max_eval_requests=10,
        start_time=utcnow() - timedelta(days=10),
        end_time=utcnow() - timedelta(days=5),
        is_archived=True,
        double_blind=True,
        timezone="UTC",
    )
    db_session.add(challenge)
    db_session.flush()
    return challenge


@pytest.fixture
def sample_task(db_session, sample_challenge):
    """Task belonging to *sample_challenge*."""
    task = Task(
        title="Sample Task",
        challenge_id=sample_challenge.id,
        time_limit_sec=300,
        max_submissions_per_period=10,
    )
    db_session.add(task)
    db_session.flush()
    return task


@pytest.fixture
def sample_stage(db_session, sample_challenge):
    """Stage within *sample_challenge*."""
    stage = Stage(
        title="Sample Stage",
        challenge_id=sample_challenge.id,
        stage_number=1,
        start_time=utcnow() - timedelta(hours=24),
        end_time=utcnow() + timedelta(hours=24),
    )
    db_session.add(stage)
    db_session.flush()
    return stage


@pytest.fixture
def sample_competitor(db_session, sample_challenge, create_user):
    """Ready-to-use competitor registered in *sample_challenge*."""
    return create_user(
        username="sample_comp",
        role="competitor",
        alias_id="Comp-001",
        challenge_id=sample_challenge.id,
    )


@pytest.fixture
def sample_admin(db_session, create_user):
    """Ready-to-use admin user."""
    return create_user(
        username="sample_admin",
        role="admin",
        alias_id="Admin-001",
    )


@pytest.fixture
def sample_other_competitor(db_session, sample_challenge, create_user):
    """Another competitor in the same challenge."""
    return create_user(
        username="other_comp",
        role="competitor",
        alias_id="Comp-002",
        challenge_id=sample_challenge.id,
    )


@pytest.fixture
def sample_comp_in_future_challenge(db_session, sample_future_challenge, create_user):
    """Competitor registered in the future challenge."""
    return create_user(
        username="future_comp",
        role="competitor",
        alias_id="Comp-003",
        challenge_id=sample_future_challenge.id,
    )


@pytest.fixture
def tokens(sample_competitor, sample_admin, sample_other_competitor):
    """JWT tokens for the three standard users."""

    class Tokens:
        competitor = generate_token(sample_competitor.id, "competitor")
        admin = generate_token(sample_admin.id, "admin")
        other = generate_token(sample_other_competitor.id, "competitor")

    return Tokens()


@pytest.fixture
def sample_submission(db_session, sample_challenge, sample_task, sample_competitor):
    """Minimal completed submission."""
    sub = Submission(
        user_id=sample_competitor.id,
        challenge_id=sample_challenge.id,
        task_id=sample_task.id,
        status="completed",
    )
    db_session.add(sub)
    db_session.flush()
    return sub
