# attachments.py — Standalone attachment uploader
# Author: David Malko

"""Standalone attachment uploader for cases where issues were restored
by another tool (CSV import, manual creation, etc.) and only
attachments need to be uploaded separately.

Supports two issue resolution strategies:
  1. key_mapping.json — if available from a prior restore run
  2. JQL query — search by original key stored in a custom field
"""

import contextlib
import logging
import os
import re
from collections import Counter

from requests.exceptions import RequestException

from jira_tool.api_client import MAX_FAILED_READS, JiraApiError, JiraClient
from jira_tool.config import JiraConfig
from jira_tool.folders import locked
from jira_tool.progress import (
    ProgressTracker,
    RestoreError,
    check_mapping,
    check_target,
)
from jira_tool.utils import attachment_names

logger = logging.getLogger("jira_tool")


def _sendable(name: str) -> str:
    """Replace half an emoji in a file name: it has no UTF-8 form, so it can't be sent."""
    return re.sub(r"[\ud800-\udfff]", "_", name)


def attached_files(
    client: JiraClient, cloud_key: str,
) -> Counter[tuple[str, int]]:
    """Count the files on a Cloud issue by name and size.

    An issue can hold several files with one name (pasted screenshots are
    often all called image.png), so a name alone doesn't identify a file.

    Raises:
        JiraApiError: If Jira doesn't say. Taken for "no files" that would
            upload all of them once more.
    """
    path = f"/rest/api/3/issue/{cloud_key}"
    data = client.get(path, params={"fields": "attachment"})
    if "fields" not in data:
        raise JiraApiError(200, path, "the answer has no fields")
    return Counter(
        (_sendable(a.get("filename") or ""), a.get("size", -1))
        for a in data["fields"].get("attachment") or []
    )


def _spellings(name: str) -> tuple[str, str, str]:
    """Return the names under which Jira may have a file with this name.

    urllib3 sends a quote or a line break percent-encoded, which Jira may take
    as it is. And versions before 1.6.0 uploaded a file under its name on disk,
    which had "_" for every character that Windows doesn't allow.
    """
    encoded = name.translate({10: "%0A", 13: "%0D", 34: "%22"})
    return name, encoded, re.sub(r'[\\/:*?"<>|]', "_", name)


class IssueFiles:
    """The files on a Cloud issue, to add only what is missing."""

    def __init__(self, client: JiraClient, cloud_key: str) -> None:
        """Read which files the issue has; may raise JiraApiError."""
        self._client = client
        self._cloud_key = cloud_key
        self._there = attached_files(client, cloud_key)
        self._unmatched = self._there.copy()

    def __len__(self) -> int:
        """Number of files on the issue."""
        return self._there.total()

    def match(self, files: dict[str, tuple[str, int]]) -> set[str]:
        """Find the files of a backup that are there already.

        Each file on the issue stands for one file of the backup only, for one
        with exactly this name if there is any.

        Args:
            files: Name and size of each file, by its name on disk.

        Returns:
            Names on disk of those that are there.
        """
        found: set[str] = set()
        for number in range(3):
            for file, (name, size) in files.items():
                key = _spellings(name)[number], size
                if file not in found and self._unmatched[key] > 0:
                    self._unmatched[key] -= 1
                    found.add(file)
        return found

    def upload(self, path: str, name: str, size: int) -> None:
        """Upload a file under this name.

        Raises:
            JiraApiError: If Jira refuses it, or if it can't be told whether
                it has arrived.
        """
        def count(files: Counter[tuple[str, int]]) -> int:
            return sum(files[spelling, size] for spelling in set(_spellings(name)))

        self._client.send_once(
            lambda: self._client.upload_file(
                f"/rest/api/3/issue/{self._cloud_key}/attachments",
                path, filename=name,
            ),
            lambda: count(attached_files(self._client, self._cloud_key))
            > count(self._there),
        )
        self._there[name, size] += 1


def backup_file(path: str, names: dict[str, str]) -> tuple[str, int]:
    """Return the name and size of a backed-up file, as Jira knows them.

    Args:
        path: The file; its name is the attachment id, "_" and a name that
            may have been changed to suit the disk.
        names: Real names by attachment id, see `attachment_names`.
    """
    att_id, *rest = os.path.basename(path).split("_", 1)
    name = names.get(att_id) or (rest[0] if rest else att_id)
    return _sendable(name), os.path.getsize(path)


