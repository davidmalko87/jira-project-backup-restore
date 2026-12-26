# backup.py — Jira project backup manager
# Author: David Malko

"""BackupManager orchestrates full backup of Jira project(s).

Collects: project metadata, components, versions, roles, issues
(with changelog), worklogs, attachments, and agile board config.
"""

import hashlib
import logging
import os
import re
from collections.abc import Iterator
from datetime import datetime

from requests.exceptions import ReadTimeout, RequestException

from jira_tool import __version__
from jira_tool.api_client import JiraApiError, JiraClient
from jira_tool.config import JiraConfig
from jira_tool.folders import (
    LOCK_FILE,
    abandon,
    check_name,
    claim,
    delete_leftover,
    find_backups,
    find_leftovers,
    finish_renames,
    folder_name,
    kept_backups,
    mark_site_folder,
    names_of_project,
    publish,
    read_manifest,
)
from jira_tool.utils import (
    check_issues,
    iter_issues,
    load_json,
    sanitize_filename,
    save_json,
    to_json,
    utc_now_iso,
)

logger = logging.getLogger("jira_tool")

# Lengths at which search has been seen to cut an issue's lists: 20 comments,
# 20 or 40 history entries. A list of exactly that length may be cut even if
# the answer's `total` says otherwise.
# https://community.developer.atlassian.com/t/83027 (RFC-61)
# https://jira.atlassian.com/browse/JRACLOUD-96459
SEARCH_LIST_LIMITS = (20, 40)

# What Jira answers if there are no boards for this account, or no sprints on a
# board. 401 comes for an API token without the scopes of Jira Software: a login
# that is no longer valid would have ended the backup before. Any other error may
# be gone tomorrow.
NONE_HERE = (400, 401, 403, 404)

# Without these files a folder is no backup, whatever its manifest says.
REQUIRED_FILES = ("project_meta.json", "issues.json")


def _sha256(path: str) -> str:
    """Return the SHA-256 hex digest of a file, read in streaming chunks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_complete_backup(backup_dir: str, config: JiraConfig | None = None) -> bool:
    """Return True if a backup's manifest marks it complete and it is.

    Manifests written before completeness verification existed have no
    ``complete`` flag and are treated as complete for backward compatibility.

    Args:
        backup_dir: Path to backup directory.
        config: If given, the backup must also hold everything that these
            settings would include in a new one.
    """
    manifest = read_manifest(backup_dir)
    return (
        manifest is not None
        and manifest.get("complete", True) is not False
        and not _missing_required(backup_dir)
        and not _damaged_files(backup_dir, manifest)
        and count_cut_issues(backup_dir) == 0
        and not lost_attachments(backup_dir, manifest)
        and (config is None or not _left_out(manifest, backup_dir, config))
    )


def _missing_required(backup_dir: str) -> list[str]:
    """Return the files that every backup needs and this one doesn't have."""
    return [
        name for name in REQUIRED_FILES
        if not os.path.exists(os.path.join(backup_dir, name))
    ]


def _is_damaged(path: str, checksum: str | None) -> bool:
    """True if a JSON file is missing or not as it was written.

    Up to 1.3.2 there were no checksums, so there only the content can tell.
    """
    try:
        if checksum:
            return _sha256(path) != checksum
        if os.path.basename(path) == "issues.json":
            check_issues(path)
        else:
            load_json(path)
    except (OSError, ValueError, TypeError):
        return True
    return False


def _damaged_files(backup_dir: str, manifest: dict) -> list[str]:
    """Return the damaged files of a backup, apart from attachments."""
    checksums = manifest.get("checksums", {})
    return [
        name for name in manifest.get("files", [])
        # An attachment can be called something.json as well.
        if name.endswith(".json") and not name.startswith("attachments")
        and _is_damaged(_file_path(backup_dir, name), checksums.get(name))
    ]


def _options(config: JiraConfig) -> dict[str, bool]:
    """Return what the settings include in a backup, for its manifest."""
    return {
        "attachments": config.include_attachments,
        "worklogs": config.include_worklogs,
        "changelog": config.include_changelog,
        "rendered_html": config.include_rendered_html,
    }


def _left_out(manifest: dict, backup_dir: str, config: JiraConfig) -> list[str]:
    """Return what the settings ask for and a backup was made without."""
    options = manifest.get("options")
    if options is None:
        options = _guess_options(manifest, backup_dir)
    return [
        name for name, wanted in _options(config).items()
        if wanted and not options.get(name, True)
    ]


