# tests/test_attachments.py — "Upload attachments only"
# Author: David Malko

"""The standalone uploader keeps no record of its own: it recognises files
that are already on the issue.
"""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from jira_tool.api_client import JiraClient
from jira_tool.attachments import AttachmentUploader
from jira_tool.config import JiraConfig
from jira_tool.folders import LOCK_FILE, FolderLock
from jira_tool.progress import RestoreError
from tests.conftest import as_version_1_3_0
from tests.fake_jira import FakeJira


@pytest.fixture
def folder(jira: FakeJira, backup: Callable) -> str:
    """A backup of SRC-1 with two files that have the same name and size."""
    key = jira.add_issue("SRC", "Task", "SRC-1 login")
    jira.add_attachment(key, "image.png", b"first")
    jira.add_attachment(key, "image.png", b"other")
    return backup()


def _files(jira: FakeJira, key: str) -> list[bytes]:
    attached = jira.issues[key]["fields"]["attachment"]
    return sorted(jira.files[a["id"]] for a in attached)


def test_second_upload_adds_only_what_is_missing(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
) -> None:
    target = jira.add_issue("DST", "Task", "Login")
    Path(folder, "key_mapping.json").write_text(f'{{"SRC-1": "{target}"}}')
    uploader = AttachmentUploader(client, config)

    jira.fail("POST", r"/attachments$", contains="other", status=500, times=3)
    uploader.upload_from_backup(folder, "DST")
    assert _files(jira, target) == [b"first"]

    uploader.upload_from_backup(folder, "DST")
    assert _files(jira, target) == [b"first", b"other"]

    uploader.upload_from_backup(folder, "DST")
    assert _files(jira, target) == [b"first", b"other"]


def test_issue_is_found_by_jql_when_there_is_no_mapping(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
) -> None:
    target = jira.add_issue("DST", "Task", "SRC-1 login")
    config.legacy_key_jql_template = 'project = {project_key} AND summary ~ "{orig_key}"'
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert _files(jira, target) == [b"first", b"other"]


def test_dry_run_uploads_nothing(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
) -> None:
    target = jira.add_issue("DST", "Task", "Login")
    Path(folder, "key_mapping.json").write_text(f'{{"SRC-1": "{target}"}}')
    AttachmentUploader(client, config).upload_from_backup(folder, "DST", dry_run=True)
    assert _files(jira, target) == []


@pytest.mark.parametrize("name", [
    "my_file   .ext", "tab\there.txt", "What?.txt", "Звіт " * 50 + ".docx",
    "x" * 99 + "." + "b" * 50,
])
@pytest.mark.parametrize("on_disk", [None, "{id}_as an older version saved it"])
@pytest.mark.parametrize("before_1_3_1", [False, True])
def test_file_gets_its_real_name_back(
    jira: FakeJira, client: JiraClient, config: JiraConfig, backup: Callable, restore: Callable,
    name: str, on_disk: str | None, before_1_3_1: bool,
) -> None:
    """Not every disk can store every name, so a backup may hold another one."""
    key = jira.add_issue("SRC", "Task", "One")
    attachment = jira.add_attachment(key, name, b"data")
    folder = backup()
    [file] = Path(folder, "attachments", key).iterdir()
    [issue] = json.loads(Path(folder, "issues.json").read_text(encoding="utf-8"))
    assert issue["fields"]["attachment"][0]["local_filename"] == file.name
    if on_disk:
        file.rename(file.with_name(on_disk.format(id=attachment["id"])))
    if before_1_3_1:
        as_version_1_3_0(folder)

    restore(folder)
    [new_key] = json.loads(Path(folder, "key_mapping.json").read_text()).values()
    [restored] = jira.issues[new_key]["fields"]["attachment"]
    assert (restored["filename"], jira.files[restored["id"]]) == (name, b"data")

    target = jira.add_issue("DST", "Task", "Only the files")
    Path(folder, "key_mapping.json").write_text(json.dumps({key: target}))
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    [uploaded] = jira.issues[target]["fields"]["attachment"]
    assert uploaded["filename"] == name


# ----------------------------------------------------------------------
# The same file under another spelling
# ----------------------------------------------------------------------

