"""Tests for the service layer."""

import os
import sys
from datetime import timedelta

import pytest

from utils.dates import utcnow

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


from models import Task, db
from services.submission_service import (
    check_execution_rules,
    submission_priority,
)


class TestServiceSandboxAndPriority:
    @pytest.fixture(autouse=True)
    def setup(self, app, db_session):
        self.task = Task(ban_magic_commands=False, banned_imports=None)

    def test_check_execution_rules_basic_pass(self):
        code_cells = ["def predict(x):\n    return x * 2"]
        passed, error = check_execution_rules(self.task, code_cells)
        assert passed
        assert error is None

    def test_check_execution_rules_banned_magic_commands(self):
        self.task.ban_magic_commands = True

        code_cells_bang = ["!pip install numpy\ndef predict(x):\n    return x"]
        passed, error = check_execution_rules(self.task, code_cells_bang)
        assert not passed
        assert "magic commands ('!' or '%') are banned" in error

        code_cells_percent = ["%matplotlib inline\ndef predict(x):\n    return x"]
        passed, error = check_execution_rules(self.task, code_cells_percent)
        assert not passed
        assert "magic commands ('!' or '%') are banned" in error

    @pytest.mark.parametrize(
        ("code", "reason", "detail"),
        [
            ("exec('1')", "forbidden_call", "exec"),
            ("f.__globals__", "forbidden_attribute", "__globals__"),
            ("!pip install x", "magic_command", "!pip"),
            ("import os", "banned_import", "os"),
            ("from sys import path", "banned_import", "sys"),
        ],
    )
    def test_rule_violations_carry_a_reason_and_detail(self, code, reason, detail):
        self.task.ban_magic_commands = True
        self.task.banned_imports = "os,sys"
        passed, error = check_execution_rules(self.task, [{"source": code}])
        assert not passed
        assert (error.reason, error.detail) == (reason, detail)

    def test_whitelist_and_syntax_violations_carry_a_reason(self):
        self.task.banned_imports = None
        self.task.whitelisted_imports = "numpy"
        _, error = check_execution_rules(self.task, [{"source": "import pandas"}])
        assert (error.reason, error.detail) == ("import_not_allowed", "pandas")
        _, error = check_execution_rules(self.task, [{"source": "import numpy\nif :"}])
        assert error.reason == "syntax_error"

    def test_check_execution_rules_banned_imports_ast(self):
        self.task.banned_imports = "os,sys,subprocess"

        code_cells_os = ["import os\nprint('hello')"]
        passed, error = check_execution_rules(self.task, code_cells_os)
        assert not passed
        assert "Import of library 'os' is banned" in error

        code_cells_from_sys = ["from sys import exit\nexit(0)"]
        passed, error = check_execution_rules(self.task, code_cells_from_sys)
        assert not passed
        assert "Import from library 'sys' is banned" in error

        code_cells_sub = ["import os.path as osp\nprint('hello')"]
        passed, error = check_execution_rules(self.task, code_cells_sub)
        assert not passed
        assert "Import of library 'os.path' is banned" in error

        code_cells_numpy = ["import numpy as np\nprint(np.zeros(5))"]
        passed, error = check_execution_rules(self.task, code_cells_numpy)
        assert passed

    def test_staff_runs_go_first(self):
        assert submission_priority("admin", 9) == 0
        assert submission_priority("jury", 0) == 0

    def test_competitors_are_grouped_by_runs_used_today(self):
        groups = {runs: submission_priority("competitor", runs) for runs in range(9)}
        assert groups == {0: 1, 1: 2, 2: 2, 3: 3, 4: 3, 5: 3, 6: 4, 7: 4, 8: 4}

    def test_get_best_submission_higher_better(self):
        from models import Challenge, Submission
        from services.contest_rules import counted_run as get_best_submission

        now = utcnow()
        challenge = Challenge(
            title="Test Challenge",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
        )
        db.session.add(challenge)
        db.session.commit()

        sub1 = Submission(
            task_id=self.task.id,
            user_id=1,
            status="completed",
            public_score=0.7,
            private_score=0.8,
            execution_time_ms=200,
            created_at=now,
        )
        sub2 = Submission(
            task_id=self.task.id,
            user_id=1,
            status="completed",
            public_score=0.9,
            private_score=0.9,
            execution_time_ms=100,
            created_at=now,
        )

        best = get_best_submission(self.task, [sub1, sub2], challenge)
        assert best.public_score == 0.9

    def test_get_best_submission_lower_better(self):
        from models import Challenge, Submission
        from services.contest_rules import counted_run as get_best_submission

        now = utcnow()
        challenge = Challenge(
            title="Test Challenge",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
        )
        db.session.add(challenge)
        db.session.commit()

        self.task.metrics_config = '{"mse": {"weight": 1.0, "higher_is_better": false}}'
        # In practice, scores are normalized by the runner to higher-is-better:
        # Sub1 (MSE = 10.0) -> normalized to 1.0 / (1.0 + 10.0) = 0.0909
        # Sub2 (MSE = 5.0)  -> normalized to 1.0 / (1.0 + 5.0) = 0.1667
        sub1 = Submission(
            task_id=self.task.id,
            user_id=1,
            status="completed",
            public_score=0.0909,
            private_score=0.0909,
            execution_time_ms=200,
            created_at=now,
        )
        sub2 = Submission(
            task_id=self.task.id,
            user_id=1,
            status="completed",
            public_score=0.1667,
            private_score=0.1667,
            execution_time_ms=100,
            created_at=now,
        )

        best = get_best_submission(self.task, [sub1, sub2], challenge)
        assert best.public_score == 0.1667

    def test_challenge_csv_generation(self):
        from models import Challenge, Submission, User
        from services.challenge_service import generate_scores_csv

        challenge = Challenge(
            title="Test Challenge",
            scores_finalized=True,
            start_time=utcnow(),
            end_time=utcnow(),
        )
        db.session.add(challenge)
        db.session.commit()

        task = Task(
            challenge_id=challenge.id,
            title="Test Task",
            ban_magic_commands=False,
            files="[]",
        )
        db.session.add(task)

        comp = User(
            username="competitor1",
            role="competitor",
            challenge_id=challenge.id,
            password_hash="dummy",
        )
        db.session.add(comp)
        db.session.commit()

        sub = Submission(
            task_id=task.id,
            challenge_id=challenge.id,
            user_id=comp.id,
            status="completed",
            public_score=0.8,
            private_score=0.85,
            execution_time_ms=100,
        )
        db.session.add(sub)
        db.session.commit()

        csv_scores = generate_scores_csv(challenge)
        assert "competitor1" in csv_scores
        assert "Total Score" in csv_scores
