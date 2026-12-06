"""Hot competitor endpoints run a fixed number of queries however many tasks and runs exist."""

from models import Submission, Task, db
from services.submission_service import QUEUE_POSITIONS_KEY
from utils.cache_utils import delete_cached


def _add_runs(user, task, count):
    for index in range(count):
        db.session.add(
            Submission(
                user_id=user.id,
                challenge_id=task.challenge_id,
                task_id=task.id,
                status="queued" if index == 0 else "completed",
                queue_name="cpu_queue",
                public_score=0.1 * index,
            )
        )
    db.session.commit()


def _queries(client, count_queries, url, token):
    delete_cached(QUEUE_POSITIONS_KEY)
    db.session.expire_all()
    with count_queries() as statements:
        response = client.get(url, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    return len(statements)


def test_task_list_query_count_does_not_grow_with_tasks(
    client, tokens, sample_task, redis_flush, count_queries
):
    url = f"/api/challenges/{sample_task.challenge_id}"
    before = _queries(client, count_queries, url, tokens.competitor)
    # One of them reads every task's environment, which decides its submit paths
    assert before <= 7
    for index in range(5):
        db.session.add(Task(title=f"Extra {index}", challenge_id=sample_task.challenge_id))
    db.session.commit()
    assert _queries(client, count_queries, url, tokens.competitor) == before


def test_submission_list_query_count_does_not_grow_with_runs(
    client, tokens, sample_task, sample_competitor, redis_flush, count_queries
):
    url = f"/api/tasks/{sample_task.id}/submissions?per_page=20"
    _add_runs(sample_competitor, sample_task, 2)
    before = _queries(client, count_queries, url, tokens.competitor)
    assert before <= 10
    _add_runs(sample_competitor, sample_task, 10)
    assert _queries(client, count_queries, url, tokens.competitor) == before


def test_my_status_query_count_does_not_grow_with_tasks(
    client, tokens, sample_task, sample_competitor, redis_flush, count_queries
):
    url = f"/api/challenges/{sample_task.challenge_id}/my-status"
    sample_task.max_submissions_per_period = 3
    sample_task.submission_period_hours = 1
    db.session.commit()
    before = _queries(client, count_queries, url, tokens.competitor)
    for index in range(5):
        db.session.add(
            Task(
                title=f"Limited {index}",
                challenge_id=sample_task.challenge_id,
                stage_id=sample_task.stage_id,
                max_submissions_per_period=2,
                submission_period_hours=index + 1,
            )
        )
    db.session.commit()
    assert _queries(client, count_queries, url, tokens.competitor) == before
