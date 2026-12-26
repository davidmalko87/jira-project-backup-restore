# tests/test_utils.py — File names and writing state files safely
# Author: David Malko

"""Jira attachment names that are not valid Windows path components (#35), and
state files: the restore rewrites them after every item, so a write that is cut
off must never cost the old content.
"""

import errno
import io
import json
import os
import sys

import pytest

from jira_tool import utils
from jira_tool.utils import (
    attachment_names,
    check_issues,
    iter_issues,
    load_json,
    sanitize_filename,
    save_json,
    setup_logging,
    without_query,
)

# Half of an emoji: valid in JSON as an escape, but there are no UTF-8 bytes
# for it. Texts that a program has cut at a fixed length can end like this.
HALF_EMOJI = "nice \ud83d"


def test_failed_write_keeps_the_old_file(tmp_path):
    path = str(tmp_path / "state.json")
    save_json({"a": 1}, path)
    with pytest.raises(TypeError):
        save_json({"a": 2, "b": object()}, path)
    assert load_json(path) == {"a": 1}


def test_disk_that_gets_full_leaves_the_old_file(tmp_path, monkeypatch):
    path = str(tmp_path / "state.json")
    save_json({"SRC-1": "DST-1"}, path)

    def full_disk(name, *args, **kwargs):
        file = open(name, *args, **kwargs)
        real = file.write

        def write(text):
            real(text[:5])
            raise OSError(errno.ENOSPC, "No space left on device")

        file.write = write
        return file

    with monkeypatch.context() as patch:
        patch.setattr(utils, "open", full_disk, raising=False)
        with pytest.raises(OSError, match="No space"):
            save_json({"SRC-1": "DST-1", "SRC-2": "DST-2"}, path)
    assert load_json(path) == {"SRC-1": "DST-1"}


def test_new_file_is_on_the_disk_before_it_replaces_the_old_one(tmp_path, monkeypatch):
    """Otherwise a power cut can leave an empty file under the good name."""
    order = []

    def replace(src, dst, real=os.replace):
        order.append("replace")
        real(src, dst)

    monkeypatch.setattr(utils.os, "fsync", lambda _: order.append("fsync"))
    monkeypatch.setattr(utils.os, "replace", replace)
    save_json({}, str(tmp_path / "state.json"))
    assert order == ["fsync", "replace"]


def test_half_an_emoji_is_saved_as_it_is(tmp_path):
    path = tmp_path / "state.json"
    save_json({"text": HALF_EMOJI, "name": "Їжак"}, str(path))
    path.read_text(encoding="utf-8")
    assert load_json(str(path)) == {"text": HALF_EMOJI, "name": "Їжак"}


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


def test_file_that_another_program_reads_is_deleted_later(tmp_path, monkeypatch):
    path = tmp_path / "file.part"
    path.write_text("x")
    refusals = iter([PermissionError(13, "in use")] * 3)

    def remove(target, real=os.remove):
        error = next(refusals, None)
        if error:
            raise error
        real(target)

    monkeypatch.setattr(utils.time, "sleep", lambda _: None)
    monkeypatch.setattr(utils.os, "remove", remove)
    utils._remove_file(str(path))
    assert not path.exists()
    utils._remove_file(str(path))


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


@pytest.mark.parametrize("name", [
    "x" * 99 + "." + "b" * 50, "x" * 99 + ". final.docx", "x" * 98 + ".. " + "y" * 50,
    "my_file   .ext", "tab\t.txt", "ends with a dot.", "...", ". .", "CON", "a<b>c:d.txt",
    "NUL.tar.gz", "Звіт " * 50 + ".docx", HALF_EMOJI + ".png", "x." + HALF_EMOJI[-1],
])
def test_name_is_one_that_every_disk_keeps_as_it_is(tmp_path, name):
    clean = sanitize_filename(name)
    assert clean
    assert not set(clean) & set('\\/:*?"<>| ')
    assert not clean.endswith(".")
    clean.encode("utf-8")
    (tmp_path / f"1_{clean}").write_bytes(b"x")
    assert os.listdir(tmp_path) == [f"1_{clean}"]


ISSUES = [{"key": f"DEV-{n}", "fields": {"summary": HALF_EMOJI}} for n in (1, 2)]
LINES = "[\n" + ",\n".join(json.dumps(i) for i in ISSUES) + "\n]"
INDENTED = json.dumps(ISSUES, indent=2)  # how versions before 1.3.1 wrote it


@pytest.mark.parametrize("text", [LINES, INDENTED, json.dumps(ISSUES)])
def test_issues_are_read_in_every_layout(tmp_path, text):
    path = tmp_path / "issues.json"
    path.write_text(text, encoding="utf-8")
    assert list(iter_issues(str(tmp_path))) == ISSUES
    check_issues(str(path))


