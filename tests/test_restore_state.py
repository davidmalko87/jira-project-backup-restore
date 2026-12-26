# tests/test_restore_state.py — What a restore remembers between two runs
# Author: David Malko

"""The state in the backup folder belongs to one project on one site.

The key mapping leads to issues by their key, and the same keys exist on other
sites. A run that trusted it there would restore nothing, or write into
issues that have nothing to do with the backup.
"""

import errno
import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from jira_tool import progress as progress_module
from jira_tool.api_client import JiraClient
from jira_tool.auth import build_session
from jira_tool.config import JiraConfig
from jira_tool.folders import LOCK_FILE, FolderLock
from jira_tool.progress import ProgressTracker, RestoreError
from jira_tool.restore import RestoreManager
from tests.fake_jira import FakeJira
from tests.test_restore_end_to_end import comment_texts, doc, text_of

READS = ("/search/jql", "/search/approximate-count", "/issue/bulkfetch")
STATE_FILES = ("key_mapping.json", "restore_progress.json")


@pytest.fixture
def folder(jira: FakeJira, backup: Callable) -> str:
    """A backup of two issues with a comment and a file."""
    for summary in ("Payroll export", "Second"):
        key = jira.add_issue("SRC", "Task", summary)
        jira.add_comment(key, doc(f"Comment on {summary}"))
        jira.add_attachment(key, "salaries.xlsx", b"secret numbers")
    return backup()


@pytest.fixture
def production() -> Iterator[FakeJira]:
    """Another site, where DST-1 and DST-2 are somebody else's issues."""
    server = FakeJira()
    server.add_project("DST")
    server.add_issue("DST", "Task", "Office party")
    server.add_issue("DST", "Task", "Parking")
    yield server
    server.close()


def _restore_on(site: FakeJira, folder: str, target: str = "DST", **options: Any) -> bool:
    """Restore a folder into a project of this site."""
    config = JiraConfig(
        jira_url=site.url, email="me@example.com", api_token="t", api_delay=0, read_timeout=5,
    )
    client = JiraClient(build_session(config), config.jira_url, config)
    progress = ProgressTracker(folder, dry_run=bool(options.get("dry_run")))
    return RestoreManager(client, config, progress).restore_project(folder, target, **options)


def _writes(site: FakeJira) -> list[str]:
    """Return the paths of all requests that changed something."""
    return [path for method, path in site.calls if method == "POST" and not path.endswith(READS)]


def _as_version_1_5_1(folder: str) -> None:
    """Take out of the state what 1.6.0 has added to it."""
    path = Path(folder, "restore_progress.json")
    if not path.exists():
        return
    state = json.loads(path.read_text(encoding="utf-8"))
    state["items"].pop("metadata", None)
    kept = {"completed_phases": ["issues"], "items": state["items"]}
    path.write_text(json.dumps(kept), encoding="utf-8")


def _move_state(folder: str) -> None:
    """Do what the message says."""
    for name in STATE_FILES:
        Path(folder, name).unlink()


# ----------------------------------------------------------------------
# Another site, or another project with the same key
# ----------------------------------------------------------------------

@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("old_state", [False, True])
@pytest.mark.parametrize("rehearsal", [None, {"issues": True}])
def test_state_from_another_site_is_refused(
    jira: FakeJira, folder: str, restore: Callable, production: FakeJira,
    rehearsal: dict | None, old_state: bool, dry_run: bool,
) -> None:
    """The rehearsal was on a sandbox; then the same command runs on production."""
    assert restore(folder, phases=rehearsal) is True
    if old_state:
        _as_version_1_5_1(folder)
    before = json.dumps(production.issues, sort_keys=True)
    with pytest.raises(RestoreError, match="key_mapping.json") as refusal:
        _restore_on(production, folder, dry_run=dry_run)
    assert production.url in str(refusal.value)
    if not old_state:
        assert jira.url in str(refusal.value)
    assert _writes(production) == []
    assert json.dumps(production.issues, sort_keys=True) == before

    _move_state(folder)
    assert _restore_on(production, folder) is True
    assert len(production.project_issues("DST")) == 4


