"""Tests for the path confinement helper in utils.files."""

from __future__ import annotations

import os

import pytest

from utils.files import path_under


def test_path_under_joins_inside_the_root(tmp_path):
    root = str(tmp_path)
    assert path_under(root, "a", "b.parquet") == os.path.join(root, "a", "b.parquet")


@pytest.mark.parametrize("parts", [("..", "x"), ("a", "..", "..", "x"), ("/etc/passwd",), ("",)])
def test_path_under_refuses_a_path_outside_the_root(tmp_path, parts):
    with pytest.raises(ValueError):
        path_under(str(tmp_path), *parts)


def test_path_under_refuses_a_sibling_with_the_same_prefix(tmp_path):
    with pytest.raises(ValueError):
        path_under(str(tmp_path / "up"), "..", "uploads-other", "x")
