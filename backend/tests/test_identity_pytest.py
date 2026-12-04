"""Tests for the one rule that decides whose identity a viewer sees."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from models import Submission
from utils.auth_utils import generate_token
from utils.dates import utcnow
from utils.identity import (
    ALIAS,
    NAMES,
    identity_view,
    jury_sees_alias,
    resolve_competitor,
    shows_alias,
)

NOW = utcnow()


def _challenge(started=True, blind=True, final=False):
    start = NOW - timedelta(hours=1) if started else NOW + timedelta(hours=1)
    return SimpleNamespace(start_time=start, double_blind=blind, scores_finalized=final)


SUBJECT = {"id": "student", "is_anonymous": False}
ANONYMOUS = {"id": "student", "is_anonymous": True}


@pytest.mark.parametrize(
    ("viewer", "viewer_id", "subject", "challenge", "expected"),
    [
        ("admin", None, SUBJECT, _challenge(), NAMES),
        ("competitor", "student", SUBJECT, _challenge(), NAMES),
        ("jury", None, SUBJECT, _challenge(started=False), NAMES),
        ("jury", None, SUBJECT, _challenge(), ALIAS),
        ("jury", None, SUBJECT, _challenge(final=True), NAMES),
        ("jury", None, SUBJECT, _challenge(blind=False), NAMES),
        ("competitor", "other", SUBJECT, _challenge(), ALIAS),
        ("competitor", "other", SUBJECT, _challenge(started=False), ALIAS),
        ("competitor", "other", SUBJECT, _challenge(final=True), NAMES),
        ("competitor", "other", ANONYMOUS, _challenge(final=True), ALIAS),
        ("competitor", "other", ANONYMOUS, _challenge(blind=False), ALIAS),
    ],
)
def test_identity_view(viewer, viewer_id, subject, challenge, expected):
    assert identity_view(viewer, viewer_id, subject, challenge, NOW) == expected


def test_jury_gets_no_alias_before_a_blind_start():
    assert not shows_alias("jury", _challenge(started=False), NOW)
    assert shows_alias("jury", _challenge(), NOW)
    assert shows_alias("jury", _challenge(started=False, blind=False), NOW)
    assert shows_alias("admin", _challenge(started=False), NOW)


def test_jury_sees_alias_only_between_start_and_final():
    assert not jury_sees_alias(_challenge(started=False), NOW)
    assert jury_sees_alias(_challenge(), NOW)
    assert not jury_sees_alias(_challenge(final=True), NOW)
    assert not jury_sees_alias(None, NOW)


def test_resolve_competitor_takes_the_key_the_viewer_sees(
    db_session, sample_challenge, sample_competitor
):
    alias, user_id = sample_competitor.alias_id, str(sample_competitor.id)

    assert str(resolve_competitor("jury", sample_challenge, alias).id) == user_id
    assert resolve_competitor("jury", sample_challenge, user_id) is None
    assert str(resolve_competitor("admin", sample_challenge, user_id).id) == user_id
    assert resolve_competitor("admin", sample_challenge, alias) is None
    assert resolve_competitor("admin", sample_challenge, "not-a-uuid") is None
    assert resolve_competitor("admin", None, user_id) is None


def test_queue_hides_the_id_from_the_jury_judging_by_alias(
    client, db_session, sample_challenge, sample_task, sample_competitor, tokens, create_user
):
    db_session.add(
        Submission(
            challenge_id=sample_challenge.id,
            task_id=sample_task.id,
            user_id=sample_competitor.id,
            status="queued",
        )
    )
    jury = create_user(username="queue_jury", role="jury", jury_challenges=[sample_challenge])
    db_session.commit()

    def queue(token):
        res = client.get(
            "/api/admin/submissions/queue", headers={"Authorization": f"Bearer {token}"}
        )
        assert res.status_code == 200
        return res.get_json()["items"][0]

    jury_item = queue(generate_token(jury.id, "jury"))
    assert jury_item["user_id"] is None
    assert jury_item["user_alias"] == sample_competitor.alias_id
    admin_item = queue(tokens.admin)
    assert admin_item["user_id"] == str(sample_competitor.id)
