# Jira Project Backup & Restore

[![CI](https://github.com/davidmalko87/jira-project-backup-restore/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/davidmalko87/jira-project-backup-restore/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/jira-project-backup-restore.svg)](https://pypi.org/project/jira-project-backup-restore/)
[![PyPI downloads](https://img.shields.io/pypi/dm/jira-project-backup-restore.svg)](https://pypi.org/project/jira-project-backup-restore/)
[![Python](https://img.shields.io/pypi/pyversions/jira-project-backup-restore.svg?logo=python&logoColor=white)](https://pypi.org/project/jira-project-backup-restore/)
[![Jira Cloud](https://img.shields.io/badge/Jira-Cloud-0052CC.svg?logo=jira&logoColor=white)](https://www.atlassian.com/software/jira)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/davidmalko87/jira-project-backup-restore/blob/master/LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)
[![Round-trip](https://img.shields.io/badge/round--trip-verified-success.svg)](#-round-trip-verified)
[![Last commit](https://img.shields.io/github/last-commit/davidmalko87/jira-project-backup-restore.svg)](https://github.com/davidmalko87/jira-project-backup-restore/commits/master)
[![GitHub issues](https://img.shields.io/github/issues/davidmalko87/jira-project-backup-restore.svg)](https://github.com/davidmalko87/jira-project-backup-restore/issues)

Backup and restore individual **Jira Cloud projects** via REST API. Backups cover issues, comments, worklogs, attachments, boards, and sprints; a restore recreates issues, links, comments, worklogs, and attachments in a target project. Resumable restore, with an interactive menu and CLI mode.

---

## Why?

Jira Cloud has no built-in per-project backup/restore. The only native option was the full-instance Backup Manager, which Atlassian [deprecated in March 2026](https://developer.atlassian.com/cloud/jira/platform/changelog/). This tool fills the gap using standard REST API v3 endpoints.

---

## Features

| Feature | Description |
|---|---|
| **Full project backup** | Metadata, components, versions, roles, issues (all fields + changelog), worklogs, attachments, agile boards, sprints |
| **5-phase restore** (+ opt-in phase 6) | Issues (epics first, subtasks last), links, comments, worklogs, attachments; opt-in phase 6 restores statuses |
| **Multi-project** | Backup dozens of projects in a single run |
| **Skip existing** | `--skip-existing` skips projects that already have a complete backup from the same Jira site, with undamaged JSON files and everything in it that the current settings include. Attachments are compared by size only; `--validate` checks their content. One exception: a backup made before 1.6.0 counts although it has no HTML. The output says so; run once without the option to get the HTML |
| **Safe folders** | A backup is written into `<name>.partial` and renamed when it is done, so nothing picks up half a backup. See [Backup Folders](#backup-folders) |
| **Auto-cleanup** | Before a backup, what interrupted runs of the same project left behind is deleted; menu option 10 does that for all projects. A backup that is still running and folders that are something else are left alone |
| **Resumable restore** | Safely re-run an interrupted restore — already-processed items are skipped. An interrupted backup is not resumed: the next run deletes it and starts over |
| **Nothing twice** | If the answer to a request gets lost (timeout, `502`/`504`, dropped connection), the restore looks into Jira before it sends an issue, link, comment, worklog, or file again — also after a crash or Ctrl+C. A restore that a version before 1.6.0 has begun can still repeat one item, see [Restore Phases](#restore-phases) |
| **Memory efficient** | Issues stream directly to disk during backup — CLI `--backup` handles 18 000+ issues on a 1 GB host without OOM. Restore, CSV export, and the menu's backup summaries and **Inspect backup details** load the whole `issues.json` into memory |
| **Verified backups** | Detects silent truncation (issue count, size of every attachment, comments and history that Jira's search cut short), records SHA-256 checksums, and validates on demand |
| **Dry-run mode** | `--dry-run` shows what the next restore run would do, going by what earlier runs have done already. It writes nothing, neither to Jira nor to the backup folder, but it still reads from Jira |
| **Rate-limit aware** | Exponential backoff with `429 / Retry-After` detection |
| **CSV export** | Export backup data to CSV files for reporting, auditing, and sharing |
| **Backup inspection** | Detailed breakdown of issue types, statuses, priorities, and assignees |
| **Connection test** | Pre-flight check: authentication, project access, and server info |
| **Interactive menu** | Guided workflow with organised sections and post-operation summaries |
| **CLI mode** | `--backup` / `--restore` / `--export-csv` / `--validate` (plus `--env`, `--with-statuses`) for scripted or cron use |

---

## Quick Start

### 1. Install

**Via PyPI (recommended)** — provides the `jira-backup` command:

```bash
pip install jira-project-backup-restore
```

**Or as an isolated app with [pipx](https://pipx.pypa.io/)** — keeps its dependencies out of your global Python:

```bash
pipx install jira-project-backup-restore
```

**Upgrade:**

```bash
pip install -U jira-project-backup-restore    # pipx: pipx upgrade jira-project-backup-restore
```

**Or clone and run from source** (development):

```bash
git clone https://github.com/davidmalko87/jira-project-backup-restore.git
cd jira-project-backup-restore
pip install -r requirements.txt
python main.py --help                         # same flags as jira-backup
```

> **Where files live:** `jira-backup` reads `.env` from the folder you run it from (or the file given with `--env /abs/path/.env`), and needs that file even for `--validate` and `--export-csv`. Backups and a `jira_tool_<timestamp>.log` for every run go to `BACKUP_ROOT` (default `./backups/<site>`, so `./backups/your-domain` for `https://your-domain.atlassian.net`), which is resolved against the folder you run from, not the `.env` location — for cron, `cd` into a dedicated folder first, or pass an absolute `--env` path and set an absolute `BACKUP_ROOT` (`~` is not expanded). A clone behaves the same with `python main.py`.

### 2. Configure

In the folder you will run `jira-backup` from, create a file named `.env` with your Jira Cloud credentials (`.env.example` is not included in the PyPI package):

```ini
JIRA_URL=https://your-domain.atlassian.net
JIRA_EMAIL=you@example.com
JIRA_API_TOKEN=your-api-token
```

> Generate an API token at [id.atlassian.com/manage-api-tokens](https://id.atlassian.com/manage-api-tokens)

Optional settings are listed in the [Configuration Reference](#configuration-reference). To start from the full commented template instead:

```bash
curl -o .env https://raw.githubusercontent.com/davidmalko87/jira-project-backup-restore/master/.env.example
cp .env.example .env                          # from a clone
```

### 3. Run

**Interactive menu:**

```bash
jira-backup --help                            # list all flags
jira-backup                                   # start the interactive menu
jira-backup --env /path/to/jira-backup/.env   # same, with a .env from another folder
```

From a clone, use `python main.py` in place of `jira-backup` — the flags are identical.

```
==================================================
  Jira Backup & Restore Tool v1.6.0
==================================================
  Instance : https://your-domain.atlassian.net
  Auth     : API Token
  Backups  : ./backups/your-domain

  --- Backup & Restore ---
  1) Backup project(s)
  2) Restore project from backup

  --- Browse & Analyze ---
  3) List existing backups
  4) Validate backup integrity
  5) Upload attachments only
  6) Export backup to CSV
  7) Inspect backup details

  --- Settings & Tools ---
  8) Test Jira connection
  9) Show current configuration
  10) Cleanup incomplete backups
  0) Exit
```

**CLI — backup:**

```bash
jira-backup --backup PROJ
jira-backup --backup PROJ1,PROJ2
jira-backup --backup PROJ1,PROJ2 --skip-existing
cd /srv/jira-backup && jira-backup --backup PROJ   # cron: run from the folder that holds .env
```

Exit code 0 = every project has a complete backup or was skipped, 2 = at least one failed or is incomplete, 1 = the backup could not start (`.env` is missing or has a mistake that the message names, no project key, or `BACKUP_ROOT` can't be written). A project that fails does not stop the others, and the last lines of the output name it.

**CLI — restore:**

```bash
jira-backup --restore backups/your-domain/PROJ_20260322_143000 --target NEWPROJ
jira-backup --restore backups/your-domain/PROJ_20260322_143000 --target NEWPROJ --dry-run         # preview, no writes
jira-backup --restore backups/your-domain/PROJ_20260322_143000 --target NEWPROJ --with-statuses   # also run phase 6
```

Exit codes:

- **0** = everything was restored. If Jira refused a field of an issue, for example labels that the target project doesn't have on its create screen, or to look up a person, the last lines of the run that created the issues say how many lack it, and their metadata comments have the value.
- **2** = something is missing. The last lines of the output say how much and the lines above say why. The same command tries again what another run can still restore, and skips finished items. A status that is more than one step away stays missing in every run, so with `--with-statuses` the exit code can stay 2. What the backup itself lacks is listed separately, because no further run can bring it back. Issues of an earlier run that somebody has deleted in the target since are named, but not created again.
- **1** = the restore could not start or go on, and the message says why: no backup in that folder, a damaged file, a target project that can't be opened, a folder that was already restored into another project or site, one whose restored issues have all been deleted since, one that another run is using, or one that can't be written.

**CLI — export to CSV:**

```bash
jira-backup --export-csv backups/your-domain/PROJ_20260322_143000                          # writes <backup>/csv_export/
jira-backup --export-csv backups/your-domain/PROJ_20260322_143000 --output-dir /tmp/report
```

There are always five files: `issues.csv`, `comments.csv`, `worklogs.csv`, `components.csv`, and `versions.csv`. One without data has only its header.

Exit code 1 = the export failed, and the message says why. If the folder is no backup or one of its files is damaged, nothing was written. If a CSV file can't be written, for example because Excel has it open, the others may be new already. The columns **Story Points** and **Epic Link** come from custom fields, whose ids differ from site to site. The export finds them by name if the backup has it (in the history of an issue, or in the settings of a board), and otherwise uses the most common ids if they hold such values.

**CLI — validate a backup** (exit code 0 = OK, 1 = backup folder, `manifest.json` or a valid `.env` missing, 2 = problems found, which the output names; for scripts/cron):

```bash
jira-backup --validate backups/your-domain/PROJ_20260322_143000
```

`--backup`, `--restore`, `--export-csv`, and `--validate` can't be combined, and an option that the chosen one would ignore is refused, `--backup` with `--dry-run` for example. Then the output shows the usage, nothing is done, and the exit code is 2.

---

## What Gets Backed Up

| File | Contents |
|---|---|
| `project_meta.json` | Project config — name, lead, category |
| `components.json` | All project components |
| `versions.json` | All fix versions |
| `roles.json` | Project role names and their API URLs (no member lists) |
| `issues.json` | All issues — every field, changelog history. The text of descriptions and comments is there twice: in Jira's own format (ADF) under `fields`, which the restore needs, and as HTML under `renderedFields` (`renderedFields.description`, `renderedFields.comment.comments[].body`). Each attachment entry also carries `local_filename`, the name that the file gets in `attachments/<KEY>/` when it is downloaded |
| `worklogs/worklogs.json` | Time tracking entries of the issues that have any. Their comments are ADF only, Jira offers no HTML for them |
| `attachments/<KEY>/` | Binary attachment files, streamed to disk, named `<id>_<sanitized filename>` |
| `boards.json` | Agile board list |
| `board_<id>_config.json` | Board columns and swimlanes |
| `board_<id>_sprints.json` | Sprint history |
| `manifest.json` | Project and site, file index, SHA-256 checksums, which data the settings included (`options`), completeness counts, what could not be read or downloaded (`not_read`, `attachments_failed`), and a `complete` flag |

---

## Backup Folders

Each backup is a folder in `BACKUP_ROOT`, called `<KEY>_<date>_<time>` unless `BACKUP_FOLDER_NAME` says otherwise. While it is being written it is called `<name>.partial`. A lock file in it (`backup.lock`) tells other runs to stay away, so two runs can share a `BACKUP_ROOT` (versions before 1.6.0 don't know the lock).

**One folder per project:** with `BACKUP_FOLDER_NAME={KEY}` the folder is just `PROJ`, and a new backup replaces the previous one:

- A complete backup is only replaced by a complete one. An incomplete one stays next to it in `PROJ.partial`, and the exit code is 2. If `PROJ` itself is incomplete, a newer incomplete backup takes its place unless it has much less in it. The next run moves the incomplete one to `PROJ.previous_<date>_<time>`, and deletes it as soon as a newer backup is finished that doesn't have much less in it.
- The previous folder is deleted last, with everything in it, also a CSV export.
- It is kept as `PROJ.previous_<date>_<time>` if a restore was started from it, or if the new backup has much less in it: more than 10 % fewer issues, or no attachments, worklogs, boards, history, or HTML at all although the previous one has some. That happens if a setting leaves them out, if a feature was switched off in Jira, or if the account may no longer see everything. The output names the folder.
- To go on with a restore after that, use the `previous` folder. `--restore PROJ` (or `PROJ.partial`) stops with a message as long as the issues of the earlier restore are in the target project, because it would create them all a second time.
- A run that is killed right before it deletes the previous folder leaves it as `PROJ.previous_<date>_<time>` as well. Each later run names such a folder, but only you can delete it.
- While a restore or "Upload attachments only" is reading from `PROJ`, the folder stays. The new backup waits in `PROJ.partial`, the exit code is 2, and the next backup run puts it in place.
- A folder `PROJ` that is something else, a link to another folder, or a backup from another Jira site, is never replaced. The backup of that project fails with a message.

**Backups from versions before 1.6.0** are in `./backups` if you never set `BACKUP_ROOT`. They stay there: the menu lists those of the current site with their full path, and `--skip-existing` counts them.

The `manifest.json` right in the folder of a site (`./backups/your-domain`) is only a note. Please leave it there: versions before 1.6.0 delete every folder in `./backups` that has no such file, with all backups in it.

---

## Restore Phases

Each phase is resumable via `restore_progress.json`. Phases can be picked individually in the interactive menu; the CLI runs phases 1–5, plus phase 6 with `--with-statuses`:

| Phase | What happens | Endpoint |
|---|---|---|
| 1 | Create issues — epics first, then regular, then subtasks | `POST /rest/api/3/issue` |
| 2 | Restore issue links (outward only, so that each comes once) | `POST /rest/api/3/issueLink` |
| 3 | Add comments — original author and date prepended as text, role/group restrictions and internal notes kept | `POST /rest/api/3/issue/{key}/comment` |
| 4 | Add worklogs — original author prepended as text, role/group restrictions kept | `POST /rest/api/3/issue/{key}/worklog` |
| 5 | Upload attachments — skips files that are already there (same name and size, also under the cleaned-up name that versions before 1.6.0 gave them) | `POST /rest/api/3/issue/{key}/attachments` |
| 6 | **Restore statuses** (opt-in, best-effort) — single workflow transition to the original status; one that is further away is left as it is and counts as not restored | `POST /rest/api/3/issue/{key}/transitions` |

Phases 1–5 run by default. Phase 6 is **opt-in** (it fires workflow rules and notifications): enable it with `--with-statuses` on the CLI, or by entering `1-6` in the interactive phase prompt (entering `6` alone runs only phase 6).

Restore state is saved inside the backup directory: `key_mapping.json` (old→new issue keys), `restore_progress.json` (the target, the finished items, and those that Jira may have created or not), and `user_cache.json`. So the folder must be writable. The state belongs to one project on one site, and the restore refuses to use it for another one, also in a dry run. To restore the same backup into another project or site, for example after a rehearsal in a sandbox, move `key_mapping.json` and `restore_progress.json` out of the folder first. `user_cache.json` belongs to them and is not used without them. Do the same to start over after all restored issues were deleted.

If the connection is lost, the run stops, and the same command goes on from there. It also stops after five items in a row for which Jira gave no usable answer, for example because the sign-in has expired. A restore that was begun with a version before 1.6.0 can be continued as well, but if it was cut off in the middle of a request, that one issue, comment or worklog can come twice: those versions kept no record of what they were sending.

**What a restore recreates:** the target project must already exist. Each new issue gets its summary, issue type, description, labels, priority, reporter/assignee (when the email exists in the target; if Jira can't say so at the moment, the issue waits for the next run; if it refuses the search, the issue comes without them and the last lines count it), components and fix versions (matched by name, so they must already exist in the target project), and — for sub-tasks only — its parent. Custom fields, due dates, sprint membership, the parent epic of stories/tasks/bugs, and boards and sprints (backup-only) are not restored as fields. Every new issue also gets a `--- Backup Metadata ---` comment that records its original key, status, people, labels, dates, due date, sprint, and parent (such as the epic, with its new key) as text. In a service project it is an internal note, which customers don't see. If Jira refuses that comment, the issue counts as not completely restored, and the next run adds it. Links to issues outside the backup are skipped. Issue security levels are not restored either: a warning says how many issues had one before the first issue is created, and the metadata comment names the level. Attachments get their original names back, also those that are stored under a cleaned-up name because Windows doesn't allow every character. Only half an emoji in a name, which can't be sent, becomes `_`.

---

## ✅ Round-trip Verified

The backup→restore round-trip has been **proven end-to-end against a live Jira Cloud site**, last with version 1.6.0 on 26 December 2026: a project with 114 issues, 109 comments, 30 worklogs and 17 attachments was backed up, restored into a fresh project, and both the backup and the new project were compared with the original via the API, with a script that uses no code of the tool. **Everything in the backup matched, and so did issue count, types, priorities, statuses, sub-task parents, ADF bodies, labels, links (no duplicates), all comments in their order (restricted ones stayed restricted), worklogs, and attachment bytes (SHA-256)**. A restore whose process was killed 14 times on the way and started again ended with the same result. A backup is only proven once it has been restored end-to-end and verified; structural checks alone are necessary but not sufficient.

---

## Known Limitations

These are Jira Cloud REST API constraints — not tool limitations:

| Data | Status | Notes |
|---|---|---|
| Timestamps (created/updated) | Not restorable | Cloud API blocks setting these fields |
| Changelog / history | Backup only | No write endpoint exists |
| Comment author | Text attribution | `[Originally by Name on Date]` prepended; original ADF body preserved |
| Worklog author | Text attribution | `[Originally logged by Name]` prepended; original ADF comment preserved |
| Reporter / Assignee | Conditional | Restored only if the user's email exists in the target instance |
| Pictures and files inside a text | Replaced by their name | Jira accepts the reference only on the original site; elsewhere the text says `[attached file: name.png]`, and the file itself is an attachment of the issue |
| Issue status | Best-effort (opt-in) | Phase 6 restores it via a single workflow transition; statuses needing a multi-step path or a required-field screen stay at the project default, and the last lines count them |
| Issue keys (e.g. `KEY-123`) | Reassigned | Cloud assigns new keys; old→new mapping is saved |
| Manual order in the backlog | Not restored | Issues are listed in the order in which they are created |

And one of the tool itself: each attachment is held in memory twice while it is uploaded. On a small host a very large file can fail with `MemoryError`. The other files are uploaded, the exit code is 2, and the file can be added by running the same restore on a machine with more memory.

---

## Project Structure

```
jira-project-backup-restore/
├── main.py                   # Source-checkout shim — same CLI as jira-backup
├── pyproject.toml            # Package metadata + jira-backup console script
├── .env.example              # Configuration template (not in the PyPI package)
├── requirements.txt          # Python dependencies
├── CHANGELOG.md
├── CONTRIBUTING.md
├── LICENSE
├── .github/                  # CI, PyPI publish workflow, issue/PR templates
│
├── jira_tool/
│   ├── __init__.py           # Package version (__version__)
│   ├── config.py             # .env loader and validation
│   ├── auth.py               # Session builder (API token / cookie auth)
│   ├── api_client.py         # HTTP client with retry and rate-limit handling
│   ├── backup.py             # BackupManager — orchestrates full project backup
│   ├── folders.py            # Backup folders — names, lock, lookup, cleanup
│   ├── restore.py            # RestoreManager — 5-phase restore + opt-in phase 6
│   ├── export.py             # CSV export and backup statistics
│   ├── attachments.py        # Standalone attachment uploader
│   ├── adf.py                # Atlassian Document Format helpers
│   ├── progress.py           # Resumability tracker
│   ├── utils.py              # Logging, JSON I/O, utilities
│   ├── cli.py                # argparse flags + jira-backup console-script entry point
│   └── menu.py               # Interactive CLI menu
│
├── tests/                    # pytest suite
│
└── backups/                  # Relative to the current folder (gitignored)
    └── your-domain/          # Default BACKUP_ROOT: one folder per Jira site
        ├── jira_tool_20260322_143000.log   # One log file per run
        ├── manifest.json     # Only a note, see Backup Folders
        └── PROJ_20260322_143000/
            ├── manifest.json     # Completion marker + file index
            ├── issues.json
            ├── attachments/
            ├── key_mapping.json       # Written by restore: old → new issue keys
            ├── restore_progress.json  # Written by restore: target, finished and open items
            ├── user_cache.json        # Written by restore: email → account ID lookups
            └── ...
```

---

## Configuration Reference

All settings live in `.env` (see [Configure](#2-configure)). Variables already exported in your shell take precedence over the values in `.env`, but the file itself must still exist. Save it as UTF-8. A setting that is left blank has its default, one that makes no sense stops the program with a message. Only `BACKUP_ROOT` is used as it stands: `{SITE}` is replaced in it, and any other `{WORD}` becomes a part of the folder name, with a warning.

| Variable | Required | Default | Description |
|---|---|---|---|
| `JIRA_URL` | Yes | — | Jira Cloud base URL, starting with `https://`. With an API token that has scopes it is `https://api.atlassian.com/ex/jira/<cloudId>`. Without the scopes for Jira Software a backup has no boards or sprints: the output says so, and it still counts as complete. A user name or password in it is not used |
| `JIRA_EMAIL` | Yes* | — | Account email for API token auth |
| `JIRA_API_TOKEN` | Yes* | — | API token — [generate here](https://id.atlassian.com/manage-api-tokens) |
| `JIRA_COOKIE_HEADER` | Alt* | — | Full `Cookie:` header value for SSO auth, in one line |
| `JIRA_VERIFY_SSL` | No | `true` | Set `false` to skip SSL verification |
| `BACKUP_ROOT` | No | `./backups/{SITE}` | Directory for backups and run logs; a relative path is resolved against the current folder (`~` is not expanded). `{SITE}` is the host of `JIRA_URL` without `.atlassian.net`; for any other address it is the host and port. That is `api.atlassian.com` for every site whose API token has scopes, so give each of them a `BACKUP_ROOT` of its own |
| `BACKUP_FOLDER_NAME` | No | `{KEY}_{DATE}_{TIME}` | Name of the folder of each backup. `{KEY}` is the project key and is required, `{DATE}` is YYYYMMDD, `{TIME}` is HHMMSS. See [Backup Folders](#backup-folders) |
| `PAGE_SIZE` | No | `100` | Issues per API page (max 100) |
| `MAX_RETRIES` | No | `3` | Max attempts per request, including the first (1 or more) |
| `READ_TIMEOUT` | No | `30` | HTTP read timeout in seconds for API calls; `0` = no timeout. Attachment downloads use a fixed 600 s read timeout, uploads 600 s for the answer and more for large files |
| `API_DELAY` | No | `0.2` | Seconds to wait between API calls |
| `CHUNK_SIZE` | No | `8192` | Bytes per chunk when streaming attachment downloads |
| `INCLUDE_ATTACHMENTS` | No | `true` | Download attachment binary files |
| `INCLUDE_CHANGELOG` | No | `true` | Include field change history in issues |
| `INCLUDE_WORKLOGS` | No | `true` | Include time tracking entries |
| `INCLUDE_RENDERED_HTML` | No | `true` | Fetch an HTML rendering of description/comment bodies into each issue's `renderedFields` (the raw ADF stays in `fields` for restore) |
| `LEGACY_KEY_JQL_TEMPLATE` | No | — | Fallback JQL for **Upload attachments only** (menu option 5), used when `key_mapping.json` has no entry for an issue. Placeholders: `{orig_key}`, `{project_key}` — e.g. for a text field `project = {project_key} AND "Original Key" ~ "\"{orig_key}\""`, where the inner quotes ask for exactly this key (`=` works only for labels, lists, and numbers). Another placeholder is refused when an upload needs the query |

> \* Either `JIRA_EMAIL` + `JIRA_API_TOKEN` **or** `JIRA_COOKIE_HEADER` is required.

---

## Requirements

- Python **3.10+**
- [`requests`](https://pypi.org/project/requests/) >= 2.33.1
- [`python-dotenv`](https://pypi.org/project/python-dotenv/) >= 1.0

---

## Changelog

See [CHANGELOG.md](https://github.com/davidmalko87/jira-project-backup-restore/blob/master/CHANGELOG.md) for the full version history.

## Contributing

See [CONTRIBUTING.md](https://github.com/davidmalko87/jira-project-backup-restore/blob/master/CONTRIBUTING.md) for the development setup, the versioning policy, and the release steps.

## Contributors

Thanks to everyone who makes this tool better with code, bug reports and ideas:

- [@scrobbleme](https://github.com/scrobbleme): 6 reports and ideas behind version 1.6.0 ([#30](https://github.com/davidmalko87/jira-project-backup-restore/issues/30) to [#35](https://github.com/davidmalko87/jira-project-backup-restore/issues/35))
- [@WhiskeyMcFumble](https://github.com/WhiskeyMcFumble): HTML export and safe file names ([#36](https://github.com/davidmalko87/jira-project-backup-restore/pull/36))
- [@LexPS75](https://github.com/LexPS75): lower memory use on large projects ([#25](https://github.com/davidmalko87/jira-project-backup-restore/issues/25))

Found a bug or have an idea? [Open an issue](https://github.com/davidmalko87/jira-project-backup-restore/issues/new/choose).

## License

[MIT](https://github.com/davidmalko87/jira-project-backup-restore/blob/master/LICENSE)