def _guess_options(manifest: dict, backup_dir: str) -> dict[str, bool]:
    """Tell from its content what a backup made before 1.6.0 includes.

    HTML is not mentioned: none of those versions saved any, and that alone is
    no reason to make all these backups again.
    """
    first = next(iter_issues(backup_dir), None)
    if first is None:
        return {}
    files = [str(name).replace("\\", "/") for name in manifest.get("files", [])]
    return {
        "attachments": (
            "attachments_expected" in manifest.get("verification", {})
            or any(name.startswith("attachments/") for name in files)
            or not any(
                (issue.get("fields") or {}).get("attachment")
                for issue in iter_issues(backup_dir)
            )
        ),
        "worklogs": "worklogs/worklogs.json" in files,
        "changelog": "changelog" in first,
    }


def is_left_out(what: str, backup_dir: str, manifest: dict | None) -> bool:
    """True if the settings left attachments or worklogs out of a backup.

    Without a manifest nobody knows, so it is False then.
    """
    if manifest is None:
        return False
    options = manifest.get("options")
    if options is None:
        options = _guess_options(manifest, backup_dir)
    return options.get(what) is False


def lost_attachments(backup_dir: str, manifest: dict | None) -> dict[str, str]:
    """Find the attachments that a backup lacks, or has only in part.

    Versions before 1.6.0 didn't compare a download with the size that Jira
    gives. So a file can be cut although the manifest says nothing about it.

    Returns:
        What is wrong with each, by issue and name on disk. Nothing if the
        settings left the attachments out.
    """
    lost: dict[str, str] = {}
    if is_left_out("attachments", backup_dir, manifest):
        return lost
    for issue in iter_issues(backup_dir):
        attachments = (issue.get("fields") or {}).get("attachment") or []
        if not attachments:
            continue
        folder = os.path.join(backup_dir, "attachments", issue["key"])
        # The id in front of the name is the same in every version.
        sizes = {
            name.split("_", 1)[0]: os.path.getsize(os.path.join(folder, name))
            for name in (os.listdir(folder) if os.path.isdir(folder) else ())
        }
        for att in attachments:
            name = f"{issue['key']} {att.get('local_filename') or _local_filename(att)}"
            size, expected = sizes.get(str(att.get("id"))), att.get("size")
            if size is None:
                lost[name] = "not in the backup"
            elif expected is not None and size != expected:
                lost[name] = f"{size} bytes instead of {expected}"
    return lost


def _local_filename(attachment: dict) -> str:
    """Return the name that an attachment gets on disk."""
    name = sanitize_filename(attachment.get("filename", "unknown"))
    return f"{attachment.get('id', '')}_{name}"


def count_cut_issues(backup_dir: str) -> int:
    """Count issues that hold fewer comments or history entries than Jira had.

    Versions before 1.5.2 saved the lists as search returned them, which is
    the first 20 comments and 40 history entries, and called it complete.
    """
    return sum(
        any(
            len(block.get(name) or []) < (block.get("total") or 0)
            for block, name in _shortened_lists(issue)
        )
        for issue in iter_issues(backup_dir)
    )


def _shortened_lists(issue: dict) -> list[tuple[dict, str]]:
    """Return the parts of an issue that search may have cut, if present."""
    fields = issue.get("fields") or {}
    return [
        (block, name)
        for block, name in (
            (fields.get("comment"), "comments"),
            (issue.get("changelog"), "histories"),
        )
        if block
    ]


