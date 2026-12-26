# tests/test_backup.py — BackupManager issue search expand params
# Author: David Malko

"""Offline tests for how BackupManager._backup_issues builds the search
request — the "expand" value that controls whether Jira Cloud returns
rendered HTML (vs. ADF-only) for description/comment bodies — and for
how truncated comments/changelogs get topped up from dedicated endpoints.
"""

import json
import os

from jira_tool.api_client import JiraApiError
from jira_tool.backup import BackupManager
from jira_tool.config import JiraConfig


class _FakeClient:
    """Captures the request bodies passed to post(), returns one empty page."""

    def __init__(self):
        self.post_calls: list[dict] = []
        self.paginate_calls: list[tuple] = []

    def post(self, path, body):
        self.post_calls.append(body)
        return {"issues": [], "total": 0, "nextPageToken": None}

    def paginate(self, path, params=None, result_key="values", check_total=False):
        self.paginate_calls.append((path, params, result_key))
        return []


def _config(**overrides) -> JiraConfig:
    return JiraConfig(
        jira_url="https://x.atlassian.net",
        email="e@x.com",
        api_token="tok",
        **overrides,
    )


def test_expand_includes_rendered_fields_by_default(tmp_path):
    client = _FakeClient()
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    body = client.post_calls[0]
    assert "renderedFields" in body["expand"].split(",")


def test_expand_includes_both_rendered_fields_and_changelog(tmp_path):
    client = _FakeClient()
    mgr = BackupManager(client, _config(include_changelog=True))

    mgr._backup_issues("DEV", str(tmp_path))

    parts = client.post_calls[0]["expand"].split(",")
    assert "renderedFields" in parts
    assert "changelog" in parts


def test_rendered_html_can_be_disabled(tmp_path):
    client = _FakeClient()
    mgr = BackupManager(
        client, _config(include_rendered_html=False, include_changelog=False),
    )

    mgr._backup_issues("DEV", str(tmp_path))

    assert "expand" not in client.post_calls[0]


def test_rendered_html_disabled_keeps_changelog(tmp_path):
    client = _FakeClient()
    mgr = BackupManager(
        client, _config(include_rendered_html=False, include_changelog=True),
    )

    mgr._backup_issues("DEV", str(tmp_path))

    assert client.post_calls[0]["expand"] == "changelog"


def test_rendered_fields_preserved_alongside_raw_adf(tmp_path):
    """renderedFields (HTML) must be written as-is next to fields (ADF)."""
    adf_description = {"type": "doc", "version": 1, "content": []}
    issue = {
        "key": "DEV-1",
        "fields": {"description": adf_description, "attachment": []},
        "renderedFields": {"description": "<p>Hello <b>world</b></p>"},
    }

    class _OnePageClient(_FakeClient):
        def post(self, path, body):
            self.post_calls.append(body)
            return {"issues": [issue], "total": 1, "nextPageToken": None}

    client = _OnePageClient()
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    with open(tmp_path / "issues.json", encoding="utf-8") as f:
        saved = json.load(f)

    assert saved[0]["fields"]["description"] == adf_description
    assert saved[0]["renderedFields"]["description"] == "<p>Hello <b>world</b></p>"


# ------------------------------------------------------------------
# Truncated comments / changelog (#issue: "Not all comments and
# changelogs exported") — the search embeds only a capped first page
# of each, so a complete backup needs a top-up fetch per issue when
# the embedded page falls short of the reported total.
# ------------------------------------------------------------------

def _issue_with_comments(embedded: int, total: int) -> dict:
    return {
        "key": "DEV-1",
        "fields": {
            "attachment": [],
            "comment": {
                "startAt": 0,
                "maxResults": embedded,
                "total": total,
                "comments": [
                    {"id": str(i), "body": f"adf-{i}"} for i in range(embedded)
                ],
            },
        },
        "renderedFields": {
            "comment": {
                "comments": [
                    {"id": str(i), "body": f"<p>{i}</p>"} for i in range(embedded)
                ],
            },
        },
    }


def _issue_with_changelog(embedded: int, total: int) -> dict:
    return {
        "key": "DEV-1",
        "fields": {"attachment": []},
        "changelog": {
            "startAt": 0,
            "maxResults": embedded,
            "total": total,
            "histories": [{"id": str(i)} for i in range(embedded)],
        },
    }


class _OnePageClient(_FakeClient):
    """Returns a single fixed issue from post(), and a stub full page
    (or raises) from paginate(), depending on what the test configures.
    """

    def __init__(self, issue, full_comments=None, full_changelog=None, error=None):
        super().__init__()
        self.issue = issue
        self.full_comments = full_comments
        self.full_changelog = full_changelog
        self.error = error

    def post(self, path, body):
        self.post_calls.append(body)
        return {"issues": [self.issue], "total": 1, "nextPageToken": None}

    def paginate(self, path, params=None, result_key="values", check_total=False):
        self.paginate_calls.append((path, params, result_key))
        if self.error is not None:
            raise self.error
        if "/comment" in path:
            return self.full_comments
        return self.full_changelog


