# tests/test_restore_end_to_end.py — Restore against a fake Jira
# Author: David Malko

"""Back up a project, restore it, and look at what arrived.

Every test runs the real code over HTTP against `FakeJira`. "Second run"
means the user started the same command again: only the files that the first
run left in the backup folder carry over.
"""

import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from jira_tool import cli
from jira_tool.config import JiraConfig
from tests.fake_jira import FakeJira


def doc(*blocks: dict | str) -> dict:
    """Build an ADF document; plain strings become paragraphs."""
    content = [
        {"type": "paragraph", "content": [{"type": "text", "text": b}]}
        if isinstance(b, str) else b
        for b in blocks
    ]
    return {"version": 1, "type": "doc", "content": content}


def bold(text: str) -> dict:
    """A paragraph in bold, to see whether formatting survives."""
    return {
        "type": "paragraph",
        "content": [{"type": "text", "text": text, "marks": [{"type": "strong"}]}],
    }


def picture(file_id: str = "6d1f-uuid", alt: str | None = "error.png") -> dict:
    """An inline picture, the way Jira returns one that was pasted in."""
    attrs = {"type": "file", "id": file_id, "collection": "", "width": 800, "height": 600}
    if alt:
        attrs["alt"] = alt
    return {
        "type": "mediaSingle", "attrs": {"layout": "center"},
        "content": [{"type": "media", "attrs": attrs}],
    }


def text_of(node: object) -> str:
    """Return all text in an ADF tree."""
    if isinstance(node, list):
        return "".join(text_of(n) for n in node)
    if not isinstance(node, dict):
        return ""
    return node.get("text", "") + text_of(node.get("content") or [])


def comment_texts(jira: FakeJira, issue: dict) -> list[str]:
    """Return the text of an issue's restored comments."""
    return [text_of(c["body"]) for c in jira.restored_comments(issue)]


# ----------------------------------------------------------------------
# The normal path
# ----------------------------------------------------------------------

def test_round_trip(jira: FakeJira, backup: Callable, restore: Callable) -> None:
    jira.add_project("DST", components=["API"], versions=["1.0"])
    ann = jira.add_user("Ann", "ann@example.com")
    task = jira.add_issue(
        "SRC", "Task", "Fix login", description=doc(bold("Steps")),
        labels=["web"], priority={"name": "High"},
        reporter={"emailAddress": "ann@example.com"},
        components=[{"name": "API"}], fixVersions=[{"name": "1.0"}],
    )
    epic = jira.add_issue("SRC", "Epic", "Login")
    child = jira.add_issue("SRC", "Sub-task", "Write a test", parent={"key": task})
    jira.links.append(("Blocks", task, epic))
    jira.add_comment(task, doc("Done?"))
    jira.issues[child]["worklogs"].append({
        "author": {"displayName": "Ann"}, "timeSpentSeconds": 3600,
        "started": "2026-01-02T10:00:00.000+0000", "comment": doc("Half a day"),
    })
    jira.add_attachment(task, "log.txt", b"\x00\x01binary\r\n--")

    restore(backup())

    new_task = jira.by_summary("DST", "Fix login")
    new_epic = jira.by_summary("DST", "Login")
    new_child = jira.by_summary("DST", "Write a test")
    fields = new_task["fields"]
    assert fields["description"] == doc(bold("Steps"))
    assert (fields["labels"], fields["priority"]) == (["web"], {"name": "High"})
    assert fields["reporter"] == {"id": ann}
    assert fields["components"] == [{"name": "API"}]
    assert fields["fixVersions"] == [{"name": "1.0"}]
    assert new_child["fields"]["parent"] == {"key": new_task["key"]}
    assert ("Blocks", new_task["key"], new_epic["key"]) in jira.links
    assert len(jira.links) == 2
    assert comment_texts(jira, new_task) == ["[Originally by Ann Source on 2026-01-02]Done?"]
    [log] = new_child["worklogs"]
    assert (log["timeSpentSeconds"], log["started"]) == (3600, "2026-01-02T10:00:00.000+0000")
    [att] = fields["attachment"]
    assert (att["filename"], jira.files[att["id"]]) == ("log.txt", b"\x00\x01binary\r\n--")


def test_second_run_of_a_finished_restore_changes_nothing(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, doc("Hi"))
    folder = backup()
    restore(folder)
    before = json.dumps(jira.issues, sort_keys=True)
    restore(folder)
    assert json.dumps(jira.issues, sort_keys=True) == before


