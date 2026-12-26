# tests/test_folders.py — Where backups are written, found and deleted
# Author: David Malko

"""The code under test is the only one in the tool that deletes folders, so
most of these tests are about what has to survive.
"""

import errno
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

import pytest

from jira_tool import folders
from jira_tool.api_client import JiraClient
from jira_tool.auth import build_session
from jira_tool.backup import BackupManager, validate_backup
from jira_tool.config import JiraConfig
from jira_tool.folders import (
    LOCK_FILE,
    BackupError,
    FolderLock,
    claim,
    delete_leftover,
    find_backups,
    find_leftovers,
    folder_name,
)
from jira_tool.restore import RestoreManager
from tests.fake_jira import FakeJira


@pytest.fixture
def root(config: JiraConfig) -> Path:
    """The folder that BACKUP_ROOT names."""
    path = Path(config.backup_root)
    path.mkdir(parents=True)
    return path


@pytest.fixture
def one_folder(config: JiraConfig, jira: FakeJira) -> JiraConfig:
    """The setting that issue #31 asks for, and an issue with a file to save."""
    config.backup_folder_name = "{KEY}"
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    return config


@pytest.fixture
def manager(client: JiraClient, config: JiraConfig) -> BackupManager:
    return BackupManager(client, config)


def _names(root: Path) -> list[str]:
    return sorted(path.name for path in root.iterdir())


def _manifest(folder: Path) -> dict:
    return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))


def _summaries(folder: Path) -> list[str]:
    issues = json.loads((folder / "issues.json").read_text(encoding="utf-8"))
    return [issue["fields"]["summary"] for issue in issues]


def _is_good(folder: str | Path) -> bool:
    """True if a backup is complete and every file is as it was written."""
    result = validate_backup(str(folder))
    return result["complete_flag"] is True and not (
        result["missing"] or result["checksum_failed"] or result["problems"]
    )


def _tree(folder: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*") if path.is_file()
    }


def _previous(root: Path) -> list[Path]:
    """Return the backups of SRC that were moved aside."""
    return sorted(root.glob("SRC.previous_*"))


def _file_that_is_gone(jira: FakeJira, key: str = "SRC-1") -> dict:
    """Add an attachment that Jira lists, but answers with 404."""
    attachment = jira.add_attachment(key, "gone.bin", b"b")
    del jira.files[attachment["id"]]
    return attachment


# ----------------------------------------------------------------------
# Names (#31)
# ----------------------------------------------------------------------

def test_name_of_a_backup_is_the_same_as_ever(root: Path, backup: Callable) -> None:
    folder = Path(backup())
    assert _names(root) == [folder.name]
    assert re.fullmatch(r"SRC_\d{8}_\d{6}", folder.name)
    assert _is_good(folder)
    assert LOCK_FILE not in _names(folder)


@pytest.mark.parametrize("template, key, name", [
    ("{KEY}_{DATE}_{TIME}", "DEV", "DEV_20260102_030405"),
    ("{KEY}", "DEV", "DEV"),
    ("jira {DATE} {KEY}", "DEV", "jira 20260102 DEV"),
    ("{KEY}", "NUL", "_NUL"),  # no folder can have this name on Windows
    ("{KEY}.{DATE}", "CON", "_CON.20260102"),
    ("{KEY}", "CONS", "CONS"),
])
def test_folder_name(template: str, key: str, name: str) -> None:
    assert folder_name(template, key, datetime(2026, 1, 2, 3, 4, 5)) == name


@pytest.mark.parametrize("key", ["../DEV", "A/B", "A\\B", "C:"])
def test_project_key_can_not_lead_out_of_the_folder(key: str) -> None:
    with pytest.raises(BackupError, match="not a project key"):
        folder_name("{KEY}", key, datetime(2026, 1, 2))


# ----------------------------------------------------------------------
# One folder per project: a new backup replaces the old one
# ----------------------------------------------------------------------