@pytest.mark.parametrize("old_state", [False, True])
def test_state_does_not_fit_an_empty_project_on_another_site(
    folder: str, restore: Callable, production: FakeJira, old_state: bool,
) -> None:
    """Until 1.5.2 this created nothing, said OK and ended with exit code 0."""
    production.delete_project("DST")
    production.add_project("DST")
    restore(folder)
    if old_state:
        _as_version_1_5_1(folder)
    with pytest.raises(RestoreError):
        _restore_on(production, folder)


@pytest.mark.parametrize("old_state", [False, True])
def test_project_that_was_deleted_and_made_again(
    jira: FakeJira, folder: str, restore: Callable, old_state: bool,
) -> None:
    restore(folder)
    if old_state:
        _as_version_1_5_1(folder)
    jira.delete_project("DST")
    jira.add_project("DST")
    jira.add_issue("DST", "Task", "Office party")
    with pytest.raises(RestoreError) as refusal:
        restore(folder)
    if not old_state:
        assert "deleted" in str(refusal.value)
    _move_state(folder)
    assert restore(folder) is True
    assert len(jira.project_issues("DST")) == 3


def test_refusal_ends_with_exit_code_1(
    jira: FakeJira, config: JiraConfig, folder: str, restore: Callable, production: FakeJira,
    run_cli: Callable, capsys: pytest.CaptureFixture,
) -> None:
    restore(folder)
    config.jira_url = production.url
    assert run_cli("--restore", folder, "--target", "DST") == 1
    out = capsys.readouterr().out
    assert jira.url in out and "key_mapping.json" in out


