# tests/test_attachments.py — "Upload attachments only"
# Author: David Malko

"""The standalone uploader keeps no record of its own: it recognises files
that are already on the issue.
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from jira_tool.api_client import JiraClient
from jira_tool.attachments import AttachmentUploader
from jira_tool.config import JiraConfig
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
