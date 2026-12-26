# tests/test_restore_once.py — Nothing is created twice, whatever happens to the answers
# Author: David Malko

"""A lost answer doesn't tell whether Jira has carried out the request.

`after=True` means that it has. The restore has to find out before it sends
anything again: in the same run if it can, otherwise at the start of the next.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from jira_tool.api_client import JiraClient
from jira_tool.config import JiraConfig
from jira_tool.progress import ProgressTracker, RestoreError
from jira_tool.restore import RestoreManager
from tests.fake_jira import FakeJira, JiraError
from tests.test_restore_end_to_end import comment_texts, doc, picture

EVERYTHING = dict.fromkeys(
    ("issues", "links", "comments", "worklogs", "attachments", "statuses"), True,
)
HTML = "<html>Sign in</html>"

# What a restore sends to create something: the path, and a text in the request.
WRITES = {
    "issue": (r"/issue$", '"Two"'),
    "metadata": (r"/comment$", "Original Key: SRC-2"),
    "link": (r"/issueLink$", ""),
    "comment": (r"/comment$", "A comment on Two"),
    "worklog": (r"/worklog$", ""),
    "file": (r"/attachments$", ""),
    "status": (r"/transitions$", ""),
}


@pytest.fixture
def project(jira: FakeJira) -> None:
    """One of everything that a restore creates."""
    one = jira.add_issue("SRC", "Task", "One")
    two = jira.add_issue("SRC", "Task", "Two", status={"name": "In Progress"})
    jira.links.append(("Blocks", one, two))
    jira.add_comment(two, doc("A comment on Two"))
    jira.issues[two]["worklogs"].append({
        "author": {"displayName": "Ann"}, "timeSpentSeconds": 3600,
        "started": "2026-01-02T10:00:00.000+0000", "comment": doc("Half a day"),
    })
    jira.add_attachment(two, "two.txt", b"2")


@pytest.fixture
def folder(project: None, backup: Callable) -> str:
    """A backup of that project."""
    return backup()


def _lose(jira: FakeJira, kind: str, **fault: Any) -> None:
    """Let the answer to one kind of write get lost."""
    pattern, contains = WRITES[kind]
    jira.fail("POST", pattern, contains=contains, **fault)


def _sent(jira: FakeJira, kind: str) -> int:
    """Count how often a write was sent (a comment includes the metadata)."""
    return sum(
        method == "POST" and path.endswith(WRITES[kind][0].rstrip("$"))
        for method, path in jira.calls
    )


def _assert_everything_once(jira: FakeJira) -> None:
    one, two = jira.by_summary("DST", "One"), jira.by_summary("DST", "Two")
    assert jira.links[1:] == [("Blocks", one["key"], two["key"])]
    assert comment_texts(jira, two) == [
        "[Originally by Ann Source on 2026-01-02]A comment on Two",
    ]
    assert [len(issue["comments"]) for issue in (one, two)] == [1, 2]
    assert len(two["worklogs"]) == 1
    assert [a["filename"] for a in two["fields"]["attachment"]] == ["two.txt"]
    assert two["fields"]["status"] == {"name": "In Progress"}


# ----------------------------------------------------------------------
# Settled in the same run
# ----------------------------------------------------------------------

@pytest.mark.parametrize("fault", [
    {"status": 500}, {"status": 500, "after": True},
    {"status": 504}, {"status": 504, "after": True},
    {"status": 200, "body": HTML}, {"status": 200, "body": HTML, "after": True},
    {"drop": True}, {"drop": True, "after": True}, {"cut": True},
], ids=[
    "500", "500-after", "504", "504-after", "html", "html-after", "drop", "drop-after", "cut",
])
@pytest.mark.parametrize("kind", WRITES)
def test_lost_answer(
    jira: FakeJira, folder: str, restore: Callable, kind: str, fault: dict,
) -> None:
    _lose(jira, kind, **fault)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)
    before = json.dumps(jira.issues, sort_keys=True)
    assert restore(folder, phases=EVERYTHING) is True
    assert json.dumps(jira.issues, sort_keys=True) == before


@pytest.mark.parametrize("carried_out", [True, False])
@pytest.mark.parametrize("kind", WRITES)
def test_answer_that_takes_too_long(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str, restore: Callable,
    monkeypatch: pytest.MonkeyPatch, kind: str, carried_out: bool,
) -> None:
    """READ_TIMEOUT is over before the answer comes. Uploads have a limit of their own."""
    config.read_timeout = 0.2
    monkeypatch.setattr("jira_tool.api_client.UPLOAD_TIMEOUT", 0.2)
    real, (pattern, contains) = client.session.request, WRITES[kind]
    late: list[str] = []

    def request(method: str, url: str, **options: Any) -> object:
        """Give any other request more time: a busy machine may need it."""
        if late or method != "POST" or not re.search(pattern, url) or (
            contains not in json.dumps(options.get("json"))
        ):
            options["timeout"] = 9
        else:
            late.append(url)
        return real(method, url, **options)

    monkeypatch.setattr(client.session, "request", request)
    _lose(jira, kind, hang=True, after=carried_out)
    started = time.monotonic()
    assert restore(folder, phases=EVERYTHING) is True
    assert time.monotonic() - started < 9
    _assert_everything_once(jira)


@pytest.mark.parametrize("carried_out", [True, False])
@pytest.mark.parametrize("kind", ["issue", "metadata", "comment", "worklog", "file"])
def test_answer_that_does_not_name_what_was_created(
    jira: FakeJira, folder: str, restore: Callable, kind: str, carried_out: bool,
) -> None:
    """JSON, but not from Jira: each of these answers has an id otherwise."""
    _lose(jira, kind, status=200, body={}, after=carried_out)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


@pytest.mark.parametrize("kind", WRITES)
def test_write_that_never_gets_through(
    jira: FakeJira, folder: str, restore: Callable, kind: str,
) -> None:
    """It is looked for after every attempt, so it isn't an open question."""
    _lose(jira, kind, status=503, times=3)
    assert restore(folder, phases=EVERYTHING) is False
    state = json.loads(Path(folder, "restore_progress.json").read_text())
    assert not any(state["unconfirmed"].values())
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