def test_link_to_an_issue_outside_the_backup_is_not_a_failure(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    jira.add_project("OTHER")
    outside = jira.add_issue("OTHER", "Task", "Elsewhere")
    jira.links.append(("Blocks", jira.add_issue("SRC", "Task", "One"), outside))
    assert restore(backup()) is True
    assert len(jira.links) == 1


def test_worklog_without_a_start_gets_one_that_jira_accepts(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.issues[key]["worklogs"].append({"timeSpentSeconds": 60})
    assert restore(backup()) is True
    assert len(jira.by_summary("DST", "One")["worklogs"]) == 1


def test_dry_run_writes_nothing(jira: FakeJira, backup: Callable, restore: Callable) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, doc("Hi"))
    jira.add_attachment(key, "a.txt", b"a")
    folder = backup()
    files = sorted(Path(folder).rglob("*"))
    jira.calls.clear()
    restore(folder, dry_run=True)
    assert not [c for c in jira.calls if c[0] == "POST"]
    assert jira.project_issues("DST") == []
    assert sorted(Path(folder).rglob("*")) == files


def test_statuses_move_one_step(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    jira.add_issue("SRC", "Task", "Near", status={"name": "In Progress"})
    jira.add_issue("SRC", "Task", "Far", status={"name": "Done"})
    restore(backup(), phases={"issues": True, "statuses": True})
    status = {
        i["fields"]["summary"]: i["fields"]["status"]["name"]
        for i in jira.project_issues("DST")
    }
    assert status == {"Near": "In Progress", "Far": "To Do"}


def test_statuses_of_missing_issues_are_reported(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    jira.add_issue("SRC", "Task", "One", status={"name": "In Progress"})
    assert restore(backup(), phases={"statuses": True}) is False


# ----------------------------------------------------------------------
# A second run has to finish what the first one could not
# ----------------------------------------------------------------------

def _project_with_one_of_everything(jira: FakeJira) -> None:
    one = jira.add_issue("SRC", "Task", "One")
    two = jira.add_issue("SRC", "Task", "Two")
    jira.links.append(("Blocks", one, two))
    jira.add_comment(two, doc("A comment on Two"))
    jira.issues[two]["worklogs"].append({
        "author": {"displayName": "Ann"}, "timeSpentSeconds": 60,
        "started": "2026-01-02T10:00:00.000+0000",
    })
    jira.add_attachment(two, "two.txt", b"2")


def _assert_two_is_complete(jira: FakeJira) -> None:
    one, two = jira.by_summary("DST", "One"), jira.by_summary("DST", "Two")
    assert ("Blocks", one["key"], two["key"]) in jira.links
    assert len(jira.restored_comments(two)) == 1
    assert len(two["worklogs"]) == 1
    assert [a["filename"] for a in two["fields"]["attachment"]] == ["two.txt"]


def test_second_run_fills_in_an_issue_that_failed_at_first(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    _project_with_one_of_everything(jira)
    folder = backup()
    jira.fail("POST", r"/issue$", contains='"Two"', status=403)
    restore(folder)
    assert len(jira.project_issues("DST")) == 1
    restore(folder)
    _assert_two_is_complete(jira)


def test_gaps_left_by_version_1_5_1_are_filled(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """1.5.1 called the later phases complete although an issue was missing."""
    _project_with_one_of_everything(jira)
    folder = backup()
    jira.fail("POST", r"/issue$", contains='"Two"', status=403)
    restore(folder)
    restore(folder, phases={"issues": True})
    Path(folder, "restore_progress.json").write_text(json.dumps({
        "completed_phases": ["issues", "links", "comments", "worklogs", "attachments"],
        "items": {},
    }))
    restore(folder)
    _assert_two_is_complete(jira)


def test_sub_task_waits_for_a_parent_that_failed(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    parent = jira.add_issue("SRC", "Task", "Parent")
    jira.add_issue("SRC", "Sub-task", "Child", parent={"key": parent})
    folder = backup()
    jira.fail("POST", r"/issue$", contains='"Parent"', status=403)
    assert restore(folder) is False
    assert jira.project_issues("DST") == []
    assert "parent SRC-1 was not created" in caplog.text
    assert restore(folder) is True
    new_parent = jira.by_summary("DST", "Parent")["key"]
    assert jira.by_summary("DST", "Child")["fields"]["parent"] == {"key": new_parent}


def test_phases_run_before_the_issues_exist_are_not_used_up(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    _project_with_one_of_everything(jira)
    folder = backup()
    restore(folder, phases={"comments": True, "attachments": True})
    restore(folder)
    _assert_two_is_complete(jira)


@pytest.mark.parametrize("recorded", [True, False])
def test_same_file_name_twice_survives_an_interrupted_upload(
    jira: FakeJira, backup: Callable, restore: Callable, recorded: bool,
) -> None:
    """Two files with one name and size; only the first gets through at first.

    Not recorded: the run died before it could write that upload down.
    """
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_attachment(key, "image.png", b"first")
    jira.add_attachment(key, "image.png", b"other")
    folder = backup()
    jira.fail("POST", r"/attachments$", contains="other", status=500, times=3)
    restore(folder)
    if not recorded:
        Path(folder, "restore_progress.json").unlink()
    restore(folder)
    files = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert sorted(jira.files[a["id"]] for a in files) == [b"first", b"other"]


def test_damaged_key_mapping_stops_instead_of_duplicating(
    jira: FakeJira, config: JiraConfig, backup: Callable, restore: Callable,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    restore(folder)
    Path(folder, "key_mapping.json").write_text('{"SRC-1": "DS')
    assert _run_cli(monkeypatch, config, "--restore", folder, "--target", "DST") == 1
    assert "key_mapping.json" in capsys.readouterr().out
    assert len(jira.project_issues("DST")) == 1


def test_wrong_folder_is_not_reported_as_restored(
    jira: FakeJira, config: JiraConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = ("--restore", str(tmp_path / "typo"), "--target", "DST")
    assert _run_cli(monkeypatch, config, *args) == 1


def test_another_target_is_refused_while_the_old_mapping_is_there(
    jira: FakeJira, config: JiraConfig, backup: Callable, restore: Callable,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    jira.add_project("NEW")
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    restore(folder)
    assert _run_cli(monkeypatch, config, "--restore", folder, "--target", "NEW") == 1
    out = capsys.readouterr().out
    assert "DST" in out and "key_mapping.json" in out
    assert jira.project_issues("NEW") == []


# ----------------------------------------------------------------------
# Say so when something was not restored
# ----------------------------------------------------------------------

def _run_cli(monkeypatch: pytest.MonkeyPatch, config: JiraConfig, *args: str) -> int:
    """Run the command line and return its exit code."""
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    monkeypatch.setattr(cli, "setup_logging", lambda **_: logging.getLogger("jira_tool"))
    monkeypatch.setattr(sys, "argv", ["jira-backup", *args])
    try:
        cli.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def test_exit_code_tells_whether_everything_was_restored(
    jira: FakeJira, config: JiraConfig, backup: Callable,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="jira_tool")
    _project_with_one_of_everything(jira)
    folder = backup()
    jira.fail("POST", r"/issue$", contains='"Two"', status=403)
    args = ("--restore", folder, "--target", "DST")

    assert _run_cli(monkeypatch, config, *args) == 2
    assert "[OK] Restore complete" not in caplog.text
    for missing in ("issues", "links", "comments", "worklogs", "attachments"):
        assert f"    1 {missing}\n" in caplog.text

    caplog.clear()
    assert _run_cli(monkeypatch, config, *args) == 0
    assert "[OK] Restore complete" in caplog.text


def test_lost_connection_ends_cleanly_and_can_be_resumed(
    jira: FakeJira, config: JiraConfig, backup: Callable,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _project_with_one_of_everything(jira)
    folder = backup()
    jira.fail("POST", r"/comment$", contains="A comment on Two", drop=True, times=3)
    args = ("--restore", folder, "--target", "DST")
    assert _run_cli(monkeypatch, config, *args) == 2
    assert "onnection" in caplog.text
    assert _run_cli(monkeypatch, config, *args) == 0
    _assert_two_is_complete(jira)


# ----------------------------------------------------------------------
# Jira refuses part of an issue or a comment
# ----------------------------------------------------------------------

@pytest.mark.parametrize("names_the_field", [True, False])
def test_inline_picture_in_a_description_keeps_the_formatting(
    jira: FakeJira, backup: Callable, restore: Callable, names_the_field: bool,
) -> None:
    """Jira has two ways to refuse a picture; one doesn't name the field."""
    jira.add_issue(
        "SRC", "Task", "One", description=doc(bold("Before"), picture(), "After"),
    )
    folder = backup()
    if not names_the_field:
        jira.fail(
            "POST", r"/issue$", contains="6d1f-uuid", status=400, times=9,
            body={"errorMessages": ["ATTACHMENT_VALIDATION_ERROR"], "errors": {}},
        )
    restore(folder)
    body = jira.by_summary("DST", "One")["fields"]["description"]
    assert body["content"][0] == bold("Before")
    assert "error.png" in text_of(body["content"][1])
    assert text_of(body["content"][2]) == "After"


def test_inline_picture_in_a_comment(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, doc(bold("Look"), picture()))
    jira.add_comment(key, doc(picture(alt=None)))
    restore(backup())
    issue = jira.by_summary("DST", "One")
    first, second = jira.restored_comments(issue)
    assert first["body"]["content"][1] == bold("Look")
    assert "error.png" in text_of(first["body"])
    assert "file" in text_of(second["body"]["content"][1:])


def test_inline_picture_stays_when_jira_accepts_it(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    key = jira.add_issue("SRC", "Task", "One", description=doc(picture()))
    jira.add_comment(key, doc(picture()))
    jira.media_of_me.add("6d1f-uuid")
    restore(backup())
    issue = jira.by_summary("DST", "One")
    assert issue["fields"]["description"] == doc(picture())
    assert picture() in jira.restored_comments(issue)[0]["body"]["content"]


def test_refused_formatting_falls_back_to_text_with_names_and_links(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    body = doc({
        "type": "paragraph",
        "content": [
            {"type": "text", "text": "Ask "},
            {"type": "mention", "attrs": {"id": "x", "text": "@Ann"}},
            {"type": "text", "text": " about "},
            {"type": "inlineCard", "attrs": {"url": "https://example.com/spec"}},
        ],
    })
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, body)
    folder = backup()
    jira.fail(
        "POST", r"/comment$", contains="inlineCard", status=400, times=9,
        body={"errorMessages": ["INVALID_INPUT"], "errors": {}},
    )
    restore(folder)
    [comment] = comment_texts(jira, jira.by_summary("DST", "One"))
    assert "Ask @Ann about https://example.com/spec" in comment


@pytest.mark.parametrize("field", ["priority", "reporter", "labels"])
def test_field_missing_from_the_create_screen(
    jira: FakeJira, backup: Callable, restore: Callable, field: str,
) -> None:
    jira.add_user("Ann", "ann@example.com")
    jira.add_project("DST", off_screen=[field])
    jira.add_issue(
        "SRC", "Task", "One", priority={"name": "High"}, labels=["web"],
        reporter={"emailAddress": "ann@example.com"},
    )
    restore(backup())
    fields = jira.by_summary("DST", "One")["fields"]
    assert field not in fields or not fields[field]
    kept = {"priority", "reporter", "labels"} - {field}
    assert all(fields[k] for k in kept)


def test_long_error_answer_is_read_to_the_end(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """The refused field can be named after the first 300 characters."""
    jira.add_user("Ann", "ann@example.com")
    jira.add_issue("SRC", "Task", "One", reporter={"emailAddress": "ann@example.com"})
    folder = backup()
    jira.fail(
        "POST", r"/issue$", contains='"reporter"', status=400, times=9,
        body={"errorMessages": ["x" * 400], "errors": {"reporter": "not allowed"}},
    )
    restore(folder)
    assert "reporter" not in jira.by_summary("DST", "One")["fields"]


def test_answer_without_an_issue_key_is_a_failure(
    jira: FakeJira, config: JiraConfig, backup: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proxy's login page is a 200 too, and nothing was created."""
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    jira.fail("POST", r"/issue$", status=200, body="<html>Sign in</html>")
    args = ("--restore", folder, "--target", "DST")
    assert _run_cli(monkeypatch, config, *args) == 2
    assert _run_cli(monkeypatch, config, *args) == 0
    assert len(jira.project_issues("DST")) == 1


def test_missing_component_is_reported_and_restored_later(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Components have to exist in the target; the second run picks them up."""
    jira.add_issue("SRC", "Task", "One", components=[{"name": "API"}])
    folder = backup()
    restore(folder)
    assert jira.project_issues("DST") == []
    jira.projects["DST"]["components"].append("API")
    restore(folder)
    assert jira.by_summary("DST", "One")["fields"]["components"] == [{"name": "API"}]


def test_sub_task_type_with_another_name(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    kinds = [
        {"name": "Task", "subtask": False, "hierarchyLevel": 0},
        {"name": "Підзавдання", "subtask": True, "hierarchyLevel": -1},
    ]
    jira.add_project("SRC", types=kinds)
    jira.add_project("DST", types=kinds)
    child = jira.add_issue("SRC", "Підзавдання", "Child")
    parent = jira.add_issue("SRC", "Task", "Parent")
    jira.issues[child]["fields"]["parent"] = {"key": parent}
    restore(backup())
    new_parent = jira.by_summary("DST", "Parent")["key"]
    assert jira.by_summary("DST", "Child")["fields"]["parent"] == {"key": new_parent}


# ----------------------------------------------------------------------
# People
# ----------------------------------------------------------------------

def test_failed_user_lookup_is_not_remembered_as_unknown(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    ann = jira.add_user("Ann", "ann@example.com")
    for summary in ("One", "Two"):
        jira.add_issue(
            "SRC", "Task", summary, reporter={"emailAddress": "ann@example.com"},
        )
    folder = backup()
    jira.fail("GET", "/user/search", status=503, times=3)
    restore(folder)
    assert jira.by_summary("DST", "Two")["fields"]["reporter"] == {"id": ann}


def test_user_with_a_longer_address_is_not_taken_for_the_reporter(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """The search matches the start of an address, so .co also finds .com."""
    jira.add_user("Other Ann", "ann@example.com")
    jira.add_issue("SRC", "Task", "One", reporter={"emailAddress": "ann@example.co"})
    restore(backup())
    assert "reporter" not in jira.by_summary("DST", "One")["fields"]


def test_user_invited_after_the_first_run_is_found_by_the_second(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    jira.add_issue("SRC", "Task", "One", reporter={"emailAddress": "ann@example.com"})
    folder = backup()
    jira.fail("POST", r"/issue$", status=403)
    restore(folder)
    ann = jira.add_user("Ann", "ann@example.com")
    restore(folder)
    assert jira.by_summary("DST", "One")["fields"]["reporter"] == {"id": ann}


@pytest.mark.parametrize("allowed", [True, False])
def test_lookup_without_a_result_is_not_repeated_for_every_issue(
    jira: FakeJira, backup: Callable, restore: Callable, allowed: bool,
) -> None:
    """Either nobody has the address, or Jira doesn't let us look."""
    for summary in ("One", "Two", "Three"):
        jira.add_issue("SRC", "Task", summary, reporter={"emailAddress": "ann@example.com"})
    folder = backup()
    if not allowed:
        jira.fail("GET", "/user/search", status=403, times=9)
    restore(folder)
    assert len([p for _, p in jira.calls if p.endswith("/user/search")]) == 1
    assert len(jira.project_issues("DST")) == 3


def test_user_who_hides_the_address_is_still_found(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    ann = jira.add_user("Ann", "ann@example.com", show_email=False)
    jira.add_issue("SRC", "Task", "One", reporter={"emailAddress": "ann@example.com"})
    restore(backup())
    assert jira.by_summary("DST", "One")["fields"]["reporter"] == {"id": ann}


# ----------------------------------------------------------------------
# What was private stays private
# ----------------------------------------------------------------------

ADMINS = {"type": "role", "value": "Administrators", "identifier": "Administrators"}


def test_restricted_comment_and_worklog_stay_restricted(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, doc("Salary data"), visibility=ADMINS)
    jira.issues[key]["worklogs"].append({
        "author": {"displayName": "Ann"}, "timeSpentSeconds": 60, "visibility": ADMINS,
        "started": "2026-01-02T10:00:00.000+0000",
    })
    restore(backup())
    issue = jira.by_summary("DST", "One")
    [comment] = jira.restored_comments(issue)
    for item in (comment, issue["worklogs"][0]):
        assert item["visibility"]["type"] == "role"
        assert item["visibility"]["value"] == "Administrators"


def test_internal_note_is_not_shown_to_customers(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, doc("The customer is wrong"), jsdPublic=False)
    jira.add_comment(key, doc("We are looking into it"))
    restore(backup())
    issue = jira.by_summary("DST", "One")
    assert [c["jsdPublic"] for c in jira.restored_comments(issue)] == [False, True]


def test_comment_for_a_role_the_target_lacks_is_never_posted_openly(
    jira: FakeJira, config: JiraConfig, backup: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jira.add_project("DST", roles=[])
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, doc("Salary data", picture()), visibility=ADMINS)
    folder = backup()
    args = ("--restore", folder, "--target", "DST")
    assert _run_cli(monkeypatch, config, *args) == 2
    assert jira.restored_comments(jira.by_summary("DST", "One")) == []
    jira.projects["DST"]["roles"].append("Administrators")
    assert _run_cli(monkeypatch, config, *args) == 0
    assert len(jira.restored_comments(jira.by_summary("DST", "One"))) == 1


def test_lost_security_level_is_announced(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    jira.add_issue("SRC", "Task", "One", security={"id": "10001", "name": "Board only"})
    folder = backup()
    caplog.clear()
    restore(folder)
    assert "security level" in caplog.text
    metadata = text_of(jira.by_summary("DST", "One")["comments"][0]["body"])
    assert "Security Level: Board only" in metadata
