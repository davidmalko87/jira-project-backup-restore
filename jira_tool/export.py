# export.py — Export backup data to CSV for reporting and analysis
# Author: David Malko

"""Export Jira backup data to CSV files.

Generates human-readable CSV reports from backup JSON files,
useful for auditing, sharing, and analysis outside of Jira.
"""

import csv
import logging
import os
import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from jira_tool.utils import load_json

logger = logging.getLogger("jira_tool")

# Names of the two custom fields that have a column of their own, and the id
# that each has on many sites. It is different on others.
STORY_POINTS = ("Story Points", "Story point estimate")
STORY_POINTS_ID = "customfield_10016"
EPIC_LINK = ("Epic Link",)
EPIC_LINK_ID = "customfield_10008"


class ExportError(Exception):
    """A backup can't be exported; the message tells the user why."""


def _read(backup_dir: str, *name: str) -> Any:
    """Read a JSON file of a backup. Returns None if there is no such file.

    Raises:
        ExportError: If it is damaged.
    """
    path = os.path.join(backup_dir, *name)
    try:
        return load_json(path)
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ExportError(f"{path} is damaged: {exc}") from exc


def export_backup_to_csv(backup_dir: str, output_dir: str) -> dict[str, int]:
    """Export all backup data to CSV files.

    Args:
        backup_dir: Path to backup directory containing JSON files.
        output_dir: Path to write CSV files into.

    Returns:
        Dict mapping CSV filename to row count written.

    Raises:
        ExportError: If the folder is no backup or has a damaged file. Then
            nothing is written.
    """
    issues = _read(backup_dir, "issues.json")
    if issues is None:
        raise ExportError(
            f"{backup_dir} has no issues.json, so it is not a backup folder."
        )
    worklogs = _read(backup_dir, "worklogs", "worklogs.json")
    components = _read(backup_dir, "components.json")
    versions = _read(backup_dir, "versions.json")

    os.makedirs(output_dir, exist_ok=True)
    story_point_ids, epic_link_ids = find_field_ids(backup_dir, issues)
    results: dict[str, int] = {
        "issues.csv": _export_issues_csv(
            issues, output_dir, story_point_ids, epic_link_ids,
        ),
        "comments.csv": _export_comments_csv(issues, output_dir),
        # Written even if there is nothing for them: the folder may hold the files
        # of another backup, which would look like a part of this report.
        "worklogs.csv": _export_worklogs_csv(worklogs or {}, output_dir),
        "components.csv": _export_components_csv(components or [], output_dir),
        "versions.csv": _export_versions_csv(versions or [], output_dir),
    }
    return results


def _field_names(backup_dir: str, issues: list[dict]) -> dict[str, set[str]]:
    """Return all names of each field by its id, as far as the backup has them.

    It holds no list of fields. But the history of an issue names each field
    that was changed, and a board the one that it uses for estimates. The
    history has the name in the language of whoever made the change, and it
    keeps the old one if a field is renamed:
    https://jira.atlassian.com/browse/JRACLOUD-99411
    https://jira.atlassian.com/browse/JRACLOUD-74901
    """
    names: dict[str, set[str]] = {}
    for issue in issues:
        for entry in (issue.get("changelog") or {}).get("histories") or []:
            for item in entry.get("items") or []:
                if item.get("fieldId"):
                    names.setdefault(item["fieldId"], set()).add(item.get("field"))
    for file in sorted(os.listdir(backup_dir)):
        if not (file.startswith("board_") and file.endswith("_config.json")):
            continue
        try:
            board = _read(backup_dir, file) or {}
        except ExportError as exc:
            logger.warning("  %s", exc)
            continue
        field = (board.get("estimation") or {}).get("field") or {}
        if field.get("fieldId"):
            names.setdefault(field["fieldId"], set()).add(field.get("displayName"))
    return names


def find_field_ids(backup_dir: str, issues: list[dict]) -> tuple[list[str], list[str]]:
    """Return the ids of the fields for story points and for the epic link.

    The id that is usual elsewhere comes last, and only if its values are of the
    right kind: on this site it can be any other field.
    """
    names = _field_names(backup_dir, issues)

    def ids(wanted: tuple[str, ...], usual: str, fits: Callable[[Any], bool]) -> list[str]:
        found = [field_id for field_id, known in names.items() if known & set(wanted)]
        values = ((issue.get("fields") or {}).get(usual) for issue in issues)
        if usual not in found and all(fits(v) for v in values if v is not None):
            found.append(usual)
        return found

    return (
        ids(STORY_POINTS, STORY_POINTS_ID, lambda value: type(value) in (int, float)),
        ids(EPIC_LINK, EPIC_LINK_ID, _is_issue_key),
    )