@pytest.mark.parametrize("name, there", [
    ("RE: offer?.eml", "RE_ offer_.eml"), ('say "hi".txt', "say _hi_.txt"),
])
def test_file_from_an_older_version_is_recognised(
    jira: FakeJira, client: JiraClient, config: JiraConfig, backup: Callable, restore: Callable,
    name: str, there: str,
) -> None:
    """Up to 1.5.1 it was uploaded under the name that it has on the disk."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), name, b"data")
    folder = backup()
    restore(folder, phases={"issues": True})
    target = jira.by_summary("DST", "One")
    jira.add_attachment(target["key"], there, b"data")
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert restore(folder) is True
    assert [a["filename"] for a in target["fields"]["attachment"]] == [there]


@pytest.mark.parametrize("name", ['say "hi".txt', "two\nlines.txt", 'a:"b"\r.txt'])
def test_name_that_arrives_percent_encoded_is_recognised(
    jira: FakeJira, client: JiraClient, config: JiraConfig, backup: Callable, restore: Callable,
    name: str,
) -> None:
    """urllib3 encodes these characters, and the fake keeps the name as it is sent."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), name, b"data")
    folder = backup()
    jira.fail("POST", r"/attachments$", status=504, after=True)
    restore(folder)
    for _ in range(2):
        AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    [file] = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert "%" in file["filename"]


@pytest.mark.parametrize("by_another_tool", [False, True])
def test_half_an_emoji_in_a_file_name(
    jira: FakeJira, client: JiraClient, config: JiraConfig, backup: Callable, restore: Callable,
    by_another_tool: bool,
) -> None:
    """A program has cut it in two. That half has no UTF-8 form, so it can't be sent."""
    for summary, name in (("One", "pic\ud83d.png"), ("Two", "b.txt")):
        jira.add_attachment(jira.add_issue("SRC", "Task", summary), name, b"x")
    folder = backup()
    if by_another_tool:
        restore(folder, phases={"issues": True})
        jira.add_attachment(jira.by_summary("DST", "One")["key"], "pic\ud83d.png", b"x")
    assert restore(folder) is True
    [file] = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert file["filename"] == ("pic\ud83d.png" if by_another_tool else "pic_.png")
    assert len(jira.by_summary("DST", "Two")["fields"]["attachment"]) == 1

    # It is recognised without a record, too.
    path = Path(folder, "restore_progress.json")
    state = json.loads(path.read_text())
    del state["items"]["attachments"]
    path.write_text(json.dumps(state))
    assert restore(folder) is True
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert len(jira.by_summary("DST", "One")["fields"]["attachment"]) == 1


@pytest.mark.parametrize("error", [PermissionError(13, "in use"), MemoryError(), ValueError("?")])
def test_odd_file_costs_only_itself(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception,
) -> None:
    caplog.set_level("INFO", logger="jira_tool")
    target = jira.add_issue("DST", "Task", "Login")
    Path(folder, "key_mapping.json").write_text(f'{{"SRC-1": "{target}"}}')
    real, errors = JiraClient.upload_file, [error]

    def upload(*args: object, **options: object) -> object:
        if errors:
            raise errors.pop()
        return real(*args, **options)

    monkeypatch.setattr(JiraClient, "upload_file", upload)
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert _files(jira, target) == [b"other"]
    assert "Uploaded: 1, Skipped: 0, Failed: 1" in caplog.text


