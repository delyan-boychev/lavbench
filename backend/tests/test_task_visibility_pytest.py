"""Table-driven tests of the one competitor task access rule."""

from datetime import timedelta

import pytest

from models import Stage, Task, User, db
from utils.dates import utcnow
from utils.task_visibility import competitor_task_access

H = timedelta(hours=1)

# Each case: competition start (hours from now), the task's stage as (is_test, start, end)
# in hours from now or None, and whether a registered competitor may open the task
CASES = [
    ("no stages, started", -1, None, True),
    ("no stages, before the start", 1, None, False),
    ("running test stage before the start", 2, (True, -1, 1), True),
    ("finished test stage before the start", 2, (True, -3, -1), False),
    ("regular stage before the start", 2, (False, 2, 4), False),
    ("started regular stage", -2, (False, -1, 4), True),
    ("regular stage not started yet", -2, (False, 1, 4), False),
    ("only a test stage, after the start", -2, (True, -3, -1), True),
]


@pytest.mark.parametrize(("name", "start", "stage", "allowed"), CASES, ids=[c[0] for c in CASES])
def test_competitor_task_access(sample_challenge, sample_competitor, name, start, stage, allowed):
    now = utcnow()
    sample_challenge.start_time = now + start * H
    sample_challenge.end_time = now + 10 * H
    task = Task(title="T", challenge_id=sample_challenge.id)
    if stage is not None:
        is_test, begin, end = stage
        row = Stage(
            challenge_id=sample_challenge.id,
            title="S",
            stage_number=2 if is_test else 1,
            is_test=is_test,
            start_time=now + begin * H,
            end_time=now + end * H,
        )
        db.session.add(row)
        db.session.flush()
        task.stage_id = row.id
    db.session.add(task)
    db.session.commit()
    assert competitor_task_access(sample_competitor.id, task, now) is allowed


def test_a_competitor_of_another_competition_has_no_access(sample_task, create_user):
    other = create_user(username="elsewhere", role="competitor")
    assert isinstance(other, User)
    assert competitor_task_access(other.id, sample_task) is False
