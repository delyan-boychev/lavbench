"""Tests for environment requirements, their resolved lock and the image build's state."""

import subprocess

import pytest

from models import Environment, db
from services import environment_build as builds
from services import environment_resolver as resolver
from services.environment_resolver import RequirementsError, parse_requirements
from services.nanocolab_client import NanoColabError
from tests.helpers.nanocolab_fake import IMAGES

REQUIRED = [("ipykernel", "6.30.1"), ("jupyterlab", "4.4.9")]


# ── Requirement rules ──


def test_exact_pins_with_extras_and_comments_are_accepted():
    pins = parse_requirements(
        "# Data\nPandas==2.3.3  # tables\n\nscikit-learn[all]==1.7.2\ntorch==2.9.0+cpu\n"
    )
    assert [(pin.name, pin.version) for pin in pins] == [
        ("pandas", "2.3.3"),
        ("scikit-learn", "1.7.2"),
        ("torch", "2.9.0+cpu"),
    ]
    assert [pin.cpu_torch for pin in pins] == [False, False, True]


@pytest.mark.parametrize(
    ("text", "reason", "line", "package"),
    [
        ("pandas>=2", "not_pinned", 1, "pandas"),
        ("pandas", "not_pinned", 1, "pandas"),
        ("numpy==2.3.4\npandas==2.*", "not_pinned", 2, "pandas"),
        ("pandas==2.3.3\nPandas==2.3.3", "duplicate", 2, "pandas"),
        ("-r other.txt", "option", 1, None),
        ("--index-url https://example.org", "option", 1, None),
        ("pkg @ https://example.org/pkg.whl", "url", 1, "pkg"),
        ('pandas==2.3.3; python_version < "3.13"', "marker", 1, "pandas"),
        ("not a requirement!", "invalid", 1, None),
    ],
)
def test_each_broken_rule_names_its_line_and_package(text, reason, line, package):
    with pytest.raises(RequirementsError) as raised:
        parse_requirements(text)
    assert (raised.value.reason, raised.value.line, raised.value.package) == (
        reason,
        line,
        package,
    )
    assert raised.value.unavailable is False


def test_too_many_or_too_long_requirements_are_refused(monkeypatch):
    monkeypatch.setattr(resolver, "MAX_REQUIREMENTS", 2)
    with pytest.raises(RequirementsError) as raised:
        parse_requirements("a==1\nb==1\nc==1")
    assert raised.value.reason == "too_many"
    with pytest.raises(RequirementsError) as raised:
        parse_requirements("a==1 " * 5000)
    assert raised.value.reason == "too_long"


def test_the_stored_text_drops_trailing_spaces_and_blank_lines():
    assert resolver.normalized_requirements("\n pandas==2.3.3  \n\nnumpy==2.3.4\n\n") == (
        "pandas==2.3.3\n\nnumpy==2.3.4"
    )


# ── The resolver ──


class _Uv:
    """Stands in for uv: records the command and writes the lock it would write."""

    def __init__(self, returncode=0, stderr="", body="pandas==2.3.3 \\\n    --hash=sha256:aa\n"):
        self.returncode, self.stderr, self.body = returncode, stderr, body
        self.command = None
        self.pyproject = ""
        self.env = None

    def __call__(self, command, **kwargs):
        self.command, self.env = command, kwargs["env"]
        with open(command[3], encoding="utf-8") as handle:
            self.pyproject = handle.read()
        if self.returncode == 0:
            output = command[command.index("--output-file") + 1]
            with open(output, "w", encoding="utf-8") as handle:
                handle.write(self.body)
        return subprocess.CompletedProcess(command, self.returncode, "", self.stderr)


@pytest.fixture
def uv(monkeypatch, tmp_path):
    fake = _Uv()
    monkeypatch.setattr(resolver, "_uv_binary", lambda: "uv")
    monkeypatch.setattr(resolver.subprocess, "run", fake)
    monkeypatch.setattr(resolver.Config, "ENVIRONMENT_RESOLVER_CACHE_DIR", str(tmp_path / "uv"))
    return fake


