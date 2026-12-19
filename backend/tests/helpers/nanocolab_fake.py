"""HTTP-level fake of nanoColab /v1 that checks every exchange against the pinned OpenAPI."""

from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from config import Config
from services import nanocolab_client
from tests.helpers.environment import LIMITS
from utils.cache_utils import get_coordination_client, get_redis_client

SPEC_PATH = Path(__file__).resolve().parent.parent / "contracts" / "nanocolab-v1.openapi.json"
SPEC: dict[str, Any] = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
_REGISTRY = Registry().with_resource("urn:nanocolab", Resource(SPEC, DRAFT202012))

API_URL = "https://nanocolab.test"
STORAGE_URL = "https://storage.nanocolab.test"
API_KEY = "ncak_testkey0_" + "s" * 40
PROBLEM_BASE = "tag:noai-bg.com,2026:nanocolab/problems/"
FROZEN_AFTER_PUBLISH = ("starts_at", "profile", "image_id", "asset_version")
GROW_ONLY = ("max_attendance", "retention_days")
ENVIRONMENT_REGISTRY = LIMITS["images"]["environment_registry"]
# nanoColab lists the Python bases, the default version first, then the client's own environments
IMAGES = [
    *(
        {
            "image_id": f"python-{version}",
            "name": f"Python {version}",
            "description": "",
            "digest": f"python:{version}-slim@sha256:" + digit * 64,
            "packages": [],
            "default": False,
            "kind": "python",
            "accelerator": "cpu",
            "build_state": "READY",
            "python": f"{version}.{patch}",
            "required_packages": [
                {"name": "ipykernel", "version": "6.30.1"},
                {"name": "jupyterhub", "version": "5.5.0"},
                {"name": "jupyterlab", "version": "4.4.9"},
            ],
            "system_packages": ["libgomp1", "tini"],
        }
        for version, patch, digit in (("3.12", 16, "c"), ("3.13", 18, "d"))
    ),
    {
        "image_id": "env-ready",
        "name": "Olympiad",
        "description": "",
        "digest": f"{ENVIRONMENT_REGISTRY}/environments@sha256:" + "a" * 64,
        "packages": [{"name": "pandas", "version": "2.2.3"}],
        "default": False,
        "kind": "custom",
        "accelerator": "cpu",
        "build_state": "READY",
        "python": "3.12.16",
        "base_image_id": "python-3.12",
        "lock_sha256": "e" * 64,
    },
]


def schema_validator(pointer: str) -> Draft202012Validator:
    return Draft202012Validator({"$ref": f"urn:nanocolab#{pointer}"}, registry=_REGISTRY)


def _operation(template: str, method: str) -> dict[str, Any]:
    operation: dict[str, Any] = SPEC["paths"][template][method.lower()]
    return operation


def _schema_pointer(template: str, method: str, where: str, media: str) -> str:
    escaped = template.replace("~", "~0").replace("/", "~1")
    return f"/paths/{escaped}/{method.lower()}/{where}/content/{media.replace('/', '~1')}/schema"


def validate_request(template: str, method: str, body: Any) -> None:
    if "requestBody" not in _operation(template, method):
        assert body is None, f"{method} {template} takes no body"
        return
    pointer = _schema_pointer(template, method, "requestBody", "application/json")
    schema_validator(pointer).validate(body)


def problem_status(template: str, method: str, code: str) -> int:
    """The one status the spec gives this code on this operation."""
    for status, response in _operation(template, method)["responses"].items():
        if code in response.get("x-problem-codes", []):
            return int(status)
    raise AssertionError(f"{method} {template} never answers {code}")


def validate_response(template: str, method: str, status: int, body: Any) -> None:
    responses = _operation(template, method)["responses"]
    assert str(status) in responses, f"{method} {template} never answers {status}"
    content = responses[str(status)].get("content", {})
    if "application/problem+json" in content:
        assert body["code"] in responses[str(status)]["x-problem-codes"]
        media = "application/problem+json"
    elif "application/json" in content:
        media = "application/json"
    else:
        return
    pointer = _schema_pointer(template, method, f"responses/{status}", media)
    schema_validator(pointer).validate(body)


def problem_body(code: str, status: int, detail: str, **members: Any) -> dict[str, Any]:
    return {
        "type": PROBLEM_BASE + code,
        "title": code.replace("_", " ").capitalize(),
        "status": status,
        "detail": detail,
        "instance": f"urn:uuid:{uuid.uuid4()}",
        "code": code,
        **members,
    }


class ProblemError(Exception):
    """Raised by a handler and answered as application/problem+json."""

    def __init__(self, code: str, detail: str = "Refused", **members: Any) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.members = members


