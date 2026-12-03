"""OpenAPI spec consistency — guards contracts the frontend api.d.ts depends on.

The generated `frontend/src/types/api.d.ts` is derived from this spec. If a
path or a nullable field regresses, `tsc --noEmit` against the committed file
would still pass, so these tests pin the contracts the type pipeline relies on.
"""

from __future__ import annotations

from typing import Any

SSE_PATHS = (
    "/api/admin/backups/live",
    "/api/admin/submissions/queue/live",
    "/api/challenges/{challenge_id}/leaderboard/live",
    "/api/submissions/{submission_id}/logs/live",
)

REMOVED_PATHS = (
    "/api/admin/workers/stats",
    "/api/admin/workers/stats/live",
    "/api/tasks/{task_id}/submissions/live",
    "/api/worker-status",
    "/api/worker-status/live",
)

STATUS_PATHS = (
    "/api/status",
    "/api/admin/system-status",
    "/api/jury/system-status",
)

QUEUE_KILL_PATHS = (
    "/api/admin/submissions/queue",
    "/api/admin/submissions/queue/clear",
    "/api/admin/submissions/queue/live",
    "/api/submissions/{submission_id}/kill",
)


def _get_spec(client: Any) -> dict[str, Any]:
    resp = client.get("/apidoc/openapi.json")
    assert resp.status_code == 200
    return resp.get_json()


def test_spec_has_no_stored_credentials_route(client: Any) -> None:
    # Bulk-reset credentials are returned once in the reset response (D48)
    spec = _get_spec(client)
    assert "/api/admin/challenges/{challenge_id}/credentials" not in spec["paths"]


def test_spec_contains_queue_and_kill_paths(client: Any) -> None:
    spec = _get_spec(client)
    for path in QUEUE_KILL_PATHS:
        assert path in spec["paths"], f"missing path {path}"


def test_import_competitors_csv_has_multipart_request_body(client: Any) -> None:
    spec = _get_spec(client)
    op = spec["paths"]["/api/admin/import-competitors-csv"]["post"]
    content = op["requestBody"]["content"]
    assert "multipart/form-data" in content, "CSV import must be documented as multipart"
    schema = content["multipart/form-data"]["schema"]
    assert "$ref" in schema, "challenge_id form schema must be resolvable"
    ref_name = schema["$ref"].split("/")[-1]
    props = spec["components"]["schemas"][ref_name]["properties"]
    assert "challenge_id" in props, "challenge_id form field must be in the request schema"


def test_validation_error_model_is_error_response(client: Any) -> None:
    spec = _get_spec(client)
    op = spec["paths"]["/api/admin/backups"]["get"]
    schema = op["responses"]["422"]["content"]["application/json"]["schema"]
    assert schema.get("type") != "array", (
        "implicit 422 must use ErrorResponse, not spectree's default ValidationError array"
    )
    if "properties" in schema:
        assert {"code", "error"}.issubset(schema["properties"]), (
            "implicit 422 must follow the ErrorResponse shape (code, error)"
        )


def test_spec_contains_all_sse_live_endpoints(client: Any) -> None:
    spec = _get_spec(client)
    for path in SSE_PATHS:
        assert path in spec["paths"], f"missing SSE path {path}"


def test_spec_drops_removed_status_and_stream_paths(client: Any) -> None:
    spec = _get_spec(client)
    for path in REMOVED_PATHS:
        assert path not in spec["paths"], f"removed path still documented: {path}"


def test_spec_documents_status_response_models(client: Any) -> None:
    spec = _get_spec(client)
    for path in STATUS_PATHS:
        op = spec["paths"][path]["get"]
        schema = op["responses"]["200"]["content"]["application/json"]["schema"]
        assert "$ref" in schema, f"{path} must document its response model"
    public_ref = spec["paths"]["/api/status"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"]
    assert public_ref.split("/")[-1].startswith("PublicStatusResponse.")
    assert "security" not in spec["paths"]["/api/status"]["get"]


def test_audit_log_response_nullable_fields(client: Any) -> None:
    spec = _get_spec(client)
    schemas = spec["components"]["schemas"]
    audit = next((name for name in schemas if name.endswith(".AuditLogResponse")), None)
    assert audit is not None, "AuditLogResponse schema missing from spec"
    props = schemas[audit]["properties"]
    for field in ("admin_id", "action_type", "target_type"):
        any_of = props[field].get("anyOf", [])
        assert any(entry.get("type") == "null" for entry in any_of), (
            f"AuditLogResponse.{field} must be nullable"
        )


def _dropped(model: Any, payload: Any) -> list[str]:
    """Keys of ``payload`` that serialising it through ``model`` would drop."""
    import json

    dumped = json.loads(model.model_validate(payload).model_dump_json())
    missing: list[str] = []

    def walk(raw: Any, kept: Any, path: str) -> None:
        if isinstance(raw, dict) and isinstance(kept, dict):
            for key, value in raw.items():
                if key in kept:
                    walk(value, kept[key], f"{path}.{key}")
                else:
                    missing.append(f"{path}.{key}")
        elif isinstance(raw, list) and isinstance(kept, list):
            for raw_item, kept_item in zip(raw, kept, strict=False):
                walk(raw_item, kept_item, f"{path}[]")

    walk(payload, dumped, "")
    return missing


def test_responses_are_serialised_through_their_models() -> None:
    from unittest.mock import patch

    from spectree import SpecTree

    from utils.spec import api

    with patch.object(SpecTree, "validate") as validate:
        api.validate(tags=["x"])
    assert validate.call_args.kwargs["force_resp_serialize"] is True


def test_reserialised_responses_carry_their_true_length(
    client: Any, tokens: Any, auth_headers: Any, sample_challenge: Any
) -> None:
    """Spectree copies the handler's Content-Length; a stale one truncates the body."""
    import json as jsonlib

    responses = [
        client.post("/api/auth/login", json={"username": "nobody", "password": "wrong"}),
        client.get("/api/auth/csrf-token"),
        client.get(f"/api/challenges/{sample_challenge.id}", headers=auth_headers(tokens.admin)),
    ]
    for resp in responses:
        body = resp.get_data()
        assert int(resp.headers["Content-Length"]) == len(body), resp.request.path
        jsonlib.loads(body)


def test_error_response_keeps_the_values_its_message_names() -> None:
    from schemas.responses.common import ErrorResponse

    body = {"code": "ERR_X", "error": "x", "limit": "5 MB", "reason": "r", "resets_at": "t"}
    assert _dropped(ErrorResponse, body) == []


def test_models_declare_every_key_the_serialisers_send(
    db_session: Any, sample_task: Any, sample_submission: Any, sample_stage: Any
) -> None:
    """The response models list every key ``to_dict`` sends, for every audience."""
    from schemas.responses.challenge import ChallengeResponse, StageResponse
    from schemas.responses.submission import SubmissionResponse
    from schemas.responses.task import TaskAdminResponse

    challenge = sample_task.challenge
    owner = sample_submission.user_id
    cases = [
        (TaskAdminResponse, sample_task.to_dict("competitor")),
        (TaskAdminResponse, sample_task.to_dict("admin")),
        (ChallengeResponse, challenge.to_dict("competitor")),
        (ChallengeResponse, challenge.to_dict("admin")),
        (StageResponse, sample_stage.to_dict()),
        (SubmissionResponse, sample_submission.to_dict("competitor", owner)),
        (SubmissionResponse, sample_submission.to_dict("admin")),
        (SubmissionResponse, sample_submission.to_dict("jury")),
    ]
    for model, payload in cases:
        assert _dropped(model, payload) == [], model.__name__
