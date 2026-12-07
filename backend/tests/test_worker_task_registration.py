"""Tests for worker task registration."""

import os
import subprocess
import sys

INTERNAL_TASKS = {
    "tasks.check_and_backup",
    "tasks.recalculate_dirty_leaderboards",
    "tasks.run_backup",
    "tasks.sync_environment",
    "tasks.sync_environments",
    "tasks.reconcile_nanocolab_events",
    "tasks.run_due_baseline",
    "tasks.sweep_upload_store",
    "tasks.watchdog_stuck_submissions",
    "tasks.watchdog_stalled_fetches",
}
EVALUATION_TASKS = {
    "tasks.execute_submission",
    "tasks.prune_docker_images",
}


def _registered_tasks(env):
    # Run python to import tasks and print registered tasks
    return subprocess.check_output(
        [sys.executable, "-c", "import tasks; print(list(tasks.celery.tasks.keys()))"],
        env=env,
        cwd=os.path.join(os.path.dirname(__file__), ".."),
    ).decode()


def test_internal_only_worker_registration():
    env = os.environ.copy()
    env["WORKER_ROLE"] = "internal"
    res = _registered_tasks(env)

    for tname in EVALUATION_TASKS:
        assert tname not in res
    for tname in INTERNAL_TASKS:
        assert tname in res


def test_evaluation_only_worker_registration():
    env = os.environ.copy()
    env["WORKER_ROLE"] = "eval"
    res = _registered_tasks(env)

    for tname in EVALUATION_TASKS:
        assert tname in res
    for tname in INTERNAL_TASKS:
        assert tname not in res


def test_scheduler_registration():
    env = os.environ.copy()
    env["WORKER_ROLE"] = "scheduler"
    res = _registered_tasks(env)

    for tname in INTERNAL_TASKS | EVALUATION_TASKS:
        assert tname not in res


def test_scheduler_boots_without_server_secrets():
    # Compose gives beat no DB URL and no secrets, so importing tasks must not need them
    env = os.environ.copy()
    env["WORKER_ROLE"] = "scheduler"
    for key in (
        "DATABASE_URL",
        "SECRET_KEY",
        "ENCRYPTION_KEY",
        "WORKER_ENCRYPTION_KEY",
        "EVALUATION_SPLIT_SECRET",
        "WORKER_CAPABILITY_SECRET",
    ):
        env.pop(key, None)
    res = _registered_tasks(env)

    for tname in INTERNAL_TASKS | EVALUATION_TASKS:
        assert tname not in res


def test_default_registration():
    env = os.environ.copy()
    env.pop("WORKER_ROLE", None)
    res = _registered_tasks(env)

    for tname in INTERNAL_TASKS | EVALUATION_TASKS:
        assert tname in res


def test_task_sets_exposed():
    import tasks

    assert tasks.INTERNAL_TASKS == INTERNAL_TASKS
    assert tasks.EVALUATION_TASKS == EVALUATION_TASKS


def test_register_worker_specs_removed():
    import tasks

    assert not hasattr(tasks, "register_worker_specs")


def test_no_beat_entry_targets_an_evaluation_queue():
    import tasks

    # Evaluation queues carry only evaluations, so a waiting message there is always a run
    for name, entry in tasks.celery.conf.beat_schedule.items():
        options = entry["options"]
        assert options.get("queue") not in tasks.EVALUATION_QUEUES, name
        assert options.get("routing_key") not in tasks.EVALUATION_QUEUES, name


def test_host_maintenance_goes_to_the_broadcast_queue():
    import tasks

    queue = tasks.celery.amqp.queues[tasks.HOST_MAINTENANCE_QUEUE]
    assert queue.exchange.type == "fanout"
    schedule = tasks.celery.conf.beat_schedule
    for entry_name, task_name in (
        ("docker-prune-weekly", "tasks.prune_docker_images"),
        ("task-dir-sweep-daily", "tasks.sweep_stale_task_dirs"),
    ):
        entry = schedule[entry_name]
        assert entry["task"] == task_name
        assert entry["options"]["exchange"] == tasks.HOST_MAINTENANCE_QUEUE
        route = tasks.celery.amqp.router.route({}, task_name)
        assert route["queue"].exchange.name == tasks.HOST_MAINTENANCE_QUEUE
        assert route["queue"].exchange.type == "fanout"
    tasks_on_schedule = [entry["task"] for entry in schedule.values()]
    assert tasks_on_schedule.count("tasks.prune_docker_images") == 1
    assert tasks_on_schedule.count("tasks.sweep_stale_task_dirs") == 1


