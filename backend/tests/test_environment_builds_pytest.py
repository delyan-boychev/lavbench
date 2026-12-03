"""Tests for custom environments: builds per competition and stage, and what the workspaces run."""

from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from models import Environment, EnvironmentBuild, Stage
from services import environment_build_service, environment_service
from tests.helpers.nanocolab_fake import install
from utils.auth_utils import generate_token
from utils.dates import utcnow

WORKSPACE = {
    "enabled": True,
    "image_id": "python-ml",
    "profile_id": "cpu-compact",
    "workspace_gib": 10,
}
LIBRARIES = {"base_image_id": "python-ml", "packages": [{"name": "LightGBM", "version": "4.5.0"}]}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    return install(monkeypatch, tmp_path)


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(environment_service, "enqueue_sync", calls.append)
    return calls


def _stage(db_session, challenge, number):
    stage = Stage(
        title=f"Round {number}",
        challenge_id=challenge.id,
        stage_number=number,
        start_time=utcnow() + timedelta(days=number),
        end_time=utcnow() + timedelta(days=number, hours=3),
    )
    db_session.add(stage)
    db_session.commit()
    return stage


@pytest.fixture
def stages(db_session, sample_challenge):
    return [_stage(db_session, sample_challenge, 1), _stage(db_session, sample_challenge, 2)]


@pytest.fixture
def admin(csrf_headers, tokens):
    return csrf_headers(tokens.admin)


def _enable_workspaces(client, admin, challenge):
    response = client.put(
        f"/api/challenges/{challenge.id}", json={"workspace": WORKSPACE}, headers=admin
    )
    assert response.status_code == 200, response.get_json()


def _overview(client, headers, challenge):
    return client.get(f"/api/challenges/{challenge.id}/environment-builds", headers=headers)


def _put_competition(client, headers, challenge, body):
    return client.put(
        f"/api/challenges/{challenge.id}/environment-builds/competition", json=body, headers=headers
    )


def _put_stage(client, headers, challenge, stage, body):
    return client.put(
        f"/api/challenges/{challenge.id}/stages/{stage.id}/environment-build",
        json=body,
        headers=headers,
    )


def _image_of(stage):
    env = Environment.query.filter_by(stage_id=stage.id).one()
    return env.image_id


def test_builds_need_nanocolab(client, admin, sample_challenge):
    response = _overview(client, admin, sample_challenge)
    assert response.status_code == 404
    assert response.get_json()["code"] == "ERR_NANOCOLAB_DISABLED"


def test_overview_lists_only_catalog_bases(client, admin, sample_challenge, stages, fake):
    fake.custom_images["env-other"] = {
        **fake.images()[0],
        "image_id": "env-other",
        "kind": "custom",
    }
    body = _overview(client, admin, sample_challenge).get_json()
    assert [base["image_id"] for base in body["bases"]] == ["python-ml", "python-base"]
    assert body["competition"] is None
    assert [stage["title"] for stage in body["stages"]] == ["Round 1", "Round 2"]
    catalog = client.get("/api/environment/images", headers=admin).get_json()
    assert "env-other" not in [image["image_id"] for image in catalog["images"]]


def test_a_bare_base_is_ready_at_once(client, admin, sample_challenge, fake):
    response = _put_competition(client, admin, sample_challenge, {"base_image_id": "python-base"})
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert (body["image_id"], body["build_state"]) == ("python-base", "READY")
    assert fake.image_requests == []