def validate_backup(backup_dir: str) -> dict:
    """Validate a backup against its manifest.

    Checks file presence, SHA-256 checksums, and the recorded completeness
    counters. Returns a result dict suitable for display by the menu or CLI.
    Its ``problems`` say in words what is wrong beyond missing, changed and
    cut files, which have an entry of their own.
    """
    result: dict = {
        "manifest_found": False,
        "manifest_damaged": False,
        "problems": [],
        "notes": [],
        "left_out": [],
        "project_key": "?",
        "created_at": "?",
        "complete_flag": None,
        "files_total": 0,
        "files_present": 0,
        "missing": [],
        "checksum_total": 0,
        "checksum_ok": 0,
        "checksum_failed": [],
        "verification": {},
        "cut_issues": 0,
    }

    manifest_path = os.path.join(backup_dir, "manifest.json")
    if not os.path.exists(manifest_path):
        return result

    result["manifest_found"] = True
    manifest = read_manifest(backup_dir)
    if manifest is None:
        result["manifest_damaged"] = True
        return result
    result["problems"] = _problems(manifest, backup_dir)
    known = manifest.get("verification", {}).get("attachments_failed") or []
    lost = [
        f"{name} ({problem})"
        for name, problem in lost_attachments(backup_dir, manifest).items()
        if name not in known
    ]
    if lost:
        result["problems"].append(
            f"{len(lost)} attachment(s) are missing or damaged: {_shorten(lost)}"
        )
    if "options" not in manifest and is_left_out("attachments", backup_dir, manifest):
        result["notes"].append(
            "no attachments in this backup: left out by the settings, or not one "
            "could be downloaded"
        )
    result["left_out"] = [
        name for name, included in (manifest.get("options") or {}).items()
        if not included
    ]
    result["project_key"] = manifest.get("project_key", "?")
    result["created_at"] = manifest.get("created_at", "?")
    result["complete_flag"] = manifest.get("complete")
    result["verification"] = manifest.get("verification", {})
    result["cut_issues"] = count_cut_issues(backup_dir)

    files = manifest.get("files", [])
    checksums = manifest.get("checksums", {})
    result["files_total"] = len(files)
    result["checksum_total"] = len(checksums)

    for rel in files:
        if os.path.exists(_file_path(backup_dir, rel)):
            result["files_present"] += 1
        else:
            result["missing"].append(rel)

    for rel, expected_hash in checksums.items():
        full = _file_path(backup_dir, rel)
        if not os.path.exists(full):
            continue  # already reported as missing
        if _sha256(full) == expected_hash:
            result["checksum_ok"] += 1
        else:
            result["checksum_failed"].append(rel)

    damaged = _damaged_files(backup_dir, {
        "files": [f for f in files if f not in checksums and f not in result["missing"]],
    })
    if damaged:
        result["problems"].append(f"damaged: {_shorten(damaged)}")

    return result


def _file_path(backup_dir: str, name: str) -> str:
    """Return the path of a file that a manifest lists.

    Before 1.6.0 the names had the separator of the system that made the
    backup, so one made on Windows had no attachments anywhere else.
    """
    return os.path.join(backup_dir, *re.split(r"[\\/]", name))


def _problems(manifest: dict, backup_dir: str) -> list[str]:
    """Say what a manifest itself knows to be wrong with its backup."""
    problems = []
    listed = manifest.get("files", [])
    for name in _missing_required(backup_dir):
        if name not in listed:  # the others are reported as missing files
            problems.append(f"{name} was never saved, so this is no usable backup")
    if manifest.get("complete") is False:
        problems.append("the manifest says that the backup is incomplete")
    verification = manifest.get("verification", {})
    for what, names in (
        ("could not be read from Jira", verification.get("not_read")),
        ("could not be downloaded", verification.get("attachments_failed")),
    ):
        if names:
            problems.append(f"{what}: {_shorten(names)}")
    return problems


def _shorten(names: list[str]) -> str:
    """Join names for a message, but not more than ten."""
    more = f" and {len(names) - 10} more" if len(names) > 10 else ""
    return ", ".join(names[:10]) + more


