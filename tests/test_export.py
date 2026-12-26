# tests/test_export.py — CSV export and backup statistics
# Author: David Malko

"""What ends up in the CSV files, and what happens to a folder without data."""

import csv
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from jira_tool.api_client import JiraClient
from jira_tool.backup import BackupManager
from jira_tool.config import JiraConfig
from jira_tool.export import ExportError, export_backup_to_csv, get_backup_statistics
from tests.fake_jira import FakeJira
from tests.test_restore_end_to_end import doc


def _rows(folder: Path, name: str) -> list[dict[str, str]]:
    """Read a CSV file the way a spreadsheet does."""
    with open(folder / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


@pytest.fixture
def folder(jira: FakeJira, backup: Callable) -> Path:
    """A backup of a small project with something in every file."""
    jira.add_project("SRC", components=["API", "UI"], versions=["1.0"])
    epic = jira.add_issue("SRC", "Epic", "Каса, повернення")
    task = jira.add_issue(
        "SRC", "Task", 'He said "no",\nthen yes', labels=["a", "b"], parent={"key": epic},
        priority={"name": "High"}, assignee={"displayName": "Їжак"},
        created="2026-01-02T10:00:00.000+0000", components=[{"name": "API"}],
    )
    jira.add_comment(task, doc("Довгий " * 50))
    jira.add_comment(task, doc("Line one", "Line two"))
    jira.issues[task]["worklogs"] = [{
        "author": {"displayName": "Ann"}, "timeSpentSeconds": 5400,
        "started": "2026-01-02T10:00:00.000+0000", "comment": doc("Half a day"),
    }]
    jira.add_attachment(task, "a.txt", b"a")
    return Path(backup())


def test_every_file_has_its_rows(folder: Path, tmp_path: Path) -> None:
    out = tmp_path / "report"
    counts = export_backup_to_csv(str(folder), str(out))
    assert counts == {
        "issues.csv": 2, "comments.csv": 2, "worklogs.csv": 1,
        "components.csv": 2, "versions.csv": 1,
    }
    assert {name: len(_rows(out, name)) for name in counts} == counts
    epic, task = _rows(out, "issues.csv")
    assert (epic["Summary"], epic["Type"]) == ("Каса, повернення", "Epic")
    assert task["Summary"] == 'He said "no",\nthen yes'
    assert (task["Labels"], task["Components"], task["Parent"]) == ("a; b", "API", "SRC-1")
    assert (task["Priority"], task["Assignee"], task["Reporter"]) == ("High", "Їжак", "")
    assert (task["Comment Count"], task["Attachment Count"]) == ("2", "1")
    long, short = _rows(out, "comments.csv")
    assert len(long["Body Preview"]) == 203 and long["Body Preview"].endswith("...")
    assert short["Body Preview"] == "Line one Line two"
    [log] = _rows(out, "worklogs.csv")
    assert (log["Issue Key"], log["Time Spent (human)"]) == ("SRC-2", "1h 30m")


def test_folder_of_an_earlier_export_keeps_nothing_of_that(
    folder: Path, client: JiraClient, config: JiraConfig, tmp_path: Path,
) -> None:
    """A report is meant for others, who may not see the first project."""
    out = tmp_path / "report"
    export_backup_to_csv(str(folder), str(out))
    config.include_worklogs = False
    other = Path(BackupManager(client, config).backup_project("DST"))
    (other / "components.json").unlink()  # no version left that out, but in doubt it is empty
    counts = export_backup_to_csv(str(other), str(out))
    assert set(counts.values()) == {0}
    assert sorted(path.name for path in out.iterdir()) == sorted(counts)
    assert [_rows(out, name) for name in counts] == [[]] * 5
    assert all((out / name).read_text().count("\n") == 1 for name in counts)  # the header


def test_half_an_emoji_does_not_end_the_export(
    jira: FakeJira, backup: Callable, tmp_path: Path,
) -> None:
    """Since 1.6.0 such a text can be backed up. A CSV file in UTF-8 has no form for it."""
    for summary in ("One", "cut \ud83d", "Three"):
        key = jira.add_issue("SRC", "Task", summary, components=[{"name": summary}])
        jira.add_comment(key, summary)
        jira.issues[key]["worklogs"] = [{"id": "1", "timeSpentSeconds": 60, "comment": summary}]
    folder, out = Path(backup()), tmp_path / "report"
    for name in ("components", "versions"):
        (folder / f"{name}.json").write_text(json.dumps([{"name": "cut \ud83d"}]))
    export_backup_to_csv(str(folder), str(out))
    assert [row["Summary"] for row in _rows(out, "issues.csv")] == ["One", "cut ?", "Three"]
    assert [row["Body Preview"] for row in _rows(out, "comments.csv")] == ["One", "cut ?", "Three"]
    assert len(_rows(out, "worklogs.csv")) == 3
    for name in ("components.csv", "versions.csv"):
        assert _rows(out, name)[0]["Name"] == "cut ?"


def test_folder_that_is_no_backup(tmp_path: Path) -> None:
    out = tmp_path / "report"
    with pytest.raises(ExportError, match="issues.json"):
        export_backup_to_csv(str(tmp_path), str(out))
    assert not out.exists()


@pytest.mark.parametrize("name", ["issues.json", "worklogs/worklogs.json", "versions.json"])
def test_damaged_file(folder: Path, tmp_path: Path, name: str) -> None:
    """Nothing is written then, so that nobody takes half a report for all of it."""
    out = tmp_path / "report"
    text = (folder / name).read_text(encoding="utf-8")
    (folder / name).write_text(text[:-3], encoding="utf-8")
    with pytest.raises(ExportError, match=f"{Path(name).name} is damaged"):
        export_backup_to_csv(str(folder), str(out))
    assert not out.exists()
    with pytest.raises(ExportError, match="damaged"):
        get_backup_statistics(str(folder))


def test_statistics(folder: Path) -> None:
    stats = get_backup_statistics(str(folder))
    numbers = {name: stats[name] for name in (
        "issue_count", "comment_count", "worklog_count", "attachment_count",
        "component_count", "version_count",
    )}
    assert list(numbers.values()) == [2, 2, 1, 1, 2, 1]
    assert stats["type_counts"] == {"Epic": 1, "Task": 1}
    assert stats["assignees"] == {"Unassigned": 1, "Їжак": 1}


# ----------------------------------------------------------------------
# Custom fields have another id on every site
# ----------------------------------------------------------------------

def _change(name: str, field_id: str) -> dict:
    """A history entry the way Jira shows it, with the name and the id of the field."""
    return {"id": "1", "items": [{
        "field": name, "fieldtype": "custom", "fieldId": field_id, "toString": "8",
    }]}


def _points_and_epic(folder: str) -> list[tuple[str, str]]:
    out = Path(folder, "csv")
    export_backup_to_csv(folder, str(out))
    return [(row["Story Points"], row["Epic Link"]) for row in _rows(out, "issues.csv")]


def test_fields_are_found_by_the_names_in_the_history(jira: FakeJira, backup: Callable) -> None:
    fields = {"customfield_10026": 8.0, "customfield_10014": "SRC-9"}
    key = jira.add_issue("SRC", "Story", "One", **fields)
    jira.add_issue("SRC", "Story", "Two", **fields)
    jira.issues[key]["histories"] = [
        _change("Story Points", "customfield_10026"), _change("Epic Link", "customfield_10014"),
    ]
    assert _points_and_epic(backup()) == [("8.0", "SRC-9")] * 2


def test_story_points_are_found_by_the_name_in_the_board(jira: FakeJira, backup: Callable) -> None:
    """Without a change of the field in the history, a board may still name it."""
    jira.add_issue("SRC", "Story", "One", customfield_10026=3.0)
    folder = backup()
    config = {"id": 7, "estimation": {"type": "field", "field": {
        "fieldId": "customfield_10026", "displayName": "Story point estimate",
    }}}
    Path(folder, "board_7_config.json").write_text(json.dumps(config))
    Path(folder, "board_8_config.json").write_text(json.dumps({"id": 8}))
    Path(folder, "board_9_config.json").write_text("{")
    assert _points_and_epic(folder) == [("3.0", "")]


def test_usual_ids_are_used_if_the_backup_has_no_names(jira: FakeJira, backup: Callable) -> None:
    jira.add_issue("SRC", "Story", "One", customfield_10016=5.0, customfield_10008="SRC-9")
    jira.add_issue("SRC", "Story", "Two", customfield_10008={"key": "SRC-8"})
    assert _points_and_epic(backup()) == [("5.0", "SRC-9"), ("", "SRC-8")]


@pytest.mark.parametrize("points, link, names, board", [
    ("customfield_10026", "customfield_10014", ["Points de story", "Story Points"], None),
    ("customfield_10026", "customfield_10014", ["Story Points", "Points de story"], None),
    ("customfield_10026", "customfield_10014", ["Story Points"], "SP"),
    # With the usual ids no name has to be known.
    ("customfield_10016", "customfield_10008", ["SP"], None),
    ("customfield_10016", "customfield_10008", ["Story Points"], "SP"),
    ("customfield_10016", "customfield_10008", [], "Points de story"),
])
def test_field_can_have_several_names(
    jira: FakeJira, backup: Callable, points: str, link: str, names: list[str], board: str | None,
) -> None:
    """The history has the name in the language of whoever changed the field, or an old one."""
    key = jira.add_issue("SRC", "Story", "One", **{points: 8.0, link: "SRC-9"})
    jira.issues[key]["histories"] = [
        *(_change(name, points) for name in names),
        *(_change(name, link) for name in ("Epic Link", "Lien d'epic")),
    ]
    folder = backup()
    if board:
        Path(folder, "board_7_config.json").write_text(json.dumps({"estimation": {"field": {
            "fieldId": points, "displayName": board,
        }}}))
    assert _points_and_epic(folder) == [("8.0", "SRC-9")]


def test_usual_id_is_the_last_resort(jira: FakeJira, backup: Callable) -> None:
    """The site has two fields for story points, and the history names only the old one."""
    key = jira.add_issue("SRC", "Story", "One", customfield_10016=8.0)
    jira.add_issue("SRC", "Story", "Two", customfield_10016=1.0, customfield_10026=5.0)
    jira.issues[key]["histories"] = [_change("Story Points", "customfield_10026")]
    assert _points_and_epic(backup()) == [("8.0", ""), ("5.0", "")]


@pytest.mark.parametrize("name", ["Team", None])
def test_other_field_with_a_usual_id_is_not_exported(
    jira: FakeJira, backup: Callable, name: str | None,
) -> None:
    fields = {"customfield_10016": "Team Blue", "customfield_10008": "Some text"}
    key = jira.add_issue("SRC", "Story", "One", **fields)
    if name:
        jira.issues[key]["histories"] = [_change(name, field_id) for field_id in fields]
    assert _points_and_epic(backup()) == [("", "")]