def test_the_lock_adds_the_base_packages_and_uses_wheels_for_linux(uv):
    pins = parse_requirements("pandas==2.3.3\njupyterlab==4.4.9")
    lock = resolver.resolve_lock(pins, REQUIRED, "3.13")
    assert lock.startswith("--index-url https://pypi.org/simple\npandas==2.3.3")
    assert '"ipykernel==6.30.1"' in uv.pyproject
    # A pin on a base package is the organiser's, not a second copy
    assert uv.pyproject.count("jupyterlab") == 1
    assert 'requires-python = ">=3.13"' in uv.pyproject
    for flag in ("--no-build", "--generate-hashes", "--no-config"):
        assert flag in uv.command
    assert uv.command[uv.command.index("--python-platform") + 1] == "x86_64-manylinux_2_28"
    # No secrets of the LavBench process reach the resolver
    assert set(uv.env) == {"PATH", "HOME", "UV_CACHE_DIR", "UV_NO_PROGRESS", "UV_PYTHON_DOWNLOADS"}


def test_cpu_torch_comes_only_from_the_pytorch_cpu_index(uv):
    pins = parse_requirements("torch==2.9.0+cpu\nnumpy==2.3.4")
    lock = resolver.resolve_lock(pins, [], "3.12")
    assert "--extra-index-url https://download.pytorch.org/whl/cpu" in lock
    assert 'torch = { index = "pytorch-cpu" }' in uv.pyproject
    assert "explicit = true" in uv.pyproject
    assert "numpy" not in uv.pyproject.split("[tool.uv.sources]")[1]


# What uv 0.13.13 prints for each refusal, with the project named lavbench-environment
NO_SOLUTION = "error: No solution found when resolving dependencies\n  cause: "
NO_BUILD_HINT = (
    "\nhint: Wheels are required for `{0}` because building from source is disabled for "
    "all packages (i.e., with `--no-build`)\n"
)


@pytest.mark.parametrize(
    ("stderr", "reason", "package", "unavailable"),
    [
        (
            NO_SOLUTION + "Because this-package-does-not-exist-lavbench was not found in the "
            "package registry and lavbench-environment depends on "
            "this-package-does-not-exist-lavbench==1.0.0, we can conclude that your "
            "requirements are unsatisfiable.\n",
            "not_found",
            "this-package-does-not-exist-lavbench",
            False,
        ),
        (
            NO_SOLUTION + "Because scikitlearn was not found in the package registry and "
            "lavbench-environment depends on scikitlearn==1.7.2, we can conclude that your "
            "requirements are unsatisfiable.\n",
            "not_found",
            "scikitlearn",
            False,
        ),
        (
            NO_SOLUTION + "Because there is no version of pandas==0.0.999 and "
            "lavbench-environment depends on pandas==0.0.999, we can conclude that your "
            "requirements are unsatisfiable.\n",
            "version_not_found",
            "pandas",
            False,
        ),
        (
            NO_SOLUTION + "Because pandas==2.3.3 depends on numpy>=1.26.0 and "
            "lavbench-environment depends on pandas==2.3.3, we can conclude that "
            "lavbench-environment depends on numpy>=1.26.0.\n         And because "
            "lavbench-environment depends on numpy==1.20.0, we can conclude that your "
            "requirements are unsatisfiable.\n",
            "conflict",
            None,
            False,
        ),
        (
            NO_SOLUTION + "Because pycrypto==2.6.1 has no usable wheels and "
            "lavbench-environment depends on pycrypto==2.6.1, we can conclude that your "
            "requirements are unsatisfiable.\n" + NO_BUILD_HINT.format("pycrypto"),
            "no_wheel",
            "pycrypto",
            False,
        ),
        # No numpy 1.21.0 wheel exists for Python 3.12
        (
            NO_SOLUTION + "Because numpy==1.21.0 has no usable wheels and "
            "lavbench-environment depends on numpy==1.21.0, we can conclude that your "
            "requirements are unsatisfiable.\n" + NO_BUILD_HINT.format("numpy"),
            "no_wheel",
            "numpy",
            False,
        ),
        (
            "error: Failed to fetch: `https://pypi.org/simple/pandas/`",
            "index_unreachable",
            None,
            True,
        ),
    ],
)
def test_resolver_refusals_become_reasons(uv, stderr, reason, package, unavailable):
    uv.returncode, uv.stderr = 1, stderr
    with pytest.raises(RequirementsError) as raised:
        resolver.resolve_lock(parse_requirements("pandas==2.3.3"), [], "3.12")
    assert (raised.value.reason, raised.value.package, raised.value.unavailable) == (
        reason,
        package,
        unavailable,
    )
    assert "\n" not in raised.value.detail


def test_a_slow_index_is_unavailable_not_invalid(monkeypatch, uv):
    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr(resolver.subprocess, "run", slow)
    with pytest.raises(RequirementsError) as raised:
        resolver.resolve_lock(parse_requirements("pandas==2.3.3"), [], "3.12")
    assert (raised.value.reason, raised.value.unavailable) == ("timeout", True)