class BackupManager:
    """Orchestrates backup of one or more Jira projects."""

    def __init__(self, client: JiraClient, config: JiraConfig) -> None:
        self.client = client
        self.config = config
        # Per-project completeness counters, reset at the start of each backup.
        self._verification: dict = {}
        # Projects without a complete backup after `backup_projects`, and why.
        self.problems: dict[str, str] = {}

    def backup_project(self, project_key: str) -> str:
        """Run full backup for a single project.

        Args:
            project_key: Jira project key (e.g. "DEV", "OPS").

        Returns:
            Path to the backup directory. Its manifest says whether the backup
            is complete.
        """
        return self._backup(project_key)[0]

    def _backup(self, project_key: str) -> tuple[str, bool]:
        """Back up one project.

        Returns:
            Path to the backup directory, and True if the backup is complete
            and has its final name.
        """
        final_dir = os.path.join(
            self.config.backup_root,
            folder_name(
                self.config.backup_folder_name, project_key, datetime.now(),
            ),
        )
        check_name(final_dir, project_key, self.config.jira_url)
        mark_site_folder(self.config)
        self._clean_up(names_of_project(self.config, project_key))
        # Again, because an interrupted backup may have got the name just now.
        check_name(final_dir, project_key, self.config.jira_url)
        lock = claim(final_dir)
        try:
            logger.info("=" * 55)
            logger.info("  Backup: %s", project_key)
            logger.info("  Source: %s", self.config.jira_url)
            logger.info("  Output: %s", final_dir)
            for folder in kept_backups(final_dir):
                logger.info(
                    "  Earlier backup, delete it if you don't need it: %s", folder,
                )
            left_out = [
                name for name, on in _options(self.config).items() if not on
            ]
            if left_out:
                logger.info("  Left out by settings: %s", ", ".join(left_out))
            logger.info("=" * 55)

            complete = self._save_project(project_key, lock.folder)
        except BaseException:
            abandon(lock)
            raise
        try:
            out_dir = publish(lock)
        except OSError as exc:
            logger.error(
                "[X] The backup is done but could not be renamed, the next "
                "run tries that again: %s", exc,
            )
            out_dir = lock.folder
        finally:
            lock.release()

        if complete and out_dir == final_dir:
            logger.info("[OK] Backup complete -> %s", out_dir)
            return out_dir, True
        logger.warning(
            "[!] Backup %s -> %s",
            "complete" if complete else "INCOMPLETE", out_dir,
        )
        if out_dir != final_dir and os.path.isdir(final_dir):
            logger.warning("    %s is left as it was.", final_dir)
        return out_dir, False

    def _save_project(self, project_key: str, out_dir: str) -> bool:
        """Write all files of a backup; return whether nothing is missing."""
        self._verification = {}
        expected_issues = self._get_issue_count(project_key)

        self._backup_metadata(project_key, out_dir)
        issues = self._backup_issues(project_key, out_dir, expected_issues)

        if issues:
            if self.config.include_worklogs:
                self._backup_worklogs(project_key, issues, out_dir)
            if self.config.include_attachments:
                self._backup_attachments(issues, out_dir)

        self._backup_boards(project_key, out_dir)
        return self._write_manifest(out_dir, project_key)

    def backup_projects(
        self,
        project_keys: list[str],
        skip_existing: bool = False,
    ) -> list[str]:
        """Backup one or more projects, one after the other.

        A project that fails does not stop the others. `problems` names it
        afterwards, and also each one whose backup is not complete.

        Args:
            project_keys: List of project keys to backup.
            skip_existing: If True, skip projects that already have a
                complete backup, see ``_find_existing_backup``.

        Returns:
            List of backup directory paths.
        """
        self.problems = {}
        results: list[str] = []
        for i, key in enumerate(project_keys, 1):
            if len(project_keys) > 1:
                logger.info(
                    "\n>>> Project %d/%d: %s",
                    i, len(project_keys), key,
                )
            try:
                existing = self._find_existing_backup(key) if skip_existing else None
                if existing:
                    logger.info(
                        "[SKIP] %s - backup exists: %s%s",
                        key, existing, self._say_if_without_html(existing),
                    )
                    results.append(existing)
                    continue
                path, is_good = self._backup(key)
                results.append(path)
                if not is_good:
                    self.problems[key] = f"not complete, see {path}"
            except Exception as exc:
                # Whatever it is, the other projects still need their backup.
                logger.error("[X] Backup failed for %s: %s", key, exc)
                logger.debug("Details:", exc_info=True)
                self.problems[key] = str(exc)

        if self.problems and len(project_keys) > 1:
            logger.warning(
                "\n[!] %d of %d project(s) without a complete backup:",
                len(self.problems), len(project_keys),
            )
            for key, problem in self.problems.items():
                logger.warning("    %s: %s", key, problem)
        return results

    def _find_existing_backup(self, project_key: str) -> str | None:
        """Return the most-recent complete backup dir for a project, or None.

        It has to be from the configured site, and include what the settings
        ask for. See ``_is_complete_backup`` for what counts as complete.
        """
        # One whose run was stopped right before the rename counts as well.
        finish_renames(
            self.config.backup_root, names_of_project(self.config, project_key),
        )
        return next(
            (
                folder for folder in find_backups(self.config, project_key)
                if _is_complete_backup(folder, self.config)
            ),
            None,
        )

    def _say_if_without_html(self, backup_dir: str) -> str:
        """Return a remark on a backup that counts although it has no HTML.

        See ``_guess_options``. Who upgrades to get the HTML has to know.
        """
        first = next(iter_issues(backup_dir), None)
        if not self.config.include_rendered_html or not first or "renderedFields" in first:
            return ""
        version = (read_manifest(backup_dir) or {}).get("tool_version", "an old version")
        return f" (made by {version}, without HTML)"

    def cleanup_all_incomplete(self) -> int:
        """Delete what interrupted backups of any project left behind.

        See ``find_leftovers`` for which folders that can be.

        Returns:
            Number of folders removed.
        """
        return self._clean_up()

    def _clean_up(self, names: re.Pattern[str] | None = None) -> int:
        """Do what `cleanup_all_incomplete` says, for folders with these names."""
        root = self.config.backup_root
        finish_renames(root, names)
        removed = 0
        for path in find_leftovers(root, names, names_of_project(self.config)):
            if delete_leftover(path):
                logger.info("[cleanup] Removed incomplete backup: %s", path)
                removed += 1
            else:
                logger.warning("[cleanup] Could not remove %s", path)
        return removed

    # ------------------------------------------------------------------
    # Internal backup steps
    # ------------------------------------------------------------------

    def _backup_metadata(
        self, project_key: str, out_dir: str,
    ) -> None:
        """Fetch project config, components, versions, roles."""
        logger.info("[+] Project metadata...")

        path = f"/rest/api/3/project/{project_key}"
        meta = self.client.get(path)
        if not meta.get("key"):
            raise JiraApiError(200, path, "the answer has no project key")
        save_json(meta, os.path.join(out_dir, "project_meta.json"))
        logger.info("    Saved project_meta.json")

        for name in ("components", "versions"):
            path = f"/rest/api/3/project/{project_key}/{name}"
            rows = self.client.get(path)
            if not isinstance(rows, list):
                raise JiraApiError(200, path, f"the answer has no list of {name}")
            save_json(rows, os.path.join(out_dir, f"{name}.json"))
            logger.info("    Saved %s.json (%d)", name, len(rows))

        roles = self.client.get(
            f"/rest/api/3/project/{project_key}/role",
        )
        save_json(roles, os.path.join(out_dir, "roles.json"))
        logger.info("    Saved roles.json")

    def _get_issue_count(self, project_key: str) -> int | None:
        """Return Jira's issue count for the project, for completeness checks.

        The enhanced ``/search/jql`` endpoint no longer returns a ``total``, so
        the count is fetched from the companion ``approximate-count`` endpoint.
        The result is approximate for large projects, so callers should treat a
        small shortfall as noise and only flag a substantial one. Returns None
        if the count cannot be determined (then only a backup without any
        issue is flagged).
        """
        try:
            data = self.client.post(
                "/rest/api/3/search/approximate-count",
                {"jql": f'project = "{project_key}"'},
            )
            count = data.get("count")
            return int(count) if count is not None else None
        except (JiraApiError, ReadTimeout, TypeError, ValueError):
            return None

    def _backup_issues(
        self, project_key: str, out_dir: str,
        expected: int | None = None,
    ) -> list[dict]:
        """Paginated fetch of all issues, streaming each page directly to disk.

        Issues are written to issues.json as they arrive rather than buffered
        in memory, which keeps RAM usage flat regardless of project size.
        Returns a lite list (key + attachment field only) so downstream
        worklog and attachment phases can iterate without loading the full
        issues.json back into memory.
        """
        logger.info("[+] Fetching issues (streaming to disk)...")

        options: dict = {}
        expand: list[str] = []
        if self.config.include_rendered_html:
            expand.append("renderedFields")
        if self.config.include_changelog:
            expand.append("changelog")
        if expand:
            options["expand"] = ",".join(expand)

        issues_path = os.path.join(out_dir, "issues.json")
        lite_issues: list[dict] = []
        keys: set[str] = set()

        with open(issues_path, "w", encoding="utf-8") as f:
            f.write("[\n")

            for batch in self._search(
                f'project = "{project_key}" ORDER BY created ASC',
                ["*all"], **options,
            ):
                for issue in batch:
                    if issue["key"] in keys:
                        # A page that comes twice may stand in for a lost one,
                        # which only the number of different issues shows.
                        continue
                    self._fetch_cut_lists(issue)
                    self._annotate_attachment_local_filenames(issue)
                    if keys:
                        f.write(",\n")
                    f.write(to_json(issue))
                    keys.add(issue["key"])

                    # Keep only fields needed for downstream phases
                    # (worklogs uses key; attachments uses key + attachment)
                    fields = issue.get("fields") or {}
                    lite_issues.append({
                        "key": issue["key"],
                        "fields": {
                            "attachment": fields.get("attachment") or [],
                        },
                        "worklogs": self._count_worklogs(fields),
                    })

                logger.info(
                    "    Issues: %d%s", len(keys),
                    "" if expected is None else f" / ~{expected}",
                )

            f.write("\n]")
            f.flush()
            os.fsync(f.fileno())

        logger.info("[+] Total issues fetched: %d", len(keys))

        self._verification["issues_expected"] = expected
        self._verification["issues_actual"] = len(keys)
        # Allow 1% slack: approximate-count jitter and issues created mid-backup
        # should not raise a false alarm, but a real truncation will.
        if expected is not None and len(keys) < expected * 0.99:
            logger.warning(
                "[!] Completeness check: wrote %d issues but Jira reports ~%d. "
                "Backup may be INCOMPLETE (possible rate-limit or pagination "
                "cut-off).",
                len(keys), expected,
            )

        return lite_issues

    def _search(
        self, jql: str, fields: list[str], **options: str,
    ) -> Iterator[list[dict]]:
        """Yield the issues that a query finds, page by page.

        Raises:
            JiraApiError: If a page can't be read or has no list of issues.
        """
        path = "/rest/api/3/search/jql"
        body: dict = {
            "jql": jql, "fields": fields, "maxResults": self.config.page_size,
            **options,
        }
        while True:
            data = self.client.post(path, body)
            if "issues" not in data:
                raise JiraApiError(200, path, "the answer has no list of issues")
            yield data["issues"]
            # A page may be short or even empty; only one without a new token
            # is the last.
            token = data.get("nextPageToken")
            if not token or token == body.get("nextPageToken"):
                return
            body = {**body, "nextPageToken": token}

    def _fetch_cut_lists(self, issue: dict) -> None:
        """Replace an issue's comments and history with the full lists.

        Search returns only the first part of each; the endpoints of the
        issue itself return everything, and the comments as HTML if search
        didn't. If one can't be read, what search returned is kept and the
        backup is marked incomplete.
        """
        for block, name in _shortened_lists(issue):
            have, counted = len(block.get(name) or []), block.get("total") or 0
            is_comments = name == "comments"
            with_html = is_comments and self.config.include_rendered_html
            if (
                have >= counted
                and have not in SEARCH_LIST_LIMITS
                and not (with_html and self._lacks_html(issue))
            ):
                continue
            path = (
                f"/rest/api/3/issue/{issue['key']}/"
                f"{'comment' if is_comments else 'changelog'}"
            )
            try:
                full = self.client.paginate(
                    path,
                    params={"expand": "renderedBody"} if with_html else None,
                    result_key="comments" if is_comments else "values",
                    check_total=True,
                )
                self._compare_with_search(issue["key"], name, len(full), have, counted)
            except (JiraApiError, ReadTimeout) as exc:
                self._record_gap(issue["key"], name, exc)
                continue
            if with_html:
                # Search puts the HTML into a second list, so do the same here.
                rendered = []
                for comment in full:
                    html = comment.pop("renderedBody", "")
                    rendered.append({**comment, "body": html})
                issue.setdefault("renderedFields", {})["comment"] = {
                    "startAt": 0, "maxResults": len(full), "total": len(full),
                    "comments": rendered,
                }
            block[name] = full
            block["maxResults"] = block["total"] = len(full)

    @staticmethod
    def _lacks_html(issue: dict) -> bool:
        """True if search returned comments, but not all of them as HTML.

        For years Jira left them in its own format there:
        https://jira.atlassian.com/browse/JRACLOUD-71136
        """
        def comments(part: str) -> list[dict]:
            block = (issue.get(part) or {}).get("comment") or {}
            return block.get("comments") or []

        rendered = [
            c for c in comments("renderedFields") if isinstance(c.get("body"), str)
        ]
        return len(rendered) < len(comments("fields"))

    @staticmethod
    def _compare_with_search(key: str, name: str, count: int, shown: int, counted: int) -> None:
        """Compare the length of an issue's whole list with what search said.

        Args:
            key: The issue.
            name: What the list has: comments, histories or worklogs.
            count: Its length.
            shown: How many of its entries search returned.
            counted: How many it has according to search.

        Raises:
            JiraApiError: If entries that search returned are not in it.
        """
        if count < shown:
            raise JiraApiError(200, key, f"only {count} {name}, search had {shown}")
        if count < counted:
            # That number may include entries which this account may not see.
            logger.warning(
                "    %s has %d %s, although search counts %d", key, count, name, counted,
            )

    @staticmethod
    def _count_worklogs(fields: dict) -> tuple[int, int] | None:
        """Tell from an issue's own fields how many worklogs it has.

        Returns:
            How many search shows and how many it counts, or None if it doesn't
            say. It leaves the worklogs out if the project hides that field:
            see "Unable to view worklog information of a Jira project issue via
            API" on support.atlassian.com.
        """
        block = fields.get("worklog")
        if block is None:
            return None
        return len(block.get("worklogs") or []), block.get("total") or 0

    def _record_gap(self, key: str, what: str, exc: Exception) -> None:
        """Note data that could not be read, so the manifest can say so."""
        logger.warning("    Could not read the %s of %s: %s", what, key, exc)
        self._verification.setdefault("not_read", []).append(f"{key} {what}")

    @staticmethod
    def _annotate_attachment_local_filenames(issue: dict) -> None:
        """Record the name on disk that each attachment gets if it is downloaded.

        That name is cleaned up for Windows, with the attachment id in front.
        This entry tells a reader of issues.json which file it is. The restore
        doesn't need it: it finds the original name by the id.
        """
        attachments = (issue.get("fields") or {}).get("attachment") or []
        for att in attachments:
            att["local_filename"] = _local_filename(att)

    def _backup_worklogs(
        self, project_key: str, issues: list[dict], out_dir: str,
    ) -> None:
        """Fetch the worklogs of the issues that have any."""
        logger.info("[+] Fetching worklogs...")

        worklog_dir = os.path.join(out_dir, "worklogs")
        os.makedirs(worklog_dir, exist_ok=True)

        all_worklogs: dict[str, list] = {}
        keys: list[str] = []
        if self._is_time_tracking_off():
            logger.info(
                "    Time tracking is switched off in Jira, so there are no "
                "worklogs to read.",
            )
        else:
            keys = self._keys_to_ask_for_worklogs(project_key, issues)

        counts = {issue["key"]: issue["worklogs"] or (0, 0) for issue in issues}
        for i, key in enumerate(keys, 1):
            try:
                logs = self.client.paginate(
                    f"/rest/api/3/issue/{key}/worklog",
                    result_key="worklogs", check_total=True,
                )
                if logs:
                    all_worklogs[key] = logs
                self._compare_with_search(key, "worklogs", len(logs), *counts[key])
            except (JiraApiError, ReadTimeout) as exc:
                self._record_gap(key, "worklogs", exc)

            if i % 100 == 0 or i == len(keys):
                logger.info(
                    "    Worklogs: %d / %d checked (%d with entries)",
                    i, len(keys), len(all_worklogs),
                )

        save_json(
            all_worklogs,
            os.path.join(worklog_dir, "worklogs.json"),
        )
        logger.info(
            "    Worklogs saved for %d issues", len(all_worklogs),
        )

    def _is_time_tracking_off(self) -> bool:
        """True if Jira says so. Then the worklog endpoint answers with 404."""
        try:
            settings = self.client.get("/rest/api/3/configuration")
        except (JiraApiError, ReadTimeout):
            return False
        return settings.get("timeTrackingEnabled") is False

    def _keys_to_ask_for_worklogs(
        self, project_key: str, issues: list[dict],
    ) -> list[str]:
        """Return the issues whose worklogs have to be read one by one.

        One search finds the issues with worklogs. Its index has been wrong
        before (https://community.developer.atlassian.com/t/102607), so it is
        compared with what the issues themselves say, and an issue that says
        nothing is asked in any case.
        """
        try:
            found = {
                issue.get("key")
                for page in self._search(
                    f'project = "{project_key}" AND worklogDate is not EMPTY',
                    ["key"],
                )
                for issue in page
            }
            missed = sum(
                any(issue["worklogs"] or ()) and issue["key"] not in found
                for issue in issues
            )
            if not missed:
                return [
                    issue["key"] for issue in issues
                    if issue["key"] in found or issue["worklogs"] is None
                ]
            problem = f"it misses {missed} issue(s) that have some"
        except (JiraApiError, ReadTimeout) as exc:
            problem = str(exc)
        logger.warning(
            "    The search for worklogs is no use here, asking every issue: %s",
            problem,
        )
        return [issue["key"] for issue in issues]

    def _backup_attachments(
        self, issues: list[dict], out_dir: str,
    ) -> None:
        """Download attachment files for each issue."""
        logger.info("[+] Downloading attachments...")

        att_dir = os.path.join(out_dir, "attachments")
        total_ok = 0
        failed: list[str] = []

        for issue in issues:
            key = issue["key"]
            attachments = (
                (issue.get("fields") or {}).get("attachment") or []
            )
            if not attachments:
                continue

            issue_dir = os.path.join(att_dir, key)
            logger.info(
                "    %s: %d file(s)", key, len(attachments),
            )

            for att in attachments:
                url = att.get("content", "")
                safe_name = att.get("local_filename") or _local_filename(att)
                dest = os.path.join(issue_dir, safe_name)

                # Skip already-downloaded files (resumability)
                if os.path.exists(dest):
                    logger.debug("        Skip (exists): %s", safe_name)
                    total_ok += 1
                    continue

                logger.info("        -> %s", safe_name)
                if url and self.client.download_file(url, dest, att.get("size")):
                    total_ok += 1
                else:
                    failed.append(f"{key} {safe_name}")
                    logger.error(
                        "        [X] Failed: %s", safe_name,
                    )

        self._verification["attachments_expected"] = total_ok + len(failed)
        self._verification["attachments_actual"] = total_ok
        if failed:
            self._verification["attachments_failed"] = failed
        logger.info(
            "[+] Attachments - OK: %d, Failed: %d",
            total_ok, len(failed),
        )

    def _backup_boards(
        self, project_key: str, out_dir: str,
    ) -> None:
        """Best-effort backup of agile boards, configs, and sprints."""
        logger.info("[+] Board config (best-effort)...")

        try:
            boards = self.client.paginate(
                "/rest/agile/1.0/board",
                params={"projectKeyOrId": project_key},
                page_size=50,
            )
            save_json(boards, os.path.join(out_dir, "boards.json"))
            logger.info("    Found %d board(s)", len(boards))

            for board in boards:
                bid = board["id"]

                # Board configuration
                try:
                    cfg = self.client.get(
                        f"/rest/agile/1.0/board/{bid}/configuration",
                    )
                    save_json(
                        cfg,
                        os.path.join(out_dir, f"board_{bid}_config.json"),
                    )
                except (JiraApiError, ReadTimeout) as exc:
                    self._go_on_without(project_key, f"config of board {bid}", exc)

                # Sprints
                try:
                    sprints = self.client.paginate(
                        f"/rest/agile/1.0/board/{bid}/sprint",
                        page_size=50,
                    )
                    if sprints:
                        save_json(
                            sprints,
                            os.path.join(
                                out_dir, f"board_{bid}_sprints.json",
                            ),
                        )
                        logger.info(
                            "    Board %d: %d sprint(s)",
                            bid, len(sprints),
                        )
                except (JiraApiError, ReadTimeout) as exc:
                    self._go_on_without(project_key, f"sprints of board {bid}", exc)

        except (JiraApiError, RequestException) as exc:
            # Everything else is saved by now, so don't give that up.
            self._go_on_without(project_key, "boards", exc)

    def _go_on_without(self, project_key: str, what: str, exc: Exception) -> None:
        """Note boards, or a part of one, that Jira didn't give."""
        if isinstance(exc, JiraApiError) and exc.status_code in NONE_HERE:
            # 400 for the sprints of a kanban board, which has none, is normal.
            is_normal = exc.status_code == 400 and what != "boards"
            logger.log(
                logging.DEBUG if is_normal else logging.WARNING,
                "    There are no %s: %s", what, exc,
            )
        else:
            self._record_gap(project_key, what, exc)

    def _write_manifest(
        self, out_dir: str, project_key: str,
    ) -> bool:
        """Write manifest.json with file index, sha256 checksums, and a
        completeness verification block.

        Returns:
            True if the backup is complete.
        """
        files: list[str] = []
        checksums: dict[str, str] = {}

        for root, _, names in os.walk(out_dir):
            for fname in names:
                if fname in ("manifest.json", LOCK_FILE):
                    continue
                full = os.path.join(root, fname)
                # The same on every system, so that the backup can move.
                rel = os.path.relpath(full, out_dir).replace(os.sep, "/")
                files.append(rel)
                try:
                    checksums[rel] = _sha256(full)
                except OSError as exc:
                    # A virus scanner lets nobody open a file that it takes away.
                    self._record_gap(project_key, f"file {rel}", exc)

        verification = dict(self._verification)
        # A virus scanner can take a file away some seconds after its download.
        failed = verification.get("attachments_failed", [])
        gone = [
            name for name in lost_attachments(out_dir, {"options": _options(self.config)})
            if name not in failed
        ]
        if gone:
            logger.error("[X] Not there any more, or changed: %s", _shorten(gone))
            verification["attachments_failed"] = failed + gone
            verification["attachments_actual"] -= len(gone)
        complete = (
            self._is_backup_complete(verification)
            and not _missing_required(out_dir)
        )

        manifest = {
            "project_key": project_key,
            "source_url": self.config.jira_url,
            "created_at": utc_now_iso(),
            "tool_version": __version__,
            "complete": complete,
            "options": _options(self.config),
            "verification": verification,
            "checksums": checksums,
            "files": files,
        }

        save_json(manifest, os.path.join(out_dir, "manifest.json"))
        logger.info(
            "[+] Manifest: %d files, complete=%s", len(files), complete,
        )
        if not complete:
            logger.warning(
                "[!] Backup marked INCOMPLETE - see verification block in "
                "manifest.json and re-run the backup.",
            )
        return complete

    @staticmethod
    def _is_backup_complete(verification: dict) -> bool:
        """Decide the completeness flag from the verification counters."""
        if verification.get("not_read") or verification.get("attachments_failed"):
            return False

        issues_expected = verification.get("issues_expected")
        issues_actual = verification.get("issues_actual", 0)
        if issues_expected is None:
            # Nothing found and nothing to compare that with proves nothing.
            return issues_actual > 0
        return issues_actual >= issues_expected * 0.99