class AttachmentUploader:
    """Upload attachments to Jira Cloud issues."""

    def __init__(
        self,
        client: JiraClient,
        config: JiraConfig,
    ) -> None:
        self.client = client
        self.config = config

    def upload_from_backup(
        self,
        backup_dir: str,
        project_key: str,
        dry_run: bool = False,
        skip_existing: bool = True,
    ) -> None:
        """Upload attachments from a backup directory.

        Tries key_mapping.json first. Falls back to JQL lookup
        if configured via LEGACY_KEY_JQL_TEMPLATE in .env.

        Args:
            backup_dir: Path to backup directory.
            project_key: Target Jira Cloud project key.
            dry_run: If True, log actions without uploading.
            skip_existing: If True, skip files already attached.

        Raises:
            RestoreError: If key_mapping.json belongs to another project, or
                if another run is using the folder.
        """
        # A restore from this folder at the same time would upload the same files.
        with contextlib.nullcontext(True) if dry_run else locked(backup_dir) as is_free:
            if not is_free:
                raise RestoreError(
                    f"Another backup or restore is using {backup_dir} right now."
                )
            try:
                self._upload_all(backup_dir, project_key, dry_run, skip_existing)
            except RequestException as exc:
                logger.error("\n[!] Connection to Jira lost: %s", exc)
                logger.error(
                    "    Start the upload again to go on: files that are there "
                    "already are skipped.",
                )

    def _upload_all(
        self, backup_dir: str, project_key: str, dry_run: bool, skip_existing: bool,
    ) -> None:
        """Do what `upload_from_backup` says, as long as there is a connection."""
        att_dir = os.path.join(backup_dir, "attachments")
        if not os.path.isdir(att_dir):
            logger.error(
                "Attachments directory not found: %s", att_dir,
            )
            return

        self.client.max_failed_reads = MAX_FAILED_READS
        # Try to load key mapping from prior restore. The state is only read here.
        progress = ProgressTracker(backup_dir, dry_run=True)
        is_old = progress.is_old
        check_target(self.client, progress, project_key)
        if is_old:
            check_mapping(self.client, progress)
        key_mapping = progress.key_mapping
        names = attachment_names(backup_dir)

        orig_keys = sorted(
            d for d in os.listdir(att_dir)
            if os.path.isdir(os.path.join(att_dir, d))
        )

        logger.info(
            "Found %d issue directories in %s",
            len(orig_keys), att_dir,
        )

        total_ok = total_fail = total_skip = left_out = 0

        for orig_key in orig_keys:
            issue_dir = os.path.join(att_dir, orig_key)
            files = sorted(
                f for f in os.listdir(issue_dir)
                if os.path.isfile(os.path.join(issue_dir, f))
            )
            if not files:
                continue

            logger.info(
                "\n=== %s (%d file(s)) ===", orig_key, len(files),
            )

            # Resolve Cloud issue key
            cloud_key = key_mapping.get(orig_key)
            if not cloud_key:
                try:
                    cloud_key = self._jql_lookup(
                        orig_key, project_key,
                    )
                except JiraApiError as exc:
                    logger.error(
                        "  JQL search failed for %s: %s", orig_key, exc,
                    )
                    total_fail += len(files)
                    continue
            if not cloud_key:
                logger.warning(
                    "  Skipping %s - Cloud issue not found",
                    orig_key,
                )
                left_out += len(files)
                continue

            logger.info("  -> Cloud issue: %s", cloud_key)

            # Fetch existing attachments for dedup
            try:
                existing = IssueFiles(self.client, cloud_key)
            except JiraApiError as exc:
                logger.error(
                    "  Can't tell which files it has, so none are uploaded: %s", exc,
                )
                total_fail += len(files)
                continue
            logger.info("  Existing attachments: %d", len(existing))
            known = {f: backup_file(os.path.join(issue_dir, f), names) for f in files}
            # Two files can have one name and size. A restore may have noted which of
            # them it has put there, or for which one it could not tell.
            done = [
                f for f in files if progress.is_item_done("attachments", f"{orig_key}_{f}")
            ]
            others = sorted(
                (f for f in files if f not in done),
                key=lambda f: not progress.is_unconfirmed("attachments", f"{orig_key}_{f}"),
            )
            there: set[str] = set()
            if skip_existing:
                for group in (done, others):
                    there |= existing.match({f: known[f] for f in group})

            for fname in files:
                file_path = os.path.join(issue_dir, fname)
                clean_name, size = known[fname]

                if fname in there:
                    logger.debug(
                        "    Skip (exists): %s", clean_name,
                    )
                    total_skip += 1
                    continue

                if dry_run:
                    logger.info(
                        "    [DRY] Would upload: %s -> %s",
                        clean_name, cloud_key,
                    )
                    total_ok += 1
                    continue

                try:
                    existing.upload(file_path, clean_name, size)
                    logger.info("    Uploaded: %s", clean_name)
                    total_ok += 1
                except RequestException:
                    raise  # No connection, so all the others would fail as well.
                except (JiraApiError, OSError, MemoryError, ValueError) as exc:
                    logger.error(
                        "    Failed %s: %s", clean_name, str(exc) or repr(exc),
                    )
                    total_fail += 1

        logger.info(
            "\nDone - Uploaded: %d, Skipped: %d, Failed: %d, Left out: %d (no issue found)",
            total_ok, total_skip, total_fail, left_out,
        )

    def _jql_lookup(
        self, orig_key: str, project_key: str,
    ) -> str | None:
        """Find Cloud issue by original key using JQL template.

        Raises:
            JiraApiError: If Jira doesn't answer the query.
            RestoreError: If the template is wrong. It is checked here and not
                with the other settings, because a backup doesn't need it.
        """
        template = self.config.legacy_key_jql_template
        if not template:
            return None

        try:
            jql = template.format(
                orig_key=orig_key, project_key=project_key,
            )
        except (AttributeError, LookupError, TypeError, ValueError) as exc:
            raise RestoreError(
                "LEGACY_KEY_JQL_TEMPLATE can contain only the placeholders {orig_key} "
                "and {project_key}, and no other braces."
            ) from exc
        logger.debug("  JQL lookup: %s", jql)

        path = "/rest/api/3/search/jql"
        result = self.client.post(
            path, {"jql": jql, "maxResults": 2, "fields": ["key"]},
        )
        if "issues" not in result:
            raise JiraApiError(200, path, "the answer has no list of issues")
        issues = result["issues"]
        if not issues:
            return None
        if len(issues) > 1:
            logger.warning(
                "  Multiple issues found for %s, using first",
                orig_key,
            )
        return issues[0]["key"]