ROUTES = [
    ("GET", "/v1/limits"),
    ("GET", "/v1/images"),
    ("POST", "/v1/images"),
    ("GET", "/v1/images/{image_id}"),
    ("POST", "/v1/assets/{version}/uploads"),
    ("POST", "/v1/assets/{version}/complete"),
    ("GET", "/v1/assets/{version}"),
    ("PUT", "/v1/events/{external_id}"),
    ("GET", "/v1/events/{external_id}/readiness"),
    ("PUT", "/v1/events/{external_id}/workspaces/{external_user_id}"),
    ("POST", "/v1/events/{external_id}/workspaces"),
    ("GET", "/v1/events/{external_id}/workspaces"),
    ("POST", "/v1/workspaces/{workspace_id}/launch"),
    ("POST", "/v1/workspaces/{workspace_id}/stop"),
    ("POST", "/v1/workspaces/{workspace_id}/release"),
    ("POST", "/v1/workspaces/{workspace_id}/restart"),
    ("POST", "/v1/workspaces/{workspace_id}/restore"),
    ("POST", "/v1/workspaces/{workspace_id}/staff-sessions"),
    ("POST", "/v1/workspaces/{workspace_id}/staff-sessions/{session_id}/end"),
    ("GET", "/v1/events"),
    ("POST", "/v1/events/{external_id}/cancel"),
    ("POST", "/v1/workspaces/{workspace_id}/export/describe"),
    ("POST", "/v1/workspaces/{workspace_id}/export/raw"),
]


def _match(method: str, path: str) -> tuple[str, dict[str, str]] | None:
    for route_method, template in ROUTES:
        if route_method != method:
            continue
        pattern = re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", template)
        found = re.fullmatch(pattern, path)
        if found:
            return template, found.groupdict()
    return None


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _now() -> str:
    return _iso(datetime.now(UTC))


def _entity_tag(body: dict[str, Any]) -> str:
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    return f'"{digest[:32]}"'