def test_truncated_comments_are_topped_up(tmp_path):
    issue = _issue_with_comments(embedded=20, total=25)
    full = [
        {"id": str(i), "body": f"adf-{i}", "renderedBody": f"<p>{i}</p>"}
        for i in range(25)
    ]
    client = _OnePageClient(issue, full_comments=full)
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    assert len(client.paginate_calls) == 1
    path, params, result_key = client.paginate_calls[0]
    assert path == "/rest/api/3/issue/DEV-1/comment"
    assert params == {"expand": "renderedBody"}
    assert result_key == "comments"

    with open(tmp_path / "issues.json", encoding="utf-8") as f:
        saved = json.load(f)[0]

    comment_obj = saved["fields"]["comment"]
    assert comment_obj["total"] == 25
    assert len(comment_obj["comments"]) == 25
    assert "renderedBody" not in comment_obj["comments"][0]

    rendered_comments = saved["renderedFields"]["comment"]["comments"]
    assert len(rendered_comments) == 25
    assert rendered_comments[0]["body"] == "<p>0</p>"


def test_non_truncated_comments_are_left_alone(tmp_path):
    issue = _issue_with_comments(embedded=5, total=5)
    client = _OnePageClient(issue)
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    assert client.paginate_calls == []


def test_comment_top_up_disabled_when_rendered_html_off(tmp_path):
    issue = _issue_with_comments(embedded=20, total=25)
    full = [{"id": str(i), "body": f"adf-{i}"} for i in range(25)]
    client = _OnePageClient(issue, full_comments=full)
    mgr = BackupManager(client, _config(include_rendered_html=False))

    mgr._backup_issues("DEV", str(tmp_path))

    _, params, _ = client.paginate_calls[0]
    assert params is None


def test_comment_top_up_failure_keeps_truncated_page(tmp_path):
    issue = _issue_with_comments(embedded=20, total=25)
    client = _OnePageClient(
        issue, error=JiraApiError(500, "http://x", "boom"),
    )
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    with open(tmp_path / "issues.json", encoding="utf-8") as f:
        saved = json.load(f)[0]

    assert len(saved["fields"]["comment"]["comments"]) == 20


def test_truncated_changelog_is_topped_up(tmp_path):
    issue = _issue_with_changelog(embedded=100, total=150)
    full = [{"id": str(i)} for i in range(150)]
    client = _OnePageClient(issue, full_changelog=full)
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    assert len(client.paginate_calls) == 1
    path, _, result_key = client.paginate_calls[0]
    assert path == "/rest/api/3/issue/DEV-1/changelog"
    assert result_key == "values"

    with open(tmp_path / "issues.json", encoding="utf-8") as f:
        saved = json.load(f)[0]

    changelog = saved["changelog"]
    assert changelog["total"] == 150
    assert len(changelog["histories"]) == 150


def test_non_truncated_changelog_is_left_alone(tmp_path):
    issue = _issue_with_changelog(embedded=10, total=10)
    client = _OnePageClient(issue)
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    assert client.paginate_calls == []


def test_changelog_top_up_failure_keeps_truncated_page(tmp_path):
    issue = _issue_with_changelog(embedded=100, total=150)
    client = _OnePageClient(
        issue, error=JiraApiError(500, "http://x", "boom"),
    )
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    with open(tmp_path / "issues.json", encoding="utf-8") as f:
        saved = json.load(f)[0]

    assert len(saved["changelog"]["histories"]) == 100


# ------------------------------------------------------------------
# Attachment local_filename mapping — restore needs to know the exact
# sanitized name each attachment was saved under, since sanitization
# (e.g. spaces -> underscores) isn't reliably reversible.
# ------------------------------------------------------------------

def test_backup_issues_annotates_attachment_local_filenames(tmp_path):
    issue = {
        "key": "DEV-1",
        "fields": {
            "attachment": [
                {"id": "123", "filename": "my file.txt", "content": "http://x"},
            ],
        },
    }

    class _OnePageClient(_FakeClient):
        def post(self, path, body):
            self.post_calls.append(body)
            return {"issues": [issue], "total": 1, "nextPageToken": None}

    client = _OnePageClient()
    mgr = BackupManager(client, _config())

    mgr._backup_issues("DEV", str(tmp_path))

    with open(tmp_path / "issues.json", encoding="utf-8") as f:
        saved = json.load(f)[0]

    att = saved["fields"]["attachment"][0]
    assert att["local_filename"] == "123_my_file.txt"


class _FakeDownloadClient(_FakeClient):
    """Records download_file() calls, always reports success."""

    def __init__(self):
        super().__init__()
        self.downloads: list[tuple] = []

    def download_file(self, url, dest, expected_size=None):
        self.downloads.append((url, dest))
        return True


def test_backup_attachments_uses_precomputed_local_filename(tmp_path):
    issues = [{
        "key": "DEV-1",
        "fields": {
            "attachment": [{
                "id": "123",
                "filename": "my file.txt",
                "content": "http://x/file",
                "local_filename": "123_my_file.txt",
            }],
        },
    }]
    client = _FakeDownloadClient()
    mgr = BackupManager(client, _config())

    mgr._backup_attachments(issues, str(tmp_path))

    (_, dest), = client.downloads
    assert os.path.basename(dest) == "123_my_file.txt"


def test_backup_attachments_falls_back_without_local_filename(tmp_path):
    """Older code paths / synthetic data without local_filename still
    compute a safe name the same way _annotate_attachment_local_filenames
    does."""
    issues = [{
        "key": "DEV-1",
        "fields": {
            "attachment": [{
                "id": "123",
                "filename": "my file.txt",
                "content": "http://x/file",
            }],
        },
    }]
    client = _FakeDownloadClient()
    mgr = BackupManager(client, _config())

    mgr._backup_attachments(issues, str(tmp_path))

    (_, dest), = client.downloads
    assert os.path.basename(dest) == "123_my_file.txt"
