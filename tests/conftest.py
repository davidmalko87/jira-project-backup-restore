# tests/conftest.py — Shared fixtures for the end-to-end tests
# Author: David Malko

"""Fixtures that run the real backup and restore code against `FakeJira`."""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from jira_tool.api_client import JiraClient
from jira_tool.auth import build_session
from jira_tool.backup import BackupManager
from jira_tool.config import JiraConfig
from jira_tool.progress import ProgressTracker
from jira_tool.restore import RestoreManager
from tests.fake_jira import FakeJira


@pytest.fixture
def jira(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeJira]:
    """A running fake Jira with a source and an empty target project."""
    monkeypatch.setattr("jira_tool.api_client.time.sleep", lambda *_: None)
    server = FakeJira()
    server.add_project("SRC")
    server.add_project("DST")
    yield server
    server.close()


@pytest.fixture
def config(jira: FakeJira, tmp_path: Path) -> JiraConfig:
    """Settings that point the tool at the fake server."""
    return JiraConfig(
        jira_url=jira.url, email="me@example.com", api_token="t",
        backup_root=str(tmp_path / "backups"), api_delay=0, read_timeout=5,
    )


@pytest.fixture
def client(config: JiraConfig) -> JiraClient:
    """The tool's own HTTP client."""
    return JiraClient(build_session(config), config.jira_url, config)


@pytest.fixture
def backup(client: JiraClient, config: JiraConfig) -> Callable[[], str]:
    """Back up SRC and return the backup folder."""
    return lambda: BackupManager(client, config).backup_project("SRC")


@pytest.fixture
def restore(client: JiraClient, config: JiraConfig) -> Callable[..., object]:
    """Restore a backup folder the way the command line does.

    A new `ProgressTracker` per call is what a second run of the program
    sees: only the files the first run left on disk.
    """
    def run(folder: str, target: str = "DST", **options: object) -> object:
        progress = ProgressTracker(folder, dry_run=bool(options.get("dry_run")))
        return RestoreManager(client, config, progress).restore_project(
            folder, target, **options,
        )
    return run