class FakeNanoColab(requests.adapters.BaseAdapter):
    """Answers the client like nanoColab /v1 would, keeping state in memory."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []
        # Every call as (method, template, headers, body), to check what LavBench sent
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        self.assets: dict[str, dict[str, Any]] = {}
        self.events: dict[str, dict[str, Any]] = {}
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, bytes] = {}
        self.complete_state = "READY"
        self.complete_error: str | None = None
        self.readiness: dict[str, Any] = {
            "status": "READY",
            "message": "Workspaces are ready.",
            "retry_after_seconds": 10,
        }
        self.failures: dict[tuple[str, str], tuple[int, Any, dict[str, str]]] = {}
        # Workspace files by (workspace_id, path); ``raw_body`` overrides what export/raw sends
        self.files: dict[tuple[str, str], bytes] = {}
        self.raw_body: bytes | None = None
        # Every export request as (workspace_id, body), to check what LavBench asked for
        self.export_requests: list[tuple[str, dict[str, Any]]] = []
        self.limits: dict[str, Any] = copy.deepcopy(LIMITS)
        self.limits["client"] = {
            "client_id": "lavbench",
            "key_id": "testkey0",
            "key_expires_at": None,
            "scopes": sorted(nanocolab_client.REQUIRED_SCOPES),
        }
        self.images: list[dict[str, Any]] = copy.deepcopy(IMAGES)
        # The state a new environment build reaches at once; tests move it on by hand
        self.build_state = "READY"
        self.build_requests: list[dict[str, Any]] = []
        self.page_size = 1000
        self.idempotency: dict[str, tuple[str, dict[str, Any]]] = {}
        self.status_observed_at: str | None = _now()

    @property
    def profiles(self) -> list[dict[str, Any]]:
        profiles: list[dict[str, Any]] = self.limits["compute"]["cpu_profiles"]
        return profiles

    @profiles.setter
    def profiles(self, value: list[dict[str, Any]]) -> None:
        self.limits["compute"]["cpu_profiles"] = value

    def fail(
        self,
        method: str,
        template: str,
        code: str | None = None,
        *,
        status: int | None = None,
        detail: str = "Refused",
        headers: dict[str, str] | None = None,
        **members: Any,
    ) -> None:
        """Make the next calls to one route fail with this problem code.

        ``code=None`` with a ``status`` answers without a problem body, as a proxy or the
        edge rate limit would.
        """
        headers = dict(headers or {})
        if code is None:
            assert status is not None
            self.failures[(method, template)] = (status, None, headers)
            return
        status = status or problem_status(template, method, code)
        retry = members.get("retry_after_seconds")
        if retry is not None:
            headers.setdefault("Retry-After", str(retry))
        body = problem_body(code, status, detail, **members)
        validate_response(template, method, status, body)
        self.failures[(method, template)] = (status, body, headers)

    def close(self) -> None:
        return None

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        parts = urlsplit(request.url or "")
        if f"{parts.scheme}://{parts.netloc}" == STORAGE_URL:
            return self._storage_put(request, parts.path.rsplit("/", 1)[-1])
        assert request.headers.get("Authorization") == f"Bearer {API_KEY}"
        method = request.method or ""
        matched = _match(method, parts.path)
        assert matched, f"the client called an unknown route: {method} {parts.path}"
        template, params = matched
        assert not _operation(template, method).get("deprecated"), f"{template} is deprecated"
        body = json.loads(request.body) if request.body else None
        validate_request(template, method, body)
        headers = {str(k): str(v) for k, v in request.headers.items()}
        self.calls.append((method, template))
        self.requests.append((method, template, headers, body))
        params["query"] = parts.query
        if "/export" in template:
            self.export_requests.append((params["workspace_id"], body))
        if (method, template) in self.failures:
            status, payload, answer_headers = self.failures[(method, template)]
            return self._response(request, status, payload, answer_headers)
        try:
            if template == "/v1/workspaces/{workspace_id}/export/raw":
                return self._raw_export(request, params["workspace_id"], body)
            status, payload, answer_headers = self._handle(method, template, params, body, headers)
        except ProblemError as problem:
            return self._problem(request, template, method, problem)
        if status != 304:
            validate_response(template, method, status, payload)
        return self._response(request, status, payload, answer_headers)

    def _problem(
        self, request: requests.PreparedRequest, template: str, method: str, problem: ProblemError
    ) -> requests.Response:
        status = problem_status(template, method, problem.code)
        body = problem_body(problem.code, status, problem.detail, **problem.members)
        validate_response(template, method, status, body)
        headers = {}
        if problem.members.get("retry_after_seconds") is not None:
            headers["Retry-After"] = str(problem.members["retry_after_seconds"])
        return self._response(request, status, body, headers)

    def _response(
        self,
        request: requests.PreparedRequest,
        status: int,
        payload: Any,
        headers: dict[str, str],
    ) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response.request = request
        response.url = request.url or ""
        problem = status >= 400 and isinstance(payload, dict)
        kind = "application/problem+json" if problem else "application/json"
        response.headers.update({"Content-Type": kind, **headers})
        response._content = json.dumps(payload).encode() if payload is not None else b""
        return response

    def _storage_put(self, request: requests.PreparedRequest, version: str) -> requests.Response:
        assert "Authorization" not in request.headers
        # Like an S3 presigned PUT: every signed header must come unchanged, and a stored ZIP stays
        for name, value in self._grant_headers(version).items():
            assert request.headers.get(name) == value, name
        if self.assets[version].get("uploaded"):
            return self._response(request, 412, None, {})
        body = request.body
        if hasattr(body, "read"):
            data = b"".join(iter(lambda: body.read(1024 * 1024), b""))
        else:
            data = body
        assert isinstance(data, bytes)
        asset = self.assets[version]
        assert hashlib.sha256(data).hexdigest() == asset["sha256"]
        assert len(data) == asset["size_bytes"]
        self.uploads[version] = data
        asset["uploaded"] = True
        return self._response(request, 204, None, {})

    def _grant_headers(self, version: str) -> dict[str, str]:
        sha256 = self.assets[version]["sha256"]
        return {
            "Content-Type": "application/zip",
            "If-None-Match": "*",
            "x-amz-checksum-sha256": base64.b64encode(bytes.fromhex(sha256)).decode(),
            "x-amz-meta-sha256": sha256,
        }

    def _asset(self, version: str) -> dict[str, Any]:
        asset = self.assets[version]
        result: dict[str, Any] = {
            "version": version,
            "state": asset["state"],
            "error": asset.get("error"),
            "size_bytes": asset["size_bytes"],
            "file_count": None,
            "upload": None,
        }
        if asset["state"] == "UPLOADING":
            result["upload"] = {
                "url": f"{STORAGE_URL}/{version}",
                "method": "PUT",
                "auth": "none",
                "headers": self._grant_headers(version),
                "resumable": False,
            }
        return result

    def _event_response(self, external_id: str) -> dict[str, Any]:
        event = self.events[external_id]
        retention = int(event.get("retention_days", 1))
        return {
            "event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, external_id)),
            "external_id": external_id,
            "name": event["name"],
            "state": "SCHEDULED" if event.get("published_at") else "DRAFT",
            "starts_at": event["starts_at"],
            "planned_ends_at": event["planned_ends_at"],
            "effective_ends_at": event["ends_at"],
            "published_at": event.get("published_at"),
            "max_attendance": event["max_attendance"],
            "retention_days": retention,
            "purge_after": _iso(_parse(event["ends_at"]) + timedelta(days=retention)),
            "idle_shutdown_seconds": event.get("idle_shutdown_seconds"),
            "profile": {**event["profile"], "provisioned_disk_gib": None},
            "package_bytes": None,
            "export_paths": event.get("export_paths", []),
            "image_id": event["image_id"],
            "environment_digest": next(
                i["digest"] for i in self.images if i["image_id"] == event["image_id"]
            ),
            "cancelled_at": event.get("cancelled_at"),
        }

    def _event(self, external_id: str) -> dict[str, Any]:
        event = self.events.get(external_id)
        if event is None:
            raise ProblemError("EVENT_NOT_FOUND", "Event not found")
        return event

    def _handle(
        self,
        method: str,
        template: str,
        params: dict[str, str],
        body: Any,
        headers: dict[str, str],
    ) -> tuple[int, Any, dict[str, str]]:
        if template == "/v1/limits":
            tag = _entity_tag(self.limits)
            cache = {"ETag": tag, "Cache-Control": "private, max-age=300"}
            if headers.get("If-None-Match") == tag:
                return 304, None, cache
            return 200, self.limits, cache
        if template == "/v1/events/{external_id}/workspaces" and method == "POST":
            return 200, self._roster(params["external_id"], body), {}
        if template == "/v1/events/{external_id}/workspaces":
            return 200, self._list(params["external_id"], params["query"]), {}
        if template.startswith("/v1/workspaces/{workspace_id}/") and "/export/" not in template:
            action = template.removeprefix("/v1/workspaces/{workspace_id}/")
            return self._workspace_action(action, params, body, headers)
        status, payload = self._handle_events(method, template, params, body)
        return status, payload, {}

    def _handle_events(
        self, method: str, template: str, params: dict[str, str], body: Any
    ) -> tuple[int, Any]:
        if template == "/v1/images" and method == "POST":
            return self._request_image(body)
        if template == "/v1/images":
            return 200, {"images": self.images, "profiles": []}
        if template == "/v1/images/{image_id}":
            image = self.image(params["image_id"])
            if image is None:
                raise ProblemError("IMAGE_NOT_FOUND", "Image not found")
            return 200, image
        if template == "/v1/assets/{version}/uploads":
            version = params["version"]
            if version in self.assets and self.assets[version]["state"] != "UPLOADING":
                return 200, self._asset(version)
            self.assets[version] = {
                "state": "UPLOADING",
                "sha256": body["sha256"],
                "size_bytes": body["size_bytes"],
            }
            return 200, self._asset(version)
        if template == "/v1/assets/{version}/complete":
            asset = self.assets.get(params["version"])
            if asset is None:
                raise ProblemError("ASSET_NOT_FOUND", "Asset not found")
            if not asset.get("uploaded"):
                raise ProblemError("ASSET_UPLOAD_INCOMPLETE", "The ZIP has not been uploaded")
            asset.update(state=self.complete_state, error=self.complete_error)
            return 202, self._asset(params["version"])
        if template == "/v1/assets/{version}":
            if params["version"] not in self.assets:
                raise ProblemError("ASSET_NOT_FOUND", "Asset not found")
            return 200, self._asset(params["version"])
        if template == "/v1/events/{external_id}":
            return self._put_event(params["external_id"], body)
        if template == "/v1/events/{external_id}/readiness":
            event = self._event(params["external_id"])
            if not event.get("published_at"):
                return 200, {
                    "status": "PREPARING",
                    "message": "The event is not published.",
                    "retry_after_seconds": 10,
                    "capacity": None,
                }
            return 200, {**self.readiness, "capacity": None}
        if template == "/v1/events/{external_id}/workspaces/{external_user_id}":
            return self._ensure_workspace(params["external_id"], params["external_user_id"])
        if template == "/v1/events" and method == "GET":
            return 200, {"events": [self._event_response(e) for e in sorted(self.events)]}
        if template == "/v1/events/{external_id}/cancel":
            event = self._event(params["external_id"])
            event.setdefault("cancelled_at", _now())
            return 200, self._event_response(params["external_id"])
        if template == "/v1/workspaces/{workspace_id}/export/describe":
            return 200, self._describe(params["workspace_id"], body)
        raise AssertionError(f"unhandled {method} {template}")

    def _owned(self, workspace_id: str, external_user_id: str) -> dict[str, Any]:
        workspace = self.workspaces.get(workspace_id)
        if workspace is None or workspace["external_user_id"] != external_user_id:
            raise ProblemError("WORKSPACE_NOT_FOUND", "Workspace not found")
        return workspace

    @staticmethod
    def _stored(path: str, run_id: str | None) -> str:
        """Where a requested path lives: a run's own folder when the request names one."""
        if run_id is None:
            return path
        folder, marker, name = path.split("/")
        if marker != ".submission":
            raise ProblemError("VALIDATION_FAILED", "The path is not a run file")
        return f"{folder}/.submission/{run_id}/{name}"

    def _describe(self, workspace_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self._owned(workspace_id, body["external_user_id"])
        limit = self.limits["export"]["raw_file_max_bytes"]
        files: list[dict[str, Any]] = []
        for path in body["paths"]:
            data = self.files.get((workspace_id, self._stored(path, body.get("run_id"))))
            if data is None:
                files.append({"path": path, "status": "MISSING"})
                continue
            files.append(
                {
                    "path": path,
                    "status": "TOO_LARGE" if len(data) > limit else "OK",
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "modified_at": _now(),
                }
            )
        return {"workspace_id": workspace_id, "source": "LIVE", "generation": 1, "files": files}

    def _raw_export(
        self, request: requests.PreparedRequest, workspace_id: str, body: dict[str, Any]
    ) -> requests.Response:
        self._owned(workspace_id, body["external_user_id"])
        data = self.files.get((workspace_id, self._stored(body["path"], body.get("run_id"))))
        if data is None:
            raise ProblemError("FILE_NOT_FOUND", "The file does not exist in the workspace")
        digest = base64.b64encode(hashlib.sha256(data).digest()).decode()
        response = requests.Response()
        response.status_code = 200
        response.request = request
        response.url = request.url or ""
        response.headers.update(
            {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data)),
                "Repr-Digest": f"sha-256=:{digest}:",
                "X-Export-Source": "LIVE",
            }
        )
        response._content = data if self.raw_body is None else self.raw_body
        response._content_consumed = True
        return response

    def image(self, image_id: str) -> dict[str, Any] | None:
        return next((i for i in self.images if i["image_id"] == image_id), None)

    def set_build(self, image_id: str, state: str, error: dict[str, str] | None = None) -> None:
        """Move a requested environment build to another state."""
        image = self.image(image_id)
        assert image is not None
        digest = hashlib.sha256(image_id.encode()).hexdigest()
        image.update(
            build_state=state,
            digest=f"{ENVIRONMENT_REGISTRY}/environments@sha256:{digest}"
            if state == "READY"
            else None,
            error=error if state == "FAILED" else None,
        )

    def _request_image(self, body: dict[str, Any]) -> tuple[int, Any]:
        self.build_requests.append(body)
        base = self.image(body["base_image_id"])
        if base is None or base["kind"] != "python":
            raise ProblemError("PYTHON_BASE_UNKNOWN", "Unknown Python base")
        pins = body["lock"].split()
        for package in base.get("required_packages") or []:
            if f"{package['name']}=={package['version']}" not in pins:
                raise ProblemError(
                    "LOCK_REQUIRED_PACKAGE",
                    f"The lock must pin {package['name']}=={package['version']}",
                    package=package["name"],
                )
        key = hashlib.sha256(f"{body['base_image_id']}\n{body['lock']}".encode()).hexdigest()
        image_id = f"env-{key[:16]}"
        existing = self.image(image_id)
        if existing is not None:
            if existing["build_state"] == "FAILED":
                self.set_build(image_id, self.build_state)
            return 200, existing
        self.images.append(
            {
                "image_id": image_id,
                "name": body["name"],
                "description": "",
                "digest": None,
                "packages": [],
                "default": False,
                "kind": "custom",
                "accelerator": "cpu",
                "build_state": "QUEUED",
                "python": base["python"],
                "base_image_id": base["image_id"],
                "lock_sha256": hashlib.sha256(body["lock"].encode()).hexdigest(),
            }
        )
        self.set_build(image_id, self.build_state)
        return 201, self.image(image_id)

    def put_file(self, workspace_id: str, path: str, data: bytes) -> None:
        self.files[(workspace_id, path)] = data

    def _put_event(self, external_id: str, body: dict[str, Any]) -> tuple[int, Any]:
        image = self.image(body["image_id"])
        if image is None:
            raise ProblemError("IMAGE_UNKNOWN", "Unknown workspace image")
        if image["kind"] == "python":
            raise ProblemError("IMAGE_IS_PYTHON_BASE", "A Python base cannot run an event")
        if image["build_state"] != "READY":
            raise ProblemError("IMAGE_NOT_READY", "This environment is not ready yet")
        # Since 2.1 gpu_types is always empty, so every GPU event is refused
        gpu = body["profile"].get("gpu_type")
        if gpu is not None and gpu not in self.limits["compute"]["gpu_types"]:
            raise ProblemError("PROFILE_NOT_ALLOWED", "GPU events are not supported", allowed=[])
        disk = self.limits["disk"]
        if not disk["work_gib_min"] <= body["profile"]["disk_gib"] <= disk["work_gib_max"]:
            raise ProblemError("VALUE_OUT_OF_LIMITS", "disk_gib is out of limits")
        if body["max_attendance"] > self.limits["events"]["max_attendance"]:
            raise ProblemError("VALUE_OUT_OF_LIMITS", "max_attendance is out of limits")
        current = self.events.get(external_id)
        if current and current.get("cancelled_at"):
            raise ProblemError("EVENT_CANCELLED", "The event was cancelled")
        body = {"retention_days": 1, **body}
        if current and current.get("published_at"):
            if not body.get("published"):
                raise ProblemError("EVENT_UNPUBLISH_REFUSED", "Published events stay published")
            frozen = [k for k in FROZEN_AFTER_PUBLISH if body.get(k) != current.get(k)]
            if frozen:
                raise ProblemError("EVENT_FIELDS_FROZEN", "Fields cannot change", fields=frozen)
            lower = [k for k in GROW_ONLY if body[k] < current[k]]
            if _parse(body["ends_at"]) < _parse(current["ends_at"]):
                lower.append("ends_at")
            if lower:
                raise ProblemError("EVENT_VALUE_DECREASED", "Values can only grow", fields=lower)
            for key in ("name", "ends_at", "max_attendance", "retention_days", "actor"):
                current[key] = body[key]
            for key in ("export_paths", "extension_reason", "idle_shutdown_seconds", "actor_role"):
                current[key] = body.get(key)
            return 200, self._event_response(external_id)
        event = {**body, "planned_ends_at": body["ends_at"]}
        if body.get("published"):
            event["published_at"] = _now()
        self.events[external_id] = event
        return (200 if current else 201), self._event_response(external_id)

    @staticmethod
    def workspace_id(external_id: str, external_user_id: str) -> str:
        return hashlib.sha256(f"{external_id}\n{external_user_id}".encode()).hexdigest()

    def _create(self, external_id: str, users: list[str]) -> list[tuple[str, bool]]:
        """Create the missing workspaces of these users, all or none, as nanoColab does."""
        event = self._event(external_id)
        if event.get("cancelled_at"):
            raise ProblemError("EVENT_CANCELLED", "The event was cancelled")
        if not event.get("published_at"):
            raise ProblemError("EVENT_NOT_PUBLISHED", "The event is not published")
        if datetime.now(UTC) >= _parse(event["ends_at"]):
            raise ProblemError("EVENT_ENDED", "The event has ended")
        ids = [self.workspace_id(external_id, user) for user in users]
        new = {workspace_id for workspace_id in ids if workspace_id not in self.workspaces}
        used = sum(1 for w in self.workspaces.values() if w["external_id"] == external_id)
        if used + len(new) > event["max_attendance"]:
            raise ProblemError(
                "ATTENDANCE_LIMIT_REACHED",
                "The event has reached its maximum attendance",
                max_attendance=event["max_attendance"],
                used=used,
                requested_new=len(new),
            )
        for user, workspace_id in zip(users, ids, strict=True):
            if workspace_id in new:
                self.workspaces[workspace_id] = {
                    "external_id": external_id,
                    "external_user_id": user,
                    "requested_at": _now(),
                }
        return [(workspace_id, workspace_id in new) for workspace_id in ids]

    def _ensure_workspace(self, external_id: str, external_user_id: str) -> tuple[int, Any]:
        [(workspace_id, created)] = self._create(external_id, [external_user_id])
        return (201 if created else 200), {
            "workspace_id": workspace_id,
            "event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, external_id)),
            "external_user_id": external_user_id,
            "kind": "OFFICIAL",
            "state": "REQUESTED",
            "requested_at": self.workspaces[workspace_id]["requested_at"],
            "stopped_at": None,
            "archive_id": None,
        }

    def _roster(self, external_id: str, body: dict[str, Any]) -> dict[str, Any]:
        users = [user["external_user_id"] for user in body["users"]]
        assert len(users) == len(set(users)), "a roster batch repeats a user"
        assert len(users) <= self.limits["roster"]["users_per_request_max"]
        created = self._create(external_id, users)
        event = self.events[external_id]
        used = sum(1 for w in self.workspaces.values() if w["external_id"] == external_id)
        return {
            "event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, external_id)),
            "attendance": {"used": used, "max": event["max_attendance"]},
            "workspaces": [
                {
                    "external_user_id": user,
                    "workspace_id": workspace_id,
                    "state": "REQUESTED",
                    "disk": {"generation": 1, "state": "PENDING", "problem": None},
                }
                for user, (workspace_id, _) in zip(users, created, strict=True)
            ],
        }

    def row(self, workspace_id: str) -> dict[str, Any]:
        """The workspace's list row as nanoColab reports it."""
        workspace = self.workspaces[workspace_id]
        return {
            "workspace_id": workspace_id,
            "external_user_id": workspace["external_user_id"],
            "state": workspace.get("state", "REQUESTED"),
            "server": workspace.get("server") or {"state": "NONE"},
            "last_exit": workspace.get("last_exit"),
            "problem": workspace.get("problem"),
            "operation": workspace.get("operation"),
            "activity": workspace.get("activity"),
            "usage": workspace.get("usage"),
            "disk": {
                "generation": 1,
                "state": "READY" if workspace.get("disk_ready") else "PENDING",
                "created_at": None,
                "zone": None,
            },
            "block": workspace.get("block"),
            "staff_sessions": workspace.get("staff_sessions", []),
            "resets": {"count": 0, "last_at": None, "last_actor_role": None},
            "archive_id": None,
        }

    def _list(self, external_id: str, query: str) -> dict[str, Any]:
        self._event(external_id)
        args = parse_qs(query)
        limit = min(int(args.get("limit", ["1000"])[0]), self.page_size)
        start = int(args.get("cursor", ["0"])[0])
        ids = sorted(
            (w["external_user_id"], workspace_id)
            for workspace_id, w in self.workspaces.items()
            if w["external_id"] == external_id
        )
        page = ids[start : start + limit]
        return {
            "event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, external_id)),
            "generated_at": _now(),
            "sources": {
                "status_observed_at": self.status_observed_at,
                "usage_sampled_at": None,
                "activity_observed_at": None,
            },
            "next_cursor": str(start + limit) if start + limit < len(ids) else None,
            "workspaces": [self.row(workspace_id) for _, workspace_id in page],
        }

    def set_server(self, workspace_id: str, state: str, **extra: Any) -> None:
        """Put a workspace's server into a state, as the controller would report it."""
        self.workspaces[workspace_id]["server"] = {"state": state, "since": _now(), **extra}

    def _workspace_action(
        self,
        action: str,
        params: dict[str, str],
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[int, Any, dict[str, str]]:
        workspace_id = params["workspace_id"]
        workspace = self._owned(workspace_id, body["external_user_id"])
        if action == "launch":
            return 200, self._launch(workspace_id, workspace), {}
        if action == "stop":
            return 200, self._stop(workspace_id, workspace, body), {}
        if action == "release":
            workspace["block"] = None
            return 200, {"workspace_id": workspace_id, "block": None}, {}
        if action == "restart":
            return self._restart(workspace_id, workspace, body, headers)
        if action == "restore":
            return self._restore(workspace_id, workspace, body, headers)
        if action == "staff-sessions":
            return self._staff_session(workspace_id, workspace, body)
        session_id = params["session_id"]
        sessions = workspace.get("staff_sessions", [])
        if not any(s["session_id"] == session_id for s in sessions):
            raise ProblemError("STAFF_SESSION_NOT_FOUND", "No such staff session")
        workspace["staff_sessions"] = [s for s in sessions if s["session_id"] != session_id]
        ended = {"session_id": session_id, "ended_at": _now(), "end_cause": "END"}
        return 200, {**ended, "ended_by": body["actor"]}, {}

    def _launch(self, workspace_id: str, workspace: dict[str, Any]) -> dict[str, Any]:
        event = self.events[workspace["external_id"]]
        if event.get("cancelled_at"):
            raise ProblemError("EVENT_CANCELLED", "The event was cancelled")
        if workspace.get("block"):
            raise ProblemError("WORKSPACE_BLOCKED", "Kept closed", block=workspace["block"])
        now = datetime.now(UTC)
        if not _parse(event["starts_at"]) <= now < _parse(event["ends_at"]):
            raise ProblemError("OUTSIDE_WINDOW", "Outside the event window")
        self.set_server(workspace_id, "RUNNING")
        workspace["disk_ready"] = True
        return {
            "launch_url": "https://hub.nanocolab.test/hub/launch",
            "launch_token": uuid.uuid4().hex,
            "expires_at": _iso(now + timedelta(seconds=60)),
            "session_ends_at": event["ends_at"],
        }

    def _stop(
        self, workspace_id: str, workspace: dict[str, Any], body: dict[str, Any]
    ) -> dict[str, Any]:
        if body.get("block"):
            assert body.get("actor_role") == "STAFF" and len(body.get("reason") or "") >= 8
            workspace["block"] = workspace.get("block") or {
                "actor": body["actor"],
                "reason": body["reason"],
                "since": _now(),
            }
        ended = len(workspace.get("staff_sessions", []))
        workspace["staff_sessions"] = []
        running = (workspace.get("server") or {}).get("state") in ("RUNNING", "STARTING")
        if running:
            self.set_server(workspace_id, "STOPPED")
            workspace["last_exit"] = {"reason": "STAFF", "at": _now(), "exit_code": 0}
        return {
            "workspace_id": workspace_id,
            "server": "STOPPED" if running else "NOT_RUNNING",
            "block": workspace.get("block"),
            "sessions_revoked": 1 if body.get("block") else 0,
            "staff_sessions_ended": ended,
        }

    def _restart(
        self,
        workspace_id: str,
        workspace: dict[str, Any],
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[int, Any, dict[str, str]]:
        def check() -> None:
            if (workspace.get("server") or {}).get("state") not in ("RUNNING", "FAILED"):
                raise ProblemError("SERVER_NOT_RUNNING", "Not running", retry_after_seconds=30)

        return self._queue("RESTART", workspace_id, workspace, body, headers, check)

    def _restore(
        self,
        workspace_id: str,
        workspace: dict[str, Any],
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[int, Any, dict[str, str]]:
        event = self.events[workspace["external_id"]]

        def check() -> None:
            folders = {path.split("/", 1)[0] for path in event.get("export_paths", [])}
            if body["folder"] not in folders:
                raise ProblemError("NOT_A_TASK_FOLDER", "The folder is not a task of this event")
            if not workspace.get("disk_ready"):
                raise ProblemError("DISK_NOT_READY", "The workspace has no disk yet")
            if not _parse(event["starts_at"]) <= datetime.now(UTC) < _parse(event["ends_at"]):
                raise ProblemError("OUTSIDE_WINDOW", "Outside the event window")

        return self._queue("RESTORE", workspace_id, workspace, body, headers, check)

    def _queue(
        self,
        kind: str,
        workspace_id: str,
        workspace: dict[str, Any],
        body: dict[str, Any],
        headers: dict[str, str],
        check: Any,
    ) -> tuple[int, Any, dict[str, str]]:
        """One operation per workspace, made safe to repeat by its Idempotency-Key."""
        key = headers.get("Idempotency-Key", "")
        if not key:
            raise ProblemError("IDEMPOTENCY_KEY_MISSING", "Idempotency-Key header required")
        if not re.fullmatch(r'"[\x20-\x7e]{1,255}"', key):
            raise ProblemError("IDEMPOTENCY_KEY_INVALID", "Idempotency-Key is not an sf-string")
        fingerprint = json.dumps([workspace_id, kind, body], sort_keys=True)
        if key in self.idempotency:
            stored, answer = self.idempotency[key]
            if stored != fingerprint:
                raise ProblemError("IDEMPOTENCY_KEY_REUSED", "Key reused with another request")
            return 202, answer, {"Idempotent-Replayed": "true"}
        if workspace.get("block"):
            raise ProblemError("WORKSPACE_BLOCKED", "Kept closed", block=workspace["block"])
        operation = workspace.get("operation")
        if operation and operation["state"] in ("QUEUED", "RUNNING"):
            raise ProblemError(
                "OPERATION_IN_PROGRESS",
                "Another operation is in progress",
                operation_id=operation["operation_id"],
                kind=operation["kind"],
                retry_after_seconds=5,
            )
        check()
        workspace["operation"] = {
            "operation_id": str(uuid.uuid4()),
            "kind": kind,
            "state": "QUEUED",
            "actor_role": body["actor_role"],
            "requested_at": _now(),
            "started_at": None,
            "finished_at": None,
            "restarts": kind == "RESTART",
            "queue_position": None,
            "result": None,
            "error": None,
        }
        answer = {"workspace_id": workspace_id, "operation": workspace["operation"]}
        self.idempotency[key] = (fingerprint, answer)
        return 202, answer, {}

    def _staff_session(
        self, workspace_id: str, workspace: dict[str, Any], body: dict[str, Any]
    ) -> tuple[int, Any, dict[str, str]]:
        if workspace.get("block"):
            raise ProblemError("WORKSPACE_BLOCKED", "Kept closed", block=workspace["block"])
        if (workspace.get("server") or {}).get("state") != "RUNNING":
            raise ProblemError("SERVER_NOT_RUNNING", "Workspace is not running")
        sessions = workspace.setdefault("staff_sessions", [])
        now = datetime.now(UTC)
        expires = _iso(now + timedelta(seconds=body.get("duration_seconds", 1800)))
        staff = body["staff_external_id"]
        mine = next((s for s in sessions if s["staff_external_id"] == staff), None)
        status = 200
        if mine is None:
            limit = self.limits["staff_sessions"]["active_per_workspace_max"]
            if len(sessions) >= limit:
                raise ProblemError(
                    "STAFF_SESSION_LIMIT_REACHED",
                    "Too many staff sessions",
                    limit=limit,
                    scope="workspace",
                )
            mine = {
                "session_id": str(uuid.uuid4()),
                "staff_external_id": staff,
                "created_at": _iso(now),
                "opened_at": None,
                "expires_at": expires,
            }
            sessions.append(mine)
            status = 201
        mine["expires_at"] = expires
        return (
            status,
            {
                "session_id": mine["session_id"],
                "workspace_id": workspace_id,
                "staff_hub_username": f"lbs-{staff}.{mine['session_id'].replace('-', '')}",
                "created_at": mine["created_at"],
                "expires_at": mine["expires_at"],
                "launch_url": "https://hub.nanocolab.test/hub/launch",
                "launch_token": uuid.uuid4().hex,
                "launch_expires_at": _iso(now + timedelta(seconds=60)),
            },
            {},
        )


def install(monkeypatch: Any, tmp_path: Path) -> FakeNanoColab:
    """Point the client at a fresh fake, with a key file and a temporary upload folder."""
    fake = FakeNanoColab()
    key_file = tmp_path / "nanocolab.key"
    key_file.write_text(API_KEY + "\n", encoding="utf-8")
    monkeypatch.setattr(Config, "NANOCOLAB_API_URL", API_URL)
    monkeypatch.setattr(Config, "NANOCOLAB_API_KEY_FILE", str(key_file))
    monkeypatch.setattr(Config, "UPLOAD_FOLDER", str(tmp_path / "uploads"))

    def session() -> requests.Session:
        new = requests.Session()
        new.mount("https://", fake)
        new.mount("http://", fake)
        return new

    monkeypatch.setattr(nanocolab_client, "_new_session", session)
    # The process's session belongs to the fake of an earlier test
    monkeypatch.setattr(nanocolab_client, "_session", None)
    # A fresh nanoColab starts with a closed circuit and no cached limits or workspace lists,
    # whatever earlier tests left in Redis
    for redis in (get_coordination_client(), get_redis_client()):
        if redis is not None:
            with contextlib.suppress(Exception):
                stale = list(redis.scan_iter("nanocolab:*"))
                if stale:
                    redis.delete(*stale)
    return fake
