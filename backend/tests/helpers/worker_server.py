"""Serve a worker's HTTP calls from the app's test client, so runs go through the worker routes."""

from __future__ import annotations

import base64
import json
from typing import Any

import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from utils.metadata import build_submission_metadata

WORKER_ID = "test-worker"
SERVER_URL = "http://server"


class _Answer:
    """The parts of ``requests.Response`` the worker reads."""

    def __init__(self, response: Any) -> None:
        self.status_code = response.status_code
        self.headers = dict(response.headers)
        self.content = response.data
        self.text = response.get_data(as_text=True)
        self.ok = self.status_code < 400

    def json(self) -> Any:
        return json.loads(self.content)

    def iter_content(self, chunk_size: int = 1) -> Any:
        return iter([self.content])

    def close(self) -> None:
        return None


def register_worker(monkeypatch: Any) -> str:
    """Give this process a worker identity the server trusts, and return its id."""
    key = Ed25519PrivateKey.generate()
    private = base64.urlsafe_b64encode(key.private_bytes_raw()).decode()
    public = base64.urlsafe_b64encode(key.public_key().public_bytes_raw()).decode()
    monkeypatch.setenv("WORKER_ID", WORKER_ID)
    monkeypatch.setenv("WORKER_PRIVATE_KEY", private)
    monkeypatch.setenv("WORKER_PUBLIC_KEYS_JSON", json.dumps({WORKER_ID: public}))
    monkeypatch.setenv("WORKER_CAPABILITY_SECRET", "test-worker-capability-secret")
    return WORKER_ID


class WorkerServer:
    """One registered worker whose requests reach the app in process."""

    def __init__(self, app: Any, monkeypatch: Any) -> None:
        register_worker(monkeypatch)
        monkeypatch.setattr(requests, "get", self.get)
        monkeypatch.setattr(requests, "post", self.post)
        self.client = app.test_client()

    def _send(self, method: str, url: str, headers: dict[str, str] | None, **body: Any) -> _Answer:
        path = url.split("://", 1)[-1]
        path = path[path.index("/") :]
        sent = {k: v for k, v in (headers or {}).items() if k.lower() != "content-length"}
        data = body.get("data")
        if hasattr(data, "read"):
            data = data.read()
        answer = self.client.open(
            path, method=method, headers=sent, json=body.get("json"), data=data
        )
        return _Answer(answer)

    def get(self, url: str, headers: dict[str, str] | None = None, **_: Any) -> _Answer:
        return self._send("GET", url, headers)

    def post(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: Any = None,
        **_: Any,
    ) -> _Answer:
        return self._send("POST", url, headers, json=json, data=data)

    @staticmethod
    def metadata(submission: Any, execution: Any = None) -> dict[str, Any]:
        """What dispatch sends for *submission*, with its time limit recorded on the row."""
        task = submission.task
        files = json.loads(task.files) if task.files else []
        return build_submission_metadata(
            task, submission.challenge, submission, files, execution, main_server_url=SERVER_URL
        )