# ── Python bases and the build ──


def test_python_bases_offer_one_version_per_minor_with_the_first_as_default():
    images = [
        IMAGES[0],
        {**IMAGES[3], "python": "3.13.18"},
        {**IMAGES[2], "python": "3.12.16"},
        {**IMAGES[2], "image_id": "python-3.12-old", "python": "3.12.3"},
    ]
    bases = builds.python_bases(images)
    assert [(b["version"], b["image_id"], b["default"]) for b in bases] == [
        ("3.13", "python-3.13", True),
        ("3.12", "python-3.12", False),
    ]
    assert bases[0]["required_packages"][0] == {"name": "ipykernel", "version": "6.30.1"}


def _env(**values):
    return Environment(
        **{
            "python_version": "3.12",
            "lock": "pandas==2.3.3",
            "build_state": builds.WAITING,
            "image_id": "",
            **values,
        }
    )


@pytest.fixture
def stored(db_session, sample_challenge):
    """A saved environment, since the sync applies nanoColab's answer to its locked row."""

    def make(**values):
        env = _env(challenge_id=sample_challenge.id, **values)
        db_session.add(env)
        db_session.commit()
        return env

    return make


def test_apply_image_follows_nanocolab_to_ready_or_failed():
    env = _env()
    assert builds.apply_image(env, {"image_id": "env-1", "build_state": "BUILDING"}) is False
    assert (env.build_state, env.image_id, env.image_digest) == ("BUILDING", "env-1", None)
    ready = {"image_id": "env-1", "build_state": "READY", "digest": "r/e@sha256:" + "1" * 64}
    assert builds.apply_image(env, ready) is True
    assert (env.build_state, env.image_digest) == ("READY", ready["digest"])
    failed = {"image_id": "env-1", "build_state": "FAILED", "error": {"code": "TEST_FAILED"}}
    assert builds.apply_image(env, failed) is False
    assert (env.build_state, env.build_error_code, env.image_digest) == (
        "FAILED",
        "TEST_FAILED",
        None,
    )


@pytest.mark.parametrize("digest", [None, "", "registry.test/env:latest", "sha256:" + "4" * 64])
def test_a_ready_build_without_a_pinned_digest_is_a_failed_build(digest):
    env = _env()
    image = {"image_id": "env-1", "build_state": "READY", "digest": digest}
    assert builds.apply_image(env, image) is False
    assert (env.build_state, env.build_error_code, env.image_digest) == (
        "FAILED",
        "INVALID_DIGEST",
        None,
    )


class _Client:
    def __init__(self, image=None, error=None):
        self.image, self.error = image, error
        self.requested = []
        self.followed = []

    def catalog(self):
        return {"images": IMAGES}

    def request_image(self, base_image_id, lock, name, actor):
        self.requested.append(base_image_id)
        if self.error:
            raise self.error
        return self.image

    def get_image(self, image_id):
        self.followed.append(image_id)
        if self.error:
            raise self.error
        return self.image


def test_ensure_image_requests_follows_and_leaves_failures_alone(stored):
    building = {"image_id": "env-1", "build_state": "QUEUED"}
    client = _Client(image=building)
    env = stored()
    assert builds.ensure_image(env, client, "Round 1", "lavbench:job:sync") is False
    assert (client.requested, env.build_state) == (["python-3.12"], "QUEUED")
    client.image = {"image_id": "env-1", "build_state": "READY", "digest": "r/e@sha256:" + "2" * 64}
    assert builds.ensure_image(env, client, "Round 1", "lavbench:job:sync") is True
    assert client.followed == ["env-1"]
    # Ready: nanoColab is not asked again, so the baselines rerun once
    assert builds.ensure_image(env, client, "Round 1", "lavbench:job:sync") is False
    assert client.followed == ["env-1"]
    env.build_state = builds.FAILED
    assert builds.ensure_image(env, client, "Round 1", "lavbench:job:sync") is False
    assert client.requested == ["python-3.12"]
    # Without a lock there is nothing to build
    assert builds.ensure_image(_env(lock=None), client, "Round 1", "a") is False


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (NanoColabError(429, "Busy", code="IMAGE_BUILDS_BUSY"), builds.WAITING),
        (NanoColabError(404, "Gone", code="IMAGE_NOT_FOUND"), builds.WAITING),
        (NanoColabError(422, "Too large", code="LOCK_TOO_LARGE"), builds.FAILED),
    ],
)
def test_ensure_image_waits_on_busy_builds_and_fails_on_refusals(stored, error, state):
    env = stored()
    assert builds.ensure_image(env, _Client(error=error), "Round 1", "a") is False
    assert env.build_state == state


