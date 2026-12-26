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
from jira_tool.api_client import MAX_FAILED_READS, JiraClient
from jira_tool.config import JiraConfig
from jira_tool.progress import ProgressTracker, RestoreError
from jira_tool.restore import RestoreManager
from tests.fake_jira import FakeJira, JiraError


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


def test_link_to_an_issue_that_somebody_deleted_is_reported(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    one, two = (jira.add_issue("SRC", "Task", summary) for summary in ("One", "Two"))
    jira.links.append(("Blocks", one, two))
    folder = backup()
    restore(folder, phases={"issues": True})
    del jira.issues[jira.by_summary("DST", "Two")["key"]]
    assert restore(folder, phases={"links": True}) is False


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


def test_status_that_is_too_far_away_is_reported(
    jira: FakeJira, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """Exit code 0 would mean that everything was restored."""
    caplog.set_level(logging.INFO, logger="jira_tool")
    jira.add_issue("SRC", "Task", "Near", status={"name": "In Progress"})
    jira.add_issue("SRC", "Task", "Same")
    for n in range(2):
        jira.add_issue("SRC", "Task", f"Far {n}", status={"name": "Done"})
    args = ("--restore", backup(), "--target", "DST", "--with-statuses")
    for moved, skipped in ((1, 1), (0, 2)):
        assert run_cli(*args) == 2
        assert (
            f"Transitioned: {moved}, Skipped: {skipped}, Not reachable: 2, Failed: 0"
        ) in caplog.text
        assert "    2 statuses that no single transition leads to\n" in caplog.text
        caplog.clear()
    # Somebody has moved them on by hand.
    for n in range(2):
        jira.by_summary("DST", f"Far {n}")["fields"]["status"] = {"name": "In Progress"}
    assert run_cli(*args) == 0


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


def test_network_that_goes_down_in_the_last_phase(
    jira: FakeJira, config: JiraConfig, backup: Callable,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """It stops at the first file instead of trying every one of them."""
    for n in range(6):
        jira.add_attachment(jira.add_issue("SRC", "Task", f"Issue {n}"), "a.txt", b"a")
    folder = backup()
    jira.fail("POST", r"/attachments$", drop=True, times=99, skip=2)
    jira.fail("GET", r"/issue/DST-\d+$", drop=True, times=99, skip=3)
    args = ("--restore", folder, "--target", "DST")
    jira.calls.clear()
    assert _run_cli(monkeypatch, config, *args) == 2
    assert "Connection to Jira lost" in caplog.text
    assert len([path for _, path in jira.calls if path.endswith("/attachments")]) == 3
    jira.failures.clear()
    assert _run_cli(monkeypatch, config, *args) == 0
    files = [i["fields"]["attachment"] for i in jira.project_issues("DST")]
    assert [len(f) for f in files] == [1] * 6


@pytest.mark.parametrize("path, first", [
    (r"/issue$", "/issue"), (r"/comment$", "/comment"), (r"/attachments$", "/attachments"),
])
def test_writes_that_never_get_an_answer_stop_the_run(
    jira: FakeJira, config: JiraConfig, backup: Callable,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, path: str, first: str,
) -> None:
    """Jira can still be read, but nothing that is sent to it comes through."""
    for n in range(6):
        jira.add_attachment(jira.add_issue("SRC", "Task", f"Issue {n}"), "a.txt", b"a")
    folder = backup()
    jira.fail("POST", path, drop=True, times=999)
    args = ("--restore", folder, "--target", "DST")
    jira.calls.clear()
    assert _run_cli(monkeypatch, config, *args) == 2
    assert "Connection to Jira lost" in caplog.text
    # At most three attempts, and one more request to see whether it's only this item.
    assert len([p for method, p in jira.calls if method == "POST" and p.endswith(first)]) <= 4
    jira.failures.clear()
    assert _run_cli(monkeypatch, config, *args) == 0
    assert [
        (len(_metadata(i)), len(i["fields"]["attachment"])) for i in jira.project_issues("DST")
    ] == [(1, 1)] * 6


def test_file_that_a_proxy_does_not_let_through_costs_only_itself(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """Stopping there would keep all files after it out of the target for ever."""
    key = jira.add_issue("SRC", "Task", "One")
    for name, content in (("1.mp4", b"video"), ("2.mp4", b"video"), ("3.txt", b"3")):
        jira.add_attachment(key, name, content)
    folder = backup()
    jira.fail("POST", r"/attachments$", contains="video", drop=True, times=999)
    assert restore(folder) is False
    assert "    2 attachments\n" in caplog.text
    [file] = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert file["filename"] == "3.txt"


@pytest.mark.parametrize("error", [
    PermissionError(13, "in use"), MemoryError(), ValueError("in use by something odd"),
])
def test_file_that_can_not_be_read_costs_only_itself(
    jira: FakeJira, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, error: Exception,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_attachment(key, "locked.txt", b"1")
    jira.add_attachment(key, "good.txt", b"2")
    folder = backup()
    real = JiraClient.upload_file

    def upload(client: JiraClient, path: str, file_path: str, filename: str) -> object:
        if filename == "locked.txt":
            raise error
        return real(client, path, file_path, filename)

    monkeypatch.setattr(JiraClient, "upload_file", upload)
    assert restore(folder) is False
    assert type(error).__name__ in caplog.text or "in use" in caplog.text
    [file] = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert file["filename"] == "good.txt"
    # It was never sent, so there is nothing to look for in the next run.
    state = json.loads(Path(folder, "restore_progress.json").read_text())
    assert state["unconfirmed"]["attachments"] == {}


# ----------------------------------------------------------------------
# The metadata comment
# ----------------------------------------------------------------------

def _metadata(issue: dict) -> list[list[str]]:
    """Return the lines of each metadata comment on an issue."""
    texts = [[text_of(line) for line in c["body"]["content"]] for c in issue["comments"]]
    return [lines for lines in texts if lines[0] == "--- Backup Metadata ---"]


def test_metadata_comment_names_the_epic_of_a_story(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Jira Cloud has it in `parent`, which the restore sets for sub-tasks only."""
    story = jira.add_issue("SRC", "Story", "New form")
    epic = jira.add_issue("SRC", "Epic", "Checkout")
    jira.issues[story]["fields"]["parent"] = {"key": epic, "fields": {"summary": "Checkout"}}
    outside = jira.add_issue("SRC", "Story", "Old form", parent={"key": "GONE-7"})
    restore(backup())
    restored = jira.by_summary("DST", "New form")
    [lines] = _metadata(restored)
    new_epic = jira.by_summary("DST", "Checkout")["key"]
    assert lines[:2] == ["--- Backup Metadata ---", f"Original Key: {story}"]
    assert f"Parent: {epic} - Checkout (now {new_epic})" in lines
    assert "parent" not in restored["fields"]
    [lines] = _metadata(jira.by_summary("DST", "Old form"))
    assert f"Original Key: {outside}" in lines and "Parent: GONE-7" in lines


def test_metadata_comment_finds_story_points_by_name(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Custom fields have another id on every site; the history has their names."""
    key = jira.add_issue(
        "SRC", "Story", "One", customfield_10026=8.0, customfield_10014="SRC-9",
        customfield_10016="Team Blue", customfield_10008="not an epic",
    )
    jira.issues[key]["histories"] = [{"id": "1", "items": [
        {"field": name, "fieldId": field_id} for name, field_id in (
            ("Story Points", "customfield_10026"), ("Epic Link", "customfield_10014"),
        )
    ]}]
    restore(backup())
    [lines] = _metadata(jira.by_summary("DST", "One"))
    assert "Story Points: 8.0" in lines and "Epic Link: SRC-9" in lines
    assert not [line for line in lines if "Team Blue" in line or "not an epic" in line]


def test_metadata_comment_that_was_refused_is_reported_and_made_up_for(
    jira: FakeJira, config: JiraConfig, backup: Callable,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    for summary in ("One", "Two"):
        jira.add_issue("SRC", "Task", summary)
    folder = backup()
    jira.fail("POST", r"/comment$", contains="Original Key: SRC-1", status=403)
    args = ("--restore", folder, "--target", "DST")
    assert _run_cli(monkeypatch, config, *args) == 2
    assert "    1 metadata comments\n" in caplog.text
    assert _run_cli(monkeypatch, config, *args) == 0
    assert _run_cli(monkeypatch, config, *args) == 0
    assert [len(_metadata(issue)) for issue in jira.project_issues("DST")] == [1, 1]


def test_metadata_comment_that_is_refused_again_is_reported_again(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    jira.fail("POST", r"/comment$", contains="Original Key", status=403, times=2)
    for _ in range(2):
        caplog.clear()
        assert restore(folder) is False
        assert "    1 metadata comments\n" in caplog.text
    assert restore(folder) is True


def test_metadata_comment_from_an_older_version_is_not_repeated(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """1.5.2 kept no record of these comments. One of them is missing here."""
    for summary in ("One", "Two"):
        key = jira.add_issue("SRC", "Task", summary)
        # As in a project that was restored itself.
        jira.add_comment(key, doc("--- Backup Metadata ---", "Original Key: OLD-1"))
    folder = backup()
    restore(folder)
    path = Path(folder, "restore_progress.json")
    items = json.loads(path.read_text())["items"]
    del items["metadata"]
    path.write_text(json.dumps({"items": items}))
    del jira.by_summary("DST", "Two")["comments"][0]

    jira.calls.clear()
    assert restore(folder) is True
    assert [len(_metadata(issue)) for issue in jira.project_issues("DST")] == [1, 1]
    # A project can have thousands of issues, so they aren't asked one by one.
    assert ("GET", "/rest/api/3/issue/DST-1/comment") not in jira.calls
    jira.calls.clear()
    assert restore(folder) is True
    assert not [path for _, path in jira.calls if path.endswith("/comment")]


def test_metadata_comment_is_looked_for_one_by_one_if_need_be(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Jira doesn't answer the request for many issues at once."""
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    restore(folder)
    path = Path(folder, "restore_progress.json")
    state = json.loads(path.read_text())
    del state["items"]["metadata"]
    path.write_text(json.dumps(state))
    # The first one looks whether the restored issues are still there.
    jira.fail("POST", "/bulkfetch$", skip=1, status=500, times=99)
    assert restore(folder) is True
    assert len(_metadata(jira.by_summary("DST", "One"))) == 1


# ----------------------------------------------------------------------
# What the backup lacks can't be restored, and that has to be said
# ----------------------------------------------------------------------

def _project_with_files(jira: FakeJira) -> str:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_attachment(key, "kept.txt", b"kept")
    jira.add_attachment(key, "lost.txt", b"lost")
    jira.issues[key]["worklogs"].append({
        "id": "1", "timeSpentSeconds": 60, "started": "2026-01-02T10:00:00.000+0000",
    })
    return key


def test_attachment_that_the_backup_could_not_download(
    jira: FakeJira, config: JiraConfig, backup: Callable,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="jira_tool")
    _project_with_files(jira)
    jira.fail("GET", "^/media/", skip=1, status=500, times=3)
    folder = backup()
    caplog.clear()
    args = ("--restore", folder, "--target", "DST")
    for _ in range(2):
        assert _run_cli(monkeypatch, config, *args) == 2
        assert "the manifest says that the backup is incomplete" in caplog.text
        assert "SRC-1 10003_lost.txt (not in the backup)" in caplog.text
        assert "The backup itself lacks something" in caplog.text
        assert "    1 attachments\n" in caplog.text
        assert "[OK] Restore complete" not in caplog.text
        caplog.clear()
    [file] = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert file["filename"] == "kept.txt"


def test_backup_of_an_older_version_in_which_no_download_worked(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """It is not one that was made without attachments on purpose."""
    _project_with_files(jira)
    jira.fail("GET", "^/media/", status=500, times=99)
    path = Path(backup(), "manifest.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["options"], manifest["verification"]["attachments_failed"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert restore(str(path.parent)) is False
    assert "    2 attachments\n" in caplog.text


def test_attachment_that_an_older_version_saved_only_in_part(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    _project_with_files(jira)
    folder = backup()
    [path] = Path(folder, "attachments", "SRC-1").glob("*_lost.txt")
    path.write_bytes(b"lo")
    assert restore(folder) is False
    assert "SRC-1 10003_lost.txt (2 bytes instead of 4)" in caplog.text
    # Half a file may still be better than none.
    assert len(jira.by_summary("DST", "One")["fields"]["attachment"]) == 2


def test_backup_that_was_interrupted(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """No manifest, and nothing of what comes after the issues."""
    _project_with_files(jira)
    folder = Path(backup())
    (folder / "manifest.json").unlink()
    (folder / "worklogs" / "worklogs.json").unlink()
    for path in (folder / "attachments" / "SRC-1").iterdir():
        path.unlink()
    (folder / "attachments" / "SRC-1").rmdir()
    (folder / "attachments").rmdir()
    assert restore(str(folder)) is False
    assert "no readable manifest.json" in caplog.text
    assert "    1 worklogs\n" in caplog.text and "    2 attachments\n" in caplog.text


def test_missing_manifest_alone_is_only_a_warning(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    _project_with_files(jira)
    folder = backup()
    Path(folder, "manifest.json").unlink()
    assert restore(folder) is True
    assert "no readable manifest.json" in caplog.text


@pytest.mark.parametrize("has_options", [True, False])
def test_backup_without_attachments_and_worklogs_on_purpose(
    jira: FakeJira, config: JiraConfig, backup: Callable, restore: Callable,
    caplog: pytest.LogCaptureFixture, has_options: bool,
) -> None:
    """The settings left them out. Before 1.6.0 the manifest didn't say so."""
    caplog.set_level(logging.INFO, logger="jira_tool")
    _project_with_files(jira)
    config.include_attachments = config.include_worklogs = False
    folder = backup()
    if not has_options:
        path = Path(folder, "manifest.json")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        del manifest["options"]
        path.write_text(json.dumps(manifest), encoding="utf-8")
    assert restore(folder) is True
    assert "made without attachments" in caplog.text
    assert "made without worklogs" in caplog.text


@pytest.mark.parametrize("path, lacks", [
    ("/comment$", "5 comments"), ("/worklog$", "1 worklogs"), ("/changelog$", ""),
])
def test_data_that_the_backup_could_not_read(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    path: str, lacks: str,
) -> None:
    """The history doesn't count: no restore could bring that back."""
    key = _project_with_files(jira)
    for n in range(25):
        jira.add_comment(key, doc(f"comment {n}"))
    jira.issues[key]["histories"] = [{"id": str(n)} for n in range(50)]
    jira.fail("GET", path, status=500, times=3)
    folder = backup()
    caplog.clear()
    assert restore(folder) is not bool(lacks)
    assert "could not be read from Jira: SRC-1" in caplog.text
    assert f"    {lacks}\n" in caplog.text or not lacks


def test_issues_that_the_backup_lacks(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    jira.fail("POST", "/approximate-count$", status=200, body={"count": 40})
    folder = backup()
    assert restore(folder) is False
    assert "    39 issues\n" in caplog.text


def test_one_issue_less_than_jira_counts_is_no_gap(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """The number is approximate, and the backup lets 1 % pass as well."""
    for n in range(100):
        jira.add_issue("SRC", "Task", f"Issue {n}")
    jira.fail("POST", "/approximate-count$", status=200, body={"count": 101})
    assert restore(backup(), dry_run=True) is True


@pytest.mark.parametrize("status", [401, 403])
def test_people_whom_jira_refuses_to_look_up_are_counted(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    status: int,
) -> None:
    """A token without the scope for it: nobody has a reporter, and the run said just OK."""
    jira.add_user("Ann", "ann@example.com")
    for summary in ("One", "Two"):
        jira.add_issue("SRC", "Task", summary, reporter={"emailAddress": "ann@example.com"})
    folder = backup()
    jira.fail("GET", "/user/search$", status=status)
    assert restore(folder) is True
    assert "    2 issue(s) without reporter\n" in caplog.text
    assert "without assignee" not in caplog.text


def test_person_whose_lookup_never_works_does_not_block_the_rest(
    jira: FakeJira, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Their issues come one after the other, and five useless reads end a run."""
    for n in range(12):
        who = "broken" if n < 6 else f"p{n}"
        jira.add_issue("SRC", "Task", f"Issue {n}", reporter={"emailAddress": f"{who}@example.com"})
    folder, real = backup(), jira._user_search

    def search(query: str) -> list[dict]:
        if query.startswith("broken"):
            raise JiraError(500)
        return real(query)

    monkeypatch.setattr(jira, "_user_search", search)
    assert restore(folder) is False
    assert len(jira.project_issues("DST")) == 6


@pytest.mark.parametrize("fault", [{"status": 504}, {"hang": True}])
def test_comments_are_asked_for_one_by_one_before_the_run_ends(
    jira: FakeJira, config: JiraConfig, client: JiraClient, tmp_path: Path, fault: dict,
) -> None:
    """Jira can't give the comments of 100 issues at once, and there are six times as many."""
    config.read_timeout, config.max_retries = 0.3, 1
    client.max_failed_reads = MAX_FAILED_READS
    (tmp_path / "key_mapping.json").write_text(
        json.dumps({f"SRC-{n}": f"DST-{n}" for n in range(1, 601)}),
    )
    jira.fail("POST", "/bulkfetch$", contains='"comment"', times=99, **fault)
    manager = RestoreManager(client, config, ProgressTracker(str(tmp_path)))
    manager._find_unrecorded_metadata()
    assert len([call for call in jira.calls if "bulkfetch" in call[1]]) == 3


@pytest.mark.parametrize("dry_run", [False, True])
def test_last_lines_do_not_advise_what_can_not_help(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    dry_run: bool,
) -> None:
    """A deleted issue isn't created again, however often the restore runs."""
    for summary in ("One", "Two"):
        jira.add_issue("SRC", "Task", summary)
    folder = backup()
    assert restore(folder) is True
    del jira.issues["DST-2"]
    assert restore(folder, dry_run=dry_run) is False
    assert "Run the same restore again to retry" not in caplog.text
    assert ("tries again what another run can still restore" in caplog.text) is not dry_run


def test_damaged_issues_json_stops_before_anything_is_written(
    jira: FakeJira, config: JiraConfig, backup: Callable,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    _project_with_files(jira)
    folder = backup()
    path = Path(folder, "issues.json")
    path.write_text(path.read_text(encoding="utf-8")[:-20], encoding="utf-8")
    assert _run_cli(monkeypatch, config, "--restore", folder, "--target", "DST") == 1
    assert "issues.json is damaged" in capsys.readouterr().out
    assert jira.project_issues("DST") == []


@pytest.mark.parametrize("damage", [lambda issue: issue.pop("key"), lambda issue: None])
def test_issue_without_a_key_stops_before_anything_is_written(
    jira: FakeJira, config: JiraConfig, backup: Callable, damage: Callable,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    """One wrong letter in the word "key" is enough, and it is valid JSON."""
    _project_with_files(jira)
    folder = backup()
    path = Path(folder, "issues.json")
    issues = json.loads(path.read_text(encoding="utf-8"))
    issues[-1] = issues[-1] if damage(issues[-1]) else None
    path.write_text(json.dumps(issues), encoding="utf-8")
    assert _run_cli(monkeypatch, config, "--restore", folder, "--target", "DST") == 1
    assert "issues.json is damaged" in capsys.readouterr().out
    assert jira.project_issues("DST") == []


def test_damaged_worklogs_json_does_not_cost_the_attachments(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    _project_with_files(jira)
    folder = backup()
    Path(folder, "worklogs", "worklogs.json").write_text('{"SRC-1": [')
    assert restore(folder) is False
    assert "worklogs.json is damaged" in caplog.text and "    1 worklogs\n" in caplog.text
    assert len(jira.by_summary("DST", "One")["fields"]["attachment"]) == 2


@pytest.mark.parametrize("damage", ["damaged", "missing"])
def test_lost_worklogs_of_a_project_that_hides_the_field(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    damage: str,
) -> None:
    """Then the issues don't say how many there were."""
    _project_with_files(jira)
    jira.hidden_fields = {"worklog"}
    folder = backup()
    path = Path(folder, "worklogs", "worklogs.json")
    if damage == "damaged":
        path.write_text(path.read_text()[:40])
    else:
        path.unlink()
    assert restore(folder) is False
    assert f"worklogs.json is {damage}" in caplog.text and "nobody knows how many" in caplog.text
    assert "    1 or more worklogs\n" in caplog.text


def test_missing_worklogs_of_a_project_that_has_none(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    Path(folder, "worklogs", "worklogs.json").unlink()
    assert restore(folder) is True


def test_backup_of_an_empty_project(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """It has no worklogs.json, because there was nothing to ask for."""
    assert restore(backup()) is True


def test_phases_without_a_single_one_switched_on_are_refused(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    with pytest.raises(RestoreError, match="phase"):
        restore(folder, phases={"issues": False, "comments": False})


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


@pytest.mark.parametrize("field, line", [
    ("priority", "Priority: High"), ("reporter", "Reporter: ann@example.com"),
    ("assignee", "Assignee: ann@example.com"), ("labels", "Labels: web, customer-42"),
])
def test_field_missing_from_the_create_screen(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    field: str, line: str,
) -> None:
    """The issue comes without it, the metadata comment has the value, and the last
    lines say for how many issues that is so.
    """
    caplog.set_level(logging.INFO, logger="jira_tool")
    jira.add_user("Ann", "ann@example.com")
    jira.add_project("DST", off_screen=[field])
    for summary in ("One", "Two", "Three"):
        jira.add_issue(
            "SRC", "Task", summary, priority={"name": "High"}, labels=["web", "customer-42"],
            reporter={"emailAddress": "ann@example.com"},
            assignee={"emailAddress": "ann@example.com", "displayName": None},
            components=[{"name": "missing"}] if summary == "Three" else [],
        )
    jira.add_issue("SRC", "Task", "Plain")  # it has none of them, so it lacks nothing
    folder = backup()
    assert restore(folder) is False
    for summary in ("One", "Two"):
        issue = jira.by_summary("DST", summary)
        assert not issue["fields"].get(field)
        kept = {"priority", "reporter", "assignee", "labels"} - {field}
        assert all(issue["fields"][k] for k in kept)
        [lines] = _metadata(issue)
        assert line in lines
    assert f"    2 issue(s) without {field}\n" in caplog.text  # "Three" isn't there at all
    caplog.clear()
    jira.projects["DST"]["components"].append("missing")
    assert restore(folder) is True
    assert f"    1 issue(s) without {field}\n" in caplog.text
    assert caplog.records[-1].getMessage().endswith("[OK] Restore complete.")


def test_fields_that_jira_refuses_one_after_the_other(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    jira.add_project("DST", off_screen=["priority"])
    jira.add_issue("SRC", "Task", "One", priority={"name": "High"}, labels=["web"])
    folder = backup()
    jira.fail(
        "POST", r"/issue$", contains='"labels"', status=400, times=9,
        body={"errorMessages": [], "errors": {"labels": "not allowed"}},
    )
    assert restore(folder) is True
    for name in ("labels", "priority"):
        assert f"    1 issue(s) without {name}\n" in caplog.text


def test_refused_fields_are_counted_if_the_connection_is_lost_later(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """The next run skips the issue, so it can't say that any more."""
    jira.add_project("DST", off_screen=["labels"])
    jira.add_comment(jira.add_issue("SRC", "Task", "One", labels=["web"]), doc("Hi"))
    folder = backup()
    jira.fail("POST", r"/comment$", contains="Hi", drop=True, times=9)
    jira.fail("GET", r"/comment$", drop=True, times=9)
    assert restore(folder) is False
    assert "Connection to Jira lost" in caplog.text
    assert "    1 issue(s) without labels\n" in caplog.text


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
    jira.fail("POST", r"/issue$", status=200, body="<html>Sign in</html>", times=3)
    args = ("--restore", folder, "--target", "DST")
    assert _run_cli(monkeypatch, config, *args) == 2
    assert _run_cli(monkeypatch, config, *args) == 0
    assert len(jira.project_issues("DST")) == 1


def test_sign_in_page_is_not_recorded_as_restored(
    jira: FakeJira, config: JiraConfig, backup: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same page as the answer to everything that comes after the issues."""
    _project_with_one_of_everything(jira)
    folder = backup()
    for path, text in (
        ("/issueLink$", ""), ("/comment$", "A comment on Two"),
        ("/worklog$", ""), ("/attachments$", ""),
    ):
        jira.fail(
            "POST", path, contains=text, status=200, body="<html>Sign in</html>", times=3,
        )
    args = ("--restore", folder, "--target", "DST")
    assert _run_cli(monkeypatch, config, *args) == 2
    assert _run_cli(monkeypatch, config, *args) == 0
    _assert_two_is_complete(jira)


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


@pytest.mark.parametrize("person", ["reporter", "assignee"])
@pytest.mark.parametrize("fault", [
    {"status": 503}, {"status": 429, "headers": {"Retry-After": "0"}},
    {"status": 200, "body": "<html>Sign in</html>"}, {"cut": True},
    {"status": 200, "body": {}},
], ids=["503", "429", "html", "cut", "no list"])
def test_issue_waits_if_nobody_can_say_whether_a_person_is_there(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    fault: dict, person: str,
) -> None:
    """Created without the person it would stay like that: the next run skips it."""
    ann = jira.add_user("Ann", "ann@example.com")
    jira.add_issue("SRC", "Task", "One", **{person: {"emailAddress": "ann@example.com"}})
    folder = backup()
    jira.fail("GET", "/user/search$", times=1 if fault.get("body") == {} else 3, **fault)
    assert restore(folder) is False
    assert "    1 issues\n" in caplog.text
    assert jira.project_issues("DST") == []
    assert restore(folder) is True
    assert jira.by_summary("DST", "One")["fields"][person] == {"id": ann}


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


def test_metadata_comment_is_not_a_reply_to_the_customer(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """In a service project a comment is public unless it says otherwise: see jsdPublic
    in the reference of /issue/{issueIdOrKey}/comment.
    """
    jira.add_issue("SRC", "Task", "One", security={"name": "Board only"})
    restore(backup())
    [metadata] = jira.by_summary("DST", "One")["comments"]
    assert "Security Level: Board only" in text_of(metadata["body"])
    assert metadata["jsdPublic"] is False


@pytest.mark.parametrize("times", [1, 9])
def test_metadata_comment_is_never_posted_openly(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    times: int,
) -> None:
    """If Jira refuses the text, a simpler one is tried, as for any internal note. If it
    refuses the note itself, that is missing and reported.
    """
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    jira.fail("POST", r"/comment$", contains="sd.public.comment", status=400, times=times)
    assert restore(folder) is (times == 1)
    assert ("    1 metadata comments\n" in caplog.text) is (times == 9)
    comments = jira.by_summary("DST", "One")["comments"]
    assert [c["jsdPublic"] for c in comments] == [False] * (times == 1)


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
