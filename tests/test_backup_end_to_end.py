# tests/test_backup_end_to_end.py — Backup against a fake Jira
# Author: David Malko

"""A restore can only bring back what the backup holds.

Jira's search returns the first part of an issue's comments and history, so
these tests use issues with more than that.
"""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from jira_tool.api_client import JiraClient
from jira_tool.backup import BackupManager, validate_backup
from jira_tool.config import JiraConfig
from tests.fake_jira import (
    PAGE_CAPS,
    SEARCH_MAX_COMMENTS,
    SEARCH_MAX_HISTORIES,
    FakeJira,
)


def _load(folder: str, name: str) -> dict | list:
    return json.loads(Path(folder, name).read_text(encoding="utf-8"))


def _busy_issue(jira: FakeJira, comments: int = 0, histories: int = 0, logs: int = 0) -> str:
    """Create an issue with numbered comments, history entries and worklogs."""
    key = jira.add_issue("SRC", "Task", "Busy")
    for n in range(comments):
        jira.add_comment(key, f"comment {n}")
    issue = jira.issues[key]
    issue["histories"] = [{"id": str(n)} for n in range(histories)]
    issue["worklogs"] = [
        {"id": str(n), "timeSpentSeconds": 60, "started": "2026-01-02T10:00:00.000+0000"}
        for n in range(logs)
    ]
    return key


@pytest.mark.parametrize("honest_total", [True, False])
@pytest.mark.parametrize("count", [
    0, SEARCH_MAX_COMMENTS - 1, SEARCH_MAX_COMMENTS, SEARCH_MAX_COMMENTS + 1, 250,
])
def test_every_comment_is_saved(
    jira: FakeJira, backup: Callable, count: int, honest_total: bool,
) -> None:
    jira.honest_total = honest_total
    _busy_issue(jira, comments=count)
    folder = backup()
    [issue] = _load(folder, "issues.json")
    saved = [c["body"] for c in issue["fields"]["comment"]["comments"]]
    assert saved == [f"comment {n}" for n in range(count)]
    assert _load(folder, "manifest.json")["complete"] is True


@pytest.mark.parametrize("count", [SEARCH_MAX_HISTORIES, SEARCH_MAX_HISTORIES + 1, 250])
def test_the_whole_history_is_saved(jira: FakeJira, backup: Callable, count: int) -> None:
    _busy_issue(jira, histories=count)
    [issue] = _load(backup(), "issues.json")
    assert [h["id"] for h in issue["changelog"]["histories"]] == [
        str(n) for n in range(count)
    ]


def test_every_worklog_is_saved(
    jira: FakeJira, backup: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(PAGE_CAPS, "/worklog", 100)
    key = _busy_issue(jira, logs=250)
    assert len(_load(backup(), "worklogs/worklogs.json")[key]) == 250


@pytest.mark.parametrize("path", ["/comment$", "/changelog$", "/worklog$"])
def test_backup_with_a_gap_is_marked_incomplete(
    jira: FakeJira, backup: Callable, path: str,
) -> None:
    _busy_issue(jira, comments=30, histories=50, logs=1)
    jira.fail("GET", path, status=500, times=3)
    folder = backup()
    manifest = _load(folder, "manifest.json")
    assert manifest["complete"] is False
    assert "SRC-1" in json.dumps(manifest["verification"])
    # What the search did return is kept.
    [issue] = _load(folder, "issues.json")
    assert len(issue["fields"]["comment"]["comments"]) >= SEARCH_MAX_COMMENTS


def test_only_cut_lists_cost_an_extra_request(jira: FakeJira, backup: Callable) -> None:
    _busy_issue(jira, comments=5, histories=30)
    _busy_issue(jira, comments=25)
    backup()
    extra = [path for _, path in jira.calls if path.endswith(("/comment", "/changelog"))]
    assert extra == ["/rest/api/3/issue/SRC-2/comment"]


# ----------------------------------------------------------------------
# Backups made before 1.5.2, which are cut but say "complete"
# ----------------------------------------------------------------------

@pytest.fixture
def old_backup(
    jira: FakeJira, backup: Callable, monkeypatch: pytest.MonkeyPatch,
) -> str:
    """A backup of an issue with 25 comments, made the way 1.5.1 did it."""
    _busy_issue(jira, comments=25)
    with monkeypatch.context() as patch:
        patch.setattr(BackupManager, "_fetch_cut_lists", lambda *_: None)
        folder = backup()
    assert _load(folder, "manifest.json")["complete"] is True
    return folder


def test_validation_finds_an_old_cut_backup(old_backup: str) -> None:
    assert validate_backup(old_backup)["cut_issues"] == 1


def test_validation_accepts_a_new_backup(jira: FakeJira, backup: Callable) -> None:
    _busy_issue(jira, comments=25, histories=45)
    result = validate_backup(backup())
    assert (result["cut_issues"], result["complete_flag"]) == (0, True)


def test_skip_existing_does_not_keep_an_old_cut_backup(
    old_backup: str, client: JiraClient, config: JiraConfig,
) -> None:
    manager = BackupManager(client, config)
    assert manager._find_existing_backup("SRC") is None
    # Folder names have a resolution of one second.
    Path(old_backup).rename(Path(old_backup).with_name("SRC_20260101_000000"))
    [new] = manager.backup_projects(["SRC"], skip_existing=True)
    assert manager.backup_projects(["SRC"], skip_existing=True) == [new]


def test_restore_warns_about_an_old_cut_backup(
    old_backup: str, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    restore(old_backup)
    assert "1 issue(s) in this backup lack some of their comments" in caplog.text


def test_paging_follows_the_page_size_the_server_really_used(
    jira: FakeJira, client: JiraClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Atlassian may lower a page limit at any time; nothing may be skipped."""
    key = _busy_issue(jira, comments=95)
    monkeypatch.setitem(PAGE_CAPS, "/comment", 30)
    found = client.paginate(f"/rest/api/3/issue/{key}/comment", result_key="comments")
    assert [c["body"] for c in found] == [f"comment {n}" for n in range(95)]


@pytest.mark.parametrize("count", [3, SEARCH_MAX_COMMENTS + 5])
def test_comments_are_also_saved_as_html(jira: FakeJira, backup: Callable, count: int) -> None:
    key = _busy_issue(jira, comments=count)
    [issue] = _load(backup(), "issues.json")
    original = jira.issues[key]["comments"]
    assert [c["body"] for c in issue["fields"]["comment"]["comments"]] == [
        c["body"] for c in original
    ]
    assert [c["body"] for c in issue["renderedFields"]["comment"]["comments"]] == [
        jira.html(c["body"]) for c in original
    ]
    assert "renderedBody" not in json.dumps(issue)


def test_html_can_be_left_out(jira: FakeJira, backup: Callable, config: JiraConfig) -> None:
    config.include_rendered_html = False
    _busy_issue(jira, comments=SEARCH_MAX_COMMENTS + 5, histories=1)
    [issue] = _load(backup(), "issues.json")
    assert "renderedFields" not in issue
    assert len(issue["fields"]["comment"]["comments"]) == SEARCH_MAX_COMMENTS + 5
    assert issue["changelog"]["histories"]
