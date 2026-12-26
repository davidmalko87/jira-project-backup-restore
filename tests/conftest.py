# tests/conftest.py — Shared fixtures for the end-to-end tests
# Author: David Malko

"""Fixtures that run the real backup and restore code against `FakeJira`."""

import json
import logging
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from jira_tool import cli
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
    # Every state file is forced to the disk; the tests don't cut the power.
    monkeypatch.setattr("jira_tool.utils.os.fsync", lambda _: None)
    # A proxy that is set for this computer can't reach the fake server.
    monkeypatch.setenv("no_proxy", "127.0.0.1")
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


def as_version_1_3_0(folder: str) -> None:
    """Rewrite a backup folder the way versions before 1.3.1 wrote it."""
    issues_path = Path(folder, "issues.json")
    issues = json.loads(issues_path.read_text(encoding="utf-8"))
    for issue in issues:
        for attachment in issue["fields"]["attachment"]:
            attachment.pop("local_filename")
    issues_path.write_text(json.dumps(issues, indent=2), encoding="utf-8")
    manifest_path = Path(folder, "manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    kept = ("project_key", "source_url", "created_at", "files")
    manifest = {name: manifest[name] for name in kept}
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


@pytest.fixture
def run_cli(config: JiraConfig, monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """Run the command line with these arguments and return its exit code."""
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    monkeypatch.setattr(cli, "setup_logging", lambda **_: logging.getLogger("jira_tool"))

    def run(*args: str) -> int:
        monkeypatch.setattr(sys, "argv", ["jira-backup", *args])
        try:
            cli.main()
        except SystemExit as exc:
            return int(exc.code or 0)
        return 0
    return run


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
