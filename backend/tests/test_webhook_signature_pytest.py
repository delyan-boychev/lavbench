"""Tests for the Standard Webhooks v1 check, against the spec's published test vector."""

import pytest

from utils import webhook_signature
from utils.webhook_signature import TOLERANCE_SECONDS, read_secrets, signature, verified

# The test vector of the Standard Webhooks spec and its reference libraries
SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
MSG_ID = "msg_p5jXN8AQM9LWM0D4loKWxJek"
TIMESTAMP = 1614265330
BODY = b'{"test": 2432232314}'
EXPECTED = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
OTHER = "whsec_" + "QUJDREVGR0hJSktMTU5PUFFSU1RVVldY"


def _headers(signed: str = EXPECTED, timestamp: int = TIMESTAMP) -> dict[str, str]:
    return {"webhook-id": MSG_ID, "webhook-timestamp": str(timestamp), "webhook-signature": signed}


def test_the_published_vector_signs_and_verifies():
    assert signature(SECRET, MSG_ID, str(TIMESTAMP), BODY) == EXPECTED
    assert verified([SECRET], _headers(), BODY, TIMESTAMP)


@pytest.mark.parametrize("skew", [TOLERANCE_SECONDS + 1, -TOLERANCE_SECONDS - 1])
def test_a_stale_or_future_timestamp_is_refused(skew):
    assert verified([SECRET], _headers(), BODY, TIMESTAMP + TOLERANCE_SECONDS)
    assert not verified([SECRET], _headers(), BODY, TIMESTAMP + skew)


def test_a_wrong_secret_or_a_changed_body_is_refused():
    assert not verified([OTHER], _headers(), BODY, TIMESTAMP)
    assert not verified([SECRET], _headers(), BODY + b" ", TIMESTAMP)


def test_either_secret_verifies_during_a_rotation():
    assert verified([OTHER, SECRET], _headers(), BODY, TIMESTAMP)
    # Any one listed signature is enough, since nanoColab may sign with both secrets
    both = f"v1,{'A' * 44} {EXPECTED}"
    assert verified([SECRET], _headers(both), BODY, TIMESTAMP)


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_a_missing_header_is_refused(missing):
    headers = _headers()
    del headers[missing]
    assert not verified([SECRET], headers, BODY, TIMESTAMP)


@pytest.mark.parametrize(
    "timestamp", ["soon", "\uff11\uff16\uff11\uff14", "-1614265330", "1" * 5000]
)
def test_a_timestamp_that_is_not_ascii_seconds_is_refused(timestamp):
    headers = {**_headers(), "webhook-timestamp": timestamp}
    assert not verified([SECRET], headers, BODY, TIMESTAMP)


def test_the_secret_file_holds_one_secret_per_line(tmp_path):
    path = tmp_path / "secret"
    path.write_text(f"{SECRET}\n\nnot-a-secret\nwhsec_!!!\n{OTHER}\n")
    assert read_secrets(str(path)) == [SECRET, OTHER]
    assert read_secrets(str(tmp_path / "missing")) == []


def test_a_broken_secret_file_is_logged_once_a_minute(tmp_path, monkeypatch, caplog):
    monkeypatch.setitem(webhook_signature._last_logged, "at", -float("inf"))
    for _ in range(3):
        assert read_secrets(str(tmp_path / "missing")) == []
    assert len(caplog.records) == 1