def test_a_build_nanocolab_lost_is_requested_again_and_recorded(stored):
    env = stored(build_state="BUILDING", image_id="env-1")
    client = _Client(error=NanoColabError(404, "Image not found", code="IMAGE_NOT_FOUND"))
    assert builds.ensure_image(env, client, "Round 1", "a") is False
    assert client.followed == ["env-1"]
    assert (env.build_state, env.image_id, env.sync_error) == ("WAITING", "", "Image not found")
    client.error, client.image = None, {"image_id": "env-2", "build_state": "QUEUED"}
    builds.ensure_image(env, client, "Round 1", "a")
    assert (client.requested, env.image_id) == (["python-3.12"], "env-2")


class _Bumped(_Client):
    """nanoColab after a Hub upgrade: a lock without the new ipykernel is refused."""

    def request_image(self, base_image_id, lock, name, actor):
        self.requested.append(lock)
        if "ipykernel==6.30.1" not in lock or self.error:
            raise self.error or NanoColabError(
                422, "The lock must pin ipykernel", code="LOCK_REQUIRED_PACKAGE"
            )
        return self.image


def test_a_lock_refused_for_new_required_packages_is_resolved_once_and_kept(stored):
    env = stored(requirements="pandas==2.3.3")
    client = _Bumped(image={"image_id": "env-2", "build_state": "QUEUED"})
    assert builds.ensure_image(env, client, "Round 1", "a") is False
    assert len(client.requested) == 2
    assert env.build_state == "QUEUED"
    assert env.lock == client.requested[1]
    assert "ipykernel==6.30.1" in env.lock and "pandas==2.3.3" in env.lock


def test_a_lock_refused_again_after_resolving_fails_without_a_loop(stored):
    env = stored(requirements="pandas==2.3.3")
    refused = NanoColabError(422, "Still refused", code="LOCK_REQUIRED_PACKAGE")

    class _Refusing(_Bumped):
        def request_image(self, base_image_id, lock, name, actor):
            self.requested.append(lock)
            raise refused

    client = _Refusing()
    assert builds.ensure_image(env, client, "Round 1", "a") is False
    assert len(client.requested) == 2
    assert (env.build_state, env.build_error_code) == ("FAILED", "LOCK_REQUIRED_PACKAGE")


@pytest.mark.parametrize(
    ("error", "state", "code"),
    [
        (
            RequirementsError("conflict", "jupyterlab 4.5 needs a newer pandas"),
            "FAILED",
            "REQUIREMENTS_CONFLICT",
        ),
        (RequirementsError("index_unreachable", "No route", unavailable=True), "WAITING", None),
    ],
)
def test_a_lock_that_no_longer_resolves_fails_or_waits_for_the_index(
    stored, monkeypatch, error, state, code
):
    def unresolvable(pins, required, python_version):
        raise error

    monkeypatch.setattr(builds, "resolve_lock", unresolvable)
    env = stored(requirements="pandas==2.3.3")
    assert builds.ensure_image(env, _Bumped(), "Round 1", "a") is False
    assert (env.build_state, env.build_error_code, env.lock) == (state, code, "pandas==2.3.3")
    assert bool(env.sync_error) is (state == "WAITING")


def test_a_python_base_nanocolab_dropped_fails_the_build(stored):
    env = stored(python_version="3.10")
    assert builds.ensure_image(env, _Client(), "Round 1", "a") is False
    assert (env.build_state, env.build_error_code) == ("FAILED", "PYTHON_BASE_UNKNOWN")


def test_an_answer_for_requirements_an_admin_changed_meanwhile_is_dropped(stored):
    env = stored()
    ready = {"image_id": "env-1", "build_state": "READY", "digest": "r/e@sha256:" + "3" * 64}

    class _Changing(_Client):
        def request_image(self, base_image_id, lock, name, actor):
            # The admin's save commits while nanoColab answers for the old lock
            db.session.execute(
                db.update(Environment).where(Environment.id == env.id).values(lock="numpy==2.3.4")
            )
            return super().request_image(base_image_id, lock, name, actor)

    assert builds.ensure_image(env, _Changing(image=ready), "Round 1", "a") is False
    assert (env.lock, env.build_state, env.image_digest) == ("numpy==2.3.4", "WAITING", None)
