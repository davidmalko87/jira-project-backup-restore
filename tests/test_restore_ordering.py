# tests/test_restore_ordering.py — Issue creation ordering & phase sequence
# Author: David Malko

"""Offline tests for the two-pass epic->regular->subtask ordering and the
default restore phase set."""

from collections.abc import Callable

from jira_tool.restore import _is_subtask, _issue_sort_key
from tests.fake_jira import FakeJira


def _issue(itype):
    return {"key": "X-1", "fields": {"issuetype": {"name": itype}}}


def test_sort_key_order():
    assert _issue_sort_key(_issue("Epic")) == 0
    assert _issue_sort_key(_issue("Task")) == 1
    assert _issue_sort_key(_issue("Story")) == 1
    assert _issue_sort_key(_issue("Sub-task")) == 2
    assert _issue_sort_key(_issue("Subtask")) == 2


def test_sorted_puts_epics_first_subtasks_last():
    issues = [
        _issue("Sub-task"),
        _issue("Task"),
        _issue("Epic"),
    ]
    ordered = sorted(issues, key=_issue_sort_key)
    names = [i["fields"]["issuetype"]["name"] for i in ordered]
    assert names == ["Epic", "Task", "Sub-task"]


def test_is_subtask():
    assert _is_subtask(_issue("Sub-task"))
    assert _is_subtask(_issue("Subtask"))
    assert not _is_subtask(_issue("Task"))
    assert not _is_subtask(_issue("Epic"))


def test_helpers_tolerate_missing_fields():
    assert _issue_sort_key({}) == 1
    assert _issue_sort_key({"fields": {}}) == 1
    assert _issue_sort_key({"fields": {"issuetype": None}}) == 1
    assert _is_subtask({}) is False


def test_restore_creates_parents_first(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Epics, then the others, then sub-tasks, whatever their order in the backup."""
    child = jira.add_issue("SRC", "Sub-task", "Child")
    task = jira.add_issue("SRC", "Task", "Task")
    jira.add_issue("SRC", "Epic", "Epic")
    jira.issues[child]["fields"]["parent"] = {"key": task}
    assert restore(backup()) is True
    created = [issue["fields"]["summary"] for issue in jira.project_issues("DST")]
    assert created == ["Epic", "Task", "Child"]


def test_sub_task_whose_parent_is_only_in_the_epic_field(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    epic = jira.add_issue("SRC", "Epic", "Epic")
    jira.add_issue("SRC", "Sub-task", "Child", customfield_10008={"key": epic})
    assert restore(backup()) is True
    new_epic = jira.by_summary("DST", "Epic")["key"]
    assert jira.by_summary("DST", "Child")["fields"]["parent"] == {"key": new_epic}
