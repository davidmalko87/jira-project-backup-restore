# tests/test_cli.py — Options, exit codes and output of the command line
# Author: David Malko

"""A cron job sees nothing but the exit code, so it has to tell the truth."""

import json
import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from jira_tool import cli
from jira_tool.backup import BackupManager
from jira_tool.config import JiraConfig
from tests.conftest import as_version_1_3_0
from tests.fake_jira import FakeJira


@pytest.fixture
def said(caplog: pytest.LogCaptureFixture) -> Callable[[], str]:
    """Return what the tool has logged."""
    caplog.set_level(logging.INFO, logger="jira_tool")
    return lambda: caplog.text


def _folders(config: JiraConfig) -> list[str]:
    root = Path(config.backup_root)
    return sorted(path.name for path in root.glob("*")) if root.exists() else []


# ----------------------------------------------------------------------
# --backup
# ----------------------------------------------------------------------

@pytest.mark.parametrize("keys", ["SRC", "src, DST"])
def test_complete_backup(
    jira: FakeJira, config: JiraConfig, run_cli: Callable, said: Callable, keys: str,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    assert run_cli("--backup", keys) == 0
    assert said().count("[OK] Backup complete") == len(keys.split(","))
    assert len(_folders(config)) == len(keys.split(","))


def test_skipped_project_has_its_backup_already(
    jira: FakeJira, config: JiraConfig, run_cli: Callable, said: Callable,
) -> None:
    assert run_cli("--backup", "SRC") == 0
    assert run_cli("--backup", "SRC", "--skip-existing") == 0
    assert "[SKIP] SRC" in said()
    assert len(_folders(config)) == 1


@pytest.mark.parametrize("has_html", [False, True])
@pytest.mark.parametrize("wants_html", [False, True])
def test_skipped_project_whose_old_backup_has_no_html(
    jira: FakeJira, config: JiraConfig, run_cli: Callable, backup: Callable, said: Callable,
    has_html: bool, wants_html: bool,
) -> None:
    """It counts, but who upgrades to get the HTML (#34) must hear that it isn't there."""
    jira.add_issue("SRC", "Task", "One")
    config.include_rendered_html = has_html
    path = Path(backup(), "manifest.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["options"]
    path.write_text(json.dumps({**manifest, "tool_version": "1.5.1"}), encoding="utf-8")
    config.include_rendered_html = wants_html
    assert run_cli("--backup", "SRC", "--skip-existing") == 0
    assert "[SKIP] SRC - backup exists" in said()
    assert ("(made by 1.5.1, without HTML)" in said()) is (wants_html and not has_html)


@pytest.mark.parametrize("fault", [
    {"pattern": "^/media/"}, {"pattern": "/comment$"}, {"pattern": "/worklog$"},
])
def test_incomplete_backup(
    jira: FakeJira, config: JiraConfig, run_cli: Callable, said: Callable, fault: dict,
) -> None:
    key = jira.add_issue("SRC", "Task", "One")
    jira.add_attachment(key, "a.txt", b"a")
    for n in range(30):
        jira.add_comment(key, f"comment {n}")
    jira.issues[key]["worklogs"] = [{"id": "1", "timeSpentSeconds": 60}]
    jira.fail("GET", status=500, times=3, **fault)
    assert run_cli("--backup", "SRC") == 2
    assert "[!] Backup INCOMPLETE" in said()
    assert "[OK] Backup complete" not in said()
    assert len(_folders(config)) == 1
    # A later run doesn't take it for the backup it was asked for.
    assert run_cli("--backup", "SRC", "--skip-existing") == 0
    assert "[SKIP]" not in said()


@pytest.mark.parametrize("keys", ["NOPE", "NOPE,SRC", "SRC,NOPE"])
def test_unknown_project_is_a_message_and_not_a_traceback(
    jira: FakeJira, config: JiraConfig, run_cli: Callable, said: Callable, keys: str,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    assert run_cli("--backup", keys) == 2
    assert "Backup failed for NOPE: HTTP 404" in said()
    assert [name[:4] for name in _folders(config)] == ["SRC_"] * ("SRC" in keys)
    if "," in keys:
        assert "1 of 2 project(s) without a complete backup" in said()


@pytest.mark.parametrize("path", ["/project/SRC$", "/search/jql$", "/configuration$"])
def test_lost_connection_costs_one_project_not_the_others(
    jira: FakeJira, run_cli: Callable, said: Callable, path: str,
) -> None:
    jira.add_issue("SRC", "Task", "One")
    jira.add_issue("DST", "Task", "Two")
    method = "POST" if "jql" in path else "GET"
    jira.fail(method, path, drop=True, times=3)
    assert run_cli("--backup", "SRC,DST") == 2
    assert "Backup failed for SRC" in said()
    assert said().count("[OK] Backup complete") == 1


def test_nothing_that_goes_wrong_in_one_project_stops_the_others(
    jira: FakeJira, run_cli: Callable, said: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = BackupManager._backup_boards

    def break_for_src(manager: BackupManager, key: str, out_dir: str) -> None:
        if key == "SRC":
            raise KeyError("something nobody thought of")
        real(manager, key, out_dir)

    monkeypatch.setattr(BackupManager, "_backup_boards", break_for_src)
    assert run_cli("--backup", "SRC,DST") == 2
    assert "Backup failed for SRC: 'something nobody thought of'" in said()
    assert said().count("[OK] Backup complete") == 1


@pytest.mark.parametrize("keys", ["", " , "])
def test_backup_of_no_project_can_not_start(
    config: JiraConfig, run_cli: Callable, capsys: pytest.CaptureFixture, keys: str,
) -> None:
    """An empty variable in a script must not end in the interactive menu."""
    assert run_cli("--backup", keys) == 1
    assert "project key" in capsys.readouterr().out


def test_folder_that_can_not_be_written_can_not_start(
    run_cli: Callable, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    def refuse(**_: str) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(cli, "setup_logging", refuse)
    assert run_cli("--backup", "SRC") == 1
    assert "BACKUP_ROOT" in capsys.readouterr().out


def test_log_file_goes_to_the_backups(
    config: JiraConfig, run_cli: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = []

    def set_up(**options: str) -> logging.Logger:
        asked.append(options)
        return logging.getLogger("jira_tool")

    monkeypatch.setattr(cli, "setup_logging", set_up)
    run_cli("--backup", "SRC")
    assert asked == [{"log_dir": config.backup_root}]


@pytest.mark.parametrize("verify", [True, False])
def test_switched_off_certificate_check_is_announced(
    config: JiraConfig, run_cli: Callable, said: Callable, verify: bool,
) -> None:
    config.verify_ssl = verify
    run_cli("--backup", "SRC")
    assert ("JIRA_VERIFY_SSL is off" in said()) is not verify


@pytest.mark.parametrize("root, is_odd", [
    ("backups/{SITE}", False), ("backups", False), ("backups/{DATE}", True), ("{site}", True),
    ("{SITE}/{KEY}", True),
])
def test_placeholder_that_backup_root_does_not_know_is_announced(
    config: JiraConfig, run_cli: Callable, said: Callable, tmp_path: Path, root: str, is_odd: bool,
) -> None:
    """The folder is really called {DATE}, which is hardly what was wanted."""
    made = JiraConfig(jira_url=config.jira_url, backup_root=str(tmp_path / root))
    config.backup_root, config.old_backup_root = made.backup_root, made.old_backup_root
    assert run_cli("--backup", "SRC") == 0
    assert ("only {SITE} is replaced" in said()) is is_odd
    assert Path(made.backup_root).is_dir()


def test_what_the_settings_leave_out_is_announced(
    config: JiraConfig, run_cli: Callable, said: Callable,
) -> None:
    run_cli("--backup", "SRC")
    assert "Left out" not in said()
    config.include_attachments = config.include_changelog = False
    run_cli("--backup", "SRC")
    assert "Left out by settings: attachments, changelog" in said()


# ----------------------------------------------------------------------
# --validate
# ----------------------------------------------------------------------

@pytest.fixture
def folder(jira: FakeJira, backup: Callable) -> Path:
    """A good backup with one attachment."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    return Path(backup())


@pytest.fixture
def validate(run_cli: Callable, capsys: pytest.CaptureFixture) -> Callable[..., tuple[int, str]]:
    """Validate a folder; return the exit code and the output."""
    def run(path: Path) -> tuple[int, str]:
        capsys.readouterr()
        return run_cli("--validate", str(path)), capsys.readouterr().out
    return run


def test_good_backup_is_valid(folder: Path, validate: Callable) -> None:
    code, out = validate(folder)
    assert code == 0
    assert "intact and complete" in out
    assert "PROBLEM" not in out


def test_there_is_nothing_to_validate(tmp_path: Path, folder: Path, validate: Callable) -> None:
    assert validate(tmp_path / "missing")[0] == 1
    (folder / "manifest.json").unlink()
    assert validate(folder)[0] == 1


@pytest.mark.parametrize("text", ['{"project_key": "SRC", ', "[]", ""])
def test_damaged_manifest(folder: Path, validate: Callable, text: str) -> None:
    (folder / "manifest.json").write_text(text)
    code, out = validate(folder)
    assert code == 2
    assert "manifest.json is damaged" in out


def test_missing_and_changed_files(folder: Path, validate: Callable) -> None:
    [attachment] = (folder / "attachments" / "SRC-1").iterdir()
    attachment.write_bytes(b"b")
    code, out = validate(folder)
    assert (code, "CHECKSUM mismatches: 1" in out) == (2, True)
    attachment.unlink()
    code, out = validate(folder)
    assert (code, "MISSING files: 1" in out) == (2, True)


def test_missing_file_that_is_no_attachment(folder: Path, validate: Callable) -> None:
    (folder / "versions.json").unlink()
    code, out = validate(folder)
    assert (code, "MISSING files: 1 (versions.json)" in out) == (2, True)


def _damage(path: Path, old: bytes, new: bytes) -> None:
    data = path.read_bytes()
    assert old in data
    path.write_bytes(data.replace(old, new, 1))


DAMAGE = [
    ("issues.json", b"One", b"On\xd0"),  # half of a Cyrillic letter
    ("issues.json", b"One", b"0ne"),  # still a text, but another one
    ("worklogs/worklogs.json", b"{", b"\x00"),
    ("versions.json", b"]", b""),
]


@pytest.mark.parametrize("name, old, new", DAMAGE)
def test_damaged_file_is_named(
    folder: Path, validate: Callable, name: str, old: bytes, new: bytes,
) -> None:
    _damage(folder / name, old, new)
    code, out = validate(folder)
    assert code == 2
    assert f"CHECKSUM mismatches: 1 ({name})" in out
    assert "PROBLEMS FOUND" in out


@pytest.mark.parametrize("name, old, new", [
    ("issues.json", b"One", b"On\xd0"), ("issues.json", b'"key"', b'"kez"'),
    ("issues.json", b"]", b""), ("project_meta.json", b"}", b""),
])
def test_damaged_file_of_an_old_backup_is_named(
    folder: Path, validate: Callable, name: str, old: bytes, new: bytes,
) -> None:
    """Backups up to 1.3.2 have no checksums, so only the content can tell."""
    as_version_1_3_0(str(folder))
    assert validate(folder)[0] == 0
    _damage(folder / name, old, new)
    code, out = validate(folder)
    assert (code, f"PROBLEM: damaged: {name}" in out) == (2, True)


def test_incomplete_backup_says_what_it_lacks(
    jira: FakeJira, folder: Path, backup: Callable, validate: Callable,
) -> None:
    jira.issues["SRC-1"]["worklogs"] = [{"id": "1", "timeSpentSeconds": 60}]
    jira.fail("GET", "/worklog$", status=500, times=3)
    jira.fail("GET", "^/media/", status=500, times=3)
    code, out = validate(Path(backup()))
    assert code == 2
    assert "incomplete" in out
    assert "could not be read from Jira: SRC-1 worklogs" in out
    assert "could not be downloaded: SRC-1 10002_a.txt" in out


def test_backup_that_an_older_version_cut_short(
    jira: FakeJira, folder: Path, validate: Callable,
) -> None:
    """Its files are intact, and its manifest calls it complete."""
    jira.add_comment("SRC-1", "one of 25")
    path = folder / "issues.json"
    [issue] = json.loads(path.read_text(encoding="utf-8"))
    issue["fields"]["comment"]["total"] = 25
    path.write_text(f"[\n{json.dumps(issue)}\n]", encoding="utf-8")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    del manifest["checksums"]
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    code, out = validate(folder)
    assert (code, "CUT SHORT: 1 issue(s)" in out, "PROBLEMS FOUND" in out) == (2, True, True)


def test_long_list_of_gaps_is_cut(folder: Path, validate: Callable) -> None:
    path = folder / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["complete"] = False
    manifest["verification"]["not_read"] = [f"SRC-{n} comments" for n in range(1, 16)]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    out = validate(folder)[1]
    assert "SRC-10 comments and 5 more" in out
    assert "SRC-11" not in out


def test_backup_says_what_the_settings_left_out(
    jira: FakeJira, config: JiraConfig, backup: Callable, validate: Callable,
) -> None:
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "a.txt", b"a")
    config.include_worklogs = config.include_attachments = False
    code, out = validate(Path(backup()))
    assert (code, "Left out by settings: attachments, worklogs" in out) == (0, True)
    assert "NOTE" not in out  # nothing is left to guess


def test_attachment_that_looks_like_a_file_of_the_backup(
    jira: FakeJira, backup: Callable, validate: Callable,
) -> None:
    """Users attach all kinds of things, for example half a JSON file."""
    jira.add_attachment(jira.add_issue("SRC", "Task", "One"), "data.json", b'{"a": ')
    folder = Path(backup())
    as_version_1_3_0(str(folder))
    assert validate(folder)[0] == 0


@pytest.mark.parametrize("has_files", [True, False])
def test_old_backup_that_may_lack_all_its_files(
    folder: Path, validate: Callable, has_files: bool,
) -> None:
    """Up to 1.3.2 nothing in it tells whether that was on purpose."""
    if not has_files:
        [file] = (folder / "attachments" / "SRC-1").iterdir()
        file.unlink()
    path = folder / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    kept = {name: manifest[name] for name in ("project_key", "source_url", "created_at")}
    kept["files"] = [f for f in manifest["files"] if has_files or "attachments/" not in f]
    path.write_text(json.dumps(kept), encoding="utf-8")
    code, out = validate(folder)
    assert (code, "Result: OK" in out) == (0, True)
    assert ("NOTE: no attachments in this backup" in out) is not has_files


# ----------------------------------------------------------------------
# --export-csv
# ----------------------------------------------------------------------

def test_export(folder: Path, run_cli: Callable, capsys: pytest.CaptureFixture) -> None:
    assert run_cli("--export-csv", str(folder)) == 0
    assert "issues.csv: 1 rows" in capsys.readouterr().out
    assert len((folder / "csv_export" / "issues.csv").read_text().splitlines()) == 2


def test_export_into_another_folder(folder: Path, tmp_path: Path, run_cli: Callable) -> None:
    assert run_cli("--export-csv", str(folder), "--output-dir", str(tmp_path / "out")) == 0
    assert (tmp_path / "out" / "issues.csv").exists()
    assert not (folder / "csv_export").exists()


def test_export_of_a_folder_that_is_no_backup(
    folder: Path, run_cli: Callable, capsys: pytest.CaptureFixture,
) -> None:
    """One level too high. Until 1.5.2 that was "0 CSV files" and a success."""
    assert run_cli("--export-csv", str(folder.parent)) == 1
    assert "issues.json" in capsys.readouterr().out
    assert not (folder.parent / "csv_export").exists()


def test_export_of_a_damaged_backup(
    folder: Path, run_cli: Callable, capsys: pytest.CaptureFixture,
) -> None:
    (folder / "issues.json").write_text('[\n{"key": "SRC-1", "fields": {"summ')
    assert run_cli("--export-csv", str(folder)) == 1
    assert "issues.json is damaged" in capsys.readouterr().out


def test_export_that_can_not_be_written(
    folder: Path, tmp_path: Path, run_cli: Callable, capsys: pytest.CaptureFixture,
) -> None:
    (tmp_path / "file").touch()
    assert run_cli("--export-csv", str(folder), "--output-dir", str(tmp_path / "file")) == 1
    assert "[!]" in capsys.readouterr().out


# ----------------------------------------------------------------------
# Options that don't go together
# ----------------------------------------------------------------------

@pytest.mark.parametrize("options", [
    "--backup SRC --dry-run", "--backup SRC --target DST", "--backup SRC --with-statuses",
    "--backup SRC --output-dir out", "--backup SRC --validate x",
    "--validate x --restore y --target DST", "--validate x --dry-run",
    "--export-csv x --dry-run", "--export-csv x --validate x",
    "--restore x --target DST --skip-existing", "--restore x --target DST --output-dir y",
    "--dry-run", "--skip-existing", "--target DST", "--with-statuses", "--output-dir out",
])
def test_option_that_would_be_ignored_is_refused(
    jira: FakeJira, config: JiraConfig, run_cli: Callable, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture, options: str,
) -> None:
    """Who writes --backup with --dry-run doesn't expect a real backup."""
    monkeypatch.setattr(cli, "run_menu", lambda _: pytest.fail("the menu opened"))
    assert run_cli(*options.split()) == 2
    assert "usage:" in capsys.readouterr().err
    assert (jira.calls, _folders(config)) == ([], [])


@pytest.mark.parametrize("options", [
    ("--validate", ""), ("--export-csv", ""), ("--restore", "", "--target", "DST"),
    ("--restore", "x"), ("--restore", "x", "--target", ""),
])
def test_empty_value_does_not_open_the_menu(
    jira: FakeJira, run_cli: Callable, monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...],
) -> None:
    """That is what a script passes on if a variable isn't set."""
    monkeypatch.setattr(cli, "run_menu", lambda _: pytest.fail("the menu opened"))
    assert run_cli(*options) == 1


def test_no_options_open_the_menu(run_cli: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = []
    monkeypatch.setattr(cli, "run_menu", opened.append)
    assert run_cli() == 0
    assert len(opened) == 1


@pytest.mark.parametrize("options", [[], ["--with-statuses"]])
def test_dry_run_of_a_restore_writes_nothing(
    jira: FakeJira, folder: Path, run_cli: Callable, options: list[str],
) -> None:
    before = sorted(folder.rglob("*"))
    jira.calls.clear()
    assert run_cli("--restore", str(folder), "--target", "DST", "--dry-run", *options) == 0
    assert jira.project_issues("DST") == []
    assert sorted(folder.rglob("*")) == before
    searches = ("/search/jql", "/search/approximate-count", "/issue/bulkfetch")
    assert [path for method, path in jira.calls if method == "POST" and not (
        path.endswith(searches)
    )] == []


def test_reason_of_a_refused_restore_is_in_the_log(
    folder: Path, run_cli: Callable, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture,
) -> None:
    """A cron job may keep only the log file."""
    caplog.set_level(logging.DEBUG, logger="jira_tool")
    assert run_cli("--restore", str(folder), "--target", "NOPE") == 1
    assert "Can't open the project NOPE" in capsys.readouterr().out
    assert "Can't open the project NOPE" in caplog.text


def test_restore_with_statuses(jira: FakeJira, run_cli: Callable, backup: Callable) -> None:
    jira.add_issue("SRC", "Task", "One", status={"name": "In Progress"})
    folder = backup()
    assert run_cli("--restore", folder, "--target", "dst", "--with-statuses") == 0
    assert jira.by_summary("DST", "One")["fields"]["status"] == {"name": "In Progress"}