def test_project_that_got_another_key_is_still_the_same(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    restore(folder)
    jira.projects["NEW"] = {**jira.projects.pop("DST"), "key": "NEW"}
    assert restore(folder, "NEW", phases={"comments": True}) is True


# ----------------------------------------------------------------------
# State from versions that didn't record where it belongs
# ----------------------------------------------------------------------

def test_old_state_is_continued_and_gets_a_target(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    jira.fail("POST", r"/comment$", contains="Comment on Second", status=403)
    assert restore(folder) is False
    _as_version_1_5_1(folder)
    assert restore(folder) is True
    assert len(jira.project_issues("DST")) == 2
    assert len(comment_texts(jira, jira.by_summary("DST", "Second"))) == 1
    state = json.loads(Path(folder, "restore_progress.json").read_text(encoding="utf-8"))
    assert state["target"] == {"jira_url": jira.url, "project": "DST", "project_id": "2"}


def test_old_state_fits_although_issues_were_renamed_or_deleted(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """The metadata comment still says which issue it was."""
    restore(folder)
    _as_version_1_5_1(folder)
    for issue in jira.project_issues("DST"):
        issue["fields"]["summary"] = "Renamed"
    assert restore(folder) is True
    _as_version_1_5_1(folder)
    del jira.issues["DST-1"]
    jira.issues["DST-2"]["comments"].pop()  # so that there is something to restore
    path = Path(folder, "restore_progress.json")
    path.write_text(path.read_text().replace('"SRC-2_comment_0"', '"-"'))
    assert restore(folder, phases={"comments": True}) is False
    assert len(comment_texts(jira, jira.issues["DST-2"])) == 1


def test_old_state_that_can_not_be_checked_is_not_trusted(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    restore(folder)
    _as_version_1_5_1(folder)
    jira.fail("POST", "/bulkfetch$", status=500, times=3)
    with pytest.raises(RestoreError, match="Can't check"):
        restore(folder)


@pytest.mark.parametrize("mapping", [
    '{"SRC-1": "DST-1", "SRC-2": ""}', '{"SRC-2": "", "SRC-1": "DST-1"}',
])
def test_old_state_with_an_empty_key(
    jira: FakeJira, folder: str, restore: Callable, mapping: str,
) -> None:
    """1.5.1 wrote that if the answer to the creation was a page of HTML."""
    restore(folder)
    _as_version_1_5_1(folder)
    del jira.issues["DST-2"]
    Path(folder, "key_mapping.json").write_text(mapping)
    path = Path(folder, "restore_progress.json")
    state = json.loads(path.read_text())
    for phase, items in state["items"].items():
        state["items"][phase] = [item for item in items if not item.startswith("SRC-2")]
    path.write_text(json.dumps(state))
    assert restore(folder) is True
    assert len(jira.project_issues("DST")) == 2
    assert len(comment_texts(jira, jira.by_summary("DST", "Second"))) == 1


def test_old_state_does_not_lead_into_the_source_project_itself(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """1.5.1 restored into a sandbox project that is called SRC as well. On the site of
    the backup the originals have the same keys and the same summaries.
    """
    Path(folder, "key_mapping.json").write_text('{"SRC-1": "SRC-1", "SRC-2": "SRC-2"}')
    Path(folder, "restore_progress.json").write_text(
        '{"completed_phases": ["issues"], "items": {}}',
    )
    before = json.dumps(jira.issues, sort_keys=True)
    with pytest.raises(RestoreError, match="SRC-1 .*original") as refusal:
        restore(folder, "SRC")
    assert "key_mapping.json" in str(refusal.value)
    assert json.dumps(jira.issues, sort_keys=True) == before


@pytest.mark.parametrize("seen", [
    "2026-01-02T10:00:00.000+0000", "2026-01-02T12:00:00.000+0200",
])
def test_original_that_was_restored_itself_some_time_ago(
    jira: FakeJira, backup: Callable, restore: Callable, seen: str,
) -> None:
    """So it has a metadata comment, too. But it was created when the original was, which
    Jira gives in the time zone of the account.
    """
    key = jira.add_issue("SRC", "Task", "One", created="2026-01-02T10:00:00.000+0000")
    jira.add_comment(key, doc("--- Backup Metadata ---", f"Original Key: {key}"))
    folder = backup()
    jira.issues[key]["fields"]["created"] = seen
    Path(folder, "key_mapping.json").write_text(f'{{"{key}": "{key}"}}')
    with pytest.raises(RestoreError, match="original"):
        restore(folder, "SRC")
    assert len(jira.issues[key]["comments"]) == 1


def test_originals_that_all_have_one_name(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """In the sandbox the numbers were others, so each key leads to the next original."""
    for day in range(1, 5):
        time = f"2026-01-0{day}T10:00:00.000+0000"
        jira.add_issue("SRC", "Task", "Weekly report", created=time)
    folder = backup()
    Path(folder, "key_mapping.json").write_text(
        '{"SRC-1": "SRC-2", "SRC-2": "SRC-3", "SRC-3": "SRC-4"}',
    )
    with pytest.raises(RestoreError, match="original"):
        restore(folder, "SRC")
    assert not [i for i in jira.project_issues("SRC") if i["comments"]]


@pytest.mark.parametrize("has_metadata", [True, False])
def test_old_state_of_a_project_that_was_restored_in_its_old_place(
    jira: FakeJira, backup: Callable, restore: Callable, has_metadata: bool,
) -> None:
    """There the keys are the same, too, but the issues are younger than the originals.
    Without the times, the metadata comment shows that they are copies.
    """
    for summary in ("One", "Second"):
        time = {} if has_metadata else {"created": "2026-01-02T10:00:00.000+0000"}
        jira.add_comment(jira.add_issue("SRC", "Task", summary, **time), doc(f"On {summary}"))
    folder = backup()
    jira.delete_project("SRC")
    jira.add_project("SRC")
    jira.fail("POST", r"/comment$", contains="On Second", status=403)
    assert restore(folder, "SRC") is False
    _as_version_1_5_1(folder)
    if not has_metadata:
        for issue in jira.project_issues("SRC"):
            issue["fields"]["created"] = "2026-03-04T10:00:00.000+0000"
        del jira.issues["SRC-1"]["comments"][0]  # Jira had refused it, which 1.5.1 let pass
    assert restore(folder, "SRC") is True
    assert len(jira.project_issues("SRC")) == 2
    assert len(comment_texts(jira, jira.issues["SRC-2"])) == 1


def test_old_state_of_more_than_100_issues(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """Jira reads at most 100 issues at a time, and asking for each one takes hours."""
    for n in range(101):
        jira.add_issue("SRC", "Task", f"Issue {n}")
    folder = backup()
    restore(folder)
    _as_version_1_5_1(folder)
    jira.calls.clear()
    assert restore(folder) is True
    assert _writes(jira) == []
    assert not [path for _, path in jira.calls if path.endswith("/comment")]


def test_old_state_with_an_issue_that_was_moved(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """Jira gives it back under a key that the mapping doesn't have."""
    restore(folder)
    _as_version_1_5_1(folder)
    jira.move_issue("DST-2", "NEW-1")
    assert restore(folder) is True
    assert [len(jira.issues[key]["comments"]) for key in ("DST-1", "NEW-1")] == [2, 2]


def test_comment_that_quotes_the_metadata_is_not_taken_for_them(
    jira: FakeJira, backup: Callable, restore: Callable,
) -> None:
    """The project of the backup was restored itself. Its metadata comment is an ordinary
    comment now, and the one of this restore is missing.
    """
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_comment(key, doc("--- Backup Metadata ---", f"Original Key: {key}"))
    folder = backup()
    restore(folder)
    _as_version_1_5_1(folder)
    del jira.issues["DST-1"]["comments"][0]
    assert restore(folder) is True
    first_lines = [text_of(c["body"]["content"][0]) for c in jira.issues["DST-1"]["comments"]]
    assert first_lines == ["[Originally by Ann Source on 2026-01-02]", "--- Backup Metadata ---"]


# ----------------------------------------------------------------------
# Somebody has deleted or moved what was restored
# ----------------------------------------------------------------------

@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("old_state", [False, True])
def test_emptied_project_is_not_called_restored(
    jira: FakeJira, folder: str, restore: Callable, run_cli: Callable,
    capsys: pytest.CaptureFixture, old_state: bool, dry_run: bool,
) -> None:
    """It was a trial, and its issues were deleted. Up to 1.5.1 the same command created
    nothing then, said OK and ended with exit code 0.
    """
    restore(folder)
    if old_state:
        _as_version_1_5_1(folder)
    for issue in jira.project_issues("DST"):
        del jira.issues[issue["key"]]
    jira.calls.clear()
    args = ("--restore", folder, "--target", "DST", *(["--dry-run"] if dry_run else []))
    assert run_cli(*args) == 1
    out = capsys.readouterr().out
    assert "key_mapping.json and restore_progress.json" in out
    assert old_state or "or this account can't see them" in out
    assert _writes(jira) == []
    _move_state(folder)
    assert restore(folder) is True
    assert len(jira.project_issues("DST")) == 2


@pytest.mark.parametrize("dry_run", [False, True])
def test_deleted_issue_is_named_and_not_created_again(
    jira: FakeJira, folder: str, restore: Callable, run_cli: Callable,
    caplog: pytest.LogCaptureFixture, dry_run: bool,
) -> None:
    caplog.set_level(logging.INFO, logger="jira_tool")
    restore(folder)
    caplog.clear()
    del jira.issues["DST-2"]
    jira.calls.clear()
    args = ("--restore", folder, "--target", "DST", *(["--dry-run"] if dry_run else []))
    assert run_cli(*args) == 2
    if dry_run:
        assert caplog.records[-1].getMessage().endswith("Nothing was written.")
        assert "Restore finished" not in caplog.text
    assert "SRC-2 (DST-2)" in caplog.text and "SRC-1 (DST-1)" not in caplog.text
    # Issue security can hide them as well.
    assert "or this account can't see them" in caplog.text
    assert "    1 issues of earlier runs that are gone from DST\n" in caplog.text
    assert _writes(jira) == []


def test_many_deleted_issues(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """Jira reads at most 100 at a time. The message doesn't name all of them."""
    for n in range(130):
        jira.add_issue("SRC", "Task", f"Issue {n}")
    folder = backup()
    assert restore(folder) is True
    for n in range(110, 125):
        del jira.issues[f"DST-{n}"]
    assert restore(folder) is False
    assert "    15 issues of earlier runs that are gone from DST\n" in caplog.text
    assert "SRC-110 (DST-110), " in caplog.text and "SRC-119 (DST-119)" in caplog.text
    assert "SRC-120" not in caplog.text and "and 5 more" in caplog.text
    assert len(jira.project_issues("DST")) == 115


@pytest.mark.parametrize("is_one_deleted", [False, True])
def test_moved_issue_is_still_there(
    jira: FakeJira, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    is_one_deleted: bool,
) -> None:
    """Jira finds it by its old key, but gives only the new one back."""
    jira.add_project("NEW")
    for n in range(1, 6):
        jira.add_issue("SRC", "Task", f"Issue {n}")
    folder = backup()
    restore(folder)
    jira.move_issue("DST-2", "NEW-1")
    jira.move_issue("DST-5", "NEW-2")
    if is_one_deleted:
        del jira.issues["DST-4"]
    assert restore(folder) is not is_one_deleted
    assert ("SRC-4 (DST-4)" in caplog.text) is is_one_deleted
    assert "SRC-2" not in caplog.text and "SRC-5" not in caplog.text


def test_all_issues_have_another_key_because_the_project_has(
    jira: FakeJira, folder: str, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    restore(folder)
    jira.projects["NEW"] = {**jira.projects.pop("DST"), "key": "NEW"}
    for n in (1, 2):
        jira.move_issue(f"DST-{n}", f"NEW-{n}")
    assert restore(folder, "NEW") is True
    del jira.issues["NEW-1"]
    assert restore(folder, "NEW") is False
    assert "SRC-1 (DST-1)" in caplog.text and "SRC-2" not in caplog.text


def test_restored_issues_that_jira_can_not_read_right_now(
    jira: FakeJira, folder: str, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """Nobody can tell whether they are there, so the run doesn't say OK."""
    restore(folder)
    jira.fail("POST", "/bulkfetch$", status=500, times=3)
    assert restore(folder) is False
    assert "    2 issues of earlier runs that could not be looked for\n" in caplog.text
    assert restore(folder) is True


# ----------------------------------------------------------------------
# People have other ids on another site
# ----------------------------------------------------------------------

STALE = '{"ann@example.com": "id-on-the-sandbox", "bob@example.com": "id-of-bob"}'


@pytest.fixture
def folder_with_people(jira: FakeJira, backup: Callable) -> str:
    """A backup that was restored elsewhere. The two files with that state are gone."""
    for summary, name in (("One", "ann"), ("Two", "bob")):
        jira.add_issue("SRC", "Task", summary, reporter={"emailAddress": f"{name}@example.com"})
    folder = backup()
    Path(folder, "user_cache.json").write_text(STALE)
    return folder


@pytest.mark.parametrize("state", [None, "nothing restored there", "1.5.1"])
def test_people_of_another_site_are_not_used_here(
    jira: FakeJira, folder_with_people: str, restore: Callable,
    caplog: pytest.LogCaptureFixture, state: str | None,
) -> None:
    """Jira would refuse the id, and the issue would lose its reporter."""
    folder = folder_with_people
    ann = jira.add_user("Ann", "ann@example.com")
    if state == "1.5.1":
        jira.add_issue("DST", "Task", "One")
        Path(folder, "key_mapping.json").write_text('{"SRC-1": "DST-1"}')
        Path(folder, "restore_progress.json").write_text('{"completed_phases": [], "items": {}}')
        jira.issues["SRC-2"]["fields"]["reporter"] = {"emailAddress": "ann@example.com"}
    elif state:
        Path(folder, "restore_progress.json").write_text(json.dumps({
            "target": {"jira_url": "https://sandbox.atlassian.net", "project": "DST",
                       "project_id": "2"},
            "unconfirmed": {"issues": {}},
        }))
    before = Path(folder, "user_cache.json").read_bytes()
    restore(folder, dry_run=True)
    assert Path(folder, "user_cache.json").read_bytes() == before
    jira.fail("POST", r"/issue$", contains='"Two"', status=403)
    assert restore(folder) is False
    if state != "1.5.1":
        assert jira.by_summary("DST", "One")["fields"]["reporter"] == {"id": ann}
    # Bob has no account here. The next run must not go back to the old id.
    assert restore(folder) is True
    assert "refused" not in caplog.text
    assert "reporter" not in jira.by_summary("DST", "Two")["fields"]


def test_people_of_this_site_are_looked_up_once(
    jira: FakeJira, folder_with_people: str, restore: Callable,
) -> None:
    jira.issues["SRC-2"]["fields"]["reporter"] = {"emailAddress": "ann@example.com"}
    ann = jira.add_user("Ann", "ann@example.com")
    jira.add_user("Bob", "bob@example.com")
    jira.fail("POST", r"/issue$", contains='"Two"', status=403)
    assert restore(folder_with_people) is False
    jira.calls.clear()
    jira.fail("POST", r"/issue$", contains='"Two"', status=403)
    assert restore(folder_with_people) is False
    assert not [path for _, path in jira.calls if path.endswith("/user/search")]
    assert restore(folder_with_people) is True
    assert jira.by_summary("DST", "One")["fields"]["reporter"] == {"id": ann}


def test_message_names_all_files_of_the_state(
    jira: FakeJira, folder: str, restore: Callable, production: FakeJira,
) -> None:
    restore(folder)
    with pytest.raises(RestoreError, match="user_cache.json"):
        _restore_on(production, folder)


# ----------------------------------------------------------------------
# State that says nothing, or only half
# ----------------------------------------------------------------------

def test_restore_that_created_nothing_does_not_bind_the_folder(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    jira.add_project("NEW")
    jira.fail("POST", r"/issue$", status=403, times=2)
    assert restore(folder) is False
    assert restore(folder, "NEW") is True


def test_missing_key_mapping_is_noticed(
    jira: FakeJira, folder: str, restore: Callable,
) -> None:
    """Only one of the two files was moved. The issues would be created again,
    and nothing would be written into them, because all of it is "done".
    """
    restore(folder)
    Path(folder, "key_mapping.json").unlink()
    with pytest.raises(RestoreError, match="key_mapping.json"):
        restore(folder)
    assert len(jira.project_issues("DST")) == 2


@pytest.mark.parametrize("fault", [None, {"status": 401}, {"drop": True, "times": 3}])
def test_project_that_can_not_be_opened(
    jira: FakeJira, folder: str, run_cli: Callable, capsys: pytest.CaptureFixture,
    fault: dict | None,
) -> None:
    """It doesn't exist, the token is wrong, or there is no connection."""
    if fault:
        jira.fail("GET", "/project/DST$", **fault)
    files = sorted(Path(folder).iterdir())
    assert run_cli("--restore", folder, "--target", "DST" if fault else "NOPE") == 1
    assert "Can't open the project" in capsys.readouterr().out
    assert _writes(jira) == []
    assert sorted(Path(folder).iterdir()) == files


# ----------------------------------------------------------------------
# A folder that can't be written
# ----------------------------------------------------------------------

def test_nothing_is_created_if_it_can_not_be_recorded(
    jira: FakeJira, folder: str, run_cli: Callable, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """Until 1.5.2 every run created one more issue and ended in a traceback."""
    def refuse(data: object, path: str) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", path)

    with monkeypatch.context() as patch:
        patch.setattr(progress_module, "save_json", refuse)
        for _ in range(2):
            assert run_cli("--restore", folder, "--target", "DST") == 1
            assert "Permission denied" in capsys.readouterr().out
    assert _writes(jira) == []
    assert run_cli("--restore", folder, "--target", "DST") == 0
    assert len(jira.project_issues("DST")) == 2


@pytest.mark.parametrize("name", STATE_FILES)
def test_disk_that_fills_up_in_the_middle(
    jira: FakeJira, folder: str, restore: Callable, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    """The issue is there, but its key could not be written down."""
    real = progress_module.save_json

    def save(data: object, path: str) -> None:
        if path.endswith(name) and jira.project_issues("DST"):
            raise OSError(errno.ENOSPC, "No space left on device", path)
        real(data, path)

    with monkeypatch.context() as patch:
        patch.setattr(progress_module, "save_json", save)
        with pytest.raises(RestoreError, match="No space left"):
            restore(folder)
    assert len(jira.project_issues("DST")) == 1
    assert restore(folder) is True
    assert len(jira.project_issues("DST")) == 2


# ----------------------------------------------------------------------
# Somebody else works with the same folder
# ----------------------------------------------------------------------

def test_two_restores_of_one_folder_at_the_same_time(
    jira: FakeJira, folder: str, restore: Callable, run_cli: Callable,
    capsys: pytest.CaptureFixture,
) -> None:
    """Neither would see what the other creates, so all of it would come twice."""
    other_run = FolderLock(folder)
    assert other_run.acquire()
    assert run_cli("--restore", folder, "--target", "DST") == 1
    assert "right now" in capsys.readouterr().out
    assert _writes(jira) == []
    assert restore(folder, dry_run=True) is True
    other_run.release()  # as if it was killed: its lock file stays
    assert Path(folder, LOCK_FILE).exists()
    assert restore(folder) is True
    assert not Path(folder, LOCK_FILE).exists()


def test_restore_that_waited_for_another_one_sees_what_that_did(
    jira: FakeJira, client: JiraClient, config: JiraConfig, folder: str,
) -> None:
    """Both have read the state before the first of them began to work."""
    managers = [RestoreManager(client, config, ProgressTracker(folder)) for _ in range(2)]
    for manager in managers:
        assert manager.restore_project(folder, "DST") is True
    assert len(jira.project_issues("DST")) == 2


def test_disk_without_locks_can_still_be_restored_from(
    jira: FakeJira, folder: str, restore: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(_: FolderLock) -> bool:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(FolderLock, "acquire", refuse)
    assert restore(folder) is True


@pytest.fixture
def replaced(
    jira: FakeJira, config: JiraConfig, backup: Callable, restore: Callable,
) -> tuple[str, str]:
    """A backup that took the place of one whose restore isn't finished, and that one."""
    config.backup_folder_name = "{KEY}"
    for summary in ("One", "Two"):
        jira.add_issue("SRC", "Task", summary)
    folder = backup()
    jira.fail("POST", r"/issue$", contains='"Two"', status=403)
    assert restore(folder) is False
    assert backup() == folder
    [previous] = Path(folder).parent.glob("SRC.previous_*")
    return folder, str(previous)


@pytest.mark.parametrize("dry_run", [False, True])
def test_unfinished_restore_of_the_replaced_backup_is_not_started_over(
    jira: FakeJira, restore: Callable, replaced: tuple[str, str], dry_run: bool,
) -> None:
    """The same command would create all issues again: it says where to go on."""
    folder, previous = replaced
    with pytest.raises(RestoreError, match="previous_") as refusal:
        restore(folder, dry_run=dry_run)
    assert previous in str(refusal.value)
    assert len(jira.project_issues("DST")) == 1
    assert restore(previous) is True
    assert len(jira.project_issues("DST")) == 2


def test_restore_of_an_incomplete_backup_is_not_started_over_either(
    jira: FakeJira, config: JiraConfig, backup: Callable, restore: Callable,
) -> None:
    """The next run moves SRC.partial aside, with the state of the restore in it."""
    config.backup_folder_name = "{KEY}"
    key = jira.add_issue("SRC", "Task", "One")
    backup()
    del jira.files[jira.add_attachment(key, "gone.bin", b"b")["id"]]
    folder = backup()
    assert folder.endswith(".partial")
    assert restore(folder) is False  # because the backup lacks the file
    assert backup() == folder
    with pytest.raises(RestoreError, match="previous_"):
        restore(folder)
    assert len(jira.project_issues("DST")) == 1


def test_replaced_backup_is_noticed_from_a_relative_path(
    jira: FakeJira, restore: Callable, replaced: tuple[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = Path(replaced[0])
    monkeypatch.chdir(folder.parent)
    with pytest.raises(RestoreError, match="previous_"):
        restore(folder.name)


def test_replaced_backup_of_many_issues(
    jira: FakeJira, config: JiraConfig, backup: Callable, restore: Callable,
) -> None:
    """Jira reads at most 100 issues at a time."""
    config.backup_folder_name = "{KEY}"
    jira.add_issue("SRC", "Task", "One")
    folder = backup()
    restore(folder)
    Path(folder, "key_mapping.json").write_text(
        json.dumps({f"SRC-{n}": f"DST-{n}" for n in range(1, 102)}),
    )
    backup()
    with pytest.raises(RestoreError, match="previous_"):
        restore(folder)


@pytest.mark.parametrize("fault", [
    {"status": 500, "times": 3}, {"drop": True, "times": 3}, {"status": 200, "body": {}},
])
def test_replaced_backup_whose_issues_can_not_be_read_right_now(
    jira: FakeJira, restore: Callable, replaced: tuple[str, str], fault: dict,
) -> None:
    """To go on would create everything a second time if they are there."""
    jira.fail("POST", "/bulkfetch$", **fault)
    with pytest.raises(RestoreError, match="Can't look for earlier issues"):
        restore(replaced[0])
    assert len(jira.project_issues("DST")) == 1


def test_newer_backup_whose_restore_has_begun_goes_on(
    jira: FakeJira, restore: Callable, replaced: tuple[str, str],
) -> None:
    """The state of the earlier one was moved away for that, and is back in its place."""
    folder, previous = replaced
    saved = {name: Path(previous, name).read_bytes() for name in STATE_FILES}
    _move_state(previous)
    jira.fail("POST", r"/issue$", contains='"Two"', status=403)
    assert restore(folder) is False
    for name, content in saved.items():
        Path(previous, name).write_bytes(content)
    assert restore(folder) is True
    assert len(jira.project_issues("DST")) == 3


def test_backup_of_a_project_with_a_similar_key_is_not_an_earlier_one(
    jira: FakeJira, config: JiraConfig, restore: Callable, backup: Callable,
) -> None:
    config.backup_folder_name = "{KEY}"
    jira.add_issue("SRC", "Task", "One")
    folder = Path(backup())
    folder.rename(folder.with_name("SRC2"))
    assert restore(str(folder.with_name("SRC2"))) is True
    assert restore(backup()) is True


def test_new_backup_can_be_restored_into_another_or_an_emptied_project(
    jira: FakeJira, restore: Callable, replaced: tuple[str, str],
) -> None:
    folder, _ = replaced
    jira.add_project("NEW")
    assert restore(folder, "NEW") is True
    _move_state(folder)
    for issue in jira.project_issues("DST"):
        del jira.issues[issue["key"]]
    assert restore(folder) is True
    assert len(jira.project_issues("DST")) == 2


# ----------------------------------------------------------------------
# A dry run shows what the next real run would do
# ----------------------------------------------------------------------

@pytest.fixture
def said(caplog: pytest.LogCaptureFixture) -> Callable[[], str]:
    """Return what was logged since the last call."""
    caplog.set_level(logging.INFO, logger="jira_tool")

    def lines() -> str:
        text = caplog.text
        caplog.clear()
        return text
    return lines


def test_dry_run_after_a_finished_restore_has_nothing_to_do(
    jira: FakeJira, folder: str, restore: Callable, said: Callable,
) -> None:
    restore(folder)
    files = {path: path.read_bytes() for path in Path(folder).glob("*.json")}
    jira.calls.clear()
    said()
    assert restore(folder, dry_run=True) is True
    text = said()
    assert text.splitlines()[-1].endswith("Dry run finished. Nothing was written.")
    assert "[DRY]" not in text and "Restore complete" not in text
    assert "Created: 0, Skipped: 2" in text
    assert _writes(jira) == []
    assert {path: path.read_bytes() for path in Path(folder).glob("*.json")} == files


def test_dry_run_of_a_half_finished_restore_lists_the_rest(
    jira: FakeJira, folder: str, restore: Callable, said: Callable,
) -> None:
    jira.fail("POST", r"/issue$", contains="Second", status=403)
    restore(folder, phases={"issues": True})
    said()
    assert restore(folder, dry_run=True) is True
    text = said()
    assert text.splitlines()[-1].endswith("Dry run finished. Nothing was written.")
    assert "[DRY] SRC-2 - Second" in text and "[DRY] SRC-1" not in text
    assert "[DRY] Comment on DST-1" in text and "[DRY] Comment on DRY-SRC-2" in text
    assert text.count("[DRY] Upload: salaries.xlsx") == 2


def test_dry_run_into_another_project_is_refused_as_well(
    jira: FakeJira, folder: str, restore: Callable, run_cli: Callable,
) -> None:
    jira.add_project("NEW")
    restore(folder)
    assert run_cli("--restore", folder, "--target", "NEW", "--dry-run") == 1


def test_dry_run_of_old_state_says_which_metadata_are_missing(
    jira: FakeJira, folder: str, restore: Callable, said: Callable,
) -> None:
    restore(folder)
    _as_version_1_5_1(folder)
    del jira.issues["DST-2"]["comments"][0]
    said()
    restore(folder, dry_run=True)
    text = said()
    assert "[DRY] Metadata comment on DST-2" in text
    assert "DST-1" not in text
