# tests/test_backup_end_to_end.py — Backup against a fake Jira
# Author: David Malko

"""A restore can only bring back what the backup holds.

Jira's search returns the first part of an issue's comments and history, so
these tests use issues with more than that.
"""

import errno
import gzip
import io
import json
import logging
import random
from collections.abc import Callable
from pathlib import Path

import pytest
from requests.exceptions import RequestException

from jira_tool import api_client
from jira_tool import backup as backup_module
from jira_tool.api_client import JiraApiError, JiraClient
from jira_tool.backup import BackupManager, validate_backup
from jira_tool.config import JiraConfig
from tests.conftest import as_version_1_3_0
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

@pytest.fixture(params=["1.5.1", "1.3.0"])
def old_backup(
    jira: FakeJira, backup: Callable, monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> str:
    """A backup of an issue with 25 comments, made the way these versions did."""
    _busy_issue(jira, comments=25)
    with monkeypatch.context() as patch:
        patch.setattr(BackupManager, "_fetch_cut_lists", lambda *_: None)
        folder = backup()
    assert _load(folder, "manifest.json")["complete"] is True
    if request.param == "1.3.0":
        as_version_1_3_0(folder)
    return folder


def test_validation_finds_an_old_cut_backup(old_backup: str, run_cli: Callable) -> None:
    assert validate_backup(old_backup)["cut_issues"] == 1
    assert run_cli("--validate", old_backup) == 2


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
    assert restore(old_backup) is False
    assert "1 issue(s) in this backup lack some of their comments" in caplog.text
    assert "    5 comments\n" in caplog.text


@pytest.fixture(params=["cut", "missing"])
def old_backup_with_a_bad_file(
    jira: FakeJira, backup: Callable, request: pytest.FixtureRequest,
) -> str:
    """A backup of an issue with two files, one of which wasn't saved as it should be.

    Up to 1.5.1 the size wasn't checked, and up to 1.3.2 not even whether a
    download had failed: the manifest just lists what is there.
    """
    key = _busy_issue(jira)
    jira.add_attachment(key, "good.txt", b"good")
    jira.add_attachment(key, "video.mp4", b"V" * 5000)
    folder = Path(backup())
    [file] = folder.glob("attachments/*/*_video.mp4")
    if request.param == "cut":
        file.write_bytes(b"V" * 1000)
    else:
        file.unlink()
    manifest = _load(str(folder), "manifest.json")
    manifest = {name: manifest[name] for name in ("project_key", "source_url", "created_at")}
    manifest["files"] = [
        path.relative_to(folder).as_posix() for path in folder.rglob("*.*")
        if path.name != "manifest.json"
    ]
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return str(folder)


def test_validation_finds_a_bad_file_in_an_old_backup(
    old_backup_with_a_bad_file: str, run_cli: Callable, capsys: pytest.CaptureFixture,
) -> None:
    assert run_cli("--validate", old_backup_with_a_bad_file) == 2
    out = capsys.readouterr().out
    assert "PROBLEM: 1 attachment(s) are missing or damaged: SRC-1 10003_video.mp4" in out


def test_skip_existing_does_not_keep_an_old_backup_with_a_bad_file(
    old_backup_with_a_bad_file: str, client: JiraClient, config: JiraConfig,
) -> None:
    assert BackupManager(client, config)._find_existing_backup("SRC") is None


def test_validation_names_a_failed_download_only_once(
    jira: FakeJira, backup: Callable, run_cli: Callable, capsys: pytest.CaptureFixture,
) -> None:
    jira.add_attachment(_busy_issue(jira), "a.txt", b"a")
    jira.fail("GET", "^/media/", status=500, times=3)
    assert run_cli("--validate", backup()) == 2
    assert capsys.readouterr().out.count("a.txt") == 1


def test_paging_follows_the_page_size_the_server_really_used(
    jira: FakeJira, client: JiraClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Atlassian may lower a page limit at any time; nothing may be skipped."""
    key = _busy_issue(jira, comments=95)
    monkeypatch.setitem(PAGE_CAPS, "/comment", 30)
    found = client.paginate(f"/rest/api/3/issue/{key}/comment", result_key="comments")
    assert [c["body"] for c in found] == [f"comment {n}" for n in range(95)]


@pytest.mark.parametrize("header, pause", [
    ({"Retry-After": "7"}, 7), ({}, 2), ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, 2),
])
def test_pause_after_too_many_requests(
    jira: FakeJira, client: JiraClient, monkeypatch: pytest.MonkeyPatch,
    header: dict[str, str], pause: int,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr("jira_tool.api_client.time.sleep", pauses.append)
    jira.fail("GET", "/project/SRC$", status=429, headers=header)
    client.get("/rest/api/3/project/SRC")
    assert [seconds for seconds in pauses if seconds] == [pause]


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_read_that_a_gateway_gave_up_is_sent_again(
    jira: FakeJira, client: JiraClient, status: int,
) -> None:
    jira.fail("GET", "/project/SRC$", status=status, times=2)
    assert client.get("/rest/api/3/project/SRC")["key"] == "SRC"


def test_bulk_read_without_a_list_does_not_mean_that_there_are_no_issues(
    jira: FakeJira, client: JiraClient,
) -> None:
    jira.fail("POST", "/bulkfetch$", status=200, body={})
    with pytest.raises(JiraApiError, match="no list of issues"):
        client.read_issues(["SRC-1"], ["summary"])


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


def test_comments_that_search_did_not_render_are_read_as_html(
    jira: FakeJira, backup: Callable,
) -> None:
    """As Jira answered until 2025: the comments in its own format twice."""
    jira.search_renders_comments = False
    body = {"type": "doc", "version": 1, "content": []}
    for count in (0, 3, SEARCH_MAX_COMMENTS + 5):
        key = _busy_issue(jira)
        for _ in range(count):
            jira.add_comment(key, body)
    issues = _load(backup(), "issues.json")
    for issue, count in zip(issues, (0, 3, SEARCH_MAX_COMMENTS + 5), strict=True):
        assert [c["body"] for c in issue["fields"]["comment"]["comments"]] == [body] * count
        assert [c["body"] for c in issue["renderedFields"]["comment"]["comments"]] == [
            jira.html(body)] * count
    extra = [path for _, path in jira.calls if path.endswith("/comment")]
    assert extra == ["/rest/api/3/issue/SRC-2/comment", "/rest/api/3/issue/SRC-3/comment"]


def test_html_can_be_left_out(jira: FakeJira, backup: Callable, config: JiraConfig) -> None:
    config.include_rendered_html = False
    _busy_issue(jira, comments=SEARCH_MAX_COMMENTS + 5, histories=1)
    [issue] = _load(backup(), "issues.json")
    assert "renderedFields" not in issue
    assert len(issue["fields"]["comment"]["comments"]) == SEARCH_MAX_COMMENTS + 5
    assert issue["changelog"]["histories"]


# ----------------------------------------------------------------------
# Answers that are not Jira's: a proxy's sign-in page is a 200 too
# ----------------------------------------------------------------------

HTML = "<html><body>Sign in to continue</body></html>"
LISTS = ["/comment$", "/changelog$", "/worklog$"]


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize("answer", [HTML, {}, {"total": 0}])
def test_answer_without_the_list_is_a_gap_not_an_empty_list(
    jira: FakeJira, backup: Callable, path: str, answer: object,
) -> None:
    key = _busy_issue(jira, comments=30, histories=50, logs=3)
    jira.fail("GET", path, status=200, body=answer, times=3)
    folder = backup()
    manifest = _load(folder, "manifest.json")
    assert manifest["complete"] is False
    assert key in json.dumps(manifest["verification"]["not_read"])
    # What the search did return is kept.
    [issue] = _load(folder, "issues.json")
    assert len(issue["fields"]["comment"]["comments"]) >= SEARCH_MAX_COMMENTS
    assert len(issue["changelog"]["histories"]) >= SEARCH_MAX_HISTORIES


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize("fault", [{"status": 200, "body": HTML}, {"cut": True}])
def test_one_broken_answer_costs_only_another_request(
    jira: FakeJira, backup: Callable, path: str, fault: dict,
) -> None:
    key = _busy_issue(jira, comments=30, histories=50, logs=3)
    jira.fail("GET", path, **fault)
    folder = backup()
    assert _load(folder, "manifest.json")["complete"] is True
    [issue] = _load(folder, "issues.json")
    assert len(issue["fields"]["comment"]["comments"]) == 30
    assert len(issue["changelog"]["histories"]) == 50
    assert len(_load(folder, "worklogs/worklogs.json")[key]) == 3


def test_list_shorter_than_what_search_returned_is_a_gap(
    jira: FakeJira, backup: Callable,
) -> None:
    _busy_issue(jira, comments=25)
    jira.fail("GET", "/comment$", status=200, body={"comments": [], "total": 0})
    folder = backup()
    assert _load(folder, "manifest.json")["complete"] is False
    [issue] = _load(folder, "issues.json")
    assert len(issue["fields"]["comment"]["comments"]) == SEARCH_MAX_COMMENTS


EMPTY_PAGE = {"startAt": 100, "maxResults": 100, "total": 250}


@pytest.mark.parametrize("path, name", [
    ("/comment$", "comments"), ("/changelog$", "values"), ("/worklog$", "worklogs"),
])
@pytest.mark.parametrize("page", [EMPTY_PAGE, {}])
def test_list_that_ends_before_its_own_total_is_a_gap(
    jira: FakeJira, backup: Callable, monkeypatch: pytest.MonkeyPatch,
    path: str, name: str, page: dict,
) -> None:
    """The second page is empty, although the list says that it has 250 entries."""
    monkeypatch.setitem(PAGE_CAPS, "/worklog", 100)
    key = _busy_issue(jira, comments=250, histories=250, logs=250)
    jira.fail("GET", path, skip=1, status=200, body={name: [], **page})
    verification = _load(backup(), "manifest.json")["verification"]
    assert verification["not_read"] == [
        f"{key} {'histories' if name == 'values' else name}",
    ]


def test_fewer_worklogs_than_search_has_shown_is_a_gap(jira: FakeJira, backup: Callable) -> None:
    key = _busy_issue(jira, logs=3)
    jira.fail("GET", "/worklog$", status=200, body={"worklogs": [], "total": 0})
    manifest = _load(backup(), "manifest.json")
    assert (manifest["complete"], manifest["verification"]["not_read"]) == (
        False, [f"{key} worklogs"],
    )


@pytest.mark.parametrize("path, name", [
    ("/comment$", "comments"), ("/changelog$", "values"), ("/worklog$", "worklogs"),
])
def test_higher_number_in_the_search_alone_is_only_a_warning(
    jira: FakeJira, backup: Callable, caplog: pytest.LogCaptureFixture, path: str, name: str,
) -> None:
    """Nobody knows whether it counts entries that the account may not see."""
    key = _busy_issue(jira, comments=50, histories=50, logs=50)
    rows = [{"id": str(n), "body": "x", "renderedBody": "x"} for n in range(45)]
    jira.fail("GET", path, status=200, body={name: rows, "total": 45})
    folder = backup()
    assert _load(folder, "manifest.json")["complete"] is True
    assert validate_backup(folder)["cut_issues"] == 0
    [line] = [r.getMessage() for r in caplog.records if "search counts 50" in r.getMessage()]
    assert key in line and "45" in line


def test_page_of_issues_that_comes_twice_does_not_hide_the_lost_one(
    jira: FakeJira, backup: Callable,
) -> None:
    jira.search_page_cap = 2
    for _ in range(6):
        _busy_issue(jira)
    first = jira._search({
        "jql": 'project = "SRC" ORDER BY created ASC', "fields": ["*all"], "maxResults": 2,
    })
    jira.fail(
        "POST", "/search/jql$", contains="nextPageToken", status=200,
        body={"issues": first["issues"], "nextPageToken": "4"},
    )
    folder = backup()
    keys = [issue["key"] for issue in _load(folder, "issues.json")]
    assert keys == ["SRC-1", "SRC-2", "SRC-5", "SRC-6"]
    manifest = _load(folder, "manifest.json")
    assert (manifest["complete"], manifest["verification"]["issues_actual"]) == (False, 4)


@pytest.mark.parametrize("counted, is_complete", [(101, True), (102, False), (None, True)])
def test_issue_list_that_ends_too_early_is_not_complete(
    jira: FakeJira, backup: Callable, counted: int | None, is_complete: bool,
) -> None:
    """Jira's count is approximate, so one in a hundred may be missing."""
    for n in range(100):
        jira.add_issue("SRC", "Task", f"T{n}")
    jira.fail("POST", "/approximate-count$", status=200, body={"count": counted})
    assert _load(backup(), "manifest.json")["complete"] is is_complete


def test_search_that_gives_the_same_token_again_comes_to_an_end(
    jira: FakeJira, backup: Callable,
) -> None:
    key = _busy_issue(jira)
    page = {"issues": [{"key": key, "fields": {}}], "nextPageToken": "same"}
    jira.fail("POST", "/search/jql$", status=200, body=page, times=20)
    assert len(_load(backup(), "issues.json")) == 1
    assert len([path for _, path in jira.calls if path.endswith("/search/jql")]) == 4


@pytest.mark.parametrize("path", ["/components$", "/versions$"])
@pytest.mark.parametrize("answer", [None, {}, {"errorMessages": ["Try again later"]}])
def test_answer_without_the_components_or_versions_is_no_data(
    jira: FakeJira, backup: Callable, path: str, answer: object,
) -> None:
    """They are read first, so like any other error there it costs the whole attempt."""
    jira.fail("GET", path, status=200, body=answer, times=3)
    with pytest.raises(JiraApiError, match="no list"):
        backup()


@pytest.mark.parametrize("answer", [HTML, {}])
@pytest.mark.parametrize("method, path", [("POST", "/search/jql$"), ("GET", "/project/SRC$")])
def test_backup_without_the_issues_or_the_project_is_none(
    jira: FakeJira, backup: Callable, method: str, path: str, answer: object,
) -> None:
    _busy_issue(jira)
    jira.fail(method, path, status=200, body=answer, times=3)
    with pytest.raises(JiraApiError):
        backup()


def test_lost_page_of_a_search_is_read_again(jira: FakeJira, backup: Callable) -> None:
    jira.search_page_cap = 2
    for _ in range(5):
        _busy_issue(jira)
    jira.fail("POST", "/search/jql$", contains="nextPageToken", status=200, body=HTML)
    jira.fail("POST", "/search/jql$", contains="nextPageToken", cut=True)
    assert len(_load(backup(), "issues.json")) == 5


def test_search_goes_on_after_a_page_without_issues(jira: FakeJira, backup: Callable) -> None:
    """The reference: only a page without a token is the last one."""
    _busy_issue(jira)
    jira.fail(
        "POST", "/search/jql$", status=200, body={"issues": [], "nextPageToken": "0"},
    )
    assert len(_load(backup(), "issues.json")) == 1


def test_nothing_found_and_no_count_to_compare_with_is_not_complete(
    jira: FakeJira, backup: Callable,
) -> None:
    jira.fail("POST", "/approximate-count$", status=500, times=3)
    assert _load(backup(), "manifest.json")["complete"] is False


# ----------------------------------------------------------------------
# An attachment is in the backup whole, or the backup says that it isn't
# ----------------------------------------------------------------------

def _stored(folder: str, key: str = "SRC-1") -> dict[str, bytes]:
    """Return the files a backup has of an issue, by name without the id."""
    return {
        path.name.split("_", 1)[1]: path.read_bytes()
        for path in Path(folder, "attachments", key).glob("*")
    }


def _says_it_lacks(folder: str, name: str) -> bool:
    """True if the manifest names a file as missing and isn't complete."""
    manifest = _load(folder, "manifest.json")
    return manifest["complete"] is False and name in json.dumps(
        manifest["verification"]["attachments_failed"],
    )


def test_attachments_are_counted_and_listed(jira: FakeJira, backup: Callable) -> None:
    key = _busy_issue(jira)
    jira.add_attachment(key, "a.txt", b"a")
    jira.add_attachment(key, "archive.part", b"a real name")
    folder = backup()
    manifest = _load(folder, "manifest.json")
    assert _stored(folder) == {"a.txt": b"a", "archive.part": b"a real name"}
    assert manifest["complete"] is True
    assert manifest["verification"]["attachments_expected"] == 2
    assert manifest["verification"]["attachments_actual"] == 2


@pytest.mark.parametrize("fault", [
    {"status": 200, "body": HTML}, {"status": 200, "body": b""}, {"status": 500},
    {"status": 429, "headers": {"Retry-After": "0"}}, {"cut": True}, {"drop": True},
])
@pytest.mark.parametrize("times", [1, 3])
def test_download_that_fails(
    jira: FakeJira, backup: Callable, fault: dict, times: int,
) -> None:
    """Once: the next attempt gets the file. Always: no file, and it is said."""
    key = _busy_issue(jira)
    jira.add_attachment(key, "report.pdf", b"%PDF" * 5000)
    jira.add_attachment(key, "small.txt", b"ok")
    jira.fail("GET", "^/media/", times=times, **fault)
    folder = backup()
    if times == 1:
        assert _stored(folder) == {"report.pdf": b"%PDF" * 5000, "small.txt": b"ok"}
        assert _load(folder, "manifest.json")["complete"] is True
    else:
        assert _stored(folder) == {"small.txt": b"ok"}
        assert _says_it_lacks(folder, "report.pdf")


@pytest.mark.parametrize("is_deleted", [True, False])
def test_file_that_is_taken_away_after_its_download_is_missing(
    jira: FakeJira, client: JiraClient, config: JiraConfig, run_cli: Callable, is_deleted: bool,
) -> None:
    """A virus scanner deletes it, or puts a note in its place, a few seconds later."""
    key = _busy_issue(jira)
    for name in ("good.txt", "gone.txt", "sample.zip"):
        attachment = jira.add_attachment(key, name, b"Z" * 100)
        if name == "gone.txt":
            del jira.files[attachment["id"]]  # this one fails right away
    manager = BackupManager(client, config)
    real = manager._backup_boards

    def scan(*args: str) -> None:
        [path] = Path(config.backup_root).glob("*.partial/attachments/*/*_sample.zip")
        if is_deleted:
            path.unlink()
        else:
            path.write_text("A virus was removed.")
        real(*args)

    manager._backup_boards = scan
    [folder] = manager.backup_projects(["SRC"])
    assert list(manager.problems) == ["SRC"]
    verification = _load(folder, "manifest.json")["verification"]
    assert [name.split("_")[-1] for name in verification["attachments_failed"]] == [
        "gone.txt", "sample.zip",
    ]
    assert verification["attachments_expected"] == 3
    assert verification["attachments_actual"] == 1
    assert run_cli("--validate", folder) == 2


def test_disk_error_in_the_middle_of_a_file(
    jira: FakeJira, backup: Callable, config: JiraConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full disk or a lost share must not leave a cut file that counts."""
    config.chunk_size = 1024
    key = _busy_issue(jira)
    jira.add_attachment(key, "dump.zip", b"Z" * 50_000)
    jira.add_attachment(key, "small.txt", b"ok")

    monkeypatch.setattr(api_client, "open", FullDisk, raising=False)
    folder = backup()
    assert _stored(folder) == {"small.txt": b"ok"}
    assert _says_it_lacks(folder, "dump.zip")


class FullDisk(io.FileIO):
    """An open file on a disk that has room for 10 KB more."""

    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > 10 * 1024:
            raise OSError(errno.ENOSPC, "No space left on device")
        return super().write(data)


def test_damaged_compressed_answer_is_not_a_disk_error(
    jira: FakeJira, backup: Callable, config: JiraConfig,
) -> None:
    """Every exception of requests is an OSError as well."""
    config.chunk_size = 1024
    content = random.Random(1).randbytes(60_000)
    jira.add_attachment(_busy_issue(jira), "notes.txt", content)
    packed = gzip.compress(content)
    jira.fail(
        "GET", "^/media/", status=200, headers={"Content-Encoding": "gzip"},
        body=packed[:30_000] + bytes(2000) + packed[32_000:],
    )
    assert _stored(backup()) == {"notes.txt": content}


def test_signed_link_of_a_download_is_not_logged(
    jira: FakeJira, config: JiraConfig, backup: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """A firewall lets Jira through, but not the host that has the files."""
    caplog.set_level(logging.DEBUG, logger="jira_tool")
    config.max_retries = 1  # a refused connection takes two seconds on Windows
    jira.add_attachment(_busy_issue(jira), "a.txt", b"a")["content"] += "?client=SECRET"
    jira.fail(
        "GET", "/attachment/content/", status=303, times=9,
        headers={"Location": "http://127.0.0.1:9/file/1/binary?token=SECRET"},
    )
    assert _says_it_lacks(backup(), "a.txt")
    assert "/file/1/binary?..." in caplog.text
    assert "SECRET" not in caplog.text


def test_lost_connection_does_not_show_the_query(
    config: JiraConfig, client: JiraClient, caplog: pytest.LogCaptureFixture,
) -> None:
    """In a restore that is the e-mail address of somebody who is looked up."""
    config.max_retries = 1
    client.base_url = "http://127.0.0.1:9"  # nobody listens there
    with pytest.raises(RequestException) as lost:
        client.get("/rest/api/3/user/search", params={"query": "ann@example.com"})
    for text in (str(lost.value), caplog.text):
        assert "/user/search?..." in text
        assert "example.com" not in text


def test_sign_in_page_does_not_show_its_links(
    jira: FakeJira, client: JiraClient, caplog: pytest.LogCaptureFixture,
) -> None:
    page = '<a href="https://login.example.com/saml?request=SECRET">Sign in</a>'
    jira.fail("GET", "/project/SRC$", status=200, body=page, times=3)
    with pytest.raises(JiraApiError) as error:
        client.get("/rest/api/3/project/SRC")
    assert "https://login.example.com/saml?..." in str(error.value)
    assert "SECRET" not in f"{error.value} {caplog.text}"


def test_attachment_without_an_address_is_said_to_be_missing(
    jira: FakeJira, backup: Callable,
) -> None:
    del jira.add_attachment(_busy_issue(jira), "a.txt", b"a")["content"]
    assert _says_it_lacks(backup(), "a.txt")


# ----------------------------------------------------------------------
# Worklogs: one search finds the issues that have any (#32)
# ----------------------------------------------------------------------

def _asked_for_worklogs(jira: FakeJira) -> list[str]:
    """Return the issues whose worklogs were read one by one."""
    return [path.split("/")[-2] for _, path in jira.calls if path.endswith("/worklog")]


@pytest.fixture
def three_of_five(jira: FakeJira) -> list[str]:
    """Five issues, of which these three have worklogs."""
    keys = [_busy_issue(jira, logs=logs) for logs in (0, 1, 0, 2, 25)]
    return [keys[1], keys[3], keys[4]]


@pytest.mark.parametrize("page", [5000, 1])
def test_only_issues_with_worklogs_are_asked_for_them(
    jira: FakeJira, backup: Callable, three_of_five: list[str], page: int,
) -> None:
    jira.search_page_cap = page
    folder = backup()
    assert _asked_for_worklogs(jira) == three_of_five
    saved = _load(folder, "worklogs/worklogs.json")
    assert {key: len(logs) for key, logs in saved.items()} == dict(
        zip(three_of_five, (1, 2, 25), strict=True),
    )
    assert _load(folder, "manifest.json")["complete"] is True


def test_project_without_worklogs_costs_one_search(jira: FakeJira, backup: Callable) -> None:
    for _ in range(3):
        _busy_issue(jira)
    assert _load(backup(), "worklogs/worklogs.json") == {}
    assert _asked_for_worklogs(jira) == []


@pytest.mark.parametrize("fault", [
    {"status": 400, "body": {"errorMessages": ["Field 'worklogDate' does not exist"]}},
    {"status": 500, "times": 3}, {"status": 200, "body": {}},
    {"status": 200, "body": HTML, "times": 3},
])
def test_every_issue_is_asked_if_the_search_is_no_use(
    jira: FakeJira, backup: Callable, three_of_five: list[str], fault: dict,
    caplog: pytest.LogCaptureFixture,
) -> None:
    jira.fail("POST", "/search/jql$", contains="worklogDate", **fault)
    folder = backup()
    assert len(_asked_for_worklogs(jira)) == 5
    assert list(_load(folder, "worklogs/worklogs.json")) == three_of_five
    assert caplog.text.count("asking every issue") == 1
    assert _load(folder, "manifest.json")["complete"] is True


def test_every_issue_is_asked_if_the_search_misses_one(
    jira: FakeJira, backup: Callable, three_of_five: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    jira.worklogs_not_indexed = {three_of_five[1]}
    folder = backup()
    assert len(_asked_for_worklogs(jira)) == 5
    assert list(_load(folder, "worklogs/worklogs.json")) == three_of_five
    assert "misses 1 issue(s)" in caplog.text


def test_issue_that_does_not_say_whether_it_has_worklogs_is_asked(
    jira: FakeJira, backup: Callable, three_of_five: list[str],
) -> None:
    """With the field hidden, search neither finds nor shows the worklogs."""
    jira.hidden_fields = {"worklog"}
    jira.worklogs_not_indexed = set(three_of_five)
    folder = backup()
    assert len(_asked_for_worklogs(jira)) == 5
    assert list(_load(folder, "worklogs/worklogs.json")) == three_of_five


def test_time_tracking_that_is_off_is_not_a_gap(
    jira: FakeJira, backup: Callable, three_of_five: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="jira_tool")
    jira.time_tracking = False
    folder = backup()
    assert _asked_for_worklogs(jira) == []
    assert _load(folder, "manifest.json")["complete"] is True
    assert _load(folder, "worklogs/worklogs.json") == {}
    assert caplog.text.count("Time tracking is switched off") == 1


def test_answer_that_does_not_mention_time_tracking_does_not_cost_the_worklogs(
    jira: FakeJira, backup: Callable, three_of_five: list[str],
) -> None:
    """Atlassian marks the field as deprecated, so it may be gone one day."""
    jira.fail("GET", "/configuration$", status=200, body={"attachmentsEnabled": True})
    assert list(_load(backup(), "worklogs/worklogs.json")) == three_of_five


def test_worklogs_are_read_if_jira_does_not_tell_its_settings(
    jira: FakeJira, backup: Callable, three_of_five: list[str],
) -> None:
    jira.fail("GET", "/configuration$", status=500, times=3)
    assert list(_load(backup(), "worklogs/worklogs.json")) == three_of_five


# ----------------------------------------------------------------------
# Boards and sprints
# ----------------------------------------------------------------------

def test_every_board_and_sprint_is_saved(jira: FakeJira, backup: Callable) -> None:
    many = jira.add_board("SRC", sprints=130)
    kanban = jira.add_board("SRC", kind="kanban")
    jira.add_board("DST")
    for _ in range(118):
        jira.add_board("SRC")
    folder = backup()
    boards = _load(folder, "boards.json")
    assert len(boards) == 120
    assert len(_load(folder, f"board_{many['id']}_sprints.json")) == 130
    assert not Path(folder, f"board_{kanban['id']}_sprints.json").exists()
    for board in boards:
        assert _load(folder, f"board_{board['id']}_config.json")["id"] == board["id"]
    assert _load(folder, "manifest.json")["complete"] is True


def test_site_without_jira_software_has_no_boards_to_miss(
    jira: FakeJira, backup: Callable,
) -> None:
    jira.fail("GET", "/rest/agile/", status=403, times=9)
    assert _load(backup(), "manifest.json")["complete"] is True


BOARD_PATHS = {
    "/board$": "SRC boards", "/configuration$": "SRC config of board {}",
    "/sprint$": "SRC sprints of board {}",
}


@pytest.mark.parametrize("path", BOARD_PATHS)
@pytest.mark.parametrize("fault", [
    {"status": 503}, {"status": 429, "headers": {"Retry-After": "0"}},
    {"status": 200, "body": HTML}, {"cut": True}, {"hang": True},
])
def test_boards_that_jira_could_not_give_are_a_gap(
    jira: FakeJira, backup: Callable, config: JiraConfig, path: str, fault: dict,
) -> None:
    config.read_timeout, config.max_retries = 0.3, 2
    boards = [jira.add_board("SRC", sprints=3) for _ in range(2)]
    jira.fail("GET", f"/rest/agile/.*{path}", times=2, **fault)
    folder = backup()
    manifest = _load(folder, "manifest.json")
    assert manifest["complete"] is False
    assert manifest["verification"]["not_read"] == [BOARD_PATHS[path].format(boards[0]["id"])]
    if path != "/board$":  # it costs only this one
        assert len(_load(folder, f"board_{boards[1]['id']}_sprints.json")) == 3


@pytest.mark.parametrize("path", BOARD_PATHS)
@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_boards_that_are_not_there_are_no_gap(
    jira: FakeJira, backup: Callable, caplog: pytest.LogCaptureFixture, path: str, status: int,
) -> None:
    """Otherwise a board that is broken for good would make every backup incomplete."""
    jira.add_board("SRC", sprints=3)
    jira.fail("GET", f"/rest/agile/.*{path}", status=status)
    assert _load(backup(), "manifest.json")["complete"] is True
    # A kanban board has no sprints (400). Anything else that is missing gets a line.
    said = any(r.levelname == "WARNING" and "There are no" in r.message for r in caplog.records)
    assert said is (status != 400 or path == "/board$")


def test_file_that_nobody_may_open_costs_only_itself(
    jira: FakeJira, backup: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A virus scanner locks it until it takes it away. No backup at all was the result."""
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_attachment(key, "virus.zip", b"x")
    real = backup_module._sha256

    def refuse(path: str) -> str:
        if path.endswith("virus.zip"):
            raise PermissionError(13, "Permission denied", path)
        return real(path)

    monkeypatch.setattr(backup_module, "_sha256", refuse)
    manifest = _load(backup(), "manifest.json")
    assert manifest["complete"] is False
    [gap] = manifest["verification"]["not_read"]
    assert gap.startswith("SRC file attachments/") and gap.endswith("virus.zip")


@pytest.mark.parametrize("path", ["/board$", "/configuration$", "/sprint$"])
def test_lost_connection_at_the_boards_does_not_cost_the_whole_backup(
    jira: FakeJira, backup: Callable, path: str,
) -> None:
    """They come last, so everything else is there already."""
    _busy_issue(jira, comments=3)
    jira.add_board("SRC", sprints=1)
    jira.fail("GET", f"/rest/agile/.*{path}", drop=True, times=3)
    folder = backup()
    manifest = _load(folder, "manifest.json")
    assert (manifest["complete"], manifest["verification"]["not_read"]) == (False, ["SRC boards"])
    assert len(_load(folder, "issues.json")) == 1


# ----------------------------------------------------------------------
# One request that takes longer than READ_TIMEOUT
# ----------------------------------------------------------------------

@pytest.mark.parametrize("method, path, contains, not_read", [
    ("POST", "/search/jql$", "worklogDate", None), ("GET", "/api/3/configuration$", "", None),
    ("POST", "/approximate-count$", "", None), ("GET", "/SRC-1/comment$", "", "comments"),
    ("GET", "/SRC-1/changelog$", "", "histories"), ("GET", "/SRC-1/worklog$", "", "worklogs"),
])
def test_slow_request_does_not_cost_the_whole_backup(
    jira: FakeJira, config: JiraConfig, backup: Callable,
    method: str, path: str, contains: str, not_read: str | None,
) -> None:
    """No answer at all is no worse than a 504, which was only a gap or none."""
    config.read_timeout, config.max_retries = 0.3, 2
    _busy_issue(jira, comments=30, histories=50, logs=3)
    _busy_issue(jira, comments=1, logs=1)
    jira.fail(method, path, contains=contains, times=2, hang=True)
    folder = backup()
    assert len(_load(folder, "issues.json")) == 2
    manifest = _load(folder, "manifest.json")
    assert manifest["complete"] is (not_read is None)
    assert manifest["verification"].get("not_read") == (not_read and [f"SRC-1 {not_read}"])
    if not_read != "worklogs":
        assert set(_load(folder, "worklogs/worklogs.json")) == {"SRC-1", "SRC-2"}


# ----------------------------------------------------------------------
# Odds and ends
# ----------------------------------------------------------------------

@pytest.mark.parametrize("counted", [True, False])
def test_progress_is_shown_against_the_expected_number(
    jira: FakeJira, backup: Callable, caplog: pytest.LogCaptureFixture, counted: bool,
) -> None:
    caplog.set_level(logging.INFO, logger="jira_tool")
    jira.search_page_cap = 2
    for _ in range(3):
        _busy_issue(jira)
    if not counted:
        jira.fail("POST", "/approximate-count$", status=500, times=3)
    backup()
    lines = [r.getMessage().strip() for r in caplog.records if "Issues: " in r.getMessage()]
    assert lines == (
        ["Issues: 2 / ~3", "Issues: 3 / ~3"] if counted else ["Issues: 2", "Issues: 3"]
    )


def test_half_an_emoji_does_not_stop_the_backup(jira: FakeJira, backup: Callable) -> None:
    """A text that a program cut at a fixed length can end in the middle of one."""
    key = _busy_issue(jira, logs=1)
    jira.add_comment(key, "nice \ud83d")
    jira.add_comment(key, "Їжак")
    jira.issues[key]["worklogs"][0]["comment"] = "work \ud83d"
    folder = backup()
    [issue] = _load(folder, "issues.json")
    texts = [c["body"] for c in issue["fields"]["comment"]["comments"]]
    assert texts == ["nice \ud83d", "Їжак"]
    assert _load(folder, "worklogs/worklogs.json")[key][0]["comment"] == "work \ud83d"
    assert _load(folder, "manifest.json")["complete"] is True
