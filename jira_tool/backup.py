# backup.py — Jira project backup manager
# Author: David Malko

"""BackupManager orchestrates full backup of Jira project(s).

Collects: project metadata, components, versions, roles, issues
(with changelog), worklogs, attachments, and agile board config.
"""

import hashlib
import json
import logging
import os
import shutil
import stat
import sys
from datetime import datetime

from jira_tool import __version__
from jira_tool.api_client import JiraApiError, JiraClient
from jira_tool.config import JiraConfig
from jira_tool.utils import (
    iter_issues,
    load_json,
    save_json,
    sanitize_filename,
    utc_now_iso,
)

logger = logging.getLogger("jira_tool")

# Lengths at which search has been seen to cut an issue's lists: 20 comments,
# 20 or 40 history entries. A list of exactly that length may be cut even if
# the answer's `total` says otherwise.
# https://community.developer.atlassian.com/t/83027 (RFC-61)
# https://jira.atlassian.com/browse/JRACLOUD-96459
SEARCH_LIST_LIMITS = (20, 40)


def _force_rmtree(path: str) -> None:
    """Remove a directory tree, handling Windows read-only / permission errors."""
    def _on_error(func, p, exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_error)
    else:
        shutil.rmtree(path, onerror=_on_error)


def _sha256(path: str) -> str:
    """Return the SHA-256 hex digest of a file, read in streaming chunks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_complete_backup(backup_dir: str) -> bool:
    """Return True if a backup's manifest marks it complete and it is.

    Manifests written before completeness verification existed have no
    ``complete`` flag and are treated as complete for backward compatibility.
    """
    try:
        manifest = load_json(os.path.join(backup_dir, "manifest.json"))
    except (OSError, ValueError):
        return False
    return (
        manifest.get("complete", True) is not False
        and count_cut_issues(backup_dir) == 0
    )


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
    """
    result: dict = {
        "manifest_found": False,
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

    manifest = load_json(manifest_path)
    result["manifest_found"] = True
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
        full = os.path.join(backup_dir, rel)
        if os.path.exists(full):
            result["files_present"] += 1
        else:
            result["missing"].append(rel)

    for rel, expected_hash in checksums.items():
        full = os.path.join(backup_dir, rel)
        if not os.path.exists(full):
            continue  # already reported as missing
        if _sha256(full) == expected_hash:
            result["checksum_ok"] += 1
        else:
            result["checksum_failed"].append(rel)

    return result


class BackupManager:
    """Orchestrates backup of one or more Jira projects."""

    def __init__(self, client: JiraClient, config: JiraConfig) -> None:
        self.client = client
        self.config = config
        # Per-project completeness counters, reset at the start of each backup.
        self._verification: dict = {}

    def backup_project(self, project_key: str) -> str:
        """Run full backup for a single project.

        Args:
            project_key: Jira project key (e.g. "DEV", "OPS").

        Returns:
            Path to the backup directory.
        """
        self._cleanup_incomplete_backups(project_key)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = os.path.join(
            self.config.backup_root,
            f"{project_key}_{timestamp}",
        )
        os.makedirs(out_dir, exist_ok=True)

        logger.info("=" * 55)
        logger.info("  Backup: %s", project_key)
        logger.info("  Source: %s", self.config.jira_url)
        logger.info("  Output: %s", out_dir)
        logger.info("=" * 55)

        self._verification = {}
        expected_issues = self._get_issue_count(project_key)

        self._backup_metadata(project_key, out_dir)
        issues = self._backup_issues(project_key, out_dir, expected_issues)

        if issues:
            if self.config.include_worklogs:
                self._backup_worklogs(issues, out_dir)
            if self.config.include_attachments:
                self._backup_attachments(issues, out_dir)
                self._verification["attachments_expected"] = sum(
                    len((i.get("fields") or {}).get("attachment") or [])
                    for i in issues
                )

        self._backup_boards(project_key, out_dir)
        self._write_manifest(out_dir, project_key)

        logger.info("[OK] Backup complete -> %s", out_dir)
        return out_dir

    def backup_projects(
        self,
        project_keys: list[str],
        skip_existing: bool = False,
    ) -> list[str]:
        """Backup multiple projects sequentially.

        Args:
            project_keys: List of project keys to backup.
            skip_existing: If True, skip projects that already have a
                complete backup (manifest.json present) in backup_root.

        Returns:
            List of backup directory paths.
        """
        self.cleanup_all_incomplete()

        results: list[str] = []
        for i, key in enumerate(project_keys, 1):
            logger.info(
                "\n>>> Project %d/%d: %s",
                i, len(project_keys), key,
            )
            if skip_existing:
                existing = self._find_existing_backup(key)
                if existing:
                    logger.info(
                        "[SKIP] %s — backup exists: %s", key, existing,
                    )
                    results.append(existing)
                    continue
            try:
                path = self.backup_project(key)
                results.append(path)
            except JiraApiError as exc:
                logger.error(
                    "Backup failed for %s: %s", key, exc,
                )
        return results

    def _find_existing_backup(self, project_key: str) -> str | None:
        """Return the most-recent complete backup dir for a project, or None.

        See ``_is_complete_backup`` for what counts as complete.
        """
        root = self.config.backup_root
        prefix = f"{project_key}_"
        try:
            entries = [
                os.path.join(root, d)
                for d in os.listdir(root)
                if d.startswith(prefix)
                and os.path.isdir(os.path.join(root, d))
                and os.path.exists(os.path.join(root, d, "manifest.json"))
            ]
        except FileNotFoundError:
            return None
        newest_first = sorted(entries, key=os.path.getmtime, reverse=True)
        return next(filter(_is_complete_backup, newest_first), None)

    def _cleanup_incomplete_backups(self, project_key: str) -> None:
        """Delete all incomplete backup folders (no manifest.json) for a project."""
        root = self.config.backup_root
        prefix = f"{project_key}_"
        try:
            entries = [
                os.path.join(root, d)
                for d in os.listdir(root)
                if d.startswith(prefix)
                and os.path.isdir(os.path.join(root, d))
                and not os.path.exists(os.path.join(root, d, "manifest.json"))
            ]
        except FileNotFoundError:
            return
        for path in entries:
            try:
                _force_rmtree(path)
                logger.info("[cleanup] Removed incomplete backup: %s", path)
            except Exception as exc:
                logger.warning("[cleanup] Could not remove %s: %s", path, exc)

    def cleanup_all_incomplete(self) -> int:
        """Delete all incomplete backup folders across all projects.

        Returns:
            Number of folders removed.
        """
        root = self.config.backup_root
        removed = 0
        try:
            entries = os.listdir(root)
        except FileNotFoundError:
            return 0
        for name in entries:
            path = os.path.join(root, name)
            if (
                os.path.isdir(path)
                and not os.path.exists(os.path.join(path, "manifest.json"))
            ):
                try:
                    _force_rmtree(path)
                    logger.info("[cleanup] Removed incomplete backup: %s", path)
                    removed += 1
                except Exception as exc:
                    logger.warning("[cleanup] Could not remove %s: %s", path, exc)
        if removed:
            logger.info("[cleanup] Removed %d incomplete backup(s).", removed)
        return removed

    # ------------------------------------------------------------------
    # Internal backup steps
    # ------------------------------------------------------------------

    def _backup_metadata(
        self, project_key: str, out_dir: str,
    ) -> None:
        """Fetch project config, components, versions, roles."""
        logger.info("[+] Project metadata...")

        meta = self.client.get(f"/rest/api/3/project/{project_key}")
        save_json(meta, os.path.join(out_dir, "project_meta.json"))
        logger.info("    Saved project_meta.json")

        components = self.client.get(
            f"/rest/api/3/project/{project_key}/components",
        )
        save_json(components, os.path.join(out_dir, "components.json"))
        logger.info("    Saved components.json (%d)", len(components))

        versions = self.client.get(
            f"/rest/api/3/project/{project_key}/versions",
        )
        save_json(versions, os.path.join(out_dir, "versions.json"))
        logger.info("    Saved versions.json (%d)", len(versions))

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
        if the count cannot be determined (the check is then skipped).
        """
        try:
            data = self.client.post(
                "/rest/api/3/search/approximate-count",
                {"jql": f'project = "{project_key}"'},
            )
            count = data.get("count")
            return int(count) if count is not None else None
        except (JiraApiError, TypeError, ValueError):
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

        search_body: dict = {
            "jql": f'project = "{project_key}" ORDER BY created ASC',
            "fields": ["*all"],
            "maxResults": self.config.page_size,
        }
        expand: list[str] = []
        if self.config.include_rendered_html:
            expand.append("renderedFields")
        if self.config.include_changelog:
            expand.append("changelog")
        if expand:
            search_body["expand"] = ",".join(expand)

        issues_path = os.path.join(out_dir, "issues.json")
        lite_issues: list[dict] = []
        next_token: str | None = None
        is_first = True
        total_fetched = 0

        with open(issues_path, "w", encoding="utf-8") as f:
            f.write("[\n")

            while True:
                page_body = {**search_body}
                if next_token is not None:
                    page_body["nextPageToken"] = next_token

                data = self.client.post(
                    "/rest/api/3/search/jql", page_body,
                )
                batch = data.get("issues", [])
                total = data.get("total", 0)

                for issue in batch:
                    self._fetch_cut_lists(issue)
                    self._annotate_attachment_local_filenames(issue)
                    if not is_first:
                        f.write(",\n")
                    json.dump(issue, f, ensure_ascii=False)
                    is_first = False

                    # Keep only fields needed for downstream phases
                    # (worklogs uses key; attachments uses key + attachment)
                    lite_issues.append({
                        "key": issue["key"],
                        "fields": {
                            "attachment": (
                                (issue.get("fields") or {})
                                .get("attachment") or []
                            ),
                        },
                    })

                total_fetched += len(batch)
                logger.info(
                    "    Issues: %d / %d", total_fetched, total,
                )

                next_token = data.get("nextPageToken")
                if not batch or not next_token:
                    break

            f.write("\n]")

        logger.info("[+] Total issues fetched: %d", total_fetched)

        self._verification["issues_expected"] = expected
        self._verification["issues_actual"] = total_fetched
        # Allow 1% slack: approximate-count jitter and issues created mid-backup
        # should not raise a false alarm, but a real truncation will.
        if expected is not None and total_fetched < expected * 0.99:
            logger.warning(
                "[!] Completeness check: wrote %d issues but Jira reports ~%d. "
                "Backup may be INCOMPLETE (possible rate-limit or pagination "
                "cut-off).",
                total_fetched, expected,
            )

        return lite_issues

    def _fetch_cut_lists(self, issue: dict) -> None:
        """Replace an issue's comments and history with the full lists.

        Search returns only the first part of each; the endpoints of the
        issue itself return everything. If one can't be read, what search
        returned is kept and the backup is marked incomplete.
        """
        for block, name in _shortened_lists(issue):
            have = len(block.get(name) or [])
            if (
                have >= (block.get("total") or 0)
                and have not in SEARCH_LIST_LIMITS
            ):
                continue
            is_comments = name == "comments"
            with_html = is_comments and self.config.include_rendered_html
            try:
                full = self.client.paginate(
                    f"/rest/api/3/issue/{issue['key']}/"
                    f"{'comment' if is_comments else 'changelog'}",
                    params={"expand": "renderedBody"} if with_html else None,
                    result_key="comments" if is_comments else "values",
                )
            except JiraApiError as exc:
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

    def _record_gap(self, key: str, what: str, exc: JiraApiError) -> None:
        """Note data that could not be read, so the manifest can say so."""
        logger.warning("    Could not read the %s of %s: %s", what, key, exc)
        self._verification.setdefault("not_read", []).append(f"{key} {what}")

    @staticmethod
    def _annotate_attachment_local_filenames(issue: dict) -> None:
        """Record the exact filename each attachment will be saved under.

        Restore needs to re-upload attachments under their original Jira
        filename, but the file on disk is sanitized for Windows and
        prefixed with the attachment id — that transform isn't reliably
        reversible (sanitization can be lossy), so the mapping is written
        once, here, rather than guessed later from the sanitized name.
        """
        attachments = (issue.get("fields") or {}).get("attachment") or []
        for att in attachments:
            att_id = att.get("id", "")
            filename = att.get("filename", "unknown")
            att["local_filename"] = f"{att_id}_{sanitize_filename(filename)}"

    def _backup_worklogs(
        self, issues: list[dict], out_dir: str,
    ) -> None:
        """Fetch worklogs for each issue."""
        logger.info("[+] Fetching worklogs...")

        worklog_dir = os.path.join(out_dir, "worklogs")
        os.makedirs(worklog_dir, exist_ok=True)

        all_worklogs: dict[str, list] = {}
        total_issues = len(issues)

        for i, issue in enumerate(issues, 1):
            key = issue["key"]
            try:
                logs = self.client.paginate(
                    f"/rest/api/3/issue/{key}/worklog",
                    result_key="worklogs",
                )
                if logs:
                    all_worklogs[key] = logs
            except JiraApiError as exc:
                self._record_gap(key, "worklogs", exc)

            if i % 100 == 0 or i == total_issues:
                logger.info(
                    "    Worklogs: %d / %d checked (%d with entries)",
                    i, total_issues, len(all_worklogs),
                )

        save_json(
            all_worklogs,
            os.path.join(worklog_dir, "worklogs.json"),
        )
        logger.info(
            "    Worklogs saved for %d issues", len(all_worklogs),
        )

    def _backup_attachments(
        self, issues: list[dict], out_dir: str,
    ) -> None:
        """Download attachment files for each issue."""
        logger.info("[+] Downloading attachments...")

        att_dir = os.path.join(out_dir, "attachments")
        total_ok = 0
        total_fail = 0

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
                att_id = att.get("id", "")
                filename = att.get("filename", "unknown")
                url = att.get("content", "")
                if not url:
                    continue

                safe_name = att.get("local_filename") or (
                    f"{att_id}_{sanitize_filename(filename)}"
                )
                dest = os.path.join(issue_dir, safe_name)

                # Skip already-downloaded files (resumability)
                if os.path.exists(dest):
                    logger.debug("        Skip (exists): %s", safe_name)
                    continue

                logger.info("        -> %s", safe_name)
                if self.client.download_file(url, dest):
                    total_ok += 1
                else:
                    total_fail += 1
                    logger.error(
                        "        [X] Failed: %s", safe_name,
                    )

        logger.info(
            "[+] Attachments — OK: %d, Failed: %d",
            total_ok, total_fail,
        )

    def _backup_boards(
        self, project_key: str, out_dir: str,
    ) -> None:
        """Best-effort backup of agile boards, configs, and sprints."""
        logger.info("[+] Board config (best-effort)...")

        try:
            data = self.client.get(
                "/rest/agile/1.0/board",
                params={"projectKeyOrId": project_key},
            )
            boards = data.get("values", [])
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
                except JiraApiError:
                    logger.debug(
                        "    Board %d config not available", bid,
                    )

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
                except JiraApiError:
                    logger.debug(
                        "    Board %d sprints not available", bid,
                    )

        except JiraApiError as exc:
            logger.warning("    Board config skipped: %s", exc)

    def _write_manifest(
        self, out_dir: str, project_key: str,
    ) -> None:
        """Write manifest.json with file index, sha256 checksums, and a
        completeness verification block.
        """
        files: list[str] = []
        checksums: dict[str, str] = {}
        attachments_actual = 0

        for root, _, names in os.walk(out_dir):
            for fname in names:
                if fname == "manifest.json":
                    continue
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, out_dir)
                files.append(rel)
                checksums[rel] = _sha256(full)
                if rel.replace(os.sep, "/").startswith("attachments/"):
                    attachments_actual += 1

        verification = dict(self._verification)
        if "attachments_expected" in verification:
            verification["attachments_actual"] = attachments_actual

        complete = self._is_backup_complete(verification)

        manifest = {
            "project_key": project_key,
            "source_url": self.config.jira_url,
            "created_at": utc_now_iso(),
            "tool_version": __version__,
            "complete": complete,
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
                "[!] Backup marked INCOMPLETE — see verification block in "
                "manifest.json and re-run the backup.",
            )

    @staticmethod
    def _is_backup_complete(verification: dict) -> bool:
        """Decide the completeness flag from the verification counters."""
        if verification.get("not_read"):
            return False

        issues_expected = verification.get("issues_expected")
        issues_actual = verification.get("issues_actual", 0)
        if issues_expected is not None and issues_actual < issues_expected * 0.99:
            return False

        att_expected = verification.get("attachments_expected")
        att_actual = verification.get("attachments_actual", 0)
        if att_expected is not None and att_actual < att_expected:
            return False

        return True
