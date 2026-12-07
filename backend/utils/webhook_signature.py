"""Standard Webhooks v1 signatures: HMAC-SHA256 over id.timestamp.body, without a library."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
from collections.abc import Mapping

logger = logging.getLogger(__name__)

# The reference library's and Stripe's window; the spec itself sets no number
TOLERANCE_SECONDS = 300
SECRET_PREFIX = "whsec_"  # noqa: S105


def read_secrets(path: str) -> list[str]:
    """The secrets in the file, one per line; a line that is not a whsec_ secret is skipped."""
    try:
        with open(path, encoding="utf-8") as handle:
            lines = [line.strip() for line in handle if line.strip()]
    except OSError:
        logger.error("Cannot read NANOCOLAB_WEBHOOK_SECRET_FILE")
        return []
    secrets = []
    for line in lines:
        try:
            valid = line.startswith(SECRET_PREFIX) and bool(
                base64.b64decode(line.removeprefix(SECRET_PREFIX), validate=True)
            )
        except binascii.Error:
            valid = False
        if valid:
            secrets.append(line)
        else:
            logger.error("Skipped a NANOCOLAB_WEBHOOK_SECRET_FILE line that is not a whsec_ secret")
    return secrets


def signature(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    """The v1 signature of one message, as it appears in the webhook-signature header."""
    key = base64.b64decode(secret.removeprefix(SECRET_PREFIX))
    signed = f"{msg_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def verified(secrets: list[str], headers: Mapping[str, str], body: bytes, now: float) -> bool:
    """Whether any v1 signature matches any secret (two during a rotation) within the window."""
    msg_id = headers.get("webhook-id", "")
    timestamp = headers.get("webhook-timestamp", "")
    fresh = timestamp.isascii() and timestamp.isdigit()
    if not msg_id or not fresh or abs(now - int(timestamp)) > TOLERANCE_SECONDS:
        return False
    offered = headers.get("webhook-signature", "").split()
    expected = [signature(secret, msg_id, timestamp, body) for secret in secrets]
    # Every pair is compared, so the time taken never shows which one matched
    matches = [hmac.compare_digest(mine, theirs) for mine in expected for theirs in offered]
    return any(matches)
