# tests/test_utils.py — File names and writing state files safely
# Author: David Malko

"""Jira attachment names that are not valid Windows path components (#35), and
state files: the restore rewrites them after every item, so a write that is cut
off must never cost the old content.
"""

import json
import os

import pytest

from jira_tool import utils
from jira_tool.utils import attachment_names, load_json, sanitize_filename, save_json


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


def test_illegal_characters_replaced():
    assert sanitize_filename('a:b*c?d"e<f>g|h.txt') == "a_b_c_d_e_f_g_h.txt"


def test_tabs_become_underscores():
    assert sanitize_filename("my\tfile.txt") == "my_file.txt"


def test_other_control_characters_become_underscores():
    assert sanitize_filename("my\r\nfile.txt") == "my_file.txt"


def test_spaces_become_underscores():
    assert sanitize_filename("my file name.txt") == "my_file_name.txt"


def test_trailing_space_before_extension_becomes_underscore():
    assert sanitize_filename("my_file .ext") == "my_file_.ext"


def test_trailing_dot_before_extension_is_trimmed():
    assert sanitize_filename("my_file ..ext") == "my_file_.ext"


def test_trailing_space_with_no_extension_becomes_underscore():
    assert sanitize_filename("my_file ") == "my_file_"


def test_trailing_dot_with_no_extension_is_trimmed():
    assert sanitize_filename("my_file.") == "my_file"


def test_leading_dot_hidden_file_is_untouched():
    assert sanitize_filename(".gitignore") == ".gitignore"


def test_normal_filename_is_untouched():
    assert sanitize_filename("report_2026.csv") == "report_2026.csv"


def test_reserved_windows_device_name_is_escaped():
    assert sanitize_filename("CON") == "_CON"
    assert sanitize_filename("con.txt") == "_con.txt"
    assert sanitize_filename("LPT1.log") == "_LPT1.log"


def test_reserved_name_check_is_not_too_eager():
    # "CONSOLE" is not a reserved device name, only "CON" is.
    assert sanitize_filename("CONSOLE.txt") == "CONSOLE.txt"


def test_empty_name_does_not_crash():
    assert sanitize_filename("") == "_"


def test_whitespace_only_name_does_not_crash():
    assert sanitize_filename("   ") == "___"


def test_long_name_is_cut_but_keeps_its_extension():
    assert sanitize_filename("x" * 300 + ".docx") == "x" * 100 + ".docx"
    assert sanitize_filename("ї" * 300 + ".docx") == "ї" * 50 + ".docx"  # two bytes each
    assert len(sanitize_filename("See p. 5 " + "x" * 300)) == 100


def test_attachment_names_are_found_by_id(tmp_path):
    issue = {"key": "DEV-1", "fields": {"attachment": [{"id": "123", "filename": "my\tfile.txt"}]}}
    (tmp_path / "issues.json").write_text(f"[\n{json.dumps(issue)}\n]", encoding="utf-8")
    assert attachment_names(str(tmp_path)) == {"123": "my\tfile.txt"}


def test_attachment_names_without_issues_json(tmp_path):
    assert attachment_names(str(tmp_path)) == {}