@pytest.mark.parametrize("text, is_intact", [
    ("[\n\n]", True), ("[]", True), ("", False), ('[\n  {\n    "key"', False), ('"text"', False),
    ("{}", False), ("[1]", False),
])
def test_file_without_issues(tmp_path, text, is_intact):
    path = tmp_path / "issues.json"
    path.write_text(text, encoding="utf-8")
    assert list(iter_issues(str(tmp_path))) == []
    if is_intact:
        check_issues(str(path))
    else:
        with pytest.raises((ValueError, TypeError)):
            check_issues(str(path))


def test_damaged_line_costs_only_its_own_issue(tmp_path):
    lines = [json.dumps({"key": f"DEV-{n}"}) for n in (1, 2, 3)]
    lines[1] = lines[1][:-3]
    (tmp_path / "issues.json").write_text("[\n" + ",\n".join(lines) + "\n]", encoding="utf-8")
    assert [issue["key"] for issue in iter_issues(str(tmp_path))] == ["DEV-1", "DEV-3"]


@pytest.mark.parametrize("text", [LINES, INDENTED])
def test_every_lost_or_broken_byte_is_noticed(tmp_path, text):
    """0xFF is in no UTF-8 text. `iter_issues` goes on with what is left."""
    path = tmp_path / "issues.json"
    data = text.encode()
    for n in range(len(data)):
        for damaged in (data[:n], data[:n] + b"\xff" + data[n + 1:]):
            path.write_bytes(damaged)
            assert all(issue["key"] for issue in iter_issues(str(tmp_path)))
            with pytest.raises((ValueError, TypeError)):
                check_issues(str(path))


@pytest.mark.parametrize("old, new", [
    (b'"key"', b'"kez"'), (b'},', b'} '), (b'},', b'};'), (b"[", b" "), (b"]", b"}"),
    (b"\n]", b",\n]"), (b"]", b"]]"),
])
@pytest.mark.parametrize("text", [LINES, INDENTED])
def test_damage_that_leaves_plain_text_is_noticed(tmp_path, text, old, new):
    path = tmp_path / "issues.json"
    data = text.encode()
    assert old in data
    path.write_bytes(data.replace(old, new, 1))
    assert all(issue in ISSUES for issue in iter_issues(str(tmp_path)))
    with pytest.raises((ValueError, TypeError)):
        check_issues(str(path))


# ----------------------------------------------------------------------
# The log: users are asked to put it into a public issue
# ----------------------------------------------------------------------

@pytest.fixture
def log(tmp_path, monkeypatch):
    """Set logging up as the program does; return the logger and what it has written."""
    console = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="backslashreplace")
    monkeypatch.setattr(sys, "stderr", console)
    logger = setup_logging(str(tmp_path), name="jira_tool_test")
    [path] = tmp_path.glob("jira_tool_test_*.log")

    def written():
        console.flush()
        return path.read_text(encoding="utf-8"), console.buffer.getvalue().decode()

    yield logger, written
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


SIGNED_LINK = "https://api.media.example.com/file/1/binary?token=SECRET&name=it's(1).txt&x=SECRET"


def test_log_has_no_queries_of_addresses(log):
    """Whoever logs it: a download link has a token in it, a user search an address."""
    logger, written = log
    logger.info("Download error: %s - gave up", SIGNED_LINK)
    try:
        raise OSError(f"Max retries exceeded with url: {SIGNED_LINK[29:]} (Caused by x)")
    except OSError as exc:
        logger.error("Failed: %s", exc, exc_info=True)
    for text in written():
        assert "SECRET" not in text
        assert text.count("/file/1/binary?...") >= 3
        assert "- gave up" in text and "(Caused by x)" in text


def test_log_can_hold_half_an_emoji(log):
    """The line used to be missing from the file, with a traceback on the console instead."""
    logger, written = log
    logger.info("Issue: %s", HALF_EMOJI)
    assert all("Issue: nice \\ud83d" in text for text in written())


@pytest.mark.parametrize("text, clean", [
    (SIGNED_LINK, "https://api.media.example.com/file/1/binary?..."),
    ('{"href":"https://x.net?a=SECRET","n":1}', '{"href":"https://x.net?...","n":1}'),
    ("Proceed? yes/no? 1/2", "Proceed? yes/no? 1/2"),
    ("GET /rest/api/3/issue/SRC-1/comment -> 200", "GET /rest/api/3/issue/SRC-1/comment -> 200"),
])
def test_text_without_queries(text, clean):
    assert without_query(text) == clean


def test_attachment_names_are_found_by_id(tmp_path):
    issue = {"key": "DEV-1", "fields": {"attachment": [{"id": "123", "filename": "my\tfile.txt"}]}}
    (tmp_path / "issues.json").write_text(f"[\n{json.dumps(issue)}\n]", encoding="utf-8")
    assert attachment_names(str(tmp_path)) == {"123": "my\tfile.txt"}


def test_attachment_names_without_issues_json(tmp_path):
    assert attachment_names(str(tmp_path)) == {}