def test_another_file_with_a_similar_name_is_not_taken_for_it(
    jira: FakeJira, client: JiraClient, config: JiraConfig, backup: Callable, restore: Callable,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_attachment(key, "a:b.txt", b"DATA")
    jira.add_attachment(key, "a_b.txt", b"data")
    folder = backup()
    jira.fail("POST", r"/attachments$", contains="DATA", status=503, times=3)
    assert restore(folder) is False
    uploader = AttachmentUploader(client, config)
    uploader.upload_from_backup(folder, "DST")
    uploader.upload_from_backup(folder, "DST")
    files = jira.by_summary("DST", "One")["fields"]["attachment"]
    assert {a["filename"]: jira.files[a["id"]] for a in files} == {
        "a:b.txt": b"DATA", "a_b.txt": b"data",
    }
    assert len(files) == 2


# ----------------------------------------------------------------------
# Into the right project, and only what is missing
# ----------------------------------------------------------------------

def test_mapping_into_another_project_is_not_used(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str, restore: Callable,
) -> None:
    """The issues are in DST, and later they were imported into NEW as well."""
    jira.add_project("NEW")
    restore(folder, phases={"issues": True})
    target = jira.add_issue("NEW", "Task", "SRC-1 login")
    config.legacy_key_jql_template = 'project = {project_key} AND summary ~ "{orig_key}"'
    uploader = AttachmentUploader(client, config)
    with pytest.raises(RestoreError, match="DST.*NEW"):
        uploader.upload_from_backup(folder, "NEW")
    assert _files(jira, jira.by_summary("DST", "SRC-1 login")["key"]) == []

    # As the message says: without these files the issues are found by the query.
    for name in ("key_mapping.json", "restore_progress.json"):
        Path(folder, name).unlink()
    uploader.upload_from_backup(folder, "NEW")
    assert _files(jira, target) == [b"first", b"other"]


@pytest.mark.parametrize("template", [
    'key = "{KEY}"', 'key = "{orig_key}}"', "key = {}", "key = {orig_key.name}",
    "key = {orig_key[x]}", "{",
])
def test_query_template_that_does_not_work(
    client: JiraClient, config: JiraConfig, folder: str, template: str,
) -> None:
    """It used to end menu option 5 in a traceback."""
    config.legacy_key_jql_template = template
    with pytest.raises(RestoreError, match="LEGACY_KEY_JQL_TEMPLATE"):
        AttachmentUploader(client, config).upload_from_backup(folder, "DST")


def test_hand_made_mapping_into_another_project_is_not_used_either(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
) -> None:
    jira.add_project("NEW")
    Path(folder, "key_mapping.json").write_text('{"SRC-1": "DST-1"}')
    with pytest.raises(RestoreError, match="DST"):
        AttachmentUploader(client, config).upload_from_backup(folder, "NEW")


def test_folder_that_a_restore_is_using(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
) -> None:
    """Both would upload the same files, because neither sees what the other does."""
    target = jira.add_issue("DST", "Task", "Login")
    Path(folder, "key_mapping.json").write_text(f'{{"SRC-1": "{target}"}}')
    uploader = AttachmentUploader(client, config)
    restore_run = FolderLock(folder)
    assert restore_run.acquire()
    with pytest.raises(RestoreError, match="right now"):
        uploader.upload_from_backup(folder, "DST")
    uploader.upload_from_backup(folder, "DST", dry_run=True)
    assert _files(jira, target) == []
    restore_run.release()
    uploader.upload_from_backup(folder, "DST")
    assert _files(jira, target) == [b"first", b"other"]
    assert not Path(folder, LOCK_FILE).exists()


def test_upload_whose_answer_gets_lost(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
) -> None:
    target = jira.add_issue("DST", "Task", "Login")
    Path(folder, "key_mapping.json").write_text(f'{{"SRC-1": "{target}"}}')
    jira.fail("POST", r"/attachments$", status=504, after=True, times=2)
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert _files(jira, target) == [b"first", b"other"]


@pytest.mark.parametrize("is_open", [False, True])
def test_upload_knows_which_file_the_restore_has_put_there(
    jira: FakeJira, client: JiraClient, config: JiraConfig, backup: Callable, restore: Callable,
    is_open: bool,
) -> None:
    """Two scans with one name and size. Jira has not taken the first one, and the second
    is there, or it was sent and nobody could tell.
    """
    key = jira.add_issue("SRC", "Task", "One")
    for content in (b"page 1", b"page 2"):
        jira.add_attachment(key, "scan.bmp", content)
    folder = backup()
    jira.fail("POST", r"/attachments$", contains="page 1", status=503, times=3)
    if is_open:
        jira.fail("POST", r"/attachments$", contains="page 2", status=502, after=True)
        jira.fail("GET", r"/DST-1$", skip=4, status=503, times=3)
    assert restore(folder) is False
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert _files(jira, "DST-1") == [b"page 1", b"page 2"]
    assert restore(folder) is True
    assert _files(jira, "DST-1") == [b"page 1", b"page 2"]


@pytest.mark.parametrize("fault", [{"status": 500, "times": 3}, {"status": 200, "body": {}}])
def test_nothing_is_uploaded_if_jira_does_not_say_what_is_there(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
    caplog: pytest.LogCaptureFixture, fault: dict,
) -> None:
    """Until 1.5.2 that counted as an issue without files, and all came twice."""
    caplog.set_level("INFO", logger="jira_tool")
    target = jira.add_issue("DST", "Task", "Login")
    Path(folder, "key_mapping.json").write_text(f'{{"SRC-1": "{target}"}}')
    uploader = AttachmentUploader(client, config)
    uploader.upload_from_backup(folder, "DST")
    jira.fail("GET", rf"/{target}$", **fault)
    uploader.upload_from_backup(folder, "DST")
    assert _files(jira, target) == [b"first", b"other"]
    assert "Failed: 2" in caplog.text


@pytest.mark.parametrize("fault, last_line", [
    (None, "Uploaded: 0, Skipped: 0, Failed: 0, Left out: 2 (no issue found)"),
    ({"status": 500, "times": 3}, "Uploaded: 0, Skipped: 0, Failed: 2, Left out: 0"),
    ({"status": 400}, "Uploaded: 0, Skipped: 0, Failed: 2, Left out: 0"),
    ({"status": 200, "body": {}}, "Uploaded: 0, Skipped: 0, Failed: 2, Left out: 0"),
])
def test_files_without_an_issue_are_counted(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
    caplog: pytest.LogCaptureFixture, fault: dict | None, last_line: str,
) -> None:
    """The query finds nothing, or Jira doesn't answer it."""
    caplog.set_level("INFO", logger="jira_tool")
    config.legacy_key_jql_template = 'project = {project_key} AND summary ~ "{orig_key}"'
    if fault:
        jira.fail("POST", "/search/jql$", **fault)
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert last_line in caplog.records[-1].getMessage()
    assert ("Skipping SRC-1 - Cloud issue not found" in caplog.text) is (fault is None)


def test_files_without_a_mapping_and_a_query_are_counted(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="jira_tool")
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert "Left out: 2 (no issue found)" in caplog.records[-1].getMessage()


def test_dry_run_leaves_the_folder_as_it_is(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
) -> None:
    Path(folder, "user_cache.json").write_text('{"ann@example.com": "id-on-another-site"}')
    files = {path: path.read_bytes() for path in Path(folder).glob("*.json")}
    AttachmentUploader(client, config).upload_from_backup(folder, "DST", dry_run=True)
    assert {path: path.read_bytes() for path in Path(folder).glob("*.json")} == files


def test_sign_in_that_expires_stops_the_upload(
    jira: FakeJira, client: JiraClient, config: JiraConfig, backup: Callable, restore: Callable,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every issue would be asked for three times, with pauses in between."""
    for n in range(20):
        jira.add_attachment(jira.add_issue("SRC", "Task", f"Issue {n}"), "a.txt", b"a")
    folder = backup()
    restore(folder, phases={"issues": True})
    client.max_failed_reads = None  # as in a new run, which has a client of its own
    jira.calls.clear()
    jira.fail("GET", "/issue/", status=200, body="<html>Sign in</html>", times=999)
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert "sign-in" in caplog.text and "Start the upload again" in caplog.text
    assert len([path for _, path in jira.calls if "/issue/" in path]) == 5 * 3


@pytest.mark.parametrize("path", [r"/issue/DST-\d+$", "/search/jql$", "/attachments$"])
def test_lost_connection_stops_the_upload_with_a_message(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
    caplog: pytest.LogCaptureFixture, path: str,
) -> None:
    target = jira.add_issue("DST", "Task", "SRC-1 login")
    if "jql" in path:
        config.legacy_key_jql_template = 'project = {project_key} AND summary ~ "{orig_key}"'
    else:
        Path(folder, "key_mapping.json").write_text(f'{{"SRC-1": "{target}"}}')
    jira.fail("GET" if "issue" in path else "POST", path, drop=True, times=99)
    AttachmentUploader(client, config).upload_from_backup(folder, "DST")
    assert "Connection to Jira lost" in caplog.text
    assert _files(jira, target) == []


def test_state_of_an_older_version_from_another_site_is_not_used(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str, restore: Callable,
) -> None:
    """It says only that the issues are in DST, and DST-1 is another one here."""
    restore(folder, phases={"issues": True})
    Path(folder, "restore_progress.json").write_text('{"completed_phases": ["issues"]}')
    uploader = AttachmentUploader(client, config)
    uploader.upload_from_backup(folder, "DST")
    [issue] = jira.project_issues("DST")
    assert _files(jira, issue["key"]) == [b"first", b"other"]

    issue["fields"].update(summary="Office party", attachment=[])
    issue["comments"].clear()
    with pytest.raises(RestoreError, match="Office party"):
        uploader.upload_from_backup(folder, "DST")
    assert _files(jira, issue["key"]) == []