@pytest.mark.parametrize("kind", ["issue", "comment", "worklog"])
def test_write_that_arrives_after_the_run_has_given_up(
    jira: FakeJira, folder: str, restore: Callable, kind: str,
) -> None:
    """Behind a gateway that has timed out, Jira may go on for a long time."""
    _lose(jira, kind, status=504, times=2)
    _lose(jira, kind, status=504, late=True)
    assert restore(folder) is False
    jira.finish_late()
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


@pytest.mark.parametrize("fault", [
    {"status": 429, "headers": {"Retry-After": "0"}}, {"status": 403},
])
def test_clear_refusal_needs_no_look(
    jira: FakeJira, folder: str, restore: Callable, fault: dict,
) -> None:
    _lose(jira, "issue", **fault)
    restore(folder, phases={"issues": True})
    # Only the one for the numbers that the project has already.
    assert len([path for _, path in jira.calls if path.endswith("/bulkfetch")]) == 1


def test_dry_run_of_every_phase_writes_nothing(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """The issues are there already, so each of these requests would get through."""
    restore(folder, phases={"issues": True})
    before = json.dumps([jira.issues, jira.links], sort_keys=True)
    assert restore(folder, phases=EVERYTHING, dry_run=True) is True
    assert json.dumps([jira.issues, jira.links], sort_keys=True) == before


# ----------------------------------------------------------------------
# Settled by the next run
# ----------------------------------------------------------------------

# What a restore asks to find each of them. For an issue one request passes first:
# before a run creates any, it reads which numbers the project has already.
LOOKS = {
    "issue": ("POST", "/bulkfetch$"), "metadata": ("GET", "/comment$"),
    "link": ("GET", r"/DST-\d+$"), "comment": ("GET", "/comment$"),
    "worklog": ("GET", "/worklog$"), "file": ("GET", r"/DST-\d+$"),
    "status": ("GET", r"/DST-\d+$"),
}


@pytest.mark.parametrize("carried_out", [True, False])
@pytest.mark.parametrize("kind", ["issue", "metadata", "link", "comment", "worklog"])
def test_look_that_fails_leaves_it_to_the_next_run(
    jira: FakeJira, folder: str, restore: Callable, kind: str, carried_out: bool,
) -> None:
    _lose(jira, kind, status=502, after=carried_out)
    jira.fail(*LOOKS[kind], skip=int(kind == "issue"), status=500, times=99)
    assert restore(folder) is False
    jira.failures.clear()
    sent = _sent(jira, kind)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)
    if carried_out:
        assert _sent(jira, kind) == sent


# How often these phases read an issue, or the numbers in the project, before that.
READS_BEFORE = {"issue": 1, "file": 1, "status": 3}


@pytest.mark.parametrize("kind", WRITES)
def test_look_that_gets_an_answer_of_something_else_is_no_look(
    jira: FakeJira, folder: str, restore: Callable, kind: str,
) -> None:
    """It is JSON, but without what was asked for. Taken for "it isn't there" it would
    lead to a second one.
    """
    _lose(jira, kind, status=502, after=True)
    jira.fail(*LOOKS[kind], skip=READS_BEFORE.get(kind, 0), status=200, body={}, times=99)
    assert restore(folder, phases=EVERYTHING) is False
    jira.failures.clear()
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


@pytest.mark.parametrize("carried_out", [True, False])
@pytest.mark.parametrize("kind", WRITES)
def test_connection_that_is_gone_with_the_answer(
    jira: FakeJira, folder: str, restore: Callable, caplog: pytest.LogCaptureFixture,
    kind: str, carried_out: bool,
) -> None:
    """Nothing gets through any more, so the look fails as well."""
    _lose(jira, kind, drop=True, after=carried_out)
    jira.fail(*LOOKS[kind], drop=True, skip=READS_BEFORE.get(kind, 0), times=99)
    assert restore(folder, phases=EVERYTHING) is False
    assert "Connection to Jira lost" in caplog.text
    jira.failures.clear()
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


class Killed(BaseException):
    """Stands for a closed window, a crash or a power cut: no handler runs."""


