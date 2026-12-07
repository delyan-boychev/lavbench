"""Tests for the leaderboard served as cached bytes per version and audience."""

import threading
from unittest.mock import patch

import pytest

from models import JuryChallenge, Submission
from services import leaderboard_service
from services.leaderboard_service import (
    PageRequest,
    leaderboard_audience,
    leaderboard_page,
    rebuild_leaderboard,
)
from services.scoring import settle_ended
from utils.auth_utils import generate_token
from utils.cache_utils import (
    get_coordination_client,
    get_dirty_leaderboard_versions,
    invalidate_leaderboard_cache,
    leaderboard_version,
)
from utils.dates import utcnow


@pytest.fixture
def board(db_session, redis_flush, sample_challenge, sample_task, tokens, create_user):
    """A running double-blind competition with two scored competitors and a jury member."""
    from models import User

    competitors = User.query.filter_by(role="competitor", challenge_id=sample_challenge.id).all()
    for i, user in enumerate(competitors):
        db_session.add(
            Submission(
                challenge_id=sample_challenge.id,
                task_id=sample_task.id,
                user_id=user.id,
                status="completed",
                public_score=0.5 + i / 10,
                private_score=0.4 + i / 10,
                execution_time_ms=100,
                code_cells="[]",
                created_at=utcnow(),
            )
        )
    jury = create_user(username="cache_jury", role="jury", jury_challenges=[sample_challenge])
    db_session.commit()
    assert JuryChallenge.query.filter_by(jury_id=jury.id).count() == 1
    return {
        "challenge": sample_challenge,
        "competitor": tokens.competitor,
        "other": tokens.other,
        "admin": tokens.admin,
        "jury": generate_token(jury.id, "jury"),
    }


def _get(client, board, who, etag=None):
    headers = {"Authorization": f"Bearer {board[who]}"}
    if etag:
        headers["If-None-Match"] = etag
    return client.get(f"/api/challenges/{board['challenge'].id}/leaderboard", headers=headers)


def test_competitors_share_the_body_but_their_own_row(client, board):
    first = _get(client, board, "competitor")
    second = _get(client, board, "other")

    assert first.status_code == second.status_code == 200
    one, other = first.get_json(), second.get_json()
    assert one.pop("own_row") != other.pop("own_row")
    assert one == other
    assert first.headers["Cache-Control"] == "private, no-cache"


def test_competitor_body_carries_no_run_ids_times_or_names(client, board):
    body = _get(client, board, "competitor").get_json()
    rows = [*body["items"], body["own_row"]["entry"]]

    assert rows
    for row in rows:
        assert "total_execution_time_ms" not in row
        assert "earliest_submission_time" not in row
        assert set(row["user"]) <= {"id", "alias_id", "is_anonymous", "manual_points"}
        for score in row["task_scores"].values():
            assert set(score) <= {"public_score", "private_score"}


def test_staff_audiences_get_their_own_bodies(client, board):
    competitor = _get(client, board, "competitor")
    jury = _get(client, board, "jury")
    admin = _get(client, board, "admin")

    assert len({competitor.headers["ETag"], jury.headers["ETag"], admin.headers["ETag"]}) == 3
    # The jury judges a blind competition by alias, without the ids that would name it
    assert all(row["user"].get("id") is None for row in jury.get_json()["items"])
    assert all(row["user"]["id"] for row in admin.get_json()["items"])


def test_unchanged_version_answers_304(client, board):
    first = _get(client, board, "competitor")

    again = _get(client, board, "competitor", etag=first.headers["ETag"])

    assert again.status_code == 304
    assert again.data == b""
    assert again.headers["ETag"] == first.headers["ETag"]


def test_rebuild_bumps_the_version_and_serves_new_bytes(client, board):
    first = _get(client, board, "competitor")
    version = leaderboard_version(board["challenge"].id)

    invalidate_leaderboard_cache(board["challenge"].id, delete_only=True)
    again = _get(client, board, "competitor", etag=first.headers["ETag"])

    assert leaderboard_version(board["challenge"].id) == version + 1
    assert again.status_code == 200
    assert again.headers["ETag"] != first.headers["ETag"]
    assert again.get_json()["version"] == version + 1


