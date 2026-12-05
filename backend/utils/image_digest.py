"""The one form of environment image reference a run accepts: pinned by digest."""

from __future__ import annotations

import re
from typing import Any, TypeGuard

# <registry>/<repository>@sha256:<64 hex>: a digest names one image, so no tag can move it.
# At most 473 characters, so it fits the stored column
DIGEST_REFERENCE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,400}@sha256:[0-9a-f]{64}$")


def pins_a_digest(reference: Any) -> TypeGuard[str]:
    """The image reference names one image by its digest."""
    return isinstance(reference, str) and bool(DIGEST_REFERENCE.fullmatch(reference))
