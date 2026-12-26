# tests/test_menu.py — The interactive menu, with the answers typed in advance
# Author: David Malko

"""What the menu offers and what it does with the answers."""

import io
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from jira_tool.backup import BackupManager
from jira_tool.config import JiraConfig
from jira_tool.folders import LOCK_FILE
from jira_tool.menu import run_menu
from tests.fake_jira import FakeJira

ENTER = ""
# What only reads although it is a POST.
SEARCHES = ("/search/jql", "/search/approximate-count", "/issue/bulkfetch")


def _writes(jira: FakeJira) -> list[str]:
    """Return the paths of the requests that changed something in Jira."""
    return [path for method, path in jira.calls if method == "POST" and not path.endswith(SEARCHES)]


@pytest.fixture
def menu(
    config: JiraConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> Callable[..., str]:
    """Start the menu, type these answers, leave it, and return the output."""
    def run(*answers: str) -> str:
        typed = iter([*answers, "0"])
        monkeypatch.setattr("builtins.input", lambda _="": next(typed))
        capsys.readouterr()
        with pytest.raises(SystemExit):
            run_menu(config)
        assert next(typed, None) is None, "the menu asked fewer questions"
        return capsys.readouterr().out
    return run


@pytest.fixture
def root(config: JiraConfig) -> Path:
    path = Path(config.backup_root)
    path.mkdir(parents=True)
    return path


def test_backup_of_several_projects_of_which_one_fails(
    jira: FakeJira, menu: Callable, root: Path,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    out = menu("1", "nope, src", "n", "y", ENTER)
    assert out.count("Backup Summary") == 1
    assert [path.name[:4] for path in root.iterdir()] == ["SRC_"]


def test_failed_backup_does_not_end_the_menu(jira: FakeJira, menu: Callable) -> None:
    jira.fail("GET", "/project/SRC$", drop=True, times=3)
    assert "Backup Summary" not in menu("1", "SRC", "n", "y", ENTER)


def test_list_shows_backups_and_nothing_else(
    menu: Callable, backup: Callable, root: Path,
) -> None:
    name = Path(backup()).name
    (root / "OPS.partial").mkdir()
    (root / "DEV_20260101_000000").mkdir()
    (root / "DEV_20260101_000000" / "project_meta.json").write_text("{}")
    (root / "acme" / "SRC").mkdir(parents=True)
    (root / "acme" / "SRC" / "manifest.json").write_text("{}")
    out = menu("3", ENTER)
    assert "Total: 3 backup(s)" in out
    assert re.search(rf"{name} +project=SRC, site=127\.0\.0\.1_\d+, files=6", out)
    assert re.search(r"OPS\.partial +incomplete", out)
    assert re.search(r"DEV_20260101_000000 +incomplete", out)
    assert " acme " not in out


def test_list_says_what_a_backup_lacks(
    jira: FakeJira, config: JiraConfig, menu: Callable, backup: Callable,
) -> None:
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    config.include_worklogs = config.include_changelog = False
    jira.fail("GET", "^/media/", status=500, times=3)
    backup()
    assert ", without worklogs/changelog, INCOMPLETE" in menu("3", ENTER)


def test_backups_in_the_old_default_folder_can_be_used(
    menu: Callable, backup: Callable, config: JiraConfig, root: Path,
) -> None:
    """They stay where they are, and the menu knows them by their full path."""
    old = Path(backup())
    other = root / "SRC_20260101_000000"
    other.mkdir()
    (other / "manifest.json").write_text(
        '{"project_key": "SRC", "source_url": "https://other.atlassian.net"}',
    )
    here = JiraConfig(jira_url=config.jira_url, backup_root=str(root / "{SITE}"))
    config.backup_root, config.old_backup_root = here.backup_root, here.old_backup_root
    out = menu("3", ENTER, "4", "1", ENTER)
    assert f"1     {os.path.abspath(old)}" in out
    assert "Total: 1 backup(s)" in out
    assert "Backup is intact and complete." in out


def test_cleanup_shows_what_it_would_delete_and_asks(
    menu: Callable, backup: Callable, root: Path,
) -> None:
    kept = [Path(backup()), root / "acme", root / "photos.partial"]
    for path in kept[1:]:
        path.mkdir()
        (path / "1.jpg").touch()
    for name in ("SRC_20260101_000000.partial", "OPS.partial"):
        (root / name).mkdir()
        (root / name / LOCK_FILE).touch()
    (root / "DEV_20260101_000000.partial").mkdir()  # killed before it made its lock file
    os.utime(root / "DEV_20260101_000000.partial", (0, 0))

    out = menu("10", "n")
    assert "Found 3 incomplete backup folder(s)" in out
    assert re.findall(r"    - (.+)", out) == [
        "DEV_20260101_000000.partial", "OPS.partial", "SRC_20260101_000000.partial",
    ]
    assert len(list(root.iterdir())) == 6

    assert "Removed 3 incomplete backup folder(s)" in menu("10", "y", ENTER)
    assert sorted(root.iterdir()) == sorted(kept)
    assert "Nothing to clean up" in menu("10", ENTER)


def test_damaged_manifest_does_not_end_the_menu(menu: Callable, backup: Callable) -> None:
    Path(backup(), "manifest.json").write_text('{"project_key": "SR')
    out = menu("3", ENTER, "4", "1", ENTER, "7", "1", ENTER)
    assert "manifest unreadable" in out
    assert "manifest.json is damaged" in out
    assert "No readable manifest.json" in out


def test_validation_names_what_could_not_be_read(
    jira: FakeJira, menu: Callable, backup: Callable,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.issues[key]["worklogs"] = [{"id": "1", "timeSpentSeconds": 60}]
    jira.fail("GET", "/worklog$", status=500, times=3)
    backup()
    out = menu("4", "1", ENTER)
    assert "could not be read from Jira: SRC-1 worklogs" in out
    assert "the backup is not complete" in out


def test_validation_of_a_cut_backup(jira: FakeJira, menu: Callable, backup: Callable) -> None:
    """All files are as they were written, but 1.5.1 wrote only a part of the comments."""
    key = jira.add_issue("SRC", "Task", "One")
    for n in range(3):
        jira.add_comment(key, f"comment {n}")
    folder = Path(backup())
    path, manifest_path = folder / "issues.json", folder / "manifest.json"
    text = path.read_text(encoding="utf-8")
    assert text.count('"total": 3') == 2  # of the comments, and of those in HTML
    path.write_text(text.replace('"total": 3', '"total": 25'), encoding="utf-8", newline="")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["checksums"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    out = menu("4", "1", ENTER)
    assert "CUT SHORT: 1 issue(s)" in out
    assert "the backup is not complete" in out
    assert "intact and complete" not in out


def test_validation_of_an_old_backup_that_may_lack_all_its_files(
    jira: FakeJira, menu: Callable, backup: Callable,
) -> None:
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    jira.fail("GET", "^/media/", status=500, times=3)
    path = Path(backup(), "manifest.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    kept = ("project_key", "source_url", "created_at", "files")
    path.write_text(json.dumps({name: manifest[name] for name in kept}), encoding="utf-8")
    out = menu("4", "1", ENTER)
    assert "NOTE: no attachments in this backup" in out
    assert "Backup is intact and complete." in out


def test_details_do_not_show_a_password(menu: Callable, backup: Callable) -> None:
    """Before 1.6.0 one in JIRA_URL got into the manifest."""
    path = Path(backup(), "manifest.json")
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("http://", "http://me:SECRET@"), encoding="utf-8")
    out = menu("3", ENTER, "7", "1", ENTER)
    assert "Source      : http://127.0.0.1:" in out
    assert "SECRET" not in out


def test_connection_test(jira: FakeJira, config: JiraConfig, menu: Callable) -> None:
    jira.fail("GET", "/myself$", status=200, body={"displayName": "Ann"})
    jira.fail("GET", "/project/search$", status=200, body={
        "values": [{"key": "SRC", "name": "Source"}], "total": 1,
    })
    jira.fail("GET", "/serverInfo$", status=200, body={"serverTitle": "Test"})
    out = menu("8", ENTER)
    assert "Authenticated as: Ann" in out and "- SRC: Source" in out
    assert "Connection test PASSED" in out

    config.api_token = "wrong"
    out = menu("8", ENTER)
    assert "FAILED: HTTP 401" in out and "PASSED" not in out


def test_configuration_screen_shows_real_paths(
    config: JiraConfig, menu: Callable, root: Path,
) -> None:
    out = menu("9", ENTER)
    assert os.path.abspath(root) in out
    assert "{KEY}_{DATE}_{TIME}" in out


# ----------------------------------------------------------------------
# Yes or no
# ----------------------------------------------------------------------

# The third one is a mistyped word, and the Cyrillic letter that looks like a y.
@pytest.mark.parametrize("yes", [("y",), (" YES ",), ("yess", "\u0443", "true", "yes")])
def test_dry_run_in_the_menu_writes_nothing(
    jira: FakeJira, menu: Callable, backup: Callable, restore: Callable, yes: tuple[str, ...],
) -> None:
    """Only "y" used to count, and everything else started the real restore."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    folder = Path(backup())
    before = sorted(folder.iterdir())
    out = menu("2", "1", "DST", *yes, ENTER, "y", ENTER)
    assert "  Dry run: True" in out
    assert out.count("Not understood") == len(yes) - 1
    assert (_writes(jira), sorted(folder.iterdir())) == ([], before)

    restore(str(folder), phases={"issues": True})
    jira.calls.clear()
    out = menu("5", "1", "DST", *yes, "y", ENTER)
    assert "  Dry run: True" in out
    assert _writes(jira) == []


@pytest.mark.parametrize("no", [("n",), ("no",), (ENTER,), ("nope", "No")])
def test_nothing_happens_without_a_yes(
    jira: FakeJira, menu: Callable, backup: Callable, root: Path, no: tuple[str, ...],
) -> None:
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    backup()
    (root / "OPS.partial").mkdir()
    (root / "OPS.partial" / LOCK_FILE).touch()
    before = sorted(root.rglob("*"))
    jira.calls.clear()
    # OPS.partial is the second in the list, the backup of SRC the first.
    for answers in (
        ("1", "SRC", "n"), ("2", "1", "DST", "n", ENTER), ("5", "1", "DST", "n"),
        ("6", "1", ENTER), ("10",),
    ):
        out = menu(*answers, *no)
        assert "Cancelled" in out and "Invalid choice" not in out
    assert (jira.calls, sorted(root.rglob("*"))) == ([], before)


@pytest.mark.parametrize("answers, is_made", [
    ((ENTER,), False), (("y",), False), (("Yes",), False),
    (("n",), True), (("no",), True), (("not", "NO"), True),
])
def test_answers_to_the_question_about_existing_backups(
    jira: FakeJira, menu: Callable, backup: Callable, root: Path,
    answers: tuple[str, ...], is_made: bool,
) -> None:
    """"no" used to count as yes."""
    Path(backup()).rename(root / "SRC_20260101_000000")
    menu("1", "SRC", *answers, "yes", ENTER)
    assert (len(list(root.iterdir())) == 2) is is_made


# ----------------------------------------------------------------------
# Choosing a backup and the phases
# ----------------------------------------------------------------------

@pytest.mark.parametrize("option", ["2", "4", "5", "6", "7"])
@pytest.mark.parametrize("number", ["0", "-1", "-2", "3", "x", ""])
def test_number_that_is_not_in_the_list_picks_nothing(
    jira: FakeJira, menu: Callable, backup: Callable, root: Path, option: str, number: str,
) -> None:
    """0 used to pick the last backup, and -1 the one before."""
    Path(backup()).rename(root / "SRC_20260101_000000")
    backup()
    jira.calls.clear()
    out = menu(option, number, ENTER)
    assert "Invalid selection" in out
    assert jira.calls == []


def test_going_back_from_the_list(menu: Callable, backup: Callable) -> None:
    backup()
    assert "Invalid" not in menu("2", "b", "4", "B", "5", "b", "6", "b", "7", "b")


@pytest.mark.parametrize("typed, phases", [
    ("", "issues, links, comments, worklogs, attachments"),
    ("a", "issues, links, comments, worklogs, attachments"),
    ("1-5", "issues, links, comments, worklogs, attachments"),
    ("1, 2 3", "issues, links, comments"),
    ("6,1", "issues, statuses"),
    ("1 - 3, 6", "issues, links, comments, statuses"),
    ("1,2,3,4,5,6", "issues, links, comments, worklogs, attachments, statuses"),
])
def test_ways_to_name_the_phases(
    jira: FakeJira, menu: Callable, backup: Callable, typed: str, phases: str,
) -> None:
    backup()
    assert f"  Phases:  {phases}\n" in menu("2", "1", "DST", "n", typed, "n")


@pytest.mark.parametrize("typed", ["all", "7", "0", "1-9", "3-1", "1-", "-1", ",", "1;2"])
def test_phases_that_make_no_sense_are_asked_for_again(
    jira: FakeJira, menu: Callable, backup: Callable, typed: str,
) -> None:
    """They used to select nothing, and the restore did nothing and said OK."""
    jira.add_issue("SRC", "Task", "One")
    backup()
    out = menu("2", "1", "DST", "n", typed, "1", "y", ENTER)
    assert "  Phases:  issues\n" in out
    assert len(jira.project_issues("DST")) == 1


def test_restore_into_the_wrong_project_does_not_end_the_menu(
    jira: FakeJira, menu: Callable, backup: Callable, restore: Callable,
) -> None:
    jira.add_project("NEW")
    jira.add_issue("SRC", "Task", "One")
    restore(backup())
    out = menu("2", "1", "NEW", "n", ENTER, "y", ENTER)
    assert "[!] This backup was already restored into DST" in out
    assert jira.project_issues("NEW") == []


# ----------------------------------------------------------------------
# Upload attachments only
# ----------------------------------------------------------------------

@pytest.fixture
def with_file(jira: FakeJira, backup: Callable) -> str:
    """A backup of one issue with a file."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    return backup()


def test_upload_shows_what_it_is_going_to_do(
    jira: FakeJira, menu: Callable, with_file: str, restore: Callable, config: JiraConfig,
) -> None:
    out = menu("5", "1", "DST", "n", "n")
    assert f"  Backup:  {with_file}" in out
    assert "  Target:  DST" in out and "  Dry run: False" in out
    assert "LEGACY_KEY_JQL_TEMPLATE is not set" in out
    config.legacy_key_jql_template = 'summary ~ "{orig_key}"'
    assert 'found with the query summary ~ "{orig_key}"' in menu("5", "1", "DST", "n", "n")
    restore(with_file, phases={"issues": True})
    assert "restored into DST earlier" in menu("5", "1", "DST", "n", "n")
    assert jira.by_summary("DST", "One")["fields"]["attachment"] == []
    menu("5", "1", "DST", "n", "y", ENTER)
    assert len(jira.by_summary("DST", "One")["fields"]["attachment"]) == 1


def test_upload_into_another_project_than_the_restore(
    jira: FakeJira, menu: Callable, with_file: str, restore: Callable,
) -> None:
    jira.add_project("NEW")
    restore(with_file, phases={"issues": True})
    out = menu("5", "1", "NEW", "n", "y", ENTER)
    assert "[!] This backup was already restored into DST" in out
    assert jira.by_summary("DST", "One")["fields"]["attachment"] == []


def test_damaged_key_mapping_does_not_end_the_menu(menu: Callable, with_file: str) -> None:
    Path(with_file, "key_mapping.json").write_text("{")
    assert "key_mapping.json is damaged" in menu("5", "1", "DST", "n", ENTER)


# ----------------------------------------------------------------------
# Export and details
# ----------------------------------------------------------------------

def test_export(menu: Callable, with_file: str) -> None:
    out = menu("6", "1", ENTER, "y", ENTER)
    assert re.search(r"issues\.csv +1 rows", out)
    assert Path(with_file, "csv_export", "comments.csv").exists()


def test_backup_without_readable_issues_does_not_end_the_menu(
    menu: Callable, with_file: str,
) -> None:
    Path(with_file, "issues.json").write_text('[\n{"key": "SR')
    out = menu("6", "1", ENTER, "y", ENTER, "7", "1", ENTER)
    assert out.count("issues.json is damaged") == 2
    Path(with_file, "issues.json").unlink()
    assert "has no issues.json" in menu("6", "1", ENTER, "y", ENTER)


def test_damaged_letter_does_not_end_the_menu(
    jira: FakeJira, menu: Callable, with_file: str,
) -> None:
    path = Path(with_file, "issues.json")
    path.write_bytes(path.read_bytes().replace(b"One", b"On\xd0"))
    out = menu(
        "2", "1", "DST", "n", ENTER, "y", ENTER, "3", ENTER, "4", "1", ENTER,
        "5", "1", "DST", "n", "y", ENTER, "6", "1", ENTER, "y", ENTER, "7", "1", ENTER,
    )
    assert out.count("issues.json is damaged") == 3  # restore, export and details
    assert "CHECKSUM MISMATCH (1)" in out
    assert jira.project_issues("DST") == []


def test_export_that_can_not_be_written_does_not_end_the_menu(
    menu: Callable, with_file: str, tmp_path: Path,
) -> None:
    (tmp_path / "file").touch()
    out = menu("6", "1", str(tmp_path / "file"), "y", ENTER)
    assert "[!]" in out and "Export complete" not in out


def test_damaged_file_in_a_new_backup_does_not_end_the_menu(
    jira: FakeJira, menu: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = BackupManager.backup_projects

    def damage(manager: BackupManager, *args: object, **options: object) -> list[str]:
        [folder] = real(manager, *args, **options)
        Path(folder, "versions.json").write_text("[")
        return [folder]

    monkeypatch.setattr(BackupManager, "backup_projects", damage)
    out = menu("1", "SRC", "n", "y", ENTER)
    assert "[!]" in out and "versions.json is damaged" in out


def test_details(menu: Callable, with_file: str) -> None:
    out = menu("7", "1", ENTER)
    assert re.search(r"Total attachments: 1", out)
    assert re.search(r"To Do +1", out)


def test_names_that_the_output_can_not_express_do_not_end_the_program(
    jira: FakeJira, run_cli: Callable, backup: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipe on Windows has the code page of the system, for example cp1252."""
    jira.add_project("SRC", types=[{"name": "Підзавдання", "subtask": False}])
    jira.add_issue("SRC", "Підзавдання", "One", assignee={"displayName": "Їжак"})
    backup()
    typed = iter(["7", "1", ENTER, "0"])
    monkeypatch.setattr("builtins.input", lambda _="": next(typed))
    pipe = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(pipe, encoding="cp1252"))
    assert run_cli() == 0
    sys.stdout.flush()
    assert b"Total issues     : 1" in pipe.getvalue()
