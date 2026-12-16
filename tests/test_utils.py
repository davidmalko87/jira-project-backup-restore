# tests/test_utils.py — Filename sanitization
# Author: David Malko

"""Offline tests for sanitize_filename: Jira attachment names that are
not valid Windows path components (#35)."""

import json

from jira_tool.utils import load_attachment_name_map, sanitize_filename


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


# ------------------------------------------------------------------
# load_attachment_name_map — restore needs the exact original Jira
# filename for each sanitized on-disk attachment, since sanitization
# (e.g. spaces -> underscores) isn't reliably reversible.
# ------------------------------------------------------------------

def _write_issues(tmp_path, issues):
    (tmp_path / "issues.json").write_text(
        json.dumps(issues), encoding="utf-8",
    )


def test_load_attachment_name_map_maps_sanitized_to_original(tmp_path):
    _write_issues(tmp_path, [{
        "key": "DEV-1",
        "fields": {
            "attachment": [{
                "id": "123",
                "filename": "my file.txt",
                "local_filename": "123_my_file.txt",
            }],
        },
    }])

    mapping = load_attachment_name_map(str(tmp_path))

    assert mapping == {"123_my_file.txt": "my file.txt"}


def test_load_attachment_name_map_skips_attachments_without_local_filename(tmp_path):
    _write_issues(tmp_path, [{
        "key": "DEV-1",
        "fields": {
            "attachment": [{"id": "123", "filename": "my file.txt"}],
        },
    }])

    assert load_attachment_name_map(str(tmp_path)) == {}


def test_load_attachment_name_map_missing_issues_json_returns_empty(tmp_path):
    assert load_attachment_name_map(str(tmp_path)) == {}
