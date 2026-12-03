"""Tests for the worker side of Hugging Face data: mirror fetch, lock budget, mounts, run logs."""

import hashlib
import os
from unittest.mock import MagicMock

import pytest

import utils.worker_utils as wu
from config import Config
from tasks.task_modules import submission_runner as sr
from utils.metadata import hf_prep_seconds

CONTAINER_ID = "c" * 64
OTHER_ID = "e" * 64
ENDPOINT = "https://mirror.test/s/lb-hf-0123456789abcdef/token"
REVISION = "f" * 40
CONFIG = b'{"model_type": "bert", "hidden_size": 8}'
WEIGHTS = b"\x00" * 32
ASSETS = [{"kind": "model", "repo_id": "acme/tiny", "revision": REVISION}]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    root = tmp_path / "hf_cache"
    root.mkdir()
    monkeypatch.setattr(Config, "HF_CACHE_DIR", str(root))
    return root


def _mountinfo(tmp_path, monkeypatch, lines):
    path = tmp_path / "mountinfo"
    path.write_text("".join(f"{line}\n" for line in lines))
    real_open = open

    def fake_open(name, *args, **kwargs):
        if name == "/proc/self/mountinfo":
            return real_open(path, *args, **kwargs)
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)


def _line(mount_point, root):
    return f"36 35 98:0 {root} {mount_point} rw,relatime - ext4 /dev/sda1 rw"


# ── Mirror fetch ──


class _Response:
    def __init__(self, status: int, body: bytes = b"", payload: object = None) -> None:
        self.status_code = status
        self._body = body
        self._payload = payload

    def json(self) -> object:
        return self._payload

    def iter_content(self, chunk_size: int = 1) -> list[bytes]:
        return [self._body]

    def close(self) -> None:
        pass


@pytest.fixture
def mirror(monkeypatch):
    files = {"config.json": CONFIG, "weights/model.bin": WEIGHTS}
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append(url)
        if url == f"{ENDPOINT}/api/models/acme/tiny/revision/{REVISION}":
            siblings = [
                {"rfilename": "config.json", "size": len(CONFIG)},
                {
                    "rfilename": "weights/model.bin",
                    "size": len(WEIGHTS),
                    "lfs": {"sha256": hashlib.sha256(WEIGHTS).hexdigest()},
                },
            ]
            return _Response(200, payload={"siblings": siblings})
        prefix = f"{ENDPOINT}/acme/tiny/resolve/{REVISION}/"
        if url.startswith(prefix) and url[len(prefix) :] in files:
            return _Response(200, files[url[len(prefix) :]])
        return _Response(404)

    monkeypatch.setattr(wu.requests, "get", fake_get)
    return {"files": files, "calls": calls}


def test_pinned_files_land_in_an_offline_hub_cache(cache, mirror):
    logs = []
    final = wu.ensure_hf_cache(ASSETS, ENDPOINT, 100, logs)
    assert os.path.basename(final) == wu.hf_cache_key(ASSETS)
    repo = os.path.join(final, "hub", "models--acme--tiny")
    snapshot = os.path.join(repo, "snapshots", REVISION)
    with open(os.path.join(snapshot, "config.json"), "rb") as handle:
        assert handle.read() == CONFIG
    with open(os.path.join(snapshot, "weights", "model.bin"), "rb") as handle:
        assert handle.read() == WEIGHTS
    with open(os.path.join(repo, "refs", "main")) as handle:
        assert handle.read() == REVISION
    # The second run finds the cache and asks the mirror nothing
    count = len(mirror["calls"])
    assert wu.ensure_hf_cache(ASSETS, ENDPOINT, 100, logs) == final
    assert len(mirror["calls"]) == count
    assert "cached on this worker" in logs[-1]


def test_the_cache_key_ignores_the_endpoint_and_order():
    other = [{"kind": "dataset", "repo_id": "acme/data", "revision": "e" * 40}]
    assert wu.hf_cache_key(ASSETS + other) == wu.hf_cache_key(other + ASSETS)
    assert wu.hf_cache_key(ASSETS) != wu.hf_cache_key(other)


def test_a_file_that_does_not_match_its_lfs_hash_is_a_task_problem(cache, mirror):
    mirror["files"]["weights/model.bin"] = b"tampered"
    with pytest.raises(wu.HfCacheError) as caught:
        wu.ensure_hf_cache(ASSETS, ENDPOINT, 100, [])
    assert caught.value.task_problem is True
    assert sorted(p.name for p in cache.iterdir()) == [".locks"]


