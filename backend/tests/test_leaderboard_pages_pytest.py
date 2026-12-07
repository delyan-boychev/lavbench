"""Tests for the paged leaderboard: global ranks, views, the own row and the shared board."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from models import JuryChallenge, Stage, Submission, Task
from schemas.responses import LeaderboardResponse
from services import leaderboard_service
from services.leaderboard_service import LEADERBOARD_MAX_PER_PAGE, LEADERBOARD_PER_PAGE
from utils.auth_utils import generate_token
from utils.cache_utils import get_redis_client
from utils.dates import utcnow

# Alias and public score of each competitor; C, D and E tie, and so do F and G
SCORES = [
    ("A", 0.9),
    ("B", 0.8),
    ("E", 0.7),
    ("C", 0.7),
    ("D", 0.7),
    ("G", 0.5),
    ("F", 0.5),
]


@pytest.fixture
def board(db_session, redis_flush, sample_challenge, create_user):
    """A running double-blind competition: one stage, two tasks and seven scored competitors."""
    stage = Stage(
        title="Stage",
        challenge_id=sample_challenge.id,
        stage_number=1,
        start_time=utcnow() - timedelta(hours=2),
        end_time=utcnow() + timedelta(hours=2),
    )
    db_session.add(stage)
    db_session.flush()
    tasks = [
        Task(title=title, challenge_id=sample_challenge.id, stage_id=stage.id, files="[]")
        for title in ("First", "Second")
    ]
    db_session.add_all(tasks)
    db_session.flush()
    users = {}
    for alias, score in SCORES:
        user = create_user(
            username=f"page_{alias}", alias_id=alias, challenge_id=sample_challenge.id
        )
        users[alias] = user
        db_session.add(_run(sample_challenge, tasks[0], user, score, private=score / 2))
    # Only the last two score on the second task, so its view differs from the general one
    for alias in ("G", "F"):
        db_session.add(_run(sample_challenge, tasks[1], users[alias], 0.05, private=0.1))
    jury = create_user(username="page_jury", role="jury", jury_challenges=[sample_challenge])
    admin = create_user(username="page_admin", role="admin")
    db_session.commit()
    assert JuryChallenge.query.filter_by(jury_id=jury.id).count() == 1
    tokens = {alias: generate_token(user.id, "competitor") for alias, user in users.items()}
    tokens["jury"] = generate_token(jury.id, "jury")
    tokens["admin"] = generate_token(admin.id, "admin")
    return {
        "challenge": sample_challenge,
        "stage": stage,
        "tasks": tasks,
        "users": users,
        "tokens": tokens,
    }


def _run(challenge, task, user, score, private):
    return Submission(
        challenge_id=challenge.id,
        task_id=task.id,
        user_id=user.id,
        status="completed",
        public_score=score,
        private_score=private,
        execution_time_ms=100,
        code_cells="[]",
        created_at=utcnow(),
    )


def _get(client, board, who, **params):
    query = "&".join(f"{key}={value}" for key, value in params.items())
    return client.get(
        f"/api/challenges/{board['challenge'].id}/leaderboard?{query}",
        headers={"Authorization": f"Bearer {board['tokens'][who]}"},
    )


def _page(client, board, who, **params):
    res = _get(client, board, who, **params)
    assert res.status_code == 200
    # The body is joined from stored bytes, so check it still matches the documented model
    LeaderboardResponse.model_validate_json(res.data)
    return res.get_json()


def _aliases(body):
    return [row["user"]["alias_id"] for row in body["items"]]


def _all_pages(client, board, who, per_page, **params):
    first = _page(client, board, who, per_page=per_page, **params)
    pages = [first] + [
        _page(client, board, who, per_page=per_page, page=n, **params)
        for n in range(2, first["pages"] + 1)
    ]
    return [row for body in pages for row in body["items"]]


# ── Pages ──


def test_pages_split_the_ranking_at_their_boundaries(client, board):
    first = _page(client, board, "admin", per_page=3)
    last = _page(client, board, "admin", per_page=3, page=3)
    past = _page(client, board, "admin", per_page=3, page=4)

    assert (first["total"], first["pages"], first["page"], first["per_page"]) == (7, 3, 1, 3)
    assert _aliases(first) == ["A", "B", "C"]
    assert _aliases(last) == ["G"]
    assert (past["items"], past["page"], past["total"]) == ([], 4, 7)
    assert first["participants"] == 7


def test_page_and_size_out_of_range_fall_back_to_the_bounds(client, board):
    assert _page(client, board, "admin", page=0)["page"] == 1
    assert _page(client, board, "admin", per_page=0)["per_page"] == LEADERBOARD_PER_PAGE
    assert _page(client, board, "admin", per_page=10_000)["per_page"] == LEADERBOARD_MAX_PER_PAGE
    assert _page(client, board, "admin")["per_page"] == LEADERBOARD_PER_PAGE == 100


def test_ranks_are_global_and_ties_share_a_rank_across_a_page_edge(client, board):
    rows = _all_pages(client, board, "admin", per_page=2)

    # The tie of C, D and E spans pages 2 and 3, and F and G span pages 3 and 4
    assert [(row["user"]["alias_id"], row["rank"]) for row in rows] == [
        ("A", 1),
        ("B", 2),
        ("C", 3),
        ("D", 3),
        ("E", 3),
        ("F", 6),
        ("G", 6),
    ]
    whole = _page(client, board, "admin", per_page=LEADERBOARD_MAX_PER_PAGE)["items"]
    assert rows == whole


def test_every_view_pages_by_its_own_ranks(client, board):
    first, second = (str(task.id) for task in board["tasks"])
    stage = str(board["stage"].id)

    second_view = _all_pages(client, board, "admin", per_page=2, view=second)
    stage_view = _all_pages(client, board, "admin", per_page=2, view=stage)
    first_view = _all_pages(client, board, "admin", per_page=2, view=first)

    # Ranked rows first, the unranked after them by name
    assert [r["user"]["alias_id"] for r in second_view] == ["F", "G", "A", "B", "C", "D", "E"]
    assert [r["task_ranks"][second] for r in second_view] == [1, 1, None, None, None, None, None]
    assert [r["stage_ranks"][stage] for r in stage_view] == [1, 2, 3, 3, 3, 6, 6]
    assert [r["task_ranks"][first] for r in first_view] == [1, 2, 3, 3, 3, 6, 6]


def test_ties_on_stage_and_task_views_list_by_name(client, board, db_session):
    """E leads C and D overall through a task of another stage, but ties them on the first
    stage and its task, where the tie lists by the shown name like the general ranking."""
    other = Stage(
        title="Other stage",
        challenge_id=board["challenge"].id,
        stage_number=2,
        start_time=board["stage"].start_time,
        end_time=board["stage"].end_time,
    )
    db_session.add(other)
    db_session.flush()
    third = Task(title="Third", challenge_id=board["challenge"].id, stage_id=other.id, files="[]")
    db_session.add(third)
    db_session.flush()
    db_session.add(_run(board["challenge"], third, board["users"]["E"], 0.01, private=0.01))
    db_session.commit()
    first = str(board["tasks"][0].id)
    stage = str(board["stage"].id)

    overall = _all_pages(client, board, "admin", per_page=2)
    stage_view = _all_pages(client, board, "admin", per_page=2, view=stage)
    task_view = _all_pages(client, board, "admin", per_page=2, view=first)

    assert [r["user"]["alias_id"] for r in overall][:5] == ["A", "B", "E", "C", "D"]
    for rows in (stage_view, task_view):
        assert [r["user"]["alias_id"] for r in rows] == ["A", "B", "C", "D", "E", "F", "G"]
    assert [r["stage_ranks"][stage] for r in stage_view] == [1, 2, 3, 3, 3, 6, 6]
    assert [r["task_ranks"][first] for r in task_view] == [1, 2, 3, 3, 3, 6, 6]


def test_an_unknown_view_is_not_found(client, board):
    res = _get(client, board, "admin", view="no-such-view")

    assert res.status_code == 404
    assert res.get_json()["code"] == "ERR_NOT_FOUND"


# ── The competitor's own row ──


def test_competitor_gets_their_own_row_from_another_page(client, board):
    body = _page(client, board, "G", per_page=2)

    own = body["own_row"]
    assert own["entry"]["user"]["alias_id"] == board["users"]["G"].alias_id
    # Competitors never get user ids, which would order the rows by registration
    assert "id" not in own["entry"]["user"]
    assert (own["rank"], own["page"]) == (6, 4)
    assert "G" not in _aliases(body)


def test_a_competitor_registered_after_a_build_gets_their_own_row_at_once(client, board):
    """Registration drops the cached rows, so the new competitor is listed without waiting
    for the beat rebuild."""
    _page(client, board, "admin")
    _page(client, board, "A")
    res = client.post(
        "/api/admin/register-competitor",
        headers={"Authorization": f"Bearer {board['tokens']['admin']}"},
        json={
            "name": "Nova",
            "middle_name": "M",
            "surname": "Late",
            "birth_date": "2008-05-14",
            "grade": "10",
            "school": "School",
            "city": "City",
            "challenge_id": board["challenge"].id,
        },
    )
    assert res.status_code == 201, res.get_json()
    user_id = res.get_json()["user"]["id"]
    board["tokens"]["late"] = generate_token(user_id, "competitor")

    body = _page(client, board, "late", per_page=2)

    assert body["total"] == 8
    assert body["own_row"]["entry"]["user"]["alias_id"] == res.get_json()["user"]["alias_id"]
    assert (body["own_row"]["rank"], body["own_row"]["page"]) == (None, 4)


def test_own_row_follows_the_view(client, board):
    second = str(board["tasks"][1].id)

    own = _page(client, board, "G", per_page=2, view=second)["own_row"]

    assert (own["rank"], own["page"]) == (1, 1)


def test_jumping_to_the_own_page_lists_the_own_row(client, board):
    own = _page(client, board, "D", per_page=2)["own_row"]

    body = _page(client, board, "D", per_page=2, page=own["page"])

    assert "D" in _aliases(body)
    assert body["own_row"] == own


def test_own_row_is_the_only_per_student_part(client, board):
    first = _get(client, board, "A", per_page=2)
    second = _get(client, board, "B", per_page=2)

    one, other = first.get_json(), second.get_json()
    assert one.pop("own_row") != other.pop("own_row")
    assert one == other
    # The ETag names the student, so a shared browser never revalidates another's own row
    assert first.headers["ETag"] != second.headers["ETag"]


@pytest.mark.parametrize("who", ["jury", "admin"])
def test_staff_page_without_an_own_row(client, board, who):
    body = _page(client, board, who, per_page=3, page=2)

    assert "own_row" not in body
    assert [row["rank"] for row in body["items"]] == [3, 3, 6]


def test_the_blind_jury_pages_by_alias_without_ids(client, board):
    rows = _all_pages(client, board, "jury", per_page=3)

    assert len(rows) == 7
    assert all(row["user"].get("id") is None for row in rows)


# ── Score visibility ──


def test_competitors_and_the_jury_get_no_private_scores_before_the_results(client, board):
    for who in ("A", "jury"):
        body = _page(client, board, who, per_page=2, page=2)
        rows = [*body["items"], *([body["own_row"]["entry"]] if "own_row" in body else [])]
        assert body["has_private_scores"] is False
        assert all(row["private_score"] is None for row in rows)
        assert all(
            score["private_score"] is None for row in rows for score in row["task_scores"].values()
        )


def test_admins_get_private_scores_on_every_page(client, board):
    body = _page(client, board, "admin", per_page=2, page=4)

    assert body["has_private_scores"] is True
    assert body["items"][0]["private_score"] == pytest.approx(0.25 + 0.1)


def test_revealed_results_show_competitors_private_scores_and_points(client, board, db_session):
    board["challenge"].scores_finalized = True
    board["challenge"].reveal_results = True
    board["users"]["F"].manual_points = {str(board["tasks"][0].id): 40}
    db_session.commit()

    body = _page(client, board, "G", per_page=2)

    assert (body["has_private_scores"], body["has_points"]) == (True, True)
    assert body["items"][0]["user"]["alias_id"] == "F"
    assert body["own_row"]["entry"]["private_score"] is not None


# ── View sums and staff flags ──


def _other_stage_task(board, db_session):
    other = Stage(
        title="Other stage",
        challenge_id=board["challenge"].id,
        stage_number=2,
        start_time=board["stage"].start_time,
        end_time=board["stage"].end_time,
    )
    db_session.add(other)
    db_session.flush()
    task = Task(title="Third", challenge_id=board["challenge"].id, stage_id=other.id, files="[]")
    db_session.add(task)
    db_session.flush()
    return task


def test_stage_rows_carry_the_stage_sums(client, board, db_session):
    third = _other_stage_task(board, db_session)
    db_session.add(_run(board["challenge"], third, board["users"]["G"], 0.3, private=0.2))
    first, second = (str(task.id) for task in board["tasks"])
    board["users"]["G"].manual_points = {first: 10, second: 5, str(third.id): 7}
    db_session.commit()
    stage = str(board["stage"].id)

    rows = _all_pages(client, board, "admin", per_page=10, view=stage)

    g = next(row for row in rows if row["user"]["alias_id"] == "G")
    sums = g["stage_scores"][stage]
    assert sums["public_score"] == pytest.approx(0.5 + 0.05)
    assert sums["private_score"] == pytest.approx(0.25 + 0.1)
    assert sums["total_points"] == 15
    assert g["total_points"] == 22


def test_a_summed_view_shows_points_only_when_someone_holds_some_there(client, board, db_session):
    third = _other_stage_task(board, db_session)
    board["users"]["G"].manual_points = {str(third.id): 7}
    db_session.commit()

    overall = _page(client, board, "admin", per_page=2)
    stage = _page(client, board, "admin", per_page=2, view=str(board["stage"].id))

    assert overall["has_points"] is True
    assert stage["has_points"] is False


def test_a_task_view_shows_points_to_whoever_may_see_them(client, board):
    task = str(board["tasks"][0].id)

    assert _page(client, board, "admin", per_page=2, view=task)["has_points"] is True
    assert _page(client, board, "jury", per_page=2, view=task)["has_points"] is True
    assert _page(client, board, "A", per_page=2, view=task)["has_points"] is False


def test_staff_learn_which_points_may_change_and_when_a_reason_is_needed(client, board, db_session):
    task_ids = sorted(str(task.id) for task in board["tasks"])
    body = _page(client, board, "jury", per_page=2)
    assert sorted(body["editable_task_ids"]) == task_ids
    assert body["points_reason_required"] is False

    # A revealed stage locks its tasks; a finalised competition asks for a reason
    board["stage"].is_finalized = True
    board["stage"].reveal_results = True
    board["challenge"].scores_finalized = True
    board["challenge"].reveal_results = False
    db_session.commit()

    body = _page(client, board, "admin", per_page=2)
    assert body["editable_task_ids"] == []
    assert body["points_reason_required"] is True
    competitor = _page(client, board, "A", per_page=2)
    assert "editable_task_ids" not in competitor
    assert "points_reason_required" not in competitor


# ── One board per audience ──


def test_pages_and_views_of_one_audience_come_from_one_build(client, board):
    real = leaderboard_service.build_board
    with patch.object(leaderboard_service, "build_board", side_effect=real) as build:
        for who, params in (
            ("A", {}),
            ("B", {"page": 2, "per_page": 2}),
            ("G", {"view": str(board["tasks"][1].id)}),
            ("C", {"view": str(board["stage"].id), "page": 3, "per_page": 3}),
        ):
            assert _get(client, board, who, **params).status_code == 200
        assert build.call_count == 1

        _get(client, board, "jury")
        _get(client, board, "admin", page=2, per_page=2)
        assert build.call_count == 3


def test_a_board_is_one_key_holding_each_row_once(client, board):
    _get(client, board, "A")
    redis = get_redis_client()
    keys = redis.scan_iter(f"leaderboard:{board['challenge'].id}:*")
    boards = [key for key in keys if redis.type(key) == b"hash"]

    assert len(boards) == 1
    fields = redis.hkeys(boards[0])
    assert sum(1 for field in fields if field.startswith(b"r:")) == len(SCORES)
    # One own-row index per competitor; the rows themselves hold no viewer's data
    assert sum(1 for field in fields if field.startswith(b"u:")) == len(SCORES)
