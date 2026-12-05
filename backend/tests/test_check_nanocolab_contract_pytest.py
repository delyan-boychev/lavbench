"""The contract drift check: order and formatting pass, a changed contract fails."""

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_nanocolab_contract.py"


@pytest.fixture
def check():
    spec = importlib.util.spec_from_file_location("check_nanocolab_contract", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(check, monkeypatch, upstream):
    monkeypatch.setattr("sys.argv", ["check", str(upstream)])
    return check.main()


def test_reordered_and_reformatted_contract_is_current(check, monkeypatch, tmp_path):
    spec = json.loads(check.SNAPSHOT.read_text(encoding="utf-8"))
    spec["components"]["schemas"]["ProblemCode"]["enum"].reverse()
    upstream = tmp_path / "upstream.json"
    upstream.write_text(json.dumps(dict(reversed(spec.items())), indent=4), encoding="utf-8")
    assert _run(check, monkeypatch, upstream) == 0


def test_a_changed_contract_fails_with_its_diff(check, monkeypatch, tmp_path, capsys):
    spec = json.loads(check.SNAPSHOT.read_text(encoding="utf-8"))
    spec["components"]["schemas"]["ProblemCode"]["enum"].append("NEW_CODE")
    upstream = tmp_path / "upstream.json"
    upstream.write_text(json.dumps(spec), encoding="utf-8")
    assert _run(check, monkeypatch, upstream) == 1
    assert '+          "NEW_CODE"' in capsys.readouterr().out


def test_list_order_of_objects_still_counts(check):
    assert check.normalise([{"a": 1}, {"b": 2}]) != check.normalise([{"b": 2}, {"a": 1}])
    assert check.normalise(["b", "a", None]) == check.normalise([None, "a", "b"])
