# Changelog

All notable changes to this project will be documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.6.0] - 2026-12-23

HTML text and safe file names, contributed by WhiskeyMcFumble (#36).

### Added
- **Descriptions and comments are also saved as HTML** (#34), under `renderedFields` of each issue in `issues.json`.
  Jira's own format (ADF) stays in `fields`, because the restore needs it. `INCLUDE_RENDERED_HTML=false` leaves the
  HTML out.
- `issues.json` says for each attachment which file on disk it is (`local_filename`).

### Fixed
- **Files whose names a disk refuses were missing from the backup** (#35): names with a tab on Windows, and very long
  names everywhere. The name on disk is now cleaned up and cut.
- **A restored file kept the cleaned-up name.** It gets its original name back, also from backups that earlier versions
  made.

---

## [1.5.2] - 2026-12-23

The backup and the restore now run in the test suite against a fake Jira, end to end. That turned up the bugs below.

**Backups made with earlier versions hold at most 20 comments and 40 history entries per issue.** Make a new backup of
every project you still can. `--validate` now tells which existing backups are affected, and `--skip-existing` no longer
keeps them.

### Fixed
- **Backup lost comments and history without a word.** Jira's `/search/jql` returns only the first 20 comments and 40
  history entries of an issue. The backup stored that and marked itself complete. The rest is now read from the issue
  itself, and worklogs are read page by page.
- **Backup said "complete" when data could not be read.** If the comments, history or worklogs of an issue can't be
  read, the manifest now says `complete: false` and lists the issue under `verification.not_read`.
- **A second restore run did not finish the job.** If an issue could not be created at first, its links, comments,
  worklogs and attachments were skipped, and the phases were recorded as complete. When a later run created the issue,
  they stayed missing. Now only finished items are recorded, so running the restore again also fills gaps that 1.5.1
  left behind.
- **Restricted comments and internal notes became public.** Comments and worklogs limited to a role or group were
  restored for everyone, and internal notes of a service project as replies to the customer. They stay restricted now;
  if the target has no such role or group, the item is reported as not restored.
- **Restore reported success after failures.** It printed `[OK] Restore complete.` and exited with 0 whatever had
  happened. It now lists what is missing and exits with 2, or with 1 if it could not start.
- **A picture inside a comment made the whole comment fail**, and one in a description cost the description its
  formatting. Jira refuses the file reference of another site. The picture is now replaced by its file name; the file
  itself is restored as an attachment.
- **Sub-tasks were recognised by their English name only**, so renamed and translated sub-task types could not be
  created.
- **An issue failed if the target has no priority or labels field on its create screen**, or if Jira's error answer
  was longer than 300 characters. Refused optional fields are now left out one by one, with a warning.
- **A second file with the same name was lost** when an upload was interrupted (pasted screenshots are often all called
  `image.png`). Files are now compared by name and size, each one once. The same applies to **Upload attachments only**.
- **A crash while saving `key_mapping.json` could duplicate every issue**: the half-written file was taken for an empty
  one. State files are now replaced in one step, and a damaged one stops the restore.
- **Restoring one backup into a second project did nothing** and reported success, because the state of the first
  restore was still in the folder. The restore now stops and says which files to move.
- **A failed user lookup was remembered as "no such user"**, and the first search hit was taken even if its address was
  a different one.
- **A lost connection ended the restore with a traceback.** It now stops with a message, and a second run goes on from
  there.

### Added
- Warnings before a restore starts: issues whose security level will be lost, and backups that lack comments.

---

## [1.5.1] - 2026-10-18

### Changed
- **README:** install from PyPI with `pip` or `pipx` (plus how to upgrade), run it with the `jira-backup` console
  command, and where `.env`, output and logs live; the docs were re-checked against the CLI and corrected.
- **CI:** pin `ruff<0.16` (0.16 changed its default rules and failed lint on unchanged code), and add a job that
  builds the sdist and wheel, runs `twine check`, installs the wheel and runs `jira-backup --help`.

Docs and CI only — no code changes.

---

## [1.5.0] - 2026-06-02

### Fixed
- **Comment bodies were corrupted on restore** — the v3 API stores comment bodies as ADF documents (dicts). The restore code concatenated the dict straight into an f-string, so restored comments read `[Originally by …]\n{'type': 'doc', 'version': 1, …}` instead of the actual text. Comments now preserve the original ADF content with the attribution prepended as its own paragraph. Found via live round-trip testing.
- **Worklog comments had the same corruption** — fixed the same way.
- **HTTP client could crash on a valid 2xx response** — a `200`/`201` with an empty or non-JSON body raised `JSONDecodeError`. Such responses now return an empty dict.
- **`202 Accepted` is now treated as success** instead of raising an error (some endpoints return it).

### Added
- **Phase 6: best-effort status restore (opt-in)** — after creating issues, optionally transition each one to its original status via `POST /issue/{key}/transitions`. Conservative by design (single direct transition only; multi-step workflows and required-field screens are left at the default and logged). Enable with `--with-statuses` (CLI) or phase `6` in the interactive prompt. Off by default because transitions fire workflow rules and notifications.
- **Offline test suite** — 34 `pytest` tests covering ADF conversion/flattening, the comment/worklog ADF-attribution fix, key mapping, phase ordering, the two-pass subtask logic, config validation, and HTTP retry/backoff/2xx handling. `pytest` is now part of the CI matrix (Python 3.10–3.13).

### Changed
- Extracted the issue creation-ordering helpers (`_issue_sort_key`, `_is_subtask`) to module level for testability; behavior is unchanged.

---

## [1.4.0] - 2026-05-27

### Added
- **Backup completeness verification** — backups now detect silent truncation. The enhanced `/search/jql` endpoint no longer returns a total, so the expected issue count is fetched from `/search/approximate-count` and compared against what was actually written. A shortfall beyond 1% logs a clear WARNING and marks the backup incomplete. Attachment counts (referenced vs downloaded) are checked the same way.
- **SHA-256 checksums in the manifest** — `manifest.json` now records a per-file checksum plus a `verification` block (expected/actual issue and attachment counts) and a top-level `complete` flag.
- **Stronger validation** — the "Validate backup integrity" menu option and the new `--validate <dir>` CLI flag now verify file presence, SHA-256 checksums, and completeness counts (previously only checked that files existed). `--validate` exits non-zero when problems are found, for use in scripts.

### Changed
- `--skip-existing` and the interactive skip prompt now treat a backup as reusable only if its manifest's `complete` flag is not False, so an incomplete backup is re-run instead of silently reused. Manifests written by older versions (no flag) are still treated as complete.

---

## [1.3.2] - 2026-05-06

### Fixed
- **Python 3.10/3.11 compatibility** ([#25](https://github.com/davidmalko87/jira-project-backup-restore/issues/25)) — `shutil.rmtree(onexc=...)` was introduced in Python 3.12, causing `TypeError` on older versions when cleaning up incomplete backups. Now uses `onerror` on Python < 3.12.
- **SSL warning spam** — when `JIRA_VERIFY_SSL=false` (e.g. behind a corporate proxy), every API call printed an `InsecureRequestWarning` to the console, making output unreadable. Warnings are now suppressed when the user explicitly disables SSL verification.

### Added
- **Worklog progress display** — `_backup_worklogs` now logs progress every 100 issues (e.g. `Worklogs: 300 / 17800 checked (42 with entries)`), matching the existing issue-fetch progress and giving feedback on long-running backups.

---

## [1.3.1] - 2026-05-02

### Fixed
- **Memory exhaustion on large projects** ([#25](https://github.com/davidmalko87/jira-project-backup-restore/issues/25)) — `_backup_issues` previously buffered every issue in memory before writing `issues.json`, which could OOM-kill the process on small hosts when backing up projects with thousands of issues (e.g. 18k+ issues on a 1 GB RAM box). Issues are now streamed page-by-page directly to disk, keeping RAM usage flat regardless of project size. Only a lightweight per-issue summary (key + attachment list) is retained in memory for the downstream worklog and attachment phases. Thanks to [@LexPS75](https://github.com/LexPS75) for the report and proposed fix.

---

## [1.3.0] - 2026-04-13

### Added
- **Export backup to CSV** — new menu option and `--export-csv` CLI flag to export issues, comments, worklogs, components, and versions to CSV files for reporting and analysis outside of Jira.
- **Inspect backup details** — new menu option showing detailed breakdown of issue types, statuses, priorities, and top assignees with visual bar charts.
- **Test Jira connection** — new menu option that runs a 3-step pre-flight check: authentication, project access, and server info.
- **Show current configuration** — new menu option to review all active settings without opening the `.env` file.
- **Post-backup summary** — after each backup completes, a summary is displayed with issue, comment, attachment, worklog, component, and version counts plus total disk size.
- **`--output-dir`** CLI flag to control the CSV export output directory.
- New `jira_tool/export.py` module with CSV export and backup statistics/analysis functions.

### Changed
- Reorganised interactive menu into three logical sections: *Backup & Restore*, *Browse & Analyze*, and *Settings & Tools* (now 10 options, up from 6).
- Backup listing now shows disk size per backup and total size across all backups.
- All menu operations now pause with "Press Enter to return to menu" before returning.
- Backup selection prompts now accept `b` to go back without selecting.
- Restore confirmation now displays which phases are selected before proceeding.
- Menu header now shows authentication method and backup directory path.

---

## [1.2.7] - 2026-03-28

### Fixed
- Add missing `jira_tool/cli.py` entry point — the `jira-backup` console script (installed via pip) was broken because `pyproject.toml` referenced `jira_tool.cli:main` but the module did not exist.
- Sync `__init__.py` version with `pyproject.toml` (was stuck at 1.2.5).
- Update interactive menu banner and README to show the correct version.

---

## [1.2.6] - 2026-03-27

### Changed
- Add author email, keywords, and `Development Status :: 5 - Production/Stable` classifier to package metadata
- Fix pyproject.toml indentation

---

## [1.2.5] - 2026-03-27

### Fixed
- Fixed deprecated `pyproject.toml` license table format — changed to SPDX string (`license = "MIT"`) and removed deprecated license classifier, resolving setuptools deprecation warnings during build.

---

## [1.2.4] - 2026-03-27

### Fixed
- `PermissionError` (WinError 5) on Windows when deleting incomplete backup folders (e.g. on Google Drive). The cleanup now clears read-only file attributes before removal and gracefully skips any folder that is still locked by another process (e.g. Google Drive sync), logging a warning instead of crashing.

---

## [1.2.3] - 2026-03-27

### Added
- Menu option **6) Cleanup incomplete backups**: lists all folders without `manifest.json`, confirms with the user, and deletes them in one step.

---

## [1.2.2] - 2026-03-27

### Added
- Automatic cleanup of incomplete backup folders (no `manifest.json`) before each backup run.
  - Per-project: incomplete folders for the target project are deleted before a new backup starts.
  - Global: all incomplete folders across all projects are removed at the start of a multi-project backup run.
- `cleanup_all_incomplete()` public method on `BackupManager` for programmatic use.

---

## [1.2.1] - 2026-03-26

### Fixed
- JQL reserved word error when project key matches a JQL keyword (e.g. `AS`).

---

## [1.2.0] - 2026-03-26

### Added
- `--skip-existing` CLI flag and interactive menu prompt to skip projects that already have a complete backup, enabling safe incremental re-runs.

---

## [1.1.0] - 2026-03-26

### Added
- Configurable `READ_TIMEOUT` setting in `.env` / `JiraConfig` so long-running API calls no longer time out on large projects.

---

## [1.0.5] - 2026-03-23

### Fixed
- Assignee, reporter, and description fields now fall back gracefully when the value is missing or the account cannot be resolved on the target instance.

---

## [1.0.4] - 2026-03-23

### Fixed
- `--dry-run` mode no longer persists progress state to disk.
- Assignee lookup falls back to `None` instead of raising when the user is not found.
- Added metadata comment to restored issues linking back to the original issue key.

---

## [1.0.3] - 2026-03-23

### Fixed
- Search/JQL pagination now uses `nextPageToken` instead of `startAt` as required by Jira REST API v3.

---

## [1.0.2] - 2026-03-23

### Fixed
- Search/JQL `expand` parameter changed from array to comma-separated string to match the REST API v3 contract.

---

## [1.0.1] - 2026-03-23

### Changed
- Migrated all backup endpoints from Jira REST API v2 to v3.

---

## [1.0.0] - 2026-03-22

### Added
- Initial release: full backup and restore of Jira projects via REST API.
- Backup of project metadata, components, versions, roles, issues (with changelog), worklogs, attachments, and agile board configuration.
- Interactive CLI menu and non-interactive `--backup` / `--restore` modes.
- `--dry-run` flag for restore preview.
- Resumable restore via `progress.json` checkpoint file.