def test_new_backup_replaces_the_old_one_completely(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    rest = [f"T{n}" for n in range(10)]
    for summary in rest:
        jira.add_issue("SRC", "Task", summary)
    gone = jira.add_issue("SRC", "Task", "Two")
    jira.add_attachment(gone, "b.txt", b"b")
    manager.backup_project("SRC")
    (root / "SRC" / "csv_export").mkdir()
    del jira.issues[gone]

    assert manager.backup_project("SRC") == str(root / "SRC")
    assert _names(root) == ["SRC"]
    assert _is_good(root / "SRC")
    assert _summaries(root / "SRC") == ["One", *rest]
    assert not [name for name in _tree(root / "SRC") if gone in name or "csv" in name]


@pytest.mark.parametrize("fault", [
    {"method": "GET", "pattern": "/project/SRC/versions$", "status": 500, "times": 3},
    {"method": "POST", "pattern": "/search/jql$", "drop": True, "times": 3},
])
def test_failed_backup_leaves_the_old_one_as_it_was(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager, fault: dict,
) -> None:
    manager.backup_projects(["SRC"])
    before = _tree(root / "SRC")
    jira.fail(**fault)
    assert manager.backup_projects(["SRC"]) == []
    assert list(manager.problems) == ["SRC"]
    assert _tree(root / "SRC") == before

    manager.backup_projects(["SRC"])
    assert (manager.problems, _names(root)) == ({}, ["SRC"])


def test_incomplete_backup_does_not_replace_the_old_one(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    manager.backup_projects(["SRC"])
    before = _tree(root / "SRC")
    jira.fail("GET", "^/media/", status=500, times=3)
    assert manager.backup_projects(["SRC"]) == [str(root / "SRC.partial")]
    assert list(manager.problems) == ["SRC"]
    assert _tree(root / "SRC") == before
    assert _manifest(root / "SRC.partial")["complete"] is False
    assert manager._find_existing_backup("SRC") == str(root / "SRC")

    manager.backup_projects(["SRC"])
    assert (manager.problems, _names(root)) == ({}, ["SRC"])


def test_incomplete_backup_is_better_than_none(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    jira.fail("GET", "^/media/", status=500, times=3)
    assert manager.backup_projects(["SRC"]) == [str(root / "SRC")]
    assert list(manager.problems) == ["SRC"]
    assert _names(root) == ["SRC"]


def test_backup_with_a_gap_stays_until_a_newer_one_is_finished(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It lacks one file, but nothing else has what is new since the last complete one."""
    caplog.set_level("INFO", logger="jira_tool")
    manager.backup_project("SRC")
    jira.add_issue("SRC", "Task", "Two")
    gone = _file_that_is_gone(jira)
    manager.backup_projects(["SRC"])
    assert _names(root) == ["SRC", "SRC.partial"]

    jira.fail("GET", "/project/SRC$", status=401, times=2)  # the token has expired
    for _ in range(2):
        manager.backup_projects(["SRC"])
        assert "HTTP 401" in manager.problems["SRC"]
        assert manager.cleanup_all_incomplete() == 0
        [kept] = _previous(root)
        assert _names(root) == ["SRC", kept.name]
        assert _summaries(kept) == ["One", "Two"]
        assert _manifest(kept)["complete"] is False

    # One that has a gap as well takes its place, and a complete one that of both.
    manager.backup_projects(["SRC"])
    assert _names(root) == ["SRC", "SRC.partial"]
    jira.files[gone["id"]] = b"b"
    manager.backup_projects(["SRC"])
    assert (manager.problems, _names(root)) == ({}, ["SRC"])
    assert _summaries(root / "SRC") == ["One", "Two"]
    # Nobody had to do anything for that.
    assert "delete it if you don't need it" not in caplog.text


@pytest.mark.parametrize("failed", [1, 2, 10])
def test_backup_with_a_gap_is_not_lost_to_one_with_bigger_gaps(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager, failed: int,
) -> None:
    """The connection to the file server breaks after some of the 10 files."""
    for n in range(9):
        jira.add_attachment("SRC-1", f"{n}.txt", b"x")
    manager.backup_project("SRC")
    _file_that_is_gone(jira)
    manager.backup_project("SRC")
    jira.fail("GET", "^/media/", status=500, times=3 * failed, skip=10 - failed)
    manager.backup_project("SRC")
    if failed == 1:  # one in ten is no reason to keep both
        assert _names(root) == ["SRC", "SRC.partial"]
        return
    [kept] = _previous(root)
    assert _names(root) == ["SRC", "SRC.partial", kept.name]
    assert [len(_tree(folder / "attachments")) for folder in (kept, root / "SRC.partial")] == [
        10, 10 - failed,
    ]
    manager.backup_project("SRC")
    assert _names(root) == ["SRC", "SRC.partial"]


def test_state_of_a_restore_is_not_deleted_with_the_old_backup(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
    restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="jira_tool")
    manager.backup_project("SRC")
    restore(str(root / "SRC"))
    for _ in range(2):
        manager.backup_project("SRC")
    new, old = _names(root)
    assert new == "SRC"
    assert re.fullmatch(r"SRC\.previous_\d{8}_\d{6}", old)
    assert old in caplog.text
    assert "delete it if you don't need it" not in caplog.text
    # Going on from there doesn't create anything a second time.
    restore(str(root / old))
    assert len(jira.project_issues("DST")) == 1


def test_folder_that_a_restore_is_using_is_not_replaced(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
    restore: Callable, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The nightly backup comes while a long restore reads from the folder."""
    manager.backup_project("SRC")
    real = RestoreManager._restore_metadata

    def with_a_backup_in_between(*args: object, **options: object) -> bool:
        manager.backup_projects(["SRC"])
        return real(*args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(RestoreManager, "_restore_metadata", with_a_backup_in_between)
        assert restore(str(root / "SRC")) is True
    assert _names(root) == ["SRC", "SRC.partial"]
    assert (root / "SRC" / "key_mapping.json").exists()
    assert "SRC" in manager.problems
    assert "restore is running" in caplog.text or "could not be renamed" in caplog.text

    manager.backup_projects(["SRC"])
    assert manager.problems == {}
    assert _is_good(root / "SRC")
    assert not (root / "SRC" / "key_mapping.json").exists()


def test_restore_from_an_incomplete_backup_does_not_block_the_next_one(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
    restore: Callable,
) -> None:
    """The lock file in SRC.partial says that the folder is ours, so it has to stay."""
    manager.backup_project("SRC")
    jira.fail("GET", "^/media/", status=500, times=3)
    manager.backup_project("SRC")
    assert _names(root) == ["SRC", "SRC.partial"]
    assert restore(f"{root / 'SRC.partial'}/") is False
    manager.backup_projects(["SRC"])
    assert manager.problems == {}
    assert _is_good(root / "SRC")
    # What was restored is still on record, in the folder that was moved aside.
    [previous] = [name for name in _names(root) if name != "SRC"]
    assert (root / previous / "key_mapping.json").exists()


def test_lock_that_a_dead_restore_left_behind_does_not_block_a_backup(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    manager.backup_project("SRC")
    (root / "SRC" / LOCK_FILE).touch()
    manager.backup_project("SRC")
    assert _names(root) == ["SRC"]
    assert _is_good(root / "SRC")


def test_backup_without_issues_does_not_cost_the_one_that_has_some(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    """Search just finds nothing if the account may not see the issues."""
    manager.backup_project("SRC")
    jira.issues.clear()
    for _ in range(2):
        manager.backup_project("SRC")
    new, old = _names(root)
    assert _summaries(root / new) == []
    assert _summaries(root / old) == ["One"]


def test_quick_backup_without_files_does_not_cost_the_one_with_files(
    one_folder: JiraConfig, root: Path, manager: BackupManager, caplog: pytest.LogCaptureFixture,
) -> None:
    manager.backup_project("SRC")
    one_folder.include_attachments = False
    for _ in range(2):
        manager.backup_project("SRC")
    new, old = _names(root)
    assert not (root / new / "attachments").exists()
    assert (root / old / "attachments").exists()
    assert "The new backup has no attachments" in caplog.text

    one_folder.include_attachments = True
    manager.backup_project("SRC")
    assert _names(root) == [new, old]


@pytest.mark.parametrize("what", [
    "worklogs", "boards", "attachments", "changelog", "rendered_html", "issues",
])
def test_poorer_backup_does_not_cost_the_richer_one(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
    caplog: pytest.LogCaptureFixture, what: str,
) -> None:
    """All of these count as complete: nothing says that Jira had more before."""
    jira.issues["SRC-1"]["worklogs"] = [
        {"id": "1", "timeSpentSeconds": 60, "started": "2026-01-02T10:00:00.000+0000"},
    ]
    jira.add_board("SRC", sprints=1)
    for n in range(9):
        jira.add_issue("SRC", "Task", f"T{n}")
    manager.backup_project("SRC")
    if what == "worklogs":
        jira.time_tracking = False
    elif what == "boards":
        jira.fail("GET", "/rest/agile/", status=403)
    elif what == "issues":
        for key in ("SRC-2", "SRC-3"):  # the account may not see them any more
            jira.issues[key]["indexed"] = False
    else:
        # As a user may have renamed one of 1.5.1, which doesn't name its options.
        manifest = _manifest(root / "SRC")
        del manifest["options"]
        (root / "SRC" / "manifest.json").write_text(json.dumps(manifest))
        setattr(one_folder, f"include_{what}", False)
    before = _tree(root / "SRC")

    manager.backup_projects(["SRC"])
    assert manager.problems == {}
    [kept] = _previous(root)
    assert _tree(kept) == before
    said = "only 8 of 10 issues." if what == "issues" else f"no {what}."
    assert f"[!] The new backup has {said}" in caplog.text
    assert str(kept) in caplog.text


def test_damaged_list_does_not_count_as_an_empty_one(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    """There were worklogs in it, and somebody may still get them out."""
    manager.backup_project("SRC")
    (root / "SRC" / "worklogs" / "worklogs.json").write_text('{"SRC-1": [{"id": "1", "tim')
    manager.backup_project("SRC")
    assert len(_previous(root)) == 1


def test_deleted_issue_is_no_reason_to_keep_the_old_backup(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    for n in range(9):
        jira.add_issue("SRC", "Task", f"T{n}")
    manager.backup_project("SRC")
    del jira.issues["SRC-5"]  # one in ten
    manager.backup_project("SRC")
    assert _names(root) == ["SRC"]


@pytest.mark.parametrize("manifest", [
    None, "{", '{"project_key": "SRC"}',
    '{"project_key": "SRC", "source_url": "https://other.atlassian.net"}',
    '{"project_key": "OPS", "source_url": "THIS SITE"}',
])
def test_folder_that_has_the_name_but_is_not_ours_stays(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
    manifest: str | None,
) -> None:
    (root / "SRC").mkdir()
    (root / "SRC" / "main.py").write_text("print()")
    if manifest:
        (root / "SRC" / "manifest.json").write_text(manifest.replace("THIS SITE", jira.url))
    # Nor does a run that can't start delete what the other one left.
    _make(root / "SRC.partial", LOCK_FILE, "issues.json")
    before = _tree(root)
    assert manager.backup_projects(["SRC"]) == []
    assert "BACKUP_FOLDER_NAME" in manager.problems["SRC"]
    assert _tree(root) == before
    # That is known before hours of downloads.
    assert jira.calls == []


class Crash(BaseException):
    """The process ends here; no `except` of the tool can stop it."""


@pytest.mark.parametrize("step", range(1, 10))
def test_crash_while_the_folders_change_places(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
    monkeypatch: pytest.MonkeyPatch, step: int,
) -> None:
    """Whatever the last step was, a good backup is there and is found."""
    manager.backup_project("SRC")
    jira.add_issue("SRC", "Task", "Two")
    countdown = iter(range(step - 1))

    def crashing(real: Callable) -> Callable:
        def run(*args: object, **kwargs: object) -> object:
            if next(countdown, None) is None:
                raise Crash
            return real(*args, **kwargs)
        return run

    with monkeypatch.context() as patch:
        for name in ("_replace_file", "_remove_file", "_force_rmtree"):
            patch.setattr(folders, name, crashing(getattr(folders, name)))
        with pytest.raises(Crash):
            manager.backup_project("SRC")

    assert any(_is_good(folder) for folder in find_backups(one_folder, "SRC"))
    # The next run doesn't need any help.
    existing = manager._find_existing_backup("SRC")
    assert existing and _is_good(existing)
    assert manager.backup_project("SRC") == str(root / "SRC")
    assert _summaries(root / "SRC") == ["One", "Two"]
    assert not [name for name in _names(root) if name.endswith(".partial")]


def test_crash_right_before_the_first_backup_gets_its_name(
    one_folder: JiraConfig, root: Path, manager: BackupManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def crash(*_: object, **__: object) -> None:
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(folders, "_replace_file", crash)
        with pytest.raises(Crash):
            manager.backup_project("SRC")
    assert _names(root) == ["SRC.partial"]
    assert manager.backup_projects(["SRC"], skip_existing=True) == [str(root / "SRC")]
    assert _names(root) == ["SRC"]
    assert _is_good(root / "SRC")


def test_crash_right_before_the_old_backup_is_deleted(
    one_folder: JiraConfig, root: Path, manager: BackupManager, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A complete backup is not deleted later, but the user hears of it."""
    caplog.set_level("INFO", logger="jira_tool")

    def crash(*_: object) -> None:
        raise Crash

    manager.backup_project("SRC")
    with monkeypatch.context() as patch:
        patch.setattr(folders, "_retire", crash)
        with pytest.raises(Crash):
            manager.backup_project("SRC")
    [copy] = _previous(root)
    assert str(copy) not in caplog.text
    manager.backup_project("SRC")
    assert caplog.text.count(str(copy)) == 1
    assert _is_good(copy)
    assert _names(root) == ["SRC", copy.name]


def test_copy_on_its_way_out_does_not_come_back(
    one_folder: JiraConfig, client: JiraClient, root: Path, manager: BackupManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It still has its manifest when another run looks for finished backups."""
    manager.backup_project("SRC")
    real = folders.delete_leftover

    def other_run_first(folder: str) -> bool:
        monkeypatch.setattr(folders, "delete_leftover", real)
        assert _is_good(folder)
        BackupManager(client, one_folder).cleanup_all_incomplete()
        return real(folder)

    monkeypatch.setattr(folders, "delete_leftover", other_run_first)
    manager.backup_project("SRC")
    assert _names(root) == ["SRC"]


def test_crash_while_the_old_backup_is_deleted(
    one_folder: JiraConfig, root: Path, manager: BackupManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The manifest goes first, so that nobody takes the rest for a backup."""
    manager.backup_project("SRC")
    deleted: list[str] = []
    real = folders._empty

    def delete_one(path: str) -> None:
        if deleted:
            raise Crash
        os.remove(path)
        deleted.append(os.path.basename(path))

    def empty(folder: str) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(folders, "_remove_file", delete_one)
            patch.setattr(folders, "_force_rmtree", delete_one)
            real(folder)

    with monkeypatch.context() as patch:
        patch.setattr(folders, "_empty", empty)
        with pytest.raises(Crash):
            manager.backup_project("SRC")
    assert deleted == ["manifest.json"]
    assert len(_previous(root)) == 1
    assert manager.cleanup_all_incomplete() == 1
    assert _names(root) == ["SRC"]


def _link(target: Path, link: Path) -> None:
    """Let a folder be somewhere else, the way that needs no special rights."""
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)


def test_folder_that_is_a_link_is_not_replaced(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager, tmp_path: Path,
) -> None:
    """The user has put a big project on another disk."""
    manager.backup_project("SRC")
    elsewhere = tmp_path / "big disk"
    (root / "SRC").rename(elsewhere)
    (elsewhere / "my notes.txt").write_text("mine")
    _link(elsewhere, root / "SRC")
    before = _tree(elsewhere)
    jira.calls.clear()
    manager.backup_projects(["SRC"])
    assert "is a link" in manager.problems["SRC"]
    assert "BACKUP_ROOT" in manager.problems["SRC"]
    assert jira.calls == []
    assert (_tree(elsewhere), _names(root)) == (before, ["SRC"])
    # It can still be used.
    assert manager.backup_projects(["SRC"], skip_existing=True) == [str(root / "SRC")]


def test_backup_root_can_be_a_link(
    one_folder: JiraConfig, root: Path, client: JiraClient, tmp_path: Path,
) -> None:
    _link(root, tmp_path / "link")
    one_folder.backup_root = str(tmp_path / "link")
    manager = BackupManager(client, one_folder)
    for _ in range(2):
        manager.backup_projects(["SRC"])
        assert (manager.problems, _names(root)) == ({}, ["SRC"])


@pytest.mark.parametrize("name", ["SRC.partial", "SRC_20260101_000000.partial"])
def test_cleanup_does_not_follow_a_link(
    one_folder: JiraConfig, root: Path, manager: BackupManager, tmp_path: Path, name: str,
) -> None:
    elsewhere = _make(tmp_path / "elsewhere", LOCK_FILE, "issues.json")
    _link(elsewhere, root / name)
    assert manager.cleanup_all_incomplete() == 0
    manager.backup_projects(["SRC"])
    assert _names(elsewhere) == [LOCK_FILE, "issues.json"]
    assert ("in the way" in manager.problems.get("SRC", "")) is (name == "SRC.partial")


@pytest.mark.parametrize("blocked", ["SRC", "SRC.partial"])
def test_folder_that_a_program_uses_is_renamed_by_the_next_run(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
    monkeypatch: pytest.MonkeyPatch, blocked: str,
) -> None:
    """Windows doesn't rename a folder while a file in it is open."""
    manager.backup_projects(["SRC"])
    before = _tree(root / "SRC")
    real = folders._replace_file

    def refuse(src: str, dst: str, **options: int) -> None:
        if os.path.basename(src) == blocked:
            raise PermissionError(5, "Access is denied", src)
        real(src, dst, **options)

    with monkeypatch.context() as patch:
        patch.setattr(folders, "_replace_file", refuse)
        assert manager.backup_projects(["SRC"]) == [str(root / "SRC.partial")]
        assert list(manager.problems) == ["SRC"]
        assert _tree(root / "SRC") == before
        assert _is_good(root / "SRC.partial")
        # It is the only one of today, so another run must not empty it.
        assert manager.backup_projects(["SRC"]) == []
        assert list(manager.problems) == ["SRC"]
        assert _is_good(root / "SRC.partial")
    newest = _manifest(root / "SRC.partial")["created_at"]
    assert manager.backup_projects(["SRC"], skip_existing=True) == [str(root / "SRC")]
    assert _names(root) == ["SRC"]
    assert _manifest(root / "SRC")["created_at"] == newest


# ----------------------------------------------------------------------
# Two runs at the same time
# ----------------------------------------------------------------------

@pytest.mark.parametrize("template", ["{KEY}_{DATE}_{TIME}", "{KEY}"])
def test_running_backup_is_left_alone_by_everyone_else(
    one_folder: JiraConfig, jira: FakeJira, client: JiraClient, root: Path, template: str,
) -> None:
    one_folder.backup_folder_name = template
    first, second = (BackupManager(client, one_folder) for _ in range(2))
    real = first._backup_worklogs
    found = {}

    def start_a_second_run(*args: object) -> None:
        found["folder"] = _names(root)
        found["removed"] = second.cleanup_all_incomplete()
        second._clean_up(folders.names_of_project(one_folder, "SRC"))
        if template == "{KEY}":
            second.backup_projects(["SRC", "DST"])
        real(*args)

    first._backup_worklogs = start_a_second_run
    folder = first.backup_project("SRC")
    [partial] = found["folder"]
    assert partial.endswith(".partial")
    assert found["removed"] == 0
    assert _is_good(folder)
    assert _summaries(Path(folder)) == ["One"]
    if template == "{KEY}":
        assert "Another run" in second.problems["SRC"]
        assert _names(root) == ["DST", "SRC"]


@pytest.fixture
def posix_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Locks as on Linux: a file can be deleted, and its folder renamed, while it is locked."""
    held: dict[str, FolderLock] = {}

    def acquire(self: FolderLock) -> bool:
        with open(self.path, "ab"):
            pass
        return held.setdefault(self.path, self) is self

    def release(self: FolderLock) -> None:
        if held.get(self.path) is self:
            del held[self.path]

    monkeypatch.setattr(FolderLock, "acquire", acquire)
    monkeypatch.setattr(FolderLock, "release", release)


def test_backup_that_another_run_is_deleting_is_left_to_that(
    one_folder: JiraConfig, posix_locks: None, jira: FakeJira, root: Path,
    manager: BackupManager,
) -> None:
    _file_that_is_gone(jira)
    folder = root / "SRC.previous_20260101_000000.partial"
    Path(manager.backup_project("SRC")).rename(folder)
    lock = FolderLock(str(folder))
    assert lock.acquire()
    manager.backup_project("SRC")
    assert _names(root) == ["SRC", folder.name]
    lock.release()
    manager.backup_project("SRC")
    assert _names(root) == ["SRC"]


def test_incomplete_backup_that_a_restore_reads_from_is_not_deleted(
    one_folder: JiraConfig, posix_locks: None, jira: FakeJira, root: Path,
    manager: BackupManager, caplog: pytest.LogCaptureFixture,
) -> None:
    """It has just begun, so only its lock tells: there is nothing on record yet."""
    manager.backup_project("SRC")
    _file_that_is_gone(jira)
    manager.backup_project("SRC")
    folder = (root / "SRC.partial").rename(root / "SRC.previous_20260101_000000")
    before = _tree(folder)
    with folders.locked(str(folder)) as is_free:
        assert is_free
        manager.backup_project("SRC")
        assert _names(root) == ["SRC", "SRC.partial", folder.name]
        assert "A restore is running" in caplog.text
    del before[LOCK_FILE]
    assert _tree(folder) == before
    manager.backup_project("SRC")
    assert _names(root) == ["SRC", "SRC.partial"]


def test_run_that_ends_leaves_the_folder_of_the_next_one_alone(
    one_folder: JiraConfig, posix_locks: None, root: Path, manager: BackupManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager.backup_project("SRC")
    real = folders._retire

    def next_run_starts(*args: str) -> None:
        real(*args)
        claim(str(root / "SRC"))

    monkeypatch.setattr(folders, "_retire", next_run_starts)
    manager.backup_project("SRC")
    assert _names(root / "SRC.partial") == [LOCK_FILE]


def test_folder_that_appears_while_a_backup_runs_is_not_replaced(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    real = manager._backup_boards

    def user_makes_a_folder(*args: str) -> None:
        _make(root / "SRC", "main.py")
        real(*args)

    manager._backup_boards = user_makes_a_folder
    assert manager.backup_projects(["SRC"]) == [str(root / "SRC.partial")]
    assert list(manager.problems) == ["SRC"]
    # Nor by any later run, which would give the waiting backup its name.
    assert manager.cleanup_all_incomplete() == 0
    manager.backup_projects(["SRC"], skip_existing=True)
    assert _names(root) == ["SRC", "SRC.partial"]
    assert _names(root / "SRC") == ["main.py"]
    assert _is_good(root / "SRC.partial")


def test_other_run_that_does_the_rename_first(
    one_folder: JiraConfig, client: JiraClient, root: Path, manager: BackupManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Between giving the lock back and the rename nobody holds the folder."""
    real = folders._move

    def other_run_first(src: str, dst: str) -> None:
        monkeypatch.setattr(folders, "_move", real)
        BackupManager(client, one_folder).cleanup_all_incomplete()
        assert _names(root) == ["SRC"]
        real(src, dst)

    monkeypatch.setattr(folders, "_move", other_run_first)
    assert manager.backup_projects(["SRC"]) == [str(root / "SRC")]
    assert manager.problems == {}
    assert _is_good(root / "SRC")


def test_finished_backup_that_is_in_use_is_left_alone(
    one_folder: JiraConfig, posix_locks: None, root: Path, manager: BackupManager,
) -> None:
    """Its own run is about to rename it, or a restore reads from it."""
    manager.backup_project("SRC")
    (root / "SRC").rename(root / "SRC.partial")
    lock = FolderLock(str(root / "SRC.partial"))
    assert lock.acquire()
    assert manager.cleanup_all_incomplete() == 0
    assert manager._find_existing_backup("SRC") is None
    assert _names(root) == ["SRC.partial"]
    lock.release()
    assert manager._find_existing_backup("SRC") == str(root / "SRC")


def test_leftover_that_another_run_has_taken_over_is_not_deleted(root: Path) -> None:
    folder = _make(root / "SRC.partial", LOCK_FILE, "issues.json")
    assert find_leftovers(str(root)) == [str(folder)]
    lock = FolderLock(str(folder))
    assert lock.acquire()
    assert delete_leftover(str(folder)) is False
    assert _names(folder) == [LOCK_FILE, "issues.json"]
    lock.release()


def test_backup_that_lost_its_files_does_not_say_complete(
    jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    """Versions before 1.6.0 don't know the lock and may still delete them."""
    jira.add_issue("SRC", "Task", "One")
    real = manager._backup_worklogs

    def delete_first(*args: str) -> None:
        [folder] = root.iterdir()
        for path in folder.glob("*.json"):
            path.unlink()
        real(*args)

    manager._backup_worklogs = delete_first
    [folder] = manager.backup_projects(["SRC"])
    assert list(manager.problems) == ["SRC"]
    assert _manifest(Path(folder))["complete"] is False


HOLD_A_LOCK = """
import sys, time
from jira_tool.folders import FolderLock
lock = FolderLock(sys.argv[1])
print(lock.acquire(), flush=True)
time.sleep(60)
"""


def test_lock_ends_with_the_process_that_holds_it(root: Path) -> None:
    folder = root / "SRC_20260101_000000.partial"
    folder.mkdir()
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)}
    process = subprocess.Popen(
        [sys.executable, "-c", HOLD_A_LOCK, str(folder)],
        stdout=subprocess.PIPE, text=True, env=env,
    )
    try:
        assert process.stdout.readline().strip() == "True"
        assert FolderLock(str(folder)).acquire() is False
        assert find_leftovers(str(root)) == []
    finally:
        process.kill()
        process.communicate()
    # Windows may take a moment to notice.
    deadline = time.monotonic() + 10
    while not find_leftovers(str(root)) and time.monotonic() < deadline:
        pass
    assert find_leftovers(str(root)) == [str(folder)]
    lock = FolderLock(str(folder))
    assert lock.acquire() is True
    lock.release()


def test_lock_on_a_file_that_was_just_deleted_does_not_count(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Elsewhere than on Windows a cleanup can delete it between open and lock."""
    lock, real = FolderLock(str(root)), os.fstat

    def without_a_link(fd: int) -> os.stat_result:
        return os.stat_result((*real(fd)[:3], 0, *real(fd)[4:]))

    with monkeypatch.context() as patch:
        patch.setattr(folders.os, "fstat", without_a_link)
        assert lock.acquire() is False
    assert lock.acquire() is True
    lock.release()


def test_disk_without_locks_can_still_take_a_backup(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Some network disks have none. Nothing there counts as abandoned."""
    def refuse(_: FolderLock) -> bool:
        raise OSError(errno.ENOLCK, "No locks available")

    _make(root / "DST.partial", LOCK_FILE)
    monkeypatch.setattr(FolderLock, "acquire", refuse)
    manager.backup_projects(["SRC", "DST"])
    assert "No file locks" in caplog.text
    assert "Delete it yourself" in manager.problems.pop("DST")
    assert manager.problems == {}
    assert manager.cleanup_all_incomplete() == 0
    assert _names(root) == ["DST.partial", "SRC"]


def test_folder_that_another_run_renames_right_now(
    one_folder: JiraConfig, root: Path, manager: BackupManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is there when this run looks, and gone when this run wants to lock it."""
    def rename_first(lock: FolderLock, real: Callable = FolderLock.acquire) -> bool:
        monkeypatch.setattr(FolderLock, "acquire", real)
        (root / "SRC.partial").rename(root / "SRC")
        return real(lock)

    _make(root / "SRC.partial", LOCK_FILE)
    monkeypatch.setattr(folders, "find_leftovers", lambda *_: [])
    monkeypatch.setattr("jira_tool.backup.find_leftovers", lambda *_: [])
    monkeypatch.setattr(FolderLock, "acquire", rename_first)
    manager.backup_projects(["SRC"])
    assert "Another run is writing" in manager.problems["SRC"]


def test_two_runs_that_create_the_same_folder_at_once(
    one_folder: JiraConfig, root: Path, manager: BackupManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = FolderLock(str(root / "SRC.partial"))

    def makedirs(path: str, *args: object, real: Callable = os.makedirs, **kwargs: object) -> None:
        real(path, *args, **kwargs)
        if path == other.folder:
            assert other.acquire()

    monkeypatch.setattr(os, "makedirs", makedirs)
    manager.backup_projects(["SRC"])
    assert "Another run" in manager.problems["SRC"]
    assert _names(root / "SRC.partial") == [LOCK_FILE]
    other.release()


# ----------------------------------------------------------------------
# What a cleanup deletes, and what it must not
# ----------------------------------------------------------------------

def _make(folder: Path, *files: str, age_in_hours: float = 0) -> Path:
    """Create a folder with files that last changed some hours ago."""
    for name in files:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    folder.mkdir(exist_ok=True)
    changed = time.time() - age_in_hours * 3600
    for path in [folder, *folder.rglob("*")]:
        os.utime(path, (changed, changed))
    return folder


@pytest.fixture
def interrupted(root: Path) -> Iterator[list[str]]:
    """What interrupted runs leave behind: this one and versions before 1.6.0."""
    _make(root / "OPS_20260101_000000.partial", LOCK_FILE, "project_meta.json", "issues.json")
    _make(root / "SRC.partial", LOCK_FILE, "attachments/SRC-1/1_a.txt.part")
    _make(root / "SRC_20260101_000000", "project_meta.json", "worklogs/worklogs.json",
          "board_1_config.json", "attachments/SRC-1/1_a.txt", age_in_hours=25)
    _make(root / "NOPE_20260101_000000", age_in_hours=25)
    yield _names(root)


def test_cleanup_deletes_what_interrupted_runs_left(
    root: Path, manager: BackupManager, interrupted: list[str],
) -> None:
    assert [os.path.basename(f) for f in find_leftovers(str(root))] == interrupted
    assert manager.cleanup_all_incomplete() == 4
    assert _names(root) == []


def test_cleanup_leaves_everything_else_alone(root: Path, manager: BackupManager) -> None:
    old = 1000
    _make(root / "archive-2025", "SRC_20250101_000000/manifest.json", age_in_hours=old)
    _make(root / "acme", "SRC_20260101_000000/manifest.json", age_in_hours=old)
    _make(root / "reports", "issues.csv", age_in_hours=old)
    _make(root / "empty", age_in_hours=old)
    _make(root / "photos.partial", "1.jpg", age_in_hours=old)
    # By name it could be an old backup, by content it isn't.
    _make(root / "IMG_20260101_000000", "1.jpg", age_in_hours=old)
    # A restore of what there is was started from here.
    _make(root / "A_20260101_000000", "issues.json", "key_mapping.json", age_in_hours=old)
    _make(root / "B.partial", LOCK_FILE, "issues.json", "restore_progress.json", age_in_hours=old)
    # A version before 1.6.0 may still be writing it.
    _make(root / "C_20260101_000000", "project_meta.json", "issues.json", age_in_hours=23)
    _make(root / "D_20260101_000000", "project_meta.json", "manifest.json", age_in_hours=old)
    recent = _make(root / "E_20260101_000000", "attachments/E-1/1_a.txt", age_in_hours=old)
    os.utime(recent / "attachments" / "E-1" / "1_a.txt")
    before = _tree(root), _names(root)
    assert manager.cleanup_all_incomplete() == 0
    assert (_tree(root), _names(root)) == before


def test_old_folder_that_changes_while_it_is_looked_at_is_left_alone(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So a version before 1.6.0 is still writing it."""
    def gone(folder: str) -> float:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", folder)

    _make(root / "SRC_20260101_000000", "issues.json", age_in_hours=1000)
    monkeypatch.setattr(folders, "_last_change", gone)
    assert find_leftovers(str(root)) == []


@pytest.mark.parametrize("template, name", [
    ("{KEY}_{DATE}_{TIME}", "OPS_20260101_000000.partial"), ("{KEY}", "OPS.partial"),
    ("{KEY}", "OPS.previous_20260101_000000.partial"),
    ("jira {DATE} {KEY}", "jira 20260101 OPS.partial"),
])
def test_empty_folder_of_a_killed_run_is_deleted(
    config: JiraConfig, root: Path, manager: BackupManager, template: str, name: str,
) -> None:
    """Killed right before it made its lock file, or right after it deleted that."""
    config.backup_folder_name = template
    # A run may have made this one just now, and photos.partial is not ours.
    _make(root / name.replace("OPS", "DEV"))
    _make(root / "photos.partial", age_in_hours=1000)
    _make(root / name, age_in_hours=1)
    assert manager.cleanup_all_incomplete() == 1
    assert _names(root) == sorted([name.replace("OPS", "DEV"), "photos.partial"])


def test_old_dated_leftover_goes_also_with_another_folder_name(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    _make(root / "SRC_20260101_000000", "project_meta.json", age_in_hours=30)
    manager.backup_project("SRC")
    assert _names(root) == ["SRC"]


@pytest.mark.parametrize("template", ["{KEY}", "{KEY}_{DATE}_{TIME}"])
def test_leftover_that_can_not_be_emptied(
    one_folder: JiraConfig, root: Path, manager: BackupManager, monkeypatch: pytest.MonkeyPatch,
    template: str,
) -> None:
    """A program has a file in it open. The new manifest must not list that, and the next
    run has to know the folder, so its lock file must not go without the rest.
    """
    one_folder.backup_folder_name = template
    name = "SRC.partial" if template == "{KEY}" else "SRC_20260101_000000.partial"
    _make(root / name, LOCK_FILE, "attachments/GONE-1/1_old.txt")
    with monkeypatch.context() as patch:
        patch.setattr(folders, "_force_rmtree", lambda _: None)
        manager.backup_projects(["SRC"])
        assert ("can't be emptied" in manager.problems.get("SRC", "")) is (template == "{KEY}")
        assert LOCK_FILE in _names(root / name)
    [folder] = manager.backup_projects(["SRC"])
    assert manager.problems == {}
    assert not (root / name).exists()
    assert not (Path(folder) / "attachments" / "GONE-1").exists()


def test_run_cleans_up_only_after_the_projects_it_backs_up(
    root: Path, manager: BackupManager, interrupted: list[str],
) -> None:
    manager.backup_projects(["SRC", "DST"])
    left = [name for name in _names(root) if not (root / name / "manifest.json").exists()]
    # SRC.partial is not a name that this setting gives, nor did any version.
    assert left == ["NOPE_20260101_000000", "OPS_20260101_000000.partial", "SRC.partial"]


def test_cleanup_finishes_a_complete_backup_instead(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    manager.backup_project("SRC")
    (root / "SRC").rename(root / "SRC.partial")
    (root / "SRC.partial" / LOCK_FILE).touch()
    assert find_leftovers(str(root)) == []
    assert manager.cleanup_all_incomplete() == 0
    assert _names(root) == ["SRC"]
    assert _is_good(root / "SRC")


def test_run_finishes_only_backups_of_its_own_projects(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    for key in ("SRC", "DST"):
        manager.backup_project(key)
        (root / key).rename(root / f"{key}.partial")
        (root / f"{key}.partial" / LOCK_FILE).touch()
    assert manager.backup_projects(["SRC"], skip_existing=True) == [str(root / "SRC")]
    assert _names(root) == ["DST.partial", "SRC"]


def test_backup_that_waits_for_its_name_is_not_offered(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    """The path is about to change, so nothing may be told to use it."""
    manager.backup_project("SRC")
    (root / "SRC").rename(root / "SRC.partial")
    assert find_backups(one_folder, "SRC") == []
    one_folder.old_backup_root = str(root)
    assert folders.find_old_backups(one_folder) == []


def test_backup_of_another_site_that_gets_the_name_stops_the_run_at_once(
    one_folder: JiraConfig, jira: FakeJira, other_site: FakeJira, root: Path,
    manager: BackupManager,
) -> None:
    """Its run was killed right before the rename, which this run then does."""
    _manager_for(other_site, root, backup_folder_name="{KEY}").backup_project("SRC")
    (root / "SRC").rename(root / "SRC.partial")
    (root / "SRC.partial" / LOCK_FILE).touch()
    manager.backup_projects(["SRC"])
    assert "BACKUP_FOLDER_NAME" in manager.problems["SRC"]
    assert _names(root) == ["SRC"]
    assert _summaries(root / "SRC") == ["On the other site"]
    assert jira.calls == []


@pytest.mark.parametrize("change", [
    {"source_url": "https://other.atlassian.net"}, {"project_key": "OPS"}, {},
])
def test_incomplete_backup_goes_only_for_a_newer_one_of_the_same_project(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager, change: dict,
) -> None:
    _file_that_is_gone(jira)
    folder = root / "SRC.previous_20260101_000000"
    Path(manager.backup_project("SRC")).rename(folder)
    (folder / "manifest.json").write_text(json.dumps({**_manifest(folder), **change}))
    before = _tree(folder)
    for _ in range(2):
        manager.backup_project("SRC")
    if change:
        assert _tree(folder) == before
        assert _names(root) == ["SRC", folder.name]
    else:
        assert _names(root) == ["SRC"]


def test_first_backup_with_a_gap_does_not_keep_the_name_for_good(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    """The same file is missing every night, so there will never be a complete one."""
    _file_that_is_gone(jira)
    manager.backup_project("SRC")
    for night in ("Two", "Three"):
        jira.add_issue("SRC", "Task", night)
        manager.backup_projects(["SRC"])
        assert "SRC" in manager.problems  # it is still incomplete
    assert _names(root) == ["SRC"]
    assert _summaries(root / "SRC") == ["One", "Two", "Three"]


def test_deleted_issue_does_not_freeze_a_project_with_a_permanent_gap(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    """Half of the files are gone with it, but nothing more is missing than before."""
    _file_that_is_gone(jira)
    for n in range(2, 13):
        jira.add_issue("SRC", "Task", f"Issue {n}")
    jira.add_attachment("SRC-2", "b.txt", b"b")
    manager.backup_project("SRC")
    del jira.issues["SRC-2"]
    jira.add_issue("SRC", "Task", "New")
    manager.backup_project("SRC")
    assert _names(root) == ["SRC"]
    assert "New" in _summaries(root / "SRC")


def test_backup_with_bigger_gaps_does_not_take_the_name(
    one_folder: JiraConfig, jira: FakeJira, root: Path, manager: BackupManager,
) -> None:
    _file_that_is_gone(jira)
    manager.backup_project("SRC")
    before = _tree(root / "SRC")
    jira.fail("GET", "/attachment/content/", status=403, times=9)  # a bad night
    manager.backup_project("SRC")
    assert _tree(root / "SRC") == before
    assert _names(root) == ["SRC", "SRC.partial"]


def test_damaged_manifest_is_named_as_the_reason(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    """Without it nobody can tell whose backup that is, so only the user may move it."""
    manager.backup_project("SRC")
    (root / "SRC" / "manifest.json").write_text('{"complete": tru')
    before = _tree(root / "SRC")
    manager.backup_projects(["SRC"])
    assert "manifest.json" in manager.problems["SRC"] and "damaged" in manager.problems["SRC"]
    assert _tree(root / "SRC") == before


def test_partial_folder_that_is_not_ours_blocks_the_name(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    _make(root / "SRC.partial", "notes.txt")
    manager.backup_projects(["SRC"])
    assert "not made by this tool" in manager.problems["SRC"]
    assert _names(root / "SRC.partial") == ["notes.txt"]


def test_restore_state_in_a_partial_folder_is_moved_aside(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
) -> None:
    _make(root / "SRC.partial", LOCK_FILE, "issues.json", "key_mapping.json")
    manager.backup_project("SRC")
    new, old = _names(root)
    assert (new, _is_good(root / new)) == ("SRC", True)
    assert "key_mapping.json" in _names(root / old)


def test_mistyped_project_leaves_nothing_behind(root: Path, manager: BackupManager) -> None:
    assert manager.backup_projects(["NOPE"]) == []
    assert "404" in manager.problems["NOPE"]
    assert _names(root) == []


def test_read_only_files_are_deleted_as_well(root: Path, manager: BackupManager) -> None:
    folder = _make(root / "SRC.partial", LOCK_FILE, "issues.json", "attachments/SRC-1/1_a.txt")
    for path in folder.rglob("*"):
        if path.is_file() and path.name != LOCK_FILE:
            path.chmod(0o444)
    assert manager.cleanup_all_incomplete() == 1
    assert _names(root) == []


# ----------------------------------------------------------------------
# Finding a backup that is there already (#30)
# ----------------------------------------------------------------------

@pytest.fixture
def other_site() -> Iterator[FakeJira]:
    """A second Jira site that also has a project SRC."""
    server = FakeJira()
    server.add_project("SRC")
    server.add_issue("SRC", "Task", "On the other site")
    yield server
    server.close()


def _manager_for(jira: FakeJira, backup_root: str | Path, **settings: object) -> BackupManager:
    config = JiraConfig(
        jira_url=jira.url, email="me@example.com", api_token="t",
        backup_root=str(backup_root), api_delay=0, read_timeout=5, **settings,
    )
    return BackupManager(JiraClient(build_session(config), jira.url, config), config)


def test_backup_of_another_site_is_not_taken_for_this_one(
    jira: FakeJira, other_site: FakeJira, root: Path,
) -> None:
    jira.add_issue("SRC", "Task", "On this site")
    theirs = _manager_for(other_site, root)
    ours = _manager_for(jira, root)
    [foreign] = theirs.backup_projects(["SRC"])
    Path(foreign).rename(root / "SRC_20260101_000000")

    [folder] = ours.backup_projects(["SRC"], skip_existing=True)
    assert _summaries(Path(folder)) == ["On this site"]
    assert ours.backup_projects(["SRC"], skip_existing=True) == [folder]
    assert theirs.backup_projects(["SRC"], skip_existing=True) == [
        str(root / "SRC_20260101_000000"),
    ]


def test_backup_of_another_project_is_not_taken_for_this_one(
    root: Path, manager: BackupManager,
) -> None:
    """By its name it could be one: a project may have the key SRC_X."""
    [other] = manager.backup_projects(["DST"])
    Path(other).rename(root / "SRC_X_20260101_000000")
    assert manager._find_existing_backup("SRC") is None


def test_every_site_gets_its_own_folder(
    jira: FakeJira, other_site: FakeJira, root: Path,
) -> None:
    managers = [
        _manager_for(site, root / "{SITE}", backup_folder_name="{KEY}")
        for site in (jira, other_site)
    ]
    for manager in managers:
        assert manager.backup_projects(["SRC", "SRC"], skip_existing=True)
        assert manager.problems == {}
    ports = sorted(site.url.rpartition(":")[2] for site in (jira, other_site))
    assert _names(root) == [f"127.0.0.1_{port}" for port in ports]
    assert [_names(folder) for folder in root.iterdir()] == [["SRC", "manifest.json"]] * 2


def _clean_up_like_1_5_1(root: Path) -> None:
    """Do what versions 1.2 to 1.5 do in BACKUP_ROOT before they back up two projects."""
    for folder in list(root.iterdir()):
        if folder.is_dir() and not (folder / "manifest.json").exists():
            shutil.rmtree(folder)


def test_earlier_version_leaves_the_folder_of_a_site_alone(jira: FakeJira, root: Path) -> None:
    """After a downgrade, or on another computer that hasn't been upgraded yet."""
    [backup] = _manager_for(jira, root / "{SITE}").backup_projects(["SRC"])
    _clean_up_like_1_5_1(root)
    assert _is_good(backup)


def test_folder_of_a_site_is_not_taken_for_a_backup(
    jira: FakeJira, root: Path, manager: BackupManager, run_cli: Callable,
    capsys: pytest.CaptureFixture,
) -> None:
    """Its manifest.json is only a note. Here BACKUP_ROOT is the folder above."""
    _manager_for(jira, root / "{SITE}").backup_projects(["SRC"])
    [site] = root.iterdir()
    before = _tree(root)
    assert "Jira site" in _manifest(site)["note"]
    assert not folders.is_backup_folder(str(site))
    assert find_backups(manager.config, "SRC") == []
    assert manager.cleanup_all_incomplete() == 0
    assert run_cli("--validate", str(site)) == 1
    assert "no backup" in capsys.readouterr().out
    assert run_cli("--export-csv", str(site)) == 1
    assert _tree(root) == before


def test_folder_of_a_site_gets_no_note_if_the_disk_refuses(
    jira: FakeJira, root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is there for other versions, so it must not cost a backup."""
    def refuse(data: object, path: str, real: Callable = folders.save_json) -> None:
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(folders, "save_json", refuse)
    manager = _manager_for(jira, root / "{SITE}")
    assert len(manager.backup_projects(["SRC"])) == 1
    assert manager.problems == {}


def test_backup_in_the_old_default_folder_still_counts(
    jira: FakeJira, other_site: FakeJira, root: Path,
) -> None:
    """Before 1.6.0 the default was ./backups, now it is ./backups/<site>."""
    [old] = _manager_for(jira, root).backup_projects(["SRC"])
    before = _tree(root)
    here = _manager_for(jira, root / "{SITE}")
    [found] = here.backup_projects(["SRC"], skip_existing=True)
    assert os.path.samefile(found, old)
    assert _tree(root) == before

    there = _manager_for(other_site, root / "{SITE}")
    [new] = there.backup_projects(["SRC"], skip_existing=True)
    assert _summaries(Path(new)) == ["On the other site"]

    # A new backup goes to the new place, and nothing in the old one changes.
    _make(root / "SRC_20260101_000000", "project_meta.json", age_in_hours=1000)
    [new] = here.backup_projects(["SRC"])
    assert Path(new).parent.name.startswith("127.0.0.1_")
    assert here.backup_projects(["SRC"], skip_existing=True) == [new]
    assert before.items() <= _tree(root).items()
    assert (root / "SRC_20260101_000000").is_dir()


def test_old_default_folder_that_can_not_be_read_is_no_reason_to_stop(
    jira: FakeJira, root: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def scandir(path: str, real: Callable = os.scandir) -> object:
        if path == str(root):
            raise PermissionError(13, "Permission denied", path)
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    manager = _manager_for(jira, root / "{SITE}")
    manager.backup_projects(["SRC"], skip_existing=True)
    assert manager.problems == {}
    assert "Permission denied" in caplog.text


def test_newest_backup_is_the_one_made_last(
    root: Path, manager: BackupManager, backup: Callable,
) -> None:
    """Neither its name nor the time stamp of the folder says that."""
    for name, date in (("a", "2026-01-02"), ("b", "2026-03-01"), ("c", "2026-02-01")):
        folder = Path(backup())
        manifest = {**_manifest(folder), "created_at": f"{date}T00:00:00+00:00"}
        (folder / "manifest.json").write_text(json.dumps(manifest))
        folder.rename(root / name)
    assert manager._find_existing_backup("SRC") == str(root / "b")


@pytest.mark.parametrize("setting, option", [
    ("include_attachments", "attachments"), ("include_worklogs", "worklogs"),
    ("include_changelog", "changelog"), ("include_rendered_html", "rendered_html"),
])
@pytest.mark.parametrize("by_an_older_version", [False, True])
def test_backup_with_less_in_it_does_not_count(
    jira: FakeJira, config: JiraConfig, manager: BackupManager,
    setting: str, option: str, by_an_older_version: bool,
) -> None:
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    setattr(config, setting, False)
    [small] = manager.backup_projects(["SRC"])
    manifest = _manifest(Path(small))
    assert [name for name, on in manifest["options"].items() if not on] == [option]
    if by_an_older_version:
        del manifest["options"]
        Path(small, "manifest.json").write_text(json.dumps(manifest))
    assert manager._find_existing_backup("SRC") == small

    setattr(config, setting, True)
    # Those versions had no HTML at all; that alone doesn't make them useless.
    counts = by_an_older_version and option == "rendered_html"
    assert manager._find_existing_backup("SRC") == (small if counts else None)

    [full] = manager.backup_projects(["SRC"])
    setattr(config, setting, False)
    assert manager._find_existing_backup("SRC") == full


def test_old_backup_of_a_project_without_attachments_counts(
    jira: FakeJira, manager: BackupManager, backup: Callable,
) -> None:
    """Up to 1.3.2 the manifest said nothing about completeness."""
    jira.add_issue("SRC", "Task", "One")
    folder = Path(backup())
    manifest = _manifest(folder)
    for key in ("options", "verification", "complete", "checksums"):
        del manifest[key]
    (folder / "manifest.json").write_text(json.dumps(manifest))
    assert manager._find_existing_backup("SRC") == str(folder)


@pytest.mark.parametrize("separator", ["/", "\\"])
def test_old_backup_from_windows_counts(
    jira: FakeJira, manager: BackupManager, backup: Callable, separator: str,
) -> None:
    """Its manifest names worklogs\\worklogs.json, so it was not made without worklogs."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    folder = Path(backup())
    manifest = _manifest(folder)
    kept = {name: manifest[name] for name in ("project_key", "source_url", "created_at")}
    kept["files"] = [name.replace("/", separator) for name in manifest["files"]]
    (folder / "manifest.json").write_text(json.dumps(kept))
    assert manager._find_existing_backup("SRC") == str(folder)


def test_old_backup_in_which_no_download_worked_does_not_count(
    jira: FakeJira, manager: BackupManager, backup: Callable,
) -> None:
    """From 1.3.3 on the manifest says how many files there should be."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    jira.fail("GET", "^/media/", status=500, times=3)
    folder = Path(backup())
    manifest = {**_manifest(folder), "complete": True}
    del manifest["options"], manifest["verification"]["attachments_failed"]
    (folder / "manifest.json").write_text(json.dumps(manifest))
    assert manager._find_existing_backup("SRC") is None
    result = validate_backup(str(folder))
    assert "1 attachment(s) are missing" in result["problems"][0]
    assert result["notes"] == []


@pytest.mark.parametrize("template", ["{KEY}", "{KEY}_{DATE}_{TIME}"])
@pytest.mark.parametrize("name, old, new", [
    ("issues.json", b"One", b"On\xd0"), ("issues.json", b"One", b"0ne"),
    ("issues.json", b"]", b""), ("project_meta.json", b"}", b""),
    ("versions.json", None, None),
])
@pytest.mark.parametrize("is_old", [False, True])
def test_damaged_backup_is_made_again(
    one_folder: JiraConfig, root: Path, manager: BackupManager,
    template: str, name: str, old: bytes, new: bytes, is_old: bool,
) -> None:
    """It must neither count nor stop the new one, night after night."""
    one_folder.backup_folder_name = template
    folder = Path(manager.backup_project("SRC"))
    if template != "{KEY}":
        folder = folder.rename(root / "SRC_20260101_000000")
    if is_old:  # up to 1.3.2 there were no checksums
        manifest = _manifest(folder)
        del manifest["checksums"]
        (folder / "manifest.json").write_text(json.dumps(manifest))
    assert manager.backup_projects(["SRC"], skip_existing=True) == [str(folder)]

    if old is None:
        (folder / name).unlink()
    else:
        (folder / name).write_bytes((folder / name).read_bytes().replace(old, new, 1))
    [made] = manager.backup_projects(["SRC"], skip_existing=True)
    if is_old and new == b"0ne":
        assert made == str(folder)  # nothing can tell that there was another letter
        return
    assert manager.problems == {}
    assert _is_good(made)
    assert manager.backup_projects(["SRC"], skip_existing=True) == [made]


def test_shell_without_issues_json_is_no_backup(
    manager: BackupManager, backup: Callable,
) -> None:
    """1.5.x left such a folder when another run had deleted half of it."""
    folder = Path(backup())
    manifest = _manifest(folder)
    (folder / "issues.json").unlink()
    manifest["files"].remove("issues.json")
    del manifest["checksums"]["issues.json"]
    (folder / "manifest.json").write_text(json.dumps(manifest))
    assert manager._find_existing_backup("SRC") is None
    assert "issues.json" in validate_backup(str(folder))["problems"][0]


# ----------------------------------------------------------------------
# The manifest works on every system
# ----------------------------------------------------------------------

@pytest.mark.parametrize("separator", ["/", "\\"])
def test_manifest_of_a_backup_from_another_system(
    jira: FakeJira, backup: Callable, separator: str,
) -> None:
    """Before 1.6.0 Windows wrote backslashes into it."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    folder = Path(backup())
    manifest = _manifest(folder)
    assert not [name for name in manifest["files"] if "\\" in name]
    assert set(manifest["checksums"]) == set(manifest["files"]) == {
        name.replace(os.sep, "/") for name in _tree(folder) if name != "manifest.json"
    }
    manifest["files"] = [name.replace("/", separator) for name in manifest["files"]]
    manifest["checksums"] = {
        name.replace("/", separator): sha for name, sha in manifest["checksums"].items()
    }
    (folder / "manifest.json").write_text(json.dumps(manifest))
    result = validate_backup(str(folder))
    assert (result["missing"], result["checksum_failed"]) == ([], [])
    assert result["checksum_ok"] == len(manifest["files"])