def test_declared_queues_keep_every_existing_name():
    import tasks

    names = {queue.alias or queue.name for queue in tasks.celery.conf.task_queues}
    assert names == {
        "celery",
        "internal",
        "internal_long",
        "cpu_queue",
        "gpu_queue",
        "score",
        "fetch",
    } | {tasks.HOST_MAINTENANCE_QUEUE}
    options = tasks.celery.conf.broker_transport_options
    assert options["fanout_prefix"] is True
    assert options["fanout_patterns"] is True


def test_cpu_worker_scripts_consume_the_broadcast_queue():
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    for path in ("backend/worker-entrypoint.sh", "scripts/deploy-worker.sh"):
        with open(os.path.join(root, path)) as f:
            text = f.read()
        assert "-Q cpu_queue,host_maintenance" in text, path
        assert "-Q gpu_queue,host_maintenance" not in text, path


def test_every_beat_entry_expires_before_its_next_run():
    import tasks

    for name, entry in tasks.celery.conf.beat_schedule.items():
        expires = entry["options"].get("expires")
        assert expires is not None, f"{name} has no expires"
        assert 0 < expires < entry["schedule"], name


def test_evaluation_workers_prefetch_one_message():
    import tasks

    assert tasks.celery.conf.worker_prefetch_multiplier == 1


def test_an_unacknowledged_evaluation_is_redelivered_only_after_its_hard_limit():
    """Queued messages never expire; a taken one returns only once its run must be over."""
    from config import Config

    assert Config.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"] > (
        Config.CELERY_TASK_TIME_LIMIT
    )


def test_long_system_jobs_have_their_own_queue():
    """Backups and nanoColab jobs never hold the slots of the leaderboard and the watchdog."""
    import tasks

    routes = tasks.celery.conf.task_routes
    for name in (
        "tasks.run_backup",
        "tasks.sync_environment",
        "tasks.reconcile_nanocolab_events",
        "tasks.sweep_upload_store",
    ):
        assert routes[name] == {"queue": tasks.INTERNAL_LONG_QUEUE}
    assert tasks.celery.amqp.router.route({}, "tasks.run_backup")["queue"].name == "internal_long"
    for short in (
        "tasks.recalculate_dirty_leaderboards",
        "tasks.watchdog_stuck_submissions",
        "tasks.watchdog_stalled_fetches",
    ):
        assert short not in routes
    schedule = tasks.celery.conf.beat_schedule
    assert schedule["nanocolab-reconcile"]["options"]["queue"] == "internal_long"
    assert schedule["upload-store-sweep-daily"]["options"]["queue"] == "internal_long"
    assert schedule["recalculate-dirty-leaderboards-every-20s"]["options"]["queue"] == "internal"


def test_prefork_child_drops_inherited_db_connections(app, monkeypatch):
    from unittest.mock import MagicMock

    import tasks

    engine = MagicMock()
    monkeypatch.setattr(tasks, "app", app)
    monkeypatch.setattr(type(tasks.db), "engine", property(lambda _self: engine))
    tasks._dispose_inherited_db_connections()
    engine.dispose.assert_called_once_with(close=False)


def test_web_process_import_reuses_the_request_app():
    # Route handlers import tasks lazily; that must not build a second app and engine
    env = os.environ.copy()
    env["WORKER_ROLE"] = "server"
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import app as app_module\n"
            "calls = []\n"
            "original = app_module.create_app\n"
            "web = original()\n"
            "app_module.create_app = lambda *a, **k: calls.append(1) or original(*a, **k)\n"
            "with web.app_context():\n"
            "    import tasks\n"
            "print(tasks.app is web, len(calls), tasks.DISPATCH_ONLY)\n",
        ],
        env=env,
        cwd=os.path.join(os.path.dirname(__file__), ".."),
    ).decode()
    assert out.strip().splitlines()[-1] == "True 0 True"


def test_worker_import_builds_its_own_app():
    env = os.environ.copy()
    env["WORKER_ROLE"] = "internal"
    out = subprocess.check_output(
        [sys.executable, "-c", "import tasks; print(tasks.app is not None, tasks.DISPATCH_ONLY)"],
        env=env,
        cwd=os.path.join(os.path.dirname(__file__), ".."),
    ).decode()
    assert out.strip().splitlines()[-1] == "True False"