def test_libraries_are_built_and_then_run_by_every_stage(
    client, admin, sample_challenge, stages, fake, queued
):
    _enable_workspaces(client, admin, sample_challenge)
    response = _put_competition(client, admin, sample_challenge, LIBRARIES)
    assert response.status_code == 200, response.get_json()
    build = response.get_json()
    assert build["build_state"] == "QUEUED"
    assert fake.image_requests[0]["packages"] == [{"name": "lightgbm", "version": "4.5.0"}]
    assert fake.image_requests[0]["actor"].startswith("user-")
    # Still building, so the stages keep the setting's image
    assert [_image_of(stage) for stage in stages] == ["python-ml", "python-ml"]

    fake.finish_build(build["image_id"])
    overview = _overview(client, admin, sample_challenge).get_json()
    assert overview["competition"]["build_state"] == "READY"
    assert overview["competition"]["resolved_packages"] == [
        {"name": "lightgbm", "version": "4.5.0"}
    ]
    assert [_image_of(stage) for stage in stages] == [build["image_id"]] * 2

    env = Environment.query.filter_by(stage_id=stages[0].id).one()
    payload = environment_service.event_payload(
        env, environment_service.owner_of(env), "lavbench-sync", published=False
    )
    assert payload["image_id"] == build["image_id"]


def test_a_stage_build_overrides_only_its_stage(
    client, admin, sample_challenge, stages, fake, queued
):
    _enable_workspaces(client, admin, sample_challenge)
    fake.build_result = "READY"
    competition = _put_competition(client, admin, sample_challenge, LIBRARIES).get_json()
    own = _put_stage(
        client,
        admin,
        sample_challenge,
        stages[1],
        {"base_image_id": "python-base", "packages": [{"name": "torch"}]},
    ).get_json()
    assert own["scope"] == str(stages[1].id)
    assert [_image_of(stage) for stage in stages] == [competition["image_id"], own["image_id"]]

    response = client.delete(
        f"/api/challenges/{sample_challenge.id}/stages/{stages[1].id}/environment-build",
        headers=admin,
    )
    assert response.status_code == 204
    assert [_image_of(stage) for stage in stages] == [competition["image_id"]] * 2


def test_a_published_environment_locks_its_build(
    client, admin, sample_challenge, stages, fake, queued, db_session
):
    _enable_workspaces(client, admin, sample_challenge)
    env = Environment.query.filter_by(stage_id=stages[0].id).one()
    env.published_at = utcnow()
    db_session.commit()
    assert _put_competition(client, admin, sample_challenge, LIBRARIES).status_code == 409
    # The second stage is not published, so it can still get its own build
    response = _put_stage(client, admin, sample_challenge, stages[1], LIBRARIES)
    assert response.status_code == 200
    overview = _overview(client, admin, sample_challenge).get_json()
    assert overview["competition_locked"] is True
    assert [stage["locked"] for stage in overview["stages"]] == [True, False]


def test_nanocolab_refusals_are_translated(client, admin, sample_challenge, fake):
    fake.fail(
        "POST",
        "/v1/images",
        422,
        {
            "code": "PACKAGE_ALIAS",
            "package": "sklearn",
            "suggestion": "scikit-learn",
            "message": "'sklearn' is the name you import",
        },
    )
    response = _put_competition(
        client,
        admin,
        sample_challenge,
        {"base_image_id": "python-ml", "packages": [{"name": "sklearn"}]},
    )
    assert response.status_code == 422
    body = response.get_json()
    assert (body["code"], body["suggestion"]) == ("ERR_PACKAGE_ALIAS", "scikit-learn")

    fake.fail("POST", "/v1/images", 429, "Too many environments are being prepared")
    response = _put_competition(client, admin, sample_challenge, LIBRARIES)
    assert (response.status_code, response.get_json()["code"]) == (429, "ERR_ENVIRONMENT_BUSY")


def test_an_unknown_base_is_refused(client, admin, sample_challenge, fake):
    response = _put_competition(client, admin, sample_challenge, {"base_image_id": "missing"})
    assert (response.status_code, response.get_json()["code"]) == (
        422,
        "ERR_INVALID_WORKSPACE_IMAGE",
    )


def test_duplicate_libraries_are_refused(client, admin, sample_challenge, fake):
    body = {"base_image_id": "python-ml", "packages": [{"name": "Torch"}, {"name": "torch"}]}
    response = _put_competition(client, admin, sample_challenge, body)
    assert (response.status_code, response.get_json()["code"]) == (422, "ERR_INVALID_PACKAGES")