def _is_issue_key(value: Any) -> bool:
    """True for what an epic link holds: an issue key, or an object with one."""
    key = value.get("key") if isinstance(value, dict) else value
    return isinstance(key, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", key) is not None


def _export_issues_csv(
    issues: list[dict], output_dir: str, story_point_ids: list[str], epic_link_ids: list[str],
) -> int:
    """Export issues to CSV."""
    path = os.path.join(output_dir, "issues.csv")
    headers = [
        "Key", "Summary", "Type", "Status", "Priority",
        "Assignee", "Reporter", "Created", "Updated",
        "Resolution", "Resolved", "Due Date",
        "Labels", "Components", "Fix Versions",
        "Story Points", "Epic Link", "Parent",
        "Comment Count", "Attachment Count",
    ]

    with open(path, "w", newline="", encoding="utf-8", errors="replace") as f:
        writer = csv.writer(f)
        writer.writerow(headers)

        for issue in issues:
            fields = issue.get("fields", {}) or {}
            writer.writerow([
                issue.get("key", ""),
                fields.get("summary", ""),
                _nested(fields, "issuetype", "name"),
                _nested(fields, "status", "name"),
                _nested(fields, "priority", "name"),
                _nested(fields, "assignee", "displayName"),
                _nested(fields, "reporter", "displayName"),
                (fields.get("created") or "")[:19],
                (fields.get("updated") or "")[:19],
                _nested(fields, "resolution", "name"),
                (fields.get("resolutiondate") or "")[:19],
                fields.get("duedate", ""),
                "; ".join(fields.get("labels") or []),
                "; ".join(
                    c.get("name", "") for c in (fields.get("components") or [])
                ),
                "; ".join(
                    v.get("name", "") for v in (fields.get("fixVersions") or [])
                ),
                _story_points(fields, story_point_ids),
                _epic_link(fields, epic_link_ids),
                _nested(fields, "parent", "key"),
                len(
                    ((fields.get("comment") or {}).get("comments") or [])
                ),
                len(fields.get("attachment") or []),
            ])

    logger.info("    Exported %d issues to issues.csv", len(issues))
    return len(issues)


def _export_comments_csv(issues: list[dict], output_dir: str) -> int:
    """Export all comments to CSV."""
    path = os.path.join(output_dir, "comments.csv")
    headers = [
        "Issue Key", "Comment #", "Author", "Created", "Updated", "Body Preview",
    ]
    count = 0

    with open(path, "w", newline="", encoding="utf-8", errors="replace") as f:
        writer = csv.writer(f)
        writer.writerow(headers)

        for issue in issues:
            key = issue.get("key", "")
            fields = issue.get("fields", {}) or {}
            comments = (
                (fields.get("comment") or {}).get("comments") or []
            )

            for i, comment in enumerate(comments, 1):
                body = comment.get("body") or ""
                if isinstance(body, dict):
                    body = _extract_text_preview(body)
                preview = (body[:200] + "...") if len(body) > 200 else body
                preview = preview.replace("\n", " ").replace("\r", "")

                writer.writerow([
                    key,
                    i,
                    _nested(comment, "author", "displayName"),
                    (comment.get("created") or "")[:19],
                    (comment.get("updated") or "")[:19],
                    preview,
                ])
                count += 1

    logger.info("    Exported %d comments to comments.csv", count)
    return count


def _export_worklogs_csv(worklogs: dict, output_dir: str) -> int:
    """Export worklogs to CSV."""
    path = os.path.join(output_dir, "worklogs.csv")
    headers = [
        "Issue Key", "Author", "Started", "Time Spent (seconds)",
        "Time Spent (human)", "Comment Preview",
    ]
    count = 0

    with open(path, "w", newline="", encoding="utf-8", errors="replace") as f:
        writer = csv.writer(f)
        writer.writerow(headers)

        for issue_key, logs in worklogs.items():
            for log in logs:
                seconds = log.get("timeSpentSeconds", 0)
                comment = log.get("comment") or ""
                if isinstance(comment, dict):
                    comment = _extract_text_preview(comment)
                preview = (comment[:150] + "...") if len(comment) > 150 else comment
                preview = preview.replace("\n", " ").replace("\r", "")

                writer.writerow([
                    issue_key,
                    _nested(log, "author", "displayName"),
                    (log.get("started") or "")[:19],
                    seconds,
                    _format_duration(seconds),
                    preview,
                ])
                count += 1

    logger.info("    Exported %d worklogs to worklogs.csv", count)
    return count


def _export_components_csv(components: list[dict], output_dir: str) -> int:
    """Export components to CSV."""
    path = os.path.join(output_dir, "components.csv")
    headers = ["Name", "Description", "Lead"]

    with open(path, "w", newline="", encoding="utf-8", errors="replace") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for comp in components:
            writer.writerow([
                comp.get("name", ""),
                comp.get("description", ""),
                _nested(comp, "lead", "displayName"),
            ])

    return len(components)


def _export_versions_csv(versions: list[dict], output_dir: str) -> int:
    """Export versions to CSV."""
    path = os.path.join(output_dir, "versions.csv")
    headers = ["Name", "Description", "Released", "Release Date", "Start Date"]

    with open(path, "w", newline="", encoding="utf-8", errors="replace") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for ver in versions:
            writer.writerow([
                ver.get("name", ""),
                ver.get("description", ""),
                ver.get("released", False),
                ver.get("releaseDate", ""),
                ver.get("startDate", ""),
            ])

    return len(versions)


def get_backup_statistics(backup_dir: str) -> dict:
    """Compute detailed statistics from a backup directory.

    Args:
        backup_dir: Path to backup directory.

    Returns:
        Dict with keys: issue_count, type_counts, status_counts,
        priority_counts, comment_count, attachment_count,
        worklog_count, component_count, version_count,
        total_size_bytes, assignees.

    Raises:
        ExportError: If a file of the backup is damaged.
    """
    stats: dict = {
        "issue_count": 0,
        "type_counts": Counter(),
        "status_counts": Counter(),
        "priority_counts": Counter(),
        "comment_count": 0,
        "attachment_count": 0,
        "worklog_count": 0,
        "component_count": 0,
        "version_count": 0,
        "total_size_bytes": 0,
        "assignees": Counter(),
    }

    # Total directory size
    for root, _, files in os.walk(backup_dir):
        for fname in files:
            fpath = os.path.join(root, fname)
            try:
                stats["total_size_bytes"] += os.path.getsize(fpath)
            except OSError:
                pass

    # Issues
    issues = _read(backup_dir, "issues.json") or []
    stats["issue_count"] = len(issues)

    for issue in issues:
        fields = issue.get("fields", {}) or {}
        itype = _nested(fields, "issuetype", "name") or "Unknown"
        stats["type_counts"][itype] += 1

        status = _nested(fields, "status", "name") or "Unknown"
        stats["status_counts"][status] += 1

        priority = _nested(fields, "priority", "name") or "None"
        stats["priority_counts"][priority] += 1

        assignee = _nested(fields, "assignee", "displayName") or "Unassigned"
        stats["assignees"][assignee] += 1

        comments = (
            (fields.get("comment") or {}).get("comments") or []
        )
        stats["comment_count"] += len(comments)

        attachments = fields.get("attachment") or []
        stats["attachment_count"] += len(attachments)

    # Worklogs
    worklogs = _read(backup_dir, "worklogs", "worklogs.json") or {}
    stats["worklog_count"] = sum(len(logs) for logs in worklogs.values())

    # Components and versions
    stats["component_count"] = len(_read(backup_dir, "components.json") or [])
    stats["version_count"] = len(_read(backup_dir, "versions.json") or [])

    return stats


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _nested(data: dict, key1: str, key2: str) -> str:
    """Safely extract nested dict value."""
    return ((data.get(key1) or {}).get(key2) or "")


def _story_points(fields: dict, ids: list[str]) -> str:
    """Extract story points from the custom fields with these ids."""
    for key in ("story_points", *ids):
        val = fields.get(key)
        if val is not None:
            return str(val)
    return ""


def _epic_link(fields: dict, ids: list[str]) -> str:
    """Extract the epic link from the custom fields with these ids."""
    for key in ids:
        epic = fields.get(key)
        if isinstance(epic, dict):
            return epic.get("key", "")
        if isinstance(epic, str):
            return epic
    return ""


def _extract_text_preview(adf: dict) -> str:
    """Extract plain text from ADF body for CSV preview."""
    parts: list[str] = []

    def _walk(node) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        if node.get("type") == "text":
            parts.append(node.get("text", ""))
        for child in node.get("content", []):
            _walk(child)

    _walk(adf)
    return " ".join(parts)


def _format_duration(seconds: int) -> str:
    """Format seconds into human-readable duration."""
    if seconds <= 0:
        return "0m"
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    if hours > 0:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


def format_size(size_bytes: int) -> str:
    """Format byte count into human-readable size."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.1f} GB"