def test_an_unsafe_file_name_from_the_mirror_is_refused(cache, monkeypatch):
    listing = _Response(200, payload={"siblings": [{"rfilename": "../../etc/passwd"}]})
    monkeypatch.setattr(wu.requests, "get", lambda *args, **kwargs: listing)
    with pytest.raises(wu.HfCacheError, match="unsafe") as caught:
        wu.ensure_hf_cache(ASSETS, ENDPOINT, 100, [])
    assert caught.value.task_problem is True


def test_an_asset_without_a_commit_is_a_task_problem(cache):
    with pytest.raises(wu.HfCacheError) as caught:
        wu.ensure_hf_cache([{**ASSETS[0], "revision": "main"}], ENDPOINT, None, [])
    assert caught.value.task_problem is True


def test_an_unreachable_mirror_is_a_worker_problem(cache, monkeypatch):
    def down(*args, **kwargs):
        raise wu.requests.ConnectionError("refused")

    monkeypatch.setattr(wu.requests, "get", down)
    with pytest.raises(wu.HfCacheError) as caught:
        wu.ensure_hf_cache(ASSETS, ENDPOINT, None, [])
    assert caught.value.task_problem is False


# ── Preparation budget ──


def test_the_hf_lock_wait_follows_the_download_size(cache, mirror, monkeypatch):
    waits = []
    real_lock = wu._file_lock

    def spy(path, max_wait=None):
        waits.append(max_wait)
        return real_lock(path, max_wait=max_wait)

    monkeypatch.setattr(wu, "_file_lock", spy)
    size = 10 * 1024**3
    monkeypatch.setattr(wu, "ensure_hf_space", lambda root, needed: None)
    wu.ensure_hf_cache(ASSETS, ENDPOINT, size, [])
    wu.ensure_hf_cache(ASSETS, ENDPOINT, None, [])
    assert [w for w in waits if w is not None][:2] == [
        hf_prep_seconds(size),
        wu.DOWNLOAD_LOCK_MAX_WAIT,
    ]
    assert hf_prep_seconds(size) == 60 + 1024


def test_a_held_lock_is_a_worker_problem_not_the_tasks(cache, monkeypatch):
    monkeypatch.setattr(wu, "_LOCK_POLL_SECONDS", 0.01)
    monkeypatch.setattr(wu, "hf_prep_seconds", lambda size: 0)
    key = wu.hf_cache_key(ASSETS)
    with wu._file_lock(wu._hf_lock(key)), pytest.raises(wu.HfCacheError) as caught:
        wu.ensure_hf_cache(ASSETS, ENDPOINT, 1, [])
    assert caught.value.task_problem is False


# ── Mounts fail closed ──


def test_the_container_id_comes_from_the_hostname_mount_only(tmp_path, monkeypatch):
    _mountinfo(
        tmp_path,
        monkeypatch,
        [
            _line("/data", f"/var/lib/docker/containers/{OTHER_ID}/x"),
            _line("/etc/hostname", f"/var/lib/docker/containers/{CONTAINER_ID}/hostname"),
        ],
    )
    assert wu._own_container_id() == CONTAINER_ID


def test_a_host_worker_has_no_container_mounts(tmp_path, monkeypatch):
    _mountinfo(tmp_path, monkeypatch, [_line("/", "/")])
    monkeypatch.setattr(wu.os.path, "exists", lambda path: False)
    assert wu._own_container_mounts(MagicMock()) is None


def test_an_unidentified_container_fails_closed(tmp_path, monkeypatch):
    _mountinfo(tmp_path, monkeypatch, [_line("/", "/")])
    monkeypatch.setattr(wu.os.path, "exists", lambda path: path == wu.DOCKERENV)
    with pytest.raises(wu.HfCacheError, match="identified"):
        wu._own_container_mounts(MagicMock())


def test_a_failed_inspect_fails_closed(tmp_path, monkeypatch):
    _mountinfo(
        tmp_path,
        monkeypatch,
        [_line("/etc/hostname", f"/var/lib/docker/containers/{CONTAINER_ID}/hostname")],
    )
    client = MagicMock()
    client.containers.get.side_effect = RuntimeError("socket gone")
    with pytest.raises(wu.HfCacheError, match="inspected"):
        wu._own_container_mounts(client)


