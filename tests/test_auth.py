# tests/test_auth.py — What a session sends, and whom it trusts
# Author: David Malko

"""The API token is a full login. It must go out with every request, and only to
a server that has proved to be Jira.
"""

import json
from pathlib import Path

import pytest
import requests

from jira_tool.api_client import JiraApiError, JiraClient
from jira_tool.auth import build_session
from jira_tool.backup import BackupManager
from jira_tool.config import JiraConfig
from tests.fake_jira import LOGINS, FakeJira


def _config(**settings: object) -> JiraConfig:
    return JiraConfig(jira_url="https://x.atlassian.net", **settings)


def test_token_is_sent_and_certificates_are_checked() -> None:
    session = build_session(_config(email="e@x.com", api_token="t", cookie_header="c=1"))
    assert (session.auth, session.verify) == (("e@x.com", "t"), True)
    assert "Cookie" not in session.headers


def test_cookie_is_sent_if_there_is_no_token() -> None:
    session = build_session(_config(cookie_header="c=1"))
    assert (session.auth, session.verify, session.headers["Cookie"]) == (None, True, "c=1")


def test_certificate_check_can_be_switched_off() -> None:
    assert build_session(_config(cookie_header="c=1", verify_ssl=False)).verify is False


def test_there_is_no_session_without_a_login() -> None:
    with pytest.raises(ValueError, match="No authentication"):
        build_session(_config())


@pytest.mark.parametrize("login", [
    {"email": "me@example.com", "api_token": "t"}, {"cookie_header": LOGINS["Cookie"]},
])
def test_backup_with_each_kind_of_login(
    jira: FakeJira, config: JiraConfig, login: dict[str, str],
) -> None:
    config.email = config.api_token = ""
    for name, value in login.items():
        setattr(config, name, value)
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    manager = BackupManager(JiraClient(build_session(config), jira.url, config), config)
    folder = manager.backup_project("SRC")
    assert json.loads(Path(folder, "manifest.json").read_text(encoding="utf-8"))["complete"]


def test_jira_refuses_a_request_without_the_login(jira: FakeJira, config: JiraConfig) -> None:
    """The tests above would prove nothing if the fake server took any request."""
    client = JiraClient(requests.Session(), jira.url, config)
    with pytest.raises(JiraApiError, match="HTTP 401"):
        client.get("/rest/api/3/project/SRC")