def test_scores_move_no_version_until_the_rebuild(client, board):
    challenge_id = board["challenge"].id
    first = _get(client, board, "competitor")
    version = leaderboard_version(challenge_id)
    scored = Submission.query.filter_by(challenge_id=challenge_id).all()

    # A deadline burst: every settled score only marks the board dirty
    real = leaderboard_service.build_board
    with patch.object(leaderboard_service, "build_board", wraps=real) as build:
        for _ in range(50):
            for submission in scored:
                settle_ended(submission)
        again = _get(client, board, "competitor", etag=first.headers["ETag"])
    assert leaderboard_version(challenge_id) == version
    assert again.status_code == 304
    build.assert_not_called()
    assert str(challenge_id) in get_dirty_leaderboard_versions(get_coordination_client())

    # The beat's rebuild moves the version once, so readers build the new board once
    assert rebuild_leaderboard(challenge_id)
    assert leaderboard_version(challenge_id) == version + 1
    assert _get(client, board, "competitor", etag=first.headers["ETag"]).status_code == 200


def test_cached_bytes_are_served_without_a_rebuild(client, board):
    _get(client, board, "competitor")

    with patch.object(leaderboard_service, "build_board") as build:
        again = _get(client, board, "other")

    assert again.status_code == 200
    build.assert_not_called()


def test_concurrent_misses_build_the_board_once(app, board):
    challenge = board["challenge"]
    audience = leaderboard_audience("competitor", challenge)
    version = leaderboard_version(challenge.id)
    real = leaderboard_service.build_board
    calls = []
    start = threading.Barrier(5)
    bodies = []

    def slow_build(*args):
        calls.append(1)
        threading.Event().wait(0.3)
        return real(*args)

    def fetch():
        with app.app_context():
            start.wait()
            request = PageRequest(view="", page=1, per_page=100, viewer_id=None)
            bodies.append(leaderboard_page(challenge, version, audience, request))

    with patch.object(leaderboard_service, "build_board", side_effect=slow_build):
        threads = [threading.Thread(target=fetch) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert len(calls) == 1
    assert len(set(bodies)) == 1


def test_every_visibility_input_changes_the_audience(db_session, board):
    challenge = board["challenge"]
    keys = {leaderboard_audience("competitor", challenge).key}

    challenge.double_blind = False
    db_session.commit()
    keys.add(leaderboard_audience("competitor", challenge).key)

    challenge.scores_finalized = True
    challenge.reveal_results = False
    db_session.commit()
    keys.add(leaderboard_audience("competitor", challenge).key)

    challenge.reveal_results = True
    db_session.commit()
    keys.add(leaderboard_audience("competitor", challenge).key)

    assert len(keys) == 4


def test_reveal_switches_competitors_to_ranking_by_points(db_session, board):
    challenge = board["challenge"]
    assert not leaderboard_audience("competitor", challenge).by_points

    challenge.scores_finalized = True
    challenge.reveal_results = False
    db_session.commit()
    assert not leaderboard_audience("competitor", challenge).by_points
    assert leaderboard_audience("jury", challenge).by_points

    challenge.reveal_results = True
    db_session.commit()
    assert leaderboard_audience("competitor", challenge).by_points


def test_a_final_stage_is_part_of_the_staff_audience(db_session, board, sample_stage):
    before = leaderboard_audience("admin", board["challenge"])

    sample_stage.is_finalized = True
    db_session.commit()
    after = leaderboard_audience("admin", board["challenge"])

    assert after.points_stage_ids == (str(sample_stage.id),)
    assert after.key != before.key


def _add_scored_competitors(db_session, challenge, task, create_user, count):
    for i in range(count):
        user = create_user(username=f"extra_{i}", challenge_id=challenge.id)
        db_session.add(
            Submission(
                challenge_id=challenge.id,
                task_id=task.id,
                user_id=user.id,
                status="completed",
                public_score=0.1 * i,
                private_score=0.1 * i,
                code_cells="[]",
            )
        )
    db_session.commit()


@pytest.mark.parametrize("cold", [False, True])
def test_query_count_does_not_grow_with_competitors(
    client, db_session, board, sample_task, create_user, count_queries, cold
):
    def queries():
        if cold:
            invalidate_leaderboard_cache(board["challenge"].id, delete_only=True)
        else:
            _get(client, board, "competitor")
        db_session.expire_all()
        with count_queries() as statements:
            assert _get(client, board, "competitor").status_code == 200
        return len(statements)

    before = queries()
    # A cold build reads every task's environment once, for its submit paths
    assert before <= (14 if cold else 6)
    _add_scored_competitors(db_session, board["challenge"], sample_task, create_user, 6)
    assert queries() == before