def test_a_container_without_a_cache_mount_fails_closed(cache, monkeypatch):
    other = {"Type": "volume", "Name": "workspace", "Destination": "/var/lib/elsewhere"}
    monkeypatch.setattr(wu, "_own_container_mounts", lambda client: [other])
    directory = cache / ("b" * 64)
    (directory / "hub").mkdir(parents=True)
    with pytest.raises(wu.HfCacheError, match="no mount"):
        wu.hf_sandbox_mounts(MagicMock(), str(directory))


def test_a_worker_on_the_host_bind_mounts_the_cache_read_only(cache, monkeypatch):
    monkeypatch.setattr(wu, "_own_container_mounts", lambda client: None)
    directory = cache / ("b" * 64)
    directory.mkdir()
    [mount] = wu.hf_sandbox_mounts(MagicMock(), str(directory))
    assert (mount["Target"], mount["Source"], mount["ReadOnly"]) == (
        wu.HF_SANDBOX_HOME,
        str(directory),
        True,
    )


def test_a_worker_in_a_container_mounts_its_volume_with_a_subpath(cache, monkeypatch):
    volume = {"Type": "volume", "Name": "lavbench_hf_cache", "Destination": str(cache)}
    monkeypatch.setattr(wu, "_own_container_mounts", lambda client: [volume])
    directory = cache / ("b" * 64)
    directory.mkdir()
    [mount] = wu.hf_sandbox_mounts(MagicMock(), str(directory))
    assert (mount["Target"], mount["Source"], mount["Type"]) == (
        wu.HF_SANDBOX_HOME,
        "lavbench_hf_cache",
        "volume",
    )
    assert mount["VolumeOptions"]["Subpath"] == "b" * 64


# ── Runner ──


def _metadata(**overrides):
    metadata = {
        "task_id": 456,
        "time_limit": 30,
        "ram_limit": 4096,
        "gpu_required": False,
        "base_docker_image": "python:3.10-slim",
        "metrics_config": {"accuracy": {"weight": 1.0}},
        "public_eval_percentage": 100,
        "challenge_id": 789,
        "user_code": "print('hello')",
        "submission_id": "sub_hf_1",
        "attempt_id": "attempt-hf-1",
        "main_server_url": "http://localhost:5000",
        "hf_endpoint": ENDPOINT,
        "hf_assets": ASSETS,
        "hf_bytes": 10,
    }
    metadata.update(overrides)
    return metadata


@pytest.fixture
def runner(mocker):
    mocker.patch.object(sr, "fetch_submission_capabilities", return_value=None)
    mocker.patch(
        "utils.worker_utils.fetch_submission_run_content",
        side_effect=lambda metadata: (metadata.get("user_code"), None),
    )
    mocker.patch.object(sr, "check_docker_available", return_value=True)
    mocker.patch.object(sr, "_get_client", return_value=MagicMock())
    mocker.patch("tasks.task_modules.image_builder.ensure_task_image", return_value=True)
    mocker.patch.object(sr, "run_sandbox", return_value=(0, "", "", False))
    mocker.patch.object(sr, "sync_task_files_to_assets_cache", return_value=True)
    report = mocker.patch.object(sr, "report_status_to_server", return_value=True)
    problem = mocker.patch.object(sr, "_report_runtime_sync_failure")
    return report, problem


def _run(metadata):
    return sr.run_eval_submission(
        self_task=None,
        submission_id="sub_hf_1",
        metadata=metadata,
        app=None,
        db=None,
        submission_cls=None,
        challenge_cls=None,
    )


def _failed_logs(report):
    failed = [c for c in report.call_args_list if c.kwargs.get("status") == "failed"]
    assert failed and failed[-1].kwargs["detailed_status"] == "failed_infra"
    logs = failed[-1].kwargs.get("logs") or ""
    return logs if isinstance(logs, str) else "\n".join(logs)


