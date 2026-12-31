"""A thread that outlives its test must not reach a real library."""

import pytest
from fastapi import HTTPException

import backend.dependencies as deps
from metascan.utils import app_paths


def test_no_library_is_open_once_a_tests_isolation_is_undone(monkeypatch, tmp_path):
    monkeypatch.undo()
    with pytest.raises(HTTPException) as refused:
        deps.get_db()
    assert refused.value.status_code == 503
    assert "no_library" in str(app_paths.get_metascan_home())