def test_jury_of_the_competition_may_build_and_competitors_may_not(
    client, create_user, db_session, sample_challenge, csrf_headers, tokens, fake
):
    jury = create_user(username="jury_build", role="jury", jury_challenges=[sample_challenge])
    db_session.commit()
    jury_headers = csrf_headers(generate_token(jury.id, "jury"))
    body = {"base_image_id": "python-base"}
    assert _put_competition(client, jury_headers, sample_challenge, body).status_code == 200
    competitor = csrf_headers(tokens.competitor)
    assert _put_competition(client, competitor, sample_challenge, body).status_code == 403


def test_the_sync_beat_finishes_builds(client, admin, sample_challenge, stages, fake, queued):
    _enable_workspaces(client, admin, sample_challenge)
    build = _put_competition(client, admin, sample_challenge, LIBRARIES).get_json()
    fake.finish_build(build["image_id"])
    assert environment_build_service.refresh_active() == 1
    stored = EnvironmentBuild.query.one()
    assert stored.build_state == "READY"
    assert stored.digest.startswith("registry.test/lavbench-custom@sha256:")
    assert _image_of(stages[0]) == build["image_id"]


def test_a_failed_build_keeps_the_setting_image(
    client, admin, sample_challenge, stages, fake, queued
):
    _enable_workspaces(client, admin, sample_challenge)
    build = _put_competition(client, admin, sample_challenge, LIBRARIES).get_json()
    fake.finish_build(
        build["image_id"], {"code": "PACKAGE_NOT_FOUND", "message": "No such package"}
    )
    overview = _overview(client, admin, sample_challenge).get_json()
    assert overview["competition"]["build_state"] == "FAILED"
    assert overview["competition"]["error_code"] == "PACKAGE_NOT_FOUND"
    assert _image_of(stages[0]) == "python-ml"


def test_package_lookup(client, admin, fake, monkeypatch):
    environment_build_service._pypi_cache.clear()
    found = MagicMock(status_code=200)
    found.json.return_value = {
        "info": {"name": "LightGBM", "summary": "Gradient boosting", "version": "4.5.0"},
        "releases": {"4.4.0": [{"yanked": False}], "4.5.0": [{}], "5.0.0rc1": [{}], "3.0": []},
    }
    monkeypatch.setattr(environment_build_service.requests, "get", lambda *a, **k: found)
    response = client.get("/api/environment-builds/packages/LightGBM", headers=admin)
    assert response.status_code == 200
    assert response.get_json()["versions"] == ["4.4.0", "4.5.0"]

    missing = MagicMock(status_code=404)
    monkeypatch.setattr(environment_build_service.requests, "get", lambda *a, **k: missing)
    response = client.get("/api/environment-builds/packages/nothing-here", headers=admin)
    assert (response.status_code, response.get_json()["code"]) == (404, "ERR_PACKAGE_NOT_FOUND")


# ── Hugging Face models and datasets ──

TINY = {"kind": "model", "repo_id": "acme/tiny", "revision": "f" * 40, "files": 3}


def _put_hf(client, headers, challenge, assets, stage=None):
    url = (
        f"/api/challenges/{challenge.id}/stages/{stage.id}/environment-build/hf-assets"
        if stage
        else f"/api/challenges/{challenge.id}/environment-builds/competition/hf-assets"
    )
    return client.put(url, json={"assets": assets}, headers=headers)