def test_a_failed_download_logs_a_generic_line_and_reports_the_task(runner, mocker):
    report, problem = runner
    secret = f"HTTP 404 from {ENDPOINT}/acme/tiny/resolve/{REVISION}/config.json"
    mocker.patch.object(
        sr, "ensure_hf_cache", side_effect=wu.HfCacheError(secret, task_problem=True)
    )
    assert _run(_metadata()) is None
    logs = _failed_logs(report)
    assert sr.HF_FAILED_LINE in logs
    assert secret not in logs
    problem.assert_called_once()
    assert problem.call_args.args[2] == ["ERR_HF_DATA_SYNC_FAILED"]
    sr.run_sandbox.assert_not_called()


def test_a_worker_side_hf_failure_does_not_block_the_task(runner, mocker):
    report, problem = runner
    mocker.patch.object(sr, "ensure_hf_cache", side_effect=wu.HfCacheError("read-only cache"))
    assert _run(_metadata()) is None
    assert "read-only" not in _failed_logs(report)
    problem.assert_not_called()


def test_a_full_worker_disk_fails_the_run_without_blocking_the_task(runner, mocker, caplog):
    report, problem = runner
    full = wu.HfCacheError("worker disk full: 1 GB free, 3 GB needed")
    mocker.patch.object(sr, "ensure_hf_cache", side_effect=full)
    assert _run(_metadata()) is None
    logs = _failed_logs(report)
    assert sr.HF_FAILED_LINE in logs
    assert "disk" not in logs
    assert "worker disk full: 1 GB free, 3 GB needed" in caplog.text
    problem.assert_not_called()
    sr.run_sandbox.assert_not_called()


def test_a_run_that_prepared_the_hf_data_says_so_in_its_report(runner, mocker):
    report, _problem = runner
    ensure = mocker.patch.object(sr, "ensure_hf_cache", return_value="/cache/abc")
    mocker.patch.object(sr, "hf_sandbox_mounts", return_value=[])
    _run(_metadata())
    ensure.assert_called_once_with(ASSETS, ENDPOINT, 10, mocker.ANY)
    inference = [
        c for c in report.call_args_list if c.kwargs.get("detailed_status") == "running_inference"
    ]
    assert inference and inference[0].kwargs["hf_ready"] is True


def _usage(*free):
    values = iter(free)
    return lambda _path: MagicMock(free=next(values))


def test_a_short_cache_disk_is_swept_before_unpacking(cache, mocker):
    mocker.patch.object(wu.shutil, "disk_usage", side_effect=_usage(10, 100))
    sweep = mocker.patch.object(wu, "run_hf_cache_sweep", return_value=1)
    wu.ensure_hf_space(str(cache), 50)
    sweep.assert_called_once()


def test_a_cache_disk_still_short_after_the_sweep_fails_before_the_download(
    cache, mirror, mocker, caplog
):
    mocker.patch.object(wu.shutil, "disk_usage", side_effect=_usage(10, 20))
    sweep = mocker.patch.object(wu, "run_hf_cache_sweep", return_value=0)
    with pytest.raises(wu.HfCacheError, match="worker disk full") as raised:
        wu.ensure_hf_cache(ASSETS, ENDPOINT, 1000, [])
    sweep.assert_called_once()
    assert not raised.value.task_problem
    assert "1024 MB needed" in str(raised.value)
    assert "Worker disk full" in caplog.text
    assert mirror["calls"] == []
    assert sorted(p.name for p in cache.iterdir()) == [".locks"]


def test_a_mount_that_fails_closed_is_a_platform_failure(runner, mocker):
    report, problem = runner
    mocker.patch.object(sr, "ensure_hf_cache", return_value="/cache/abc")
    mocker.patch.object(
        sr, "hf_sandbox_mounts", side_effect=wu.HfCacheError("no mount of the worker container")
    )
    assert _run(_metadata()) is None
    logs = _failed_logs(report)
    assert sr.HF_FAILED_LINE in logs
    assert "no mount" not in logs
    problem.assert_not_called()
    sr.run_sandbox.assert_not_called()


# ── Startup sweep ──


def test_the_hf_cache_is_swept_when_a_worker_is_ready(mocker):
    import tasks

    sweep = mocker.patch("utils.worker_utils.run_hf_cache_sweep", return_value=2)
    tasks._hf_cache_sweep_on_ready(sender=None)
    sweep.assert_called_once_with()


def test_a_failed_startup_sweep_does_not_stop_the_worker(mocker):
    import tasks

    mocker.patch("utils.worker_utils.run_hf_cache_sweep", side_effect=OSError("gone"))
    tasks._hf_cache_sweep_on_ready(sender=None)