@pytest.mark.parametrize("kind", ["issue", "metadata", "link", "comment", "worklog", "file"])
def test_program_that_ends_right_after_a_write(
    jira: FakeJira, folder: str, restore: Callable, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    """Jira has created the item, and the state file doesn't say so yet."""
    phase = {"metadata": "metadata", "file": "attachments"}.get(kind, f"{kind}s")
    real_map, real_mark = ProgressTracker.map_key, ProgressTracker.mark_item_done

    def map_key(tracker: ProgressTracker, orig_key: str, cloud_key: str) -> None:
        if phase == "issues" and orig_key == "SRC-2":
            raise Killed
        real_map(tracker, orig_key, cloud_key)

    def mark_item_done(tracker: ProgressTracker, in_phase: str, item_id: str) -> None:
        if in_phase == phase and not item_id.startswith("SRC-1"):
            raise Killed
        real_mark(tracker, in_phase, item_id)

    with monkeypatch.context() as patch:
        patch.setattr(ProgressTracker, "map_key", map_key)
        patch.setattr(ProgressTracker, "mark_item_done", mark_item_done)
        with pytest.raises(Killed):
            restore(folder)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


def test_program_that_ends_between_the_two_state_files(
    jira: FakeJira, folder: str, restore: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key mapping has the issue, and the other file still calls it open. By the
    next run somebody else has created one with the same summary.
    """
    def end(tracker: ProgressTracker, phase: str, item_id: str) -> None:
        if item_id == "SRC-2":
            raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(ProgressTracker, "clear_unconfirmed", end)
        with pytest.raises(Killed):
            restore(folder)
    before = json.loads(Path(folder, "key_mapping.json").read_text())
    stranger = jira.add_issue("DST", "Task", "Two")
    assert restore(folder, phases=EVERYTHING) is True
    assert json.loads(Path(folder, "key_mapping.json").read_text()) == before
    assert jira.issues.pop(stranger)["comments"] == []
    _assert_everything_once(jira)


def test_issue_is_settled_even_if_the_next_run_creates_none(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    _lose(jira, "issue", status=502, after=True)
    jira.fail(*LOOKS["issue"], skip=1, status=500, times=99)
    restore(folder, phases={"issues": True})
    jira.failures.clear()
    assert restore(folder, phases={"comments": True}) is True
    assert len(comment_texts(jira, jira.by_summary("DST", "Two"))) == 1


# ----------------------------------------------------------------------
# Which issue is it?
# ----------------------------------------------------------------------

def test_issue_is_found_although_search_does_not_know_it_yet(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    jira.search_is_behind = True
    _lose(jira, "issue", status=504, after=True)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


@pytest.mark.parametrize("behind", [False, True])
@pytest.mark.parametrize("lost, carried_out", [(1, True), (2, True), (1, False), (2, False)])
@pytest.mark.parametrize("left", [0, 3])
def test_first_issues_of_a_project_from_which_issues_were_deleted(
    jira: FakeJira, project: None, backup: Callable, restore: Callable,
    left: int, lost: int, carried_out: bool, behind: bool,
) -> None:
    """Numbers are never used again, so the first new one can be any. Neither
    search nor the next numbers show the issue, until another one is created.
    """
    jira.add_issue("SRC", "Task", "Three")
    for n in range(left):
        jira.add_issue("DST", "Task", f"Old {n}")
    jira.projects["DST"]["last_number"] = 5000
    folder = backup()
    jira.search_is_behind = behind
    jira.fail("POST", r"/issue$", status=502, after=carried_out, times=lost)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)
    assert len(jira.project_issues("DST")) == left + 3


@pytest.mark.parametrize("carried_out", [True, False])
def test_only_issue_of_a_backup(
    jira: FakeJira, backup: Callable, restore: Callable, carried_out: bool,
) -> None:
    """Nothing else is created that could show the numbers of the project, so
    search is the only one to ask.
    """
    jira.projects["DST"]["last_number"] = 5000
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    jira.fail("POST", r"/issue$", status=503, after=carried_out)
    assert restore(folder) is True
    jira.by_summary("DST", "One")


def test_last_issue_is_right_after_those_of_the_run_before(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """Search doesn't know those yet, but the key mapping does."""
    jira.projects["DST"]["last_number"] = 5000
    jira.search_is_behind = True
    _lose(jira, "issue", status=403)
    assert restore(folder) is False
    _lose(jira, "issue", status=502, after=True)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


def test_older_issue_that_only_the_key_mapping_shows_to_be_older(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """Search knows neither that one nor the one that the first run has created."""
    jira.projects["DST"]["last_number"] = 4989
    old = jira.add_issue("DST", "Task", "Two")
    jira.issues[old]["indexed"] = False
    jira.projects["DST"]["last_number"] = 5000
    jira.search_is_behind = True
    _lose(jira, "issue", status=403)
    assert restore(folder) is False
    _lose(jira, "issue", status=502)
    assert restore(folder) is True
    assert jira.issues[old]["comments"] == []
    assert len(jira.project_issues("DST")) == 3


@pytest.mark.parametrize("retries", [1, 3])
def test_no_issue_is_sent_more_often_than_the_setting_allows(
    jira: FakeJira, config: JiraConfig, folder: str, restore: Callable, retries: int,
) -> None:
    """Also if the restore comes back to it at the end of the pass."""
    config.max_retries = retries
    jira.fail("POST", r"/issue$", contains='"One"', status=503, times=99)
    assert restore(folder) is False
    assert _sent(jira, "issue") == retries + 1  # and "Two" once


@pytest.mark.parametrize("summary, key", [("One", "SRC-1"), ("Two", "SRC-2")])
def test_issue_that_was_not_created_is_settled_at_the_start_of_the_next_run(
    jira: FakeJira, folder: str, restore: Callable, caplog: pytest.LogCaptureFixture,
    summary: str, key: str,
) -> None:
    """The issue that the first run did create shows which numbers to look at."""
    caplog.set_level(logging.INFO, logger="jira_tool")
    jira.projects["DST"]["last_number"] = 5000
    jira.fail("POST", r"/issue$", contains=f'"{summary}"', status=502)
    jira.fail(*LOOKS["issue"], skip=1, status=500, times=99)
    assert restore(folder, phases={"issues": True}) is False
    jira.failures.clear()
    restore(folder, phases={"links": True})
    assert f"{key} was not created" in caplog.text
    state = json.loads(Path(folder, "restore_progress.json").read_text())
    assert state["unconfirmed"]["issues"] == {}


def test_look_that_fails_for_a_moment_is_made_up_for_in_the_same_run(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """A sub-task needs its parent, so that has to be clear before its turn."""
    parent = jira.add_issue("SRC", "Task", "Parent")
    jira.add_issue("SRC", "Sub-task", "Child", parent={"key": parent})
    jira.add_issue("SRC", "Task", "Another")
    folder = backup()
    jira.fail("POST", r"/issue$", contains="Parent", status=502, after=True)
    jira.fail(*LOOKS["issue"], skip=1, status=500, times=3)
    assert restore(folder) is True
    new_parent = jira.by_summary("DST", "Parent")["key"]
    assert jira.by_summary("DST", "Child")["fields"]["parent"] == {"key": new_parent}


def test_issue_that_somebody_else_creates_meanwhile_is_not_taken_for_ours(
    jira: FakeJira, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It has the same summary, but a lower number than one that this run has created."""
    for summary in ("One", "Two", "Three"):
        jira.add_issue("SRC", "Task", summary)
    folder = backup()
    real, strangers = FakeJira._create_issue, []

    def in_a_busy_project(server: FakeJira, body: dict) -> dict:
        if body["fields"]["summary"] == "Two":
            strangers.append(server.add_issue("DST", "Task", "Three"))
        return real(server, body)

    monkeypatch.setattr(FakeJira, "_create_issue", in_a_busy_project)
    jira.fail("POST", r"/issue$", contains='"Three"', status=502)
    assert restore(folder) is True
    assert jira.issues[strangers[0]]["comments"] == []
    assert len(jira.project_issues("DST")) == 4


def test_issue_behind_a_gap_and_the_issues_of_others_is_found(
    jira: FakeJira, folder: str, restore: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jira.search_is_behind = True
    real = FakeJira._create_issue

    def in_a_busy_project(server: FakeJira, body: dict) -> dict:
        for n in range(150):
            server.add_issue("DST", "Task", f"Somebody else's {n}")
        server.projects["DST"]["last_number"] += 30
        return real(server, body)

    monkeypatch.setattr(FakeJira, "_create_issue", in_a_busy_project)
    _lose(jira, "issue", status=504, after=True)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


def test_issue_that_jira_can_not_read_right_now_is_an_open_question(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """Jira names it as unreadable, which is not the same as "not there"."""
    jira.search_is_behind = True
    jira.unreadable = {"DST-2"}
    _lose(jira, "issue", status=502, after=True)
    assert restore(folder) is False
    assert len(jira.project_issues("DST")) == 2
    jira.unreadable = set()
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


@pytest.mark.parametrize("carried_out", [True, False])
def test_older_issue_with_the_same_summary_is_not_taken_for_ours(
    jira: FakeJira, backup: Callable, restore: Callable, carried_out: bool,
) -> None:
    old = [jira.add_issue("DST", "Task", "One") for _ in range(3)]
    jira.add_issue("SRC", "Task", "One")
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    jira.fail("POST", r"/issue$", status=502, after=carried_out)
    assert restore(folder) is True
    mapped = json.loads(Path(folder, "key_mapping.json").read_text()).values()
    assert len(set(mapped)) == 2
    assert not set(mapped) & set(old)
    assert len(jira.project_issues("DST")) == 5


@pytest.mark.parametrize("carried_out", [True, False])
@pytest.mark.parametrize("others", [1, 250])
def test_issue_that_search_does_not_know_yet_is_not_taken_for_ours(
    jira: FakeJira, backup: Callable, restore: Callable, others: int, carried_out: bool,
) -> None:
    """Somebody has created it a minute ago, or another restore into the same project."""
    jira.search_is_behind = True
    old = [jira.add_issue("DST", "Task", "Weekly report") for _ in range(others)]
    for key in old:
        jira.issues[key]["indexed"] = False
    jira.add_comment(jira.add_issue("SRC", "Task", "Weekly report"), doc("ours"))
    folder = backup()
    jira.fail("POST", r"/issue$", status=502, after=carried_out)
    assert restore(folder) is True
    assert not [key for key in old if jira.issues[key]["comments"]]
    assert len(jira.project_issues("DST")) == others + 1


def test_numbers_of_issues_that_were_moved_away(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """They are used up, but Jira gives the issues back under other keys, whose
    numbers say nothing about this project.
    """
    for n in range(1, 121):
        jira.add_issue("DST", "Task", "Two")
        jira.move_issue(f"DST-{n}", f"NEW-{9000 + n}")
    jira.fail("POST", r"/issue$", status=502, after=True, times=2)
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


@pytest.mark.parametrize("lost", [1, 2])
def test_first_issues_are_found_behind_many_others(
    jira: FakeJira, backup: Callable, restore: Callable, lost: int,
) -> None:
    """The numbers go on at 5001, and the look fails as long as the first run lasts.
    That one creates more than 100 other issues.
    """
    for n in range(130):
        jira.add_issue("SRC", "Task", f"Issue {n}")
    folder = backup()
    jira.projects["DST"]["last_number"] = 5000
    jira.fail("POST", r"/issue$", status=502, after=True, times=lost)
    jira.fail(*LOOKS["issue"], status=503, skip=1, times=99)
    assert restore(folder, phases={"issues": True}) is False
    jira.failures.clear()
    assert restore(folder, phases={"issues": True}) is True
    assert len(jira.project_issues("DST")) == 130


def test_first_issue_that_arrives_after_the_others(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """The numbers go on at 5001. Jira was busy with that issue for a long time."""
    jira.projects["DST"]["last_number"] = 5000
    jira.search_is_behind = True
    jira.fail("POST", r"/issue$", contains='"One"', status=504, late=True)
    jira.fail(*LOOKS["issue"], status=503, skip=1, times=99)
    assert restore(folder) is False
    jira.failures.clear()
    jira.finish_late()
    assert restore(folder, phases=EVERYTHING) is True
    _assert_everything_once(jira)


@pytest.mark.parametrize("behind", [False, True])
def test_issue_behind_many_that_jira_refused(
    jira: FakeJira, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
    behind: bool,
) -> None:
    """A refused issue uses up a number: https://jira.atlassian.com/browse/JRACLOUD-77334
    Search finds the one after them, or else the next issue that is created.
    """
    jira.add_issue("SRC", "Task", "First")
    for n in range(120):
        jira.add_issue("SRC", "Task", f"Refused {n}", components=[{"name": "missing"}])
    jira.add_issue("SRC", "Task", "Lost")
    if behind:
        jira.add_issue("SRC", "Task", "Next")
        jira.search_is_behind = True
        jira.fail(*LOOKS["issue"], skip=1, status=500, times=3)
    folder = backup()
    real = FakeJira._create_issue

    def count_up(server: FakeJira, body: dict) -> dict:
        try:
            return real(server, body)
        except JiraError:
            server.projects["DST"]["last_number"] += 1
            raise

    monkeypatch.setattr(FakeJira, "_create_issue", count_up)
    jira.fail("POST", r"/issue$", contains='"Lost"', status=502, after=True)
    assert restore(folder, phases={"issues": True}) is False
    keys = [i["key"] for i in jira.project_issues("DST")]
    assert keys == ["DST-1", "DST-122", "DST-123"][:2 + behind]


@pytest.fixture
def weekly_reports(jira: FakeJira, backup: Callable) -> str:
    """A backup of three issues that differ only in their text."""
    for name in ("first", "second", "third"):
        jira.add_issue(
            "SRC", "Task", "Weekly report", description=doc(name, picture(alt=f"{name}.png")),
        )
    return backup()


def _assert_reports_are_right(jira: FakeJira, folder: str) -> None:
    mapped = json.loads(Path(folder, "key_mapping.json").read_text())
    assert len(jira.project_issues("DST")) == 3
    for orig_key, name in (("SRC-1", "first"), ("SRC-2", "second"), ("SRC-3", "third")):
        text = json.dumps(jira.issues[mapped[orig_key]]["fields"]["description"])
        assert f'"{name}"' in text


# How often a look fails: only at first, or in the whole run.
FAILING_LOOKS = pytest.mark.parametrize("looks", [3, 99])


def _restore_in_two_runs(jira: FakeJira, restore: Callable, folder: str, looks: int) -> None:
    """The first run settles everything if the look fails only for a moment."""
    assert restore(folder) is (looks == 3)
    jira.failures.clear()
    assert restore(folder) is True


@FAILING_LOOKS
@pytest.mark.parametrize("second_is_there", [True, False])
@pytest.mark.parametrize("first_is_there", [True, False])
def test_open_issues_with_the_same_summary_are_not_mixed_up(
    jira: FakeJira, restore: Callable, weekly_reports: str,
    first_is_there: bool, second_is_there: bool, looks: int,
) -> None:
    """The look for the first one fails, and then the answer to the second gets lost."""
    # Without its picture, because Jira refuses the first version of each text.
    for name, is_there in (("first", first_is_there), ("second", second_is_there)):
        jira.fail(
            "POST", r"/issue$", contains=f"attached file: {name}", status=502, after=is_there,
        )
    jira.fail(*LOOKS["issue"], skip=1, status=500, times=looks)
    _restore_in_two_runs(jira, restore, weekly_reports, looks)
    _assert_reports_are_right(jira, weekly_reports)


@FAILING_LOOKS
def test_open_issue_is_not_taken_for_one_that_another_issue_has(
    jira: FakeJira, backup: Callable, restore: Callable, looks: int,
) -> None:
    """The next one is the same word for word, and its answer has arrived."""
    for _ in range(2):
        jira.add_issue("SRC", "Task", "Password reset")
    folder = backup()
    jira.fail("POST", r"/issue$", status=502)
    jira.fail(*LOOKS["issue"], skip=1, status=500, times=looks)
    _restore_in_two_runs(jira, restore, folder, looks)
    mapped = json.loads(Path(folder, "key_mapping.json").read_text())
    assert len(set(mapped.values())) == len(jira.project_issues("DST")) == 2


def test_open_issue_does_not_hold_up_others_with_the_same_summary(
    jira: FakeJira, restore: Callable, weekly_reports: str,
) -> None:
    """Something in it lets Jira time out every time."""
    jira.fail("POST", r"/issue$", contains="first", status=504, times=999)
    for _ in range(2):
        assert restore(weekly_reports) is False
        assert len(jira.project_issues("DST")) == 2
    jira.failures.clear()
    assert restore(weekly_reports) is True
    _assert_reports_are_right(jira, weekly_reports)


def test_issue_with_the_same_summary_and_another_text_is_left_alone(
    jira: FakeJira, restore: Callable, weekly_reports: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """A rule in Jira has changed the text, so nobody can tell which of the two it is."""
    jira.fail("POST", r"/issue$", contains="attached file: first", status=502)
    jira.fail(*LOOKS["issue"], skip=1, status=500, times=3)
    jira.fail("POST", r"/issue$", contains="attached file: second", status=502, after=True)
    real = FakeJira._create_issue

    def with_a_rule(server: FakeJira, body: dict) -> dict:
        answer = real(server, body)
        server.issues[answer["key"]]["fields"]["description"] = doc("Please fill in the form")
        return answer

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(FakeJira, "_create_issue", with_a_rule)
        assert restore(weekly_reports) is False
        assert "can't be told whose it is" in caplog.text
        assert len(jira.project_issues("DST")) == 2
        assert restore(weekly_reports) is False
    # Somebody has a look and deletes the one in question.
    [orphan] = {i["key"] for i in jira.project_issues("DST")} - set(
        json.loads(Path(weekly_reports, "key_mapping.json").read_text()).values(),
    )
    del jira.issues[orphan]
    assert restore(weekly_reports) is True
    assert len(jira.project_issues("DST")) == 3


@FAILING_LOOKS
@pytest.mark.parametrize("types, parents, labels", [
    (("Sub-task", "Sub-task"), ("Login", "Payment"), ([], [])),
    (("Story", "Task"), (None, None), ([], [])),
    (("Task", "Task"), (None, None), (["web"], ["app"])),
], ids=["parent", "type", "labels"])
def test_look_alikes_are_not_swapped(
    jira: FakeJira, backup: Callable, restore: Callable, looks: int,
    types: tuple, parents: tuple, labels: tuple,
) -> None:
    """Templates create a "Testing" without a text for every story, for example. The
    first one is not carried out, the second one is, and the look for each of them fails.
    """
    stories = {name: jira.add_issue("SRC", "Epic", name) for name in ("Login", "Payment")}
    twins = [
        jira.add_issue(
            "SRC", kind, "Testing", labels=label,
            **({"parent": {"key": stories[parent]}} if parent else {}),
        )
        for kind, parent, label in zip(types, parents, labels, strict=True)
    ]
    for key in twins:
        jira.add_comment(key, doc(f"for {key}"))
    folder = backup()
    jira.fail("POST", r"/issue$", contains='"Testing"', status=502)
    jira.fail("POST", r"/issue$", contains='"Testing"', status=502, after=True)
    jira.fail(*LOOKS["issue"], skip=1, status=503, times=2 * looks)
    for _ in range(3):
        if restore(folder):
            break
        jira.failures.clear()
    mapped = json.loads(Path(folder, "key_mapping.json").read_text())
    assert len(jira.project_issues("DST")) == len(set(mapped.values())) == 4
    for key in twins:
        old, new = jira.issues[key]["fields"], jira.issues[mapped[key]]
        assert new["fields"]["issuetype"] == old["issuetype"]
        assert new["fields"]["labels"] == old["labels"]
        if "parent" in old:
            assert new["fields"]["parent"] == {"key": mapped[old["parent"]["key"]]}
        [comment] = comment_texts(jira, new)
        assert comment.endswith(f"for {key}")


def test_look_alikes_without_the_labels_that_jira_refused(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """What is there has no labels, and still it is one of them."""
    jira.add_project("DST", off_screen=["labels"])
    for label in ("web", "app"):
        jira.add_issue("SRC", "Task", "Testing", labels=[label])
    folder = backup()
    for _ in range(2):  # the second request for each of them, which has no labels any more
        jira.fail("POST", r"/issue$", skip=1, status=502, after=True)
    jira.fail(*LOOKS["issue"], skip=1, status=500, times=6)
    assert restore(folder) is True
    assert len(jira.project_issues("DST")) == 2
    assert "    2 issue(s) without labels\n" in caplog.text


@pytest.mark.parametrize("carried_out", [True, False])
def test_sub_task_that_a_rule_in_jira_creates_is_not_ours(
    jira: FakeJira, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
    carried_out: bool,
) -> None:
    """Every new story gets a "Testing" there."""
    for name in ("Login", "Payment"):
        story = jira.add_issue("SRC", "Story", name)
    child = jira.add_issue("SRC", "Sub-task", "Testing", parent={"key": story})
    jira.add_comment(child, doc("ours"))
    folder = backup()
    real = FakeJira._create_issue

    def with_a_rule(server: FakeJira, body: dict) -> dict:
        answer = real(server, body)
        if body["fields"]["summary"] == "Payment":
            server.add_issue("DST", "Sub-task", "Testing", parent={"key": "DST-1"})
        return answer

    monkeypatch.setattr(FakeJira, "_create_issue", with_a_rule)
    jira.fail("POST", r"/issue$", contains='"Testing"', status=502, after=carried_out)
    assert restore(folder) is True
    [by_the_rule, ours] = [
        i for i in jira.project_issues("DST") if i["fields"]["summary"] == "Testing"
    ]
    assert by_the_rule["comments"] == [] and len(comment_texts(jira, ours)) == 1


@pytest.mark.parametrize("is_twin_lost", [False, True])
def test_name_of_the_type_in_another_language(
    jira: FakeJira, backup: Callable, restore: Callable, is_twin_lost: bool,
) -> None:
    """The account that restores sees "Historia" where the backup says "Story", so
    another name is no proof that the issue isn't there.
    """
    for kind in ("Story", "Task"):
        jira.add_issue("SRC", kind, "Testing")
    folder = backup()
    jira.type_names = {"Story": "Historia", "Task": "Tarea"}
    jira.fail("POST", r"/issue$", contains='"Story"', status=502, after=True)
    if is_twin_lost:
        jira.fail(*LOOKS["issue"], skip=1, status=500, times=99)
        jira.fail("POST", r"/issue$", contains='"Task"', status=502, after=True)
    # With two of them open nobody can tell which is which, so both stay open.
    assert restore(folder) is not is_twin_lost
    jira.failures.clear()
    assert restore(folder) is not is_twin_lost
    assert len(jira.project_issues("DST")) == 2


def test_sub_task_whose_answer_got_lost(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    parent = jira.add_issue("SRC", "Task", "Parent")
    jira.add_issue("SRC", "Sub-task", "Child", parent={"key": parent})
    folder = backup()
    jira.fail("POST", r"/issue$", status=504, after=True, times=2)
    assert restore(folder) is True
    new_parent = jira.by_summary("DST", "Parent")["key"]
    assert jira.by_summary("DST", "Child")["fields"]["parent"] == {"key": new_parent}


@pytest.mark.parametrize("carried_out", [True, False])
def test_issue_with_a_refused_field_whose_answer_got_lost(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    carried_out: bool,
) -> None:
    """The field is left out in a second request, and that one's answer is lost."""
    jira.add_project("DST", off_screen=["priority"])
    jira.add_issue("SRC", "Task", "Another")
    jira.add_issue("SRC", "Task", "One", priority={"name": "High"})
    folder = backup()
    jira.fail("POST", r"/issue$", contains='"One"', skip=1, status=504, after=carried_out)
    assert restore(folder) is True
    jira.by_summary("DST", "One")
    assert "    1 issue(s) without priority\n" in caplog.text


def test_search_that_answers_without_a_list_leaves_the_issue_open(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Taken for "it isn't there" that would create the issue a second time."""
    jira.projects["DST"]["last_number"] = 5000
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    jira.fail("POST", r"/issue$", status=502, after=True)
    # The first search is for the numbers that the project has already.
    jira.fail("POST", "/search/jql$", skip=1, status=200, body={}, times=99)
    assert restore(folder) is False
    jira.failures.clear()
    assert restore(folder) is True
    jira.by_summary("DST", "One")


@pytest.mark.parametrize("path", ["/search/jql$", "/bulkfetch$"])
def test_nothing_is_created_if_the_newest_number_is_unknown(
    jira: FakeJira, folder: str, restore: Callable, path: str,
) -> None:
    jira.fail("POST", path, status=200, body={})
    with pytest.raises(RestoreError, match="no list of issues"):
        restore(folder)
    assert jira.project_issues("DST") == []


def test_second_run_with_the_same_object_starts_from_scratch(
    jira: FakeJira, client: JiraClient, config: JiraConfig, backup: Callable,
) -> None:
    """It has created an issue before, but the numbers don't go on after that one."""
    for summary in ("One", "Two", "Three"):
        jira.add_issue("SRC", "Task", summary)
    folder = backup()
    manager = RestoreManager(client, config, ProgressTracker(folder))
    jira.fail("POST", r"/issue$", skip=1, status=403, times=2)
    assert manager.restore_project(folder, "DST") is False
    jira.projects["DST"]["last_number"] = 500
    jira.search_is_behind = True
    jira.fail("POST", r"/issue$", status=502, after=True)
    assert manager.restore_project(folder, "DST") is True
    assert len(jira.project_issues("DST")) == 3


# ----------------------------------------------------------------------
# Which link, comment, worklog or file is it?
# ----------------------------------------------------------------------

def test_link_of_another_type_is_not_taken_for_ours(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """The same two issues have that one already, and the second was not created."""
    one, two = (jira.add_issue("SRC", "Task", summary) for summary in ("One", "Two"))
    jira.links += [("Blocks", one, two), ("Relates", one, two)]
    folder = backup()
    jira.fail("POST", r"/issueLink$", contains="Relates", status=502)
    assert restore(folder) is True
    assert jira.links[2:] == [("Blocks", "DST-1", "DST-2"), ("Relates", "DST-1", "DST-2")]


@pytest.mark.parametrize("change", [
    {"timeSpentSeconds": 7200}, {"started": "2026-01-03T10:00:00.000+0000"},
])
def test_worklogs_that_differ_only_in_their_time(
    jira: FakeJira, backup: Callable, restore: Callable, change: dict,
) -> None:
    """The first one is there, but the look for it fails. The second one is not there."""
    key = jira.add_issue("SRC", "Task", "One")
    log = {
        "author": {"displayName": "Ann"}, "timeSpentSeconds": 3600,
        "started": "2026-01-02T10:00:00.000+0000", "comment": doc("Meeting"),
    }
    jira.issues[key]["worklogs"] += [log, {**log, **change}]
    folder = backup()
    jira.fail("POST", r"/worklog$", status=502, after=True)
    jira.fail("GET", r"/worklog$", status=500, times=3)
    jira.fail("POST", r"/worklog$", status=502)
    assert restore(folder) is False
    assert restore(folder) is True
    kept = ("timeSpentSeconds", "started")
    there = [[w[name] for name in kept] for w in jira.by_summary("DST", "One")["worklogs"]]
    assert there == [[w[name] for name in kept] for w in jira.issues[key]["worklogs"]]


@pytest.mark.parametrize("carried_out", [True, False])
@pytest.mark.parametrize("nth", [1, 2, 3])
def test_the_same_comment_three_times(
    jira: FakeJira, backup: Callable, restore: Callable, nth: int, carried_out: bool,
) -> None:
    """Somebody wrote "+1" three times on one day: each of them counts."""
    key = jira.add_issue("SRC", "Task", "One")
    for _ in range(3):
        jira.add_comment(key, doc("+1"))
        jira.issues[key]["worklogs"].append({
            "author": {"displayName": "Ann"}, "timeSpentSeconds": 60,
            "started": "2026-01-02T10:00:00.000+0000",
        })
    folder = backup()
    fault = {"skip": nth - 1, "after": carried_out, "status": 504}
    jira.fail("POST", r"/comment$", contains="+1", **fault)
    jira.fail("POST", r"/worklog$", **fault)
    assert restore(folder) is True
    issue = jira.by_summary("DST", "One")
    assert len(jira.restored_comments(issue)) == 3
    assert len(issue["worklogs"]) == 3


def test_comment_and_worklog_that_jira_gives_back_changed(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    text = doc({"type": "paragraph", "content": [
        {"type": "text", "text": "Ask "},
        {"type": "mention", "attrs": {"id": "x", "text": "@Ann"}},
    ]})
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, text)
    jira.issues[key]["worklogs"].append({
        "author": {"displayName": "Ann"}, "timeSpentSeconds": 3600, "comment": text,
        "started": "2026-01-02T23:30:00.000+0000",
    })
    folder = backup()
    jira.rewrites_text, jira.utc_offset = True, 2
    jira.fail("POST", r"/comment$", contains="Ask ", status=504, after=True)
    jira.fail("POST", r"/worklog$", status=504, after=True)
    assert restore(folder) is True
    issue = jira.by_summary("DST", "One")
    assert len(jira.restored_comments(issue)) == len(issue["worklogs"]) == 1


@pytest.mark.parametrize("carried_out", [True, False])
@pytest.mark.parametrize("nth", [1, 2, 3])
def test_comments_that_differ_only_in_their_picture(
    jira: FakeJira, backup: Callable, restore: Callable, nth: int, carried_out: bool,
) -> None:
    """Without the pictures, which Jira refuses, their names are the only text."""
    key = jira.add_issue("SRC", "Task", "One")
    for name in ("a.png", "b.png", "a.png"):
        jira.add_comment(key, doc(picture(name, alt=name)))
    folder = backup()
    jira.fail(
        "POST", r"/comment$", contains="attached file", skip=nth - 1, status=504,
        after=carried_out,
    )
    assert restore(folder) is True
    texts = comment_texts(jira, jira.by_summary("DST", "One"))
    assert [text.partition("file: ")[2] for text in texts] == ["a.png]", "b.png]", "a.png]"]


@pytest.mark.parametrize("newest_first", [False, True])
def test_comment_that_could_also_be_one_on_record(
    jira: FakeJira, backup: Callable, restore: Callable, newest_first: bool,
) -> None:
    """Jira accepts the first picture, so that comment has no text of its own. The
    other one, which is on record, could have ended up like that as well.
    """
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, doc(picture("ours", alt="ours.png")))
    jira.add_comment(key, doc(picture("other", alt="other.png")))
    jira.media_of_me.add("ours")
    folder = backup()
    jira.fail("POST", r"/comment$", contains='"ours"', status=403)
    assert restore(folder) is False
    jira.newest_first = newest_first
    jira.fail("POST", r"/comment$", contains='"ours"', status=504, after=True)
    assert restore(folder) is True
    assert len(comment_texts(jira, jira.by_summary("DST", "One"))) == 2


def test_comment_without_its_picture_is_recognised(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Jira refuses the picture, takes the text without it, and the answer gets lost."""
    jira.add_comment(jira.add_issue("SRC", "Task", "One"), doc("Look", picture()))
    folder = backup()
    jira.fail("POST", r"/comment$", contains="attached file", status=504, after=True)
    jira.fail("GET", r"/comment$", status=500, times=3)
    assert restore(folder) is False
    assert restore(folder) is True
    [comment] = comment_texts(jira, jira.by_summary("DST", "One"))
    assert "Look[attached file: error.png]" in comment


@pytest.mark.parametrize("carried_out", [True, False])
def test_second_file_with_the_same_name_and_size(
    jira: FakeJira, backup: Callable, restore: Callable, carried_out: bool,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    for content in (b"first", b"other"):
        jira.add_attachment(key, "image.png", content)
    folder = backup()
    jira.fail("POST", r"/attachments$", contains="other", status=504, after=carried_out)
    assert restore(folder) is True
    files = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert sorted(jira.files[a["id"]] for a in files) == [b"first", b"other"]


def test_the_file_that_was_sent_last_is_the_one_that_is_there(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Two scans with one name and size. Jira doesn't take the first one, and whether the
    second has arrived is open at the end of the run.
    """
    key = jira.add_issue("SRC", "Task", "One")
    for content in (b"page 1", b"page 2"):
        jira.add_attachment(key, "scan.bmp", content)
    folder = backup()
    jira.fail("POST", r"/attachments$", contains="page 1", status=503, times=3)
    jira.fail("POST", r"/attachments$", contains="page 2", status=502, after=True)
    # One read for the files on the issue, and one after each attempt for page 1.
    jira.fail("GET", r"/DST-1$", skip=4, status=503, times=3)
    assert restore(folder) is False
    assert restore(folder) is True
    files = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert sorted(jira.files[a["id"]] for a in files) == [b"page 1", b"page 2"]


def test_file_that_is_open_does_not_take_the_place_of_another(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """The one that is there has exactly the name of the other one."""
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_attachment(key, "a:b.txt", b"DATA")
    jira.add_attachment(key, "a_b.txt", b"data")
    folder = backup()
    jira.fail("POST", r"/attachments$", contains="DATA", status=502)
    jira.fail("POST", r"/attachments$", contains="data", status=403)
    jira.fail("GET", r"/DST-1$", skip=1, status=503, times=3)
    assert restore(folder) is False
    issue = jira.by_summary("DST", "One")
    jira.add_attachment(issue["key"], "a_b.txt", b"data")  # by hand
    assert restore(folder) is True
    assert {a["filename"]: jira.files[a["id"]] for a in issue["fields"]["attachment"]} == {
        "a:b.txt": b"DATA", "a_b.txt": b"data",
    }
    assert len(issue["fields"]["attachment"]) == 2


@pytest.mark.parametrize("fault", [{"status": 500, "times": 3}, {"status": 200, "body": {}}])
def test_files_are_not_uploaded_if_nobody_knows_what_is_there(
    jira: FakeJira, folder: str, restore: Callable, caplog: pytest.LogCaptureFixture,
    fault: dict,
) -> None:
    """Until 1.5.2 an unreadable issue counted as one without files."""
    caplog.set_level(logging.INFO, logger="jira_tool")
    restore(folder)
    Path(folder, "restore_progress.json").unlink()
    jira.fail("GET", r"/DST-2$", **fault)
    assert restore(folder, phases={"attachments": True}) is False
    assert "    1 attachments\n" in caplog.text
    assert restore(folder, phases={"attachments": True}) is True
    assert len(jira.by_summary("DST", "Two")["fields"]["attachment"]) == 1


# ----------------------------------------------------------------------
# Jira is there, but nothing it says is of any use
# ----------------------------------------------------------------------

SIGN_IN = {"status": 200, "body": HTML, "times": 9999}


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch, jira: FakeJira) -> list[float]:
    """The pauses that the restore made, in seconds."""
    made: list[float] = []
    monkeypatch.setattr("jira_tool.api_client.time.sleep", made.append)
    return made


@pytest.mark.parametrize("phase", ["people", *EVERYTHING])
def test_sign_in_that_expires_stops_the_restore(
    jira: FakeJira, backup: Callable, restore: Callable, pauses: list[float],
    caplog: pytest.LogCaptureFixture, phase: str,
) -> None:
    """From then on every answer is a page of HTML. Trying each item for half a minute
    would keep the restore busy for days.
    """
    for n in range(40):
        key = jira.add_issue(
            "SRC", "Task", f"Issue {n}", status={"name": "In Progress"},
            **({"reporter": {"emailAddress": f"{n}@example.com"}} if phase == "people" else {}),
        )
        jira.add_comment(key, doc(f"Comment {n}"))
        jira.add_attachment(key, "a.txt", b"a")
        jira.issues[key]["worklogs"].append({
            "timeSpentSeconds": 60, "started": "2026-01-02T10:00:00.000+0000",
        })
        if n:
            jira.links.append(("Blocks", "SRC-1", key))
    folder = backup()
    if phase in ("people", "issues"):
        # After the project and the numbers in it have been read.
        jira.fail("GET", ".", skip=1 + 3 * (phase == "people"), **SIGN_IN)
        jira.fail("POST", ".", skip=5, **SIGN_IN)
        phases = {"issues": True}
    else:
        restore(folder, phases={"issues": True})
        jira.fail("GET", ".", skip=1, **SIGN_IN)
        jira.fail("POST", ".", skip=1, **SIGN_IN)  # the one that looks for the issues
        phases = {phase: True}
    pauses.clear()
    caplog.clear()
    assert restore(folder, phases=phases) is False
    assert 0 < sum(pauses) < 200
    assert "sign-in" in caplog.text and "Run the same restore again" in caplog.text
    jira.failures.clear()
    assert restore(folder, phases=EVERYTHING) is True
    issues = jira.project_issues("DST")
    assert len(issues) == 40 and len(jira.links) == 2 * 39
    for issue in issues:
        assert len(issue["comments"]) == 2 and len(issue["worklogs"]) == 1
        assert len(issue["fields"]["attachment"]) == 1


def test_clear_answers_in_between_keep_the_restore_going(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """Four comments get no usable answer, the fifth does, and so on."""
    for n in range(20):
        jira.add_comment(jira.add_issue("SRC", "Task", f"Issue {n}"), doc(f"Comment {n}"))
    folder = backup()
    for n in range(20):
        if n % 5 != 4:
            jira.fail("POST", r"/comment$", contains=f"Comment {n}\"", status=502)
            jira.fail("GET", rf"/DST-{n + 1}/comment$", status=500, times=3)
    assert restore(folder) is False
    assert "sign-in" not in caplog.text and "    16 comments\n" in caplog.text
    assert restore(folder) is True
