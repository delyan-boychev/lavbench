"""Which identity of a competitor a viewer sees: the one double-blind rule every view applies."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from utils.dates import utcnow

NAMES = "names"
ALIAS = "alias"


def is_blind(challenge: Any) -> bool:
    """A double-blind competition whose scores are not final yet."""
    return bool(challenge.double_blind) and not challenge.scores_finalized


def _started(challenge: Any, now: datetime | None) -> bool:
    return bool(challenge.start_time and (now or utcnow()) >= challenge.start_time)


def jury_sees_alias(challenge: Any, now: datetime | None = None) -> bool:
    """The jury judges a blind competition by alias from its start until the scores are final."""
    return challenge is not None and is_blind(challenge) and _started(challenge, now)


def identity_view(
    viewer_role: str,
    viewer_id: Any,
    subject: Any,
    challenge: Any,
    now: datetime | None = None,
) -> str:
    """``names`` or ``alias`` for one viewer looking at one competitor (``subject``).

    Admins and the subject see names. The jury sees names before the start and once the
    scores are final, the alias in between. Other competitors see the alias while the
    competition is double-blind and not final, and always for an anonymous competitor.
    """
    subject_id = subject.get("id") if isinstance(subject, dict) else getattr(subject, "id", None)
    if viewer_role == "admin" or (viewer_id is not None and str(viewer_id) == str(subject_id)):
        return NAMES
    if challenge is None:
        return NAMES
    if viewer_role == "jury":
        return ALIAS if jury_sees_alias(challenge, now) else NAMES
    anonymous = subject.get("is_anonymous") if isinstance(subject, dict) else subject.is_anonymous
    return ALIAS if is_blind(challenge) or anonymous else NAMES


def shows_alias(viewer_role: str, challenge: Any, now: datetime | None = None) -> bool:
    """Whether names come with the alias: not for the jury before a blind competition starts,
    so the alias it judges later cannot be matched to the names it saw."""
    if viewer_role != "jury" or challenge is None:
        return True
    return not is_blind(challenge) or _started(challenge, now)


def shows_id(viewer_role: str, mode: str) -> bool:
    """The jury's alias views carry no user id, which would link the alias to the names."""
    return not (viewer_role == "jury" and mode == ALIAS)


def resolve_competitor(
    viewer_role: str, challenge: Any, key: Any, now: datetime | None = None
) -> Any:
    """The competitor of ``challenge`` a viewer means by ``key``: the alias while the jury
    judges by alias, the user id otherwise; None when there is no such competitor."""
    from models import User

    if challenge is None or key in (None, ""):
        return None
    query = User.query.filter_by(role="competitor", challenge_id=challenge.id)
    if viewer_role == "jury" and jury_sees_alias(challenge, now):
        return query.filter_by(alias_id=str(key)).first()
    try:
        return query.filter_by(id=uuid.UUID(str(key))).first()
    except ValueError:
        return None
