# tests/test_utils.py — Writing state files safely
# Author: David Malko

"""The restore rewrites its state file after every item, so a write that is
cut off must never cost the old content.
"""

import os

import pytest

from jira_tool import utils
from jira_tool.utils import load_json, save_json


def test_failed_write_keeps_the_old_file(tmp_path):
    path = str(tmp_path / "state.json")
    save_json({"a": 1}, path)
    with pytest.raises(TypeError):
        save_json({"a": 2, "b": object()}, path)
    assert load_json(path) == {"a": 1}


def _locked(times):
    """Return an os.replace that finds the target locked a few times."""
    calls = []

    def replace(src, dst, real=os.replace):
        calls.append(dst)
        if len(calls) <= times:
            raise PermissionError(5, "Access is denied", dst)
        real(src, dst)
    return replace


def test_write_waits_for_a_locked_file(tmp_path, monkeypatch):
    monkeypatch.setattr(utils.time, "sleep", lambda _: None)
    monkeypatch.setattr(utils.os, "replace", _locked(times=3))
    save_json([1], str(tmp_path / "state.json"))
    assert load_json(str(tmp_path / "state.json")) == [1]


def test_write_gives_up_on_a_file_that_stays_locked(tmp_path, monkeypatch):
    monkeypatch.setattr(utils.time, "sleep", lambda _: None)
    monkeypatch.setattr(utils.os, "replace", _locked(times=1000))
    with pytest.raises(PermissionError):
        save_json([1], str(tmp_path / "state.json"))
