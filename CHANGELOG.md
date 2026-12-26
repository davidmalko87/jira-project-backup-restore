# Changelog

All notable changes to this project will be documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.6.0] - 2026-12-26

HTML text and safe file names, contributed by WhiskeyMcFumble (#36), and a backup that can be trusted when nobody is
watching: it has exit codes, checks what it downloads, and never touches a folder that something else may need. The
restore creates nothing twice and never writes into the wrong project.

**Please check after the upgrade:** `--backup` in a cron job or script now ends with an error code if a backup failed or
is incomplete, and options that don't go together are refused. If you never set `BACKUP_ROOT`, new backups and logs go
to `./backups/<site>`. And run `--validate` on the backups you keep: it now finds attachments that earlier versions
saved only in part.

### Added
- **Descriptions and comments are also saved as HTML** (#34), under `renderedFields` of each issue in `issues.json`.
  Jira's own format (ADF) stays in `fields`, because the restore needs it. `INCLUDE_RENDERED_HTML=false` leaves the
  HTML out. Worklog comments are ADF only, Jira has no HTML for them.
- `issues.json` says for each attachment what its file on disk is called (`local_filename`).
- **`BACKUP_FOLDER_NAME`** (#31) sets the name of the backup folders. With `{KEY}` each project has one folder without
  a date, and a new backup replaces the previous one; only a complete one replaces a complete one. If a restore was
  started from the previous one, or the new one has much less in it, the previous one is kept as
  `<name>.previous_<date>_<time>`. While a restore reads from it, the new backup waits.
- The manifest records which data the settings included, and `--validate` says what a backup lacks and why.
- The metadata comment of a restored issue names its labels and its parent, for example the epic of a story, with the
  old and the new key. The last lines of a restore say how many issues Jira took only without one of their fields.

### Changed
- **Every Jira site has its own backup folder** (#30). `BACKUP_ROOT` can contain `{SITE}`, and the default is now
  `./backups/{SITE}`. A value without it works as before. Backups of the same site in `./backups` stay where they are,
  and the menu and `--skip-existing` still find them. The `manifest.json` in the folder of a site is only a note: earlier
  versions delete every folder in `./backups` without such a file.
- **`--backup` has exit codes:** 0 = every project has a complete backup or was skipped, 2 = at least one failed or is
  incomplete, 1 = it could not start. It used to be 0 even then. A project that fails no longer stops the others and
  no longer ends in a traceback.
- **A backup is written into `<name>.partial`** and gets its name when it is done.
- **Worklogs are found with one search** (#32) instead of a request for every issue. If that search can't be relied on,
  every issue is asked as before. If time tracking is switched off in Jira, the backup is no longer incomplete for it.
- **`--skip-existing` is stricter.** It accepts only a backup from the configured site whose JSON files are undamaged,
  and only if it includes what the settings ask for: not one that was made without attachments, for example. Backups
  from earlier versions count although they have no HTML. The output says so; run once without the option to get the
  HTML.
- **Mistakes in `.env` stop the program** with a message: a switch that is neither true nor false, a number that is
  none, a `JIRA_URL` without `https://`, or a file that isn't saved as UTF-8. Blank settings have their default. Before,
  `JIRA_VERIFY_SSL=on` or a blank `INCLUDE_ATTACHMENTS=` meant false without a word. An empty `--env` no longer means the
  `.env` in the current folder.
- **`--restore` ends with 2 if the backup itself lacks something**, and the last lines say what: attachments that could
  not be downloaded or are damaged, or comments that earlier versions left out. It was 0 and `[OK]` before. The same
  goes for a status that `--with-statuses` can't reach in one step.
- **`--dry-run` shows what the next real run would do.** It goes by what earlier runs have done, refuses a wrong target
  like the real run, and says at the end that nothing was written. It used to show every issue as new.
- A target project that can't be opened ends `--restore` with 1 at once, instead of an error for every issue.
- **Options that don't go together are refused** with exit code 2: two actions at once, or an option that the chosen
  action would ignore. `--backup PROJ --dry-run` made a real backup.
- **`--export-csv` ends with 1** if the folder is no backup or has a damaged file. It used to write an empty report and
  say it was complete. It always writes all five files now, so nothing of another backup stays in a folder that is used
  again. The columns Story Points and Epic Link are now filled on more sites: the ids of these fields are looked up by
  name in the backup. The metadata comment of a restored issue uses the same ids.
- **Messages are plain ASCII.** Redirected output on Windows was garbled, or ended the program. A script that looks for
  `Done — Created` has to look for `Done - Created` now.
- `requests` 2.33.1 or newer is required.

### Fixed
- **A restore could create issues, comments, worklogs and attachments twice.** After a timeout or a `502`/`504` it sent
  the request again, although Jira may have carried it out. It now looks into Jira first. What can't be cleared up
  counts as not restored, and the next run begins with it. The same goes for a crash or Ctrl+C in the middle. If you
  continue a restore that an earlier version began and that was cut off in the middle of a request, that one item can
  still come twice, because the earlier version kept no record of it.
- **A restore into another site did nothing and said OK, or wrote into unrelated issues**, if the folder had been
  restored before, for example into a sandbox. The state in the folder now names the project and the site, and anything
  else is refused with exit code 1. State from earlier versions is compared with the target first.
- **After the restored issues had been deleted, the same command created nothing and said OK.** If none is left, it now
  stops with exit code 1 and says how to start over. If some are gone, it names them and ends with 2.
- **In a service project the metadata comment was a reply to the customer**, with the status, the priority and the
  assignee in it. It is an internal note now.
- **Issues lost their reporter and assignee** if the user search failed at that moment, or if the folder had been
  restored into another site before. Such an issue now waits for the next run, and people are looked up again for
  another site. If Jira refuses the search, the last lines say how many issues have no reporter or assignee.
- **A metadata comment that could not be posted stayed missing.** It is now reported, and the next run adds it.
- **A backup folder that can't be written** made every restore run create one more issue and end in a traceback. Now
  nothing is created.
- **A connection that was lost during the uploads** was tried again for every single file. The restore stops, and a file
  that a proxy doesn't let through costs only itself. An upload that never got an answer kept the restore waiting for
  ever. After ten minutes, or longer for a large file, it now looks whether the file has arrived.
- **"Upload attachments only"** ignored the target project if the folder held the state of an earlier restore, and used
  the old one. It also uploaded all files of an issue again if that issue could not be read. Its last line now counts the
  files for which it found no issue, and a `LEGACY_KEY_JQL_TEMPLATE` with other placeholders than its own is refused with
  a message instead of a traceback.
- **Two restores from the same folder at once** created everything twice. The second one is refused, and so is "Upload
  attachments only" during a restore.
- **`yes` at "Dry run?" in the menu started the real restore**, because only `y` counted. All yes/no questions now take
  `y`, `yes`, `n`, `no` and Enter, and ask again for anything else.
- **The menu took `0` for the last backup in the list** and `-1` for the one before. Phases like `1-5` or `1 2 3` ran
  nothing and said OK; now they work.
- **Logins and private links ended up in output that others may see:** signed links to attachments in the log file, a
  password in `JIRA_URL` in the log file and in every manifest, and the session cookie on the console if
  `JIRA_COOKIE_HEADER` had a blank in front or a line break. If you had a password in `JIRA_URL`, change it: the
  manifests of earlier backups still hold it.
- A damaged `issues.json` ended the restore, the CSV export and the menu in a traceback. `--validate` now names damaged
  files, also in backups from 1.3.2 and before, which have no checksums.
- **Files whose names a disk refuses were missing from the backup** (#35): names with a tab on Windows, and very long
  names everywhere. The name on disk is now cleaned up and cut.
- **A restored file kept the cleaned-up name.** It gets its original name back, also from backups that earlier versions
  made.
- **A cut or wrong attachment counted as a good one** if the disk was full or something else than Jira answered the
  download. Its size is now compared with the one Jira gives, a failed download leaves no file, and the manifest names
  it. It also names a file that is gone or can't be opened when the backup ends, because a virus scanner took it for
  example.
  `--validate` and `--skip-existing` also find such files in backups that earlier versions made.
- **A sign-in or maintenance page instead of Jira's answer erased data:** comments and worklogs were saved as empty and
  the backup said complete. Such a request is now repeated, and then counts as data that could not be read. The same
  goes for an answer that breaks off, for a list that ends too early, and for boards and sprints, whose errors nobody saw
  before. A restore recorded the item as restored; now it looks whether it is there, and if five items in a row get
  nothing but such pages, it stops, because the sign-in has probably expired.
- **One request without an answer in time cost the whole backup.** Now only what it asked for is missing.
- **A second run deleted the folder of a backup that was still being written**, which then said complete without
  `issues.json`. A run in progress now has a lock.
- **The cleanup deleted folders that were no backups.** It now removes only what interrupted runs left behind. A run
  does that for its own projects, menu option 10 for all.
- **Backups made with 1.3.0 or older** are now recognised by `--validate` and `--skip-existing` if comments are missing.
- A backup made on Windows can be validated on Linux and macOS.
- Only the first 50 boards of a project were saved.
- A text with half of an emoji in it, or a damaged `manifest.json`, ended in a traceback.
- The documented `LEGACY_KEY_JQL_TEMPLATE` used `=`, which Jira refuses for text fields.
- `pip install -e .` and `python -m build` failed in a clone with a `backups` folder.
- The progress line said `Issues: 100 / 0`.

---

## [1.5.2] - 2026-12-23

The backup and the restore now run in the test suite against a fake Jira, end to end. That turned up the bugs below.

**Backups made with earlier versions hold at most 20 comments and 40 history entries per issue.** Make a new backup of
every project you still can. `--validate` now tells which existing backups are affected, and `--skip-existing` no longer
keeps them.

### Fixed
- **Backup lost comments and history without a word** (#33). Jira's `/search/jql` returns only the first 20 comments and
  40 history entries of an issue. The backup stored that and marked itself complete. The rest is now read from the issue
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