def test_a_lookup_pins_public_repositories_only(client, admin, fake):
    response = client.get("/api/environment-builds/hf/model/acme/tiny", headers=admin)
    assert response.status_code == 200
    assert response.get_json()["revision"] == "f" * 40
    gated = client.get("/api/environment-builds/hf/model/acme/gated", headers=admin)
    assert (gated.status_code, gated.get_json()["code"]) == (422, "ERR_HF_GATED")
    missing = client.get("/api/environment-builds/hf/dataset/acme/none", headers=admin)
    assert (missing.status_code, missing.get_json()["code"]) == (404, "ERR_HF_NOT_FOUND")
    bad = client.get("/api/environment-builds/hf/space/acme/tiny", headers=admin)
    assert bad.status_code == 404


def test_models_need_a_saved_environment_first(client, admin, sample_challenge, fake):
    response = _put_hf(client, admin, sample_challenge, [TINY])
    assert (response.status_code, response.get_json()["code"]) == (
        409,
        "ERR_ENVIRONMENT_BUILD_REQUIRED",
    )


def test_pinned_models_become_a_mirror_set_for_workspaces_and_grading(
    client, admin, sample_challenge, sample_task, fake, queued
):
    _enable_workspaces(client, admin, sample_challenge)
    assert _put_competition(client, admin, sample_challenge, {"base_image_id": "python-ml"})
    response = _put_hf(client, admin, sample_challenge, [TINY])
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["hf_set_id"].startswith("lavbench-hf-")
    assert body["hf_status"][0]["state"] == "DOWNLOADING"
    assert fake.hf_prefetches == [body["hf_set_id"]]
    # The endpoint carries the set's token, so staff never see it
    assert "hf_endpoint" not in body
    assert "token" not in str(_overview(client, admin, sample_challenge).get_json())

    env = Environment.query.filter_by(challenge_id=sample_challenge.id).one()
    payload = environment_service.event_payload(
        env, environment_service.owner_of(env), "lavbench-sync", published=False
    )
    assert payload["hf_set_id"] == body["hf_set_id"]

    from utils.metadata import run_hf

    pinned = run_hf(sample_task)
    assert pinned["endpoint"] == f"https://mirror.test/s/{body['hf_set_id']}/token"
    assert pinned["assets"] == [{k: TINY[k] for k in ("kind", "repo_id", "revision")}]
    sample_task.evaluation_mode = "file"
    assert run_hf(sample_task) is None

    cleared = _put_hf(client, admin, sample_challenge, [])
    assert cleared.get_json()["hf_set_id"] is None
    assert run_hf(sample_task) is None


def test_a_stage_build_has_its_own_models(client, admin, sample_challenge, stages, fake, queued):
    _enable_workspaces(client, admin, sample_challenge)
    _put_competition(client, admin, sample_challenge, {"base_image_id": "python-ml"})
    _put_stage(client, admin, sample_challenge, stages[1], {"base_image_id": "python-base"})
    response = _put_hf(client, admin, sample_challenge, [TINY], stage=stages[1])
    assert response.status_code == 200
    payloads = []
    for stage in stages:
        env = Environment.query.filter_by(stage_id=stage.id).one()
        payloads.append(
            environment_service.event_payload(
                env, environment_service.owner_of(env), "lavbench-sync", published=False
            )
        )
    assert "hf_set_id" not in payloads[0]
    assert payloads[1]["hf_set_id"] == response.get_json()["hf_set_id"]
    download = client.post(
        f"/api/challenges/{sample_challenge.id}/stages/{stages[1].id}/environment-build/hf-download",
        headers=admin,
    )
    assert download.status_code == 200
    assert download.get_json()[0]["repo_id"] == "acme/tiny"


def test_duplicate_or_unpinned_assets_are_refused(client, admin, sample_challenge, fake):
    _put_competition(client, admin, sample_challenge, {"base_image_id": "python-ml"})
    twice = _put_hf(client, admin, sample_challenge, [TINY, {**TINY, "repo_id": "ACME/tiny"}])
    assert (twice.status_code, twice.get_json()["code"]) == (422, "ERR_HF_NOT_FOUND")
    unpinned = _put_hf(client, admin, sample_challenge, [{**TINY, "revision": "main"}])
    assert unpinned.status_code == 422
