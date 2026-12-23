# restore.py — Jira project restore manager
# Author: David Malko

"""RestoreManager orchestrates 5-phase restore of a Jira project backup
into Jira Cloud via REST API v3.

Phases:
  1. Create issues (epics -> regular -> subtasks)
  2. Restore issue links
  3. Restore comments (with author attribution)
  4. Restore worklogs (with author attribution)
  5. Upload attachments

Each phase is resumable — ProgressTracker records every finished item, and
a second run skips those and tries the rest again.

Known Jira Cloud API limitations:
  - Cannot set created/updated timestamps
  - Cannot set original author on comments/worklogs
  - Issue keys are reassigned by Cloud (tracked in key_mapping.json)
  - Status resets to project default on create
  - Changelog/history cannot be imported
"""

import json
import logging
import os
from collections.abc import Iterator
from datetime import datetime, timezone

from requests.exceptions import RequestException

from jira_tool.adf import text_to_adf
from jira_tool.api_client import JiraApiError, JiraClient
from jira_tool.attachments import attached_files, backup_file
from jira_tool.config import JiraConfig
from jira_tool.progress import ProgressTracker, RestoreError
from jira_tool.utils import attachment_names, load_json

logger = logging.getLogger("jira_tool")

# Fields an issue can do without. Components and versions are not among them:
# they have to exist in the target project, and a second run adds the issue
# once they do.
OPTIONAL_FIELDS = ("assignee", "reporter", "priority", "labels")


def _extract_text_from_adf(adf: dict) -> str:
    """Recursively extract plain text from an ADF document."""
    parts: list[str] = []

    def _walk(node: dict | list) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        if node.get("type") == "text":
            parts.append(node.get("text", ""))
        elif node.get("type") == "hardBreak":
            parts.append("\n")
        else:
            # Mentions, emoji and status keep their text here, cards their link.
            attrs = node.get("attrs") or {}
            parts.append(attrs.get("text") or attrs.get("url") or "")
        # Recurse into content
        for child in node.get("content", []):
            _walk(child)
        # Add newline after block-level nodes
        if node.get("type") in (
            "paragraph", "heading", "blockquote",
            "codeBlock", "listItem", "tableCell",
        ):
            parts.append("\n")

    _walk(adf)
    return "".join(parts).strip()


def _issue_type(issue: dict) -> dict:
    """Return an issue's type, tolerating missing fields."""
    return (issue.get("fields") or {}).get("issuetype") or {}


def _is_subtask(issue: dict) -> bool:
    """True if the issue is a sub-task (needs its parent created first).

    The name alone isn't enough: sites rename and translate their types.
    """
    itype = _issue_type(issue)
    return (
        itype.get("subtask") is True
        or itype.get("name") in ("Sub-task", "Subtask")
    )


def _issue_sort_key(issue: dict) -> int:
    """Creation order: 0=Epic, 1=regular, 2=Sub-task.

    Epics first (they may be parents), sub-tasks last (their parent must
    already exist so the key mapping resolves).
    """
    if _issue_type(issue).get("name") == "Epic":
        return 0
    return 2 if _is_subtask(issue) else 1


def _adf_with_attribution(attribution: str, body) -> dict:
    """Build an ADF comment/worklog body with an attribution line prepended.

    The v3 API stores comment and worklog bodies as ADF documents (dicts).
    This prepends the attribution as its own paragraph and preserves the
    original ADF content (rich formatting, lists, links). Falls back to
    plain text for legacy string bodies. Passing the ADF dict straight into
    an f-string would serialise ``{'type': 'doc', ...}`` into the visible
    text, so always route bodies through here.
    """
    attribution_para = {
        "type": "paragraph",
        "content": [{"type": "text", "text": attribution}],
    }

    if isinstance(body, dict) and body.get("type") == "doc":
        extra = body.get("content", [])
    elif body:
        # Plain text / legacy body — wrap each line as a paragraph.
        extra = text_to_adf(str(body)).get("content", [])
    else:
        extra = []

    return {
        "version": 1,
        "type": "doc",
        "content": [attribution_para, *extra],
    }


def _is_uploaded_file(node: dict) -> bool:
    """True for a picture or file placed inside a text."""
    return (
        node.get("type") in ("media", "mediaInline")
        and (node.get("attrs") or {}).get("type") != "external"
    )


def _without_files(node: dict) -> dict:
    """Copy an ADF node with each file inside it replaced by its name.

    A file in a text is referenced by an id that is valid only on its own
    site, and Jira has no public way to look up the id of a new upload
    (https://jira.atlassian.com/browse/CLOUD-12467). The file itself comes
    back as an attachment in phase 5.
    """
    if _is_uploaded_file(node):
        name = (node.get("attrs") or {}).get("alt")
        label = f"[attached file: {name}]" if name else "[attached file]"
        return {"type": "text", "text": label}

    children = node.get("content")
    if not children:
        return node
    content = [_without_files(child) for child in children]
    if node.get("type") in ("mediaSingle", "mediaGroup") and content != children:
        # The frame around files can't hold text, a paragraph can. A caption
        # is unpacked, its text goes on in the same paragraph.
        inline: list[dict] = []
        for child in content:
            if inline:
                inline.append({"type": "text", "text": " "})
            inline.extend(
                child.get("content", []) if child["type"] == "caption"
                else [child]
            )
        return {"type": "paragraph", "content": inline}
    return {**node, "content": content}


def _body_versions(body: dict) -> Iterator[dict]:
    """Yield an ADF body, then simpler ones to try when Jira refuses it."""
    yield body
    without_files = _without_files(body)
    if without_files != body:
        yield without_files
    yield text_to_adf(_extract_text_from_adf(without_files))


def _refused_fields(error: JiraApiError) -> set[str]:
    """Return the issue fields that a 400 answer complains about.

    An answer that names none of them is about the text of the description:
    then Jira only says ATTACHMENT_VALIDATION_ERROR or INVALID_INPUT.
    """
    try:
        answer = json.loads(error.body)
        named = set(answer.get("errors") or {})
        messages = " ".join(answer.get("errorMessages") or [])
    except (AttributeError, TypeError, ValueError):
        named, messages = set(), error.body
    named.update(
        name for name in ("description", *OPTIONAL_FIELDS) if name in messages
    )
    return named or {"description"}


def _restrictions(item: dict) -> dict:
    """Return the payload that keeps a comment or worklog as private as it was."""
    payload: dict = {}
    visibility = item.get("visibility")
    if visibility:
        # The id of a group is valid on one site only, its name on any.
        key = "value" if visibility.get("value") else "identifier"
        payload["visibility"] = {
            "type": visibility.get("type"), key: visibility.get(key),
        }
    if item.get("jsdPublic") is False:
        # An internal note of a service project. The platform API takes the
        # flag only as a property.
        payload["properties"] = [
            {"key": "sd.public.comment", "value": {"internal": True}},
        ]
    return payload


def _pick_user(hits: list[dict], email: str) -> str | None:
    """Return the account that has this email address, if one of the hits does.

    The search compares the start of names and addresses, so it can return
    other people. Someone who hides the address comes back without one: that
    hit is taken only if it is the only one of its kind.
    """
    for hit in hits:
        if (hit.get("emailAddress") or "").lower() == email.lower():
            return hit.get("accountId")
    hidden = [hit for hit in hits if not hit.get("emailAddress")]
    return hidden[0].get("accountId") if len(hidden) == 1 else None


class RestoreManager:
    """Orchestrates restore of a backup into Jira Cloud."""

    def __init__(
        self,
        client: JiraClient,
        config: JiraConfig,
        progress: ProgressTracker,
    ) -> None:
        self.client = client
        self.config = config
        self.progress = progress
        # Items per phase that this run could not restore.
        self._not_restored: dict[str, int] = {}
        # Addresses without an account. Kept for this run only: the user may
        # have been invited by the time of the next one.
        self._no_account: set[str] = set()

    def restore_project(
        self,
        backup_dir: str,
        target_project_key: str,
        dry_run: bool = False,
        phases: dict[str, bool] | None = None,
    ) -> bool:
        """Run the full restore pipeline.

        Args:
            backup_dir: Path to backup directory.
            target_project_key: Jira Cloud project key to restore into.
            dry_run: If True, log actions without making API calls.
            phases: Override which phases to run. Keys: "issues",
                "links", "comments", "worklogs", "attachments".
                Default: all enabled.

        Returns:
            True if everything the chosen phases had to do is done.

        Raises:
            RestoreError: If the restore can't start.
        """
        self._check_can_start(backup_dir, target_project_key)
        self._not_restored = {}

        run = phases or {
            "issues": True,
            "links": True,
            "comments": True,
            "worklogs": True,
            "attachments": True,
        }

        logger.info("=" * 55)
        logger.info("  Restore to: %s", target_project_key)
        logger.info("  Jira Cloud: %s", self.config.jira_url)
        logger.info("  Backup dir: %s", backup_dir)
        logger.info("  Dry run:    %s", dry_run)
        logger.info("=" * 55)

        try:
            if run.get("issues"):
                self._phase_create_issues(
                    backup_dir, target_project_key, dry_run,
                )

            if run.get("links"):
                self._phase_restore_links(backup_dir, dry_run)

            if run.get("comments"):
                self._phase_restore_comments(backup_dir, dry_run)

            if run.get("worklogs"):
                self._phase_restore_worklogs(backup_dir, dry_run)

            if run.get("attachments"):
                self._phase_restore_attachments(backup_dir, dry_run)

            # Opt-in: not in the default phase set (transitions fire workflow
            # rules/notifications, so it must be explicitly requested).
            if run.get("statuses"):
                self._phase_restore_statuses(backup_dir, dry_run)
        except RequestException as exc:
            logger.error("\n[!] Connection to Jira lost: %s", exc)
            logger.error(
                "    Run the same restore again to go on from here.",
            )
            return False

        if self._not_restored:
            logger.warning("\n[!] Restore finished, but not restored:")
            for phase, count in self._not_restored.items():
                logger.warning("    %d %s", count, phase)
            logger.warning(
                "    The reasons are above. Run the same restore again to "
                "retry: finished items are skipped.",
            )
            return False

        logger.info("\n[OK] Restore complete.")
        return True

    def _check_can_start(self, backup_dir: str, target_key: str) -> None:
        """Stop before anything is written if the restore would go wrong."""
        if not os.path.exists(os.path.join(backup_dir, "issues.json")):
            raise RestoreError(
                f"{backup_dir} has no issues.json, so it is not a backup folder."
            )
        earlier = self.progress.target_project
        if earlier and earlier != target_key:
            raise RestoreError(
                f"This backup was already restored into {earlier}, and "
                "key_mapping.json and restore_progress.json in its folder "
                f"belong to that restore. To restore into {target_key}, move "
                "both files somewhere else first."
            )

    def _note_missing(self, phase: str, failed: int, waiting: int = 0) -> None:
        """Remember what a phase could not restore, for the final report.

        Args:
            phase: Name of the phase, which is also what it restores.
            failed: Items that Jira refused.
            waiting: Items whose issue doesn't exist in the target yet.
        """
        if waiting:
            logger.warning(
                "  %d %s left out: their issue was not created",
                waiting, phase,
            )
        if failed or waiting:
            self._not_restored[phase] = failed + waiting

    # ------------------------------------------------------------------
    # Phase 1 — Create Issues
    # ------------------------------------------------------------------

    def _phase_create_issues(
        self,
        backup_dir: str,
        target_key: str,
        dry_run: bool,
    ) -> None:
        """Create issues: epics first, regular issues, subtasks last."""
        logger.info("\n[PHASE 1] Creating issues...")

        issues_path = os.path.join(backup_dir, "issues.json")
        if not os.path.exists(issues_path):
            logger.warning("  issues.json not found — skipping.")
            return

        issues = load_json(issues_path)
        ok = skip = fail = 0
        self._announce_losses(issues, target_key)

        # Two-pass: non-subtasks first, then subtasks
        # Why: subtasks need parent key mapping to exist
        for pass_num, pass_label in enumerate(
            ["non-subtask", "subtask"]
        ):
            for issue in sorted(issues, key=_issue_sort_key):
                orig_key = issue["key"]
                fields = issue.get("fields", {}) or {}
                is_subtask = _is_subtask(issue)

                if pass_num == 0 and is_subtask:
                    continue
                if pass_num == 1 and not is_subtask:
                    continue

                # Skip already-created issues
                if self.progress.is_issue_created(orig_key):
                    skip += 1
                    logger.debug(
                        "  Skip (exists): %s -> %s",
                        orig_key,
                        self.progress.get_cloud_key(orig_key),
                    )
                    continue

                payload = self._build_issue_payload(
                    issue, target_key,
                )

                # Subtask parent linking
                if is_subtask:
                    orig_parent = (
                        (fields.get("parent") or {}).get("key")
                    )
                    if not orig_parent:
                        # Try epic link custom field as fallback
                        epic_field = fields.get("customfield_10008")
                        if isinstance(epic_field, dict):
                            orig_parent = epic_field.get("key")

                    cloud_parent = self.progress.get_cloud_key(
                        orig_parent or "",
                    )
                    if not cloud_parent:
                        logger.error(
                            "  Failed %s: its parent %s was not created",
                            orig_key, orig_parent,
                        )
                        fail += 1
                        continue
                    payload["fields"]["parent"] = {"key": cloud_parent}

                if dry_run:
                    summary = fields.get("summary", "")[:60]
                    logger.info(
                        "  [DRY] %s — %s", orig_key, summary,
                    )
                    self.progress.map_key(
                        orig_key, f"DRY-{orig_key}",
                    )
                    ok += 1
                    continue

                try:
                    cloud_key = self._create_issue(payload, orig_key)
                except JiraApiError as exc:
                    logger.error(
                        "  Failed %s: %s", orig_key, exc,
                    )
                    fail += 1
                    continue

                self.progress.map_key(orig_key, cloud_key)
                logger.info(
                    "  Created: %s -> %s", orig_key, cloud_key,
                )
                self._post_metadata_comment(cloud_key, orig_key, fields)
                ok += 1

        logger.info(
            "  Done — Created: %d, Skipped: %d, Failed: %d",
            ok, skip, fail,
        )
        self._note_missing("issues", fail)

    @staticmethod
    def _announce_losses(issues: list[dict], target_key: str) -> None:
        """Say before anything is created what this restore can't bring back."""
        fields = [issue.get("fields") or {} for issue in issues]
        secured = sum(bool(f.get("security")) for f in fields)
        if secured:
            logger.warning(
                "  %d issue(s) have a security level. It is not restored: "
                "everyone who can browse %s will see them.",
                secured, target_key,
            )
        comments = [f.get("comment") or {} for f in fields]
        cut = sum(
            len(c.get("comments") or []) < (c.get("total") or 0)
            for c in comments
        )
        if cut:
            logger.warning(
                "  %d issue(s) in this backup lack some of their comments: "
                "versions before 1.5.2 saved only the first 20 of an issue. "
                "If the source project still exists, make a new backup.",
                cut,
            )

    def _build_issue_payload(
        self,
        issue: dict,
        target_key: str,
    ) -> dict:
        """Construct Cloud API v3 issue creation payload."""
        fields = issue.get("fields", {}) or {}
        summary = fields.get("summary") or "(no summary)"
        itype = (
            (fields.get("issuetype") or {}).get("name", "Task")
        )
        priority = (fields.get("priority") or {}).get("name")

        # Resolve reporter
        reporter_email = (
            (fields.get("reporter") or {}).get("emailAddress", "")
        )
        reporter_id = self._resolve_user(reporter_email)

        # Resolve assignee
        assignee_email = (
            (fields.get("assignee") or {}).get("emailAddress", "")
        )
        assignee_id = self._resolve_user(assignee_email)

        # Description -> ADF (may already be ADF dict from v3 backup)
        desc_raw = fields.get("description")
        if isinstance(desc_raw, dict) and desc_raw.get("type") == "doc":
            description_adf = desc_raw
        else:
            description_adf = text_to_adf(desc_raw or "")

        payload: dict = {
            "fields": {
                "project": {"key": target_key},
                "summary": summary,
                "issuetype": {"name": itype},
                "description": description_adf,
                "labels": fields.get("labels") or [],
            },
        }

        if priority:
            payload["fields"]["priority"] = {"name": priority}
        if reporter_id:
            payload["fields"]["reporter"] = {"id": reporter_id}
        if assignee_id:
            payload["fields"]["assignee"] = {"id": assignee_id}

        # Components
        components = fields.get("components") or []
        if components:
            payload["fields"]["components"] = [
                {"name": c["name"]}
                for c in components
                if c.get("name")
            ]

        # Fix versions
        fix_versions = fields.get("fixVersions") or []
        if fix_versions:
            payload["fields"]["fixVersions"] = [
                {"name": v["name"]}
                for v in fix_versions
                if v.get("name")
            ]

        return payload

    def _create_issue(self, payload: dict, orig_key: str) -> str:
        """Create an issue, leaving out what Jira refuses.

        Refused optional fields are dropped (the metadata comment still names
        the people and the priority) and a refused description gets simpler
        step by step. Anything else that is refused fails the issue.

        Returns:
            The key of the new issue.

        Raises:
            JiraApiError: If the issue can't be created.
        """
        fields = payload["fields"]
        descriptions = _body_versions(fields["description"])
        fields["description"] = next(descriptions)

        while True:
            try:
                result = self.client.post("/rest/api/3/issue", payload)
            except JiraApiError as exc:
                if exc.status_code != 400:
                    raise
                refused = _refused_fields(exc)
                changed = [
                    name for name in OPTIONAL_FIELDS
                    if name in refused and fields.pop(name, None) is not None
                ]
                if "description" in refused:
                    simpler = next(descriptions, None)
                    if simpler is not None:
                        fields["description"] = simpler
                        changed.append("the description's formatting")
                if not changed:
                    raise
                logger.warning(
                    "  %s: Jira refused %s, trying without. %s",
                    orig_key, " and ".join(changed), exc.body[:300],
                )
                continue
            if not result.get("key"):
                raise JiraApiError(
                    200, "/rest/api/3/issue", "the answer has no issue key",
                )
            return result["key"]

    def _post_text(self, path: str, payload: dict, field: str) -> None:
        """Post a comment or worklog, with a simpler text if Jira refuses it.

        Only the text changes. If Jira refuses the role or group that may see
        the item, the item fails rather than becoming visible to everyone.

        Args:
            path: API path to post to.
            payload: Request body.
            field: Name of the ADF text in the payload.

        Raises:
            JiraApiError: If Jira refuses every version.
        """
        refusal = None
        for version in _body_versions(payload[field]):
            try:
                self.client.post(path, {**payload, field: version})
            except JiraApiError as exc:
                if exc.status_code != 400:
                    raise
                refusal = exc
                continue
            if refusal:
                logger.warning(
                    "  %s: posted without its pictures or formatting, which "
                    "Jira refused. %s", path, refusal.body[:300],
                )
            return
        raise refusal

    @staticmethod
    def _build_metadata_text(
        orig_key: str, fields: dict,
    ) -> str:
        """Build a metadata summary from backup fields.

        Includes original key, status, assignee, and other notable
        fields that cannot be set via the API during restore.
        """
        lines = ["--- Backup Metadata ---"]
        lines.append(f"Original Key: {orig_key}")

        # Status
        status_name = (
            (fields.get("status") or {}).get("name")
        )
        if status_name:
            lines.append(f"Status: {status_name}")

        # Resolution
        resolution = (
            (fields.get("resolution") or {}).get("name")
        )
        if resolution:
            lines.append(f"Resolution: {resolution}")

        # Assignee
        assignee = fields.get("assignee") or {}
        assignee_name = assignee.get(
            "displayName",
            assignee.get("emailAddress"),
        )
        if assignee_name:
            lines.append(f"Assignee: {assignee_name}")

        # Reporter
        reporter = fields.get("reporter") or {}
        reporter_name = reporter.get(
            "displayName",
            reporter.get("emailAddress"),
        )
        if reporter_name:
            lines.append(f"Reporter: {reporter_name}")

        # Priority
        priority = (fields.get("priority") or {}).get("name")
        if priority:
            lines.append(f"Priority: {priority}")

        # Security level
        security = (fields.get("security") or {}).get("name")
        if security:
            lines.append(f"Security Level: {security}")

        # Created / Updated / Resolved dates
        if fields.get("created"):
            lines.append(f"Created: {fields['created']}")
        if fields.get("updated"):
            lines.append(f"Updated: {fields['updated']}")
        if fields.get("resolutiondate"):
            lines.append(f"Resolved: {fields['resolutiondate']}")

        # Due date
        if fields.get("duedate"):
            lines.append(f"Due Date: {fields['duedate']}")

        # Story points (common custom fields)
        for cf_key in ("story_points", "customfield_10016"):
            sp = fields.get(cf_key)
            if sp is not None:
                lines.append(f"Story Points: {sp}")
                break

        # Sprint
        sprint = fields.get("sprint") or fields.get(
            "customfield_10020",
        )
        if sprint:
            if isinstance(sprint, list):
                sprint_names = [
                    s.get("name", str(s))
                    if isinstance(s, dict) else str(s)
                    for s in sprint
                ]
                lines.append(f"Sprint: {', '.join(sprint_names)}")
            elif isinstance(sprint, dict):
                lines.append(
                    f"Sprint: {sprint.get('name', str(sprint))}",
                )

        # Epic link
        epic_key = None
        epic_field = fields.get("customfield_10008")
        if isinstance(epic_field, dict):
            epic_key = epic_field.get("key")
        elif isinstance(epic_field, str):
            epic_key = epic_field
        # Also check epic name
        epic_name = fields.get("customfield_10011")
        if epic_key:
            lines.append(f"Epic Link: {epic_key}")
        if epic_name and isinstance(epic_name, str):
            lines.append(f"Epic Name: {epic_name}")

        # Time tracking
        tt = fields.get("timetracking") or {}
        if tt.get("originalEstimate"):
            lines.append(
                f"Original Estimate: {tt['originalEstimate']}",
            )
        if tt.get("timeSpent"):
            lines.append(f"Time Spent: {tt['timeSpent']}")

        # Environment
        env = fields.get("environment")
        if env and isinstance(env, str):
            lines.append(f"Environment: {env}")

        lines.append("--- End Metadata ---")
        return "\n".join(lines)

    def _post_metadata_comment(
        self,
        cloud_key: str,
        orig_key: str,
        fields: dict,
    ) -> None:
        """Post a comment with backup metadata to the restored issue."""
        text = self._build_metadata_text(orig_key, fields)
        try:
            self.client.post(
                f"/rest/api/3/issue/{cloud_key}/comment",
                {"body": text_to_adf(text)},
            )
        except JiraApiError as exc:
            logger.warning(
                "  Could not add metadata comment to %s: %s",
                cloud_key, exc,
            )

    def _resolve_user(self, email: str) -> str | None:
        """Look up Cloud accountId by email, with caching."""
        if not email or email in self._no_account:
            return None

        _, cached_id = self.progress.get_cached_user(email)
        if cached_id:
            return cached_id

        try:
            result = self.client.get(
                "/rest/api/3/user/search",
                params={"query": email},
            )
        except JiraApiError as exc:
            logger.warning("  Could not look up %s: %s", email, exc)
            # A refusal (no right to browse users) will not change during the
            # run. After any other failure the next issue asks again.
            if 400 <= exc.status_code < 500:
                self._no_account.add(email)
            return None

        # result is a list when successful
        account_id = (
            _pick_user(result, email) if isinstance(result, list) else None
        )
        if account_id:
            self.progress.cache_user(email, account_id)
        else:
            self._no_account.add(email)
        return account_id

    # ------------------------------------------------------------------
    # Phase 2 — Issue Links
    # ------------------------------------------------------------------

    def _phase_restore_links(
        self, backup_dir: str, dry_run: bool,
    ) -> None:
        """Restore issue links (outward-only to avoid duplicates)."""
        logger.info("\n[PHASE 2] Restoring issue links...")

        issues_path = os.path.join(backup_dir, "issues.json")
        if not os.path.exists(issues_path):
            logger.warning("  issues.json not found — skipping.")
            return

        issues = load_json(issues_path)
        in_backup = {issue["key"] for issue in issues}
        ok = fail = skip = waiting = 0

        for issue in issues:
            orig_key = issue["key"]
            links = (
                (issue.get("fields", {}) or {})
                .get("issuelinks") or []
            )

            for link in links:
                # Process outward only — avoids duplicate links
                outward = link.get("outwardIssue")
                if not outward:
                    continue

                link_type = (
                    (link.get("type") or {}).get("name", "Relates")
                )
                orig_target = outward.get("key")
                if orig_target not in in_backup:
                    logger.debug(
                        "  Outside the backup: %s -> %s",
                        orig_key, orig_target,
                    )
                    skip += 1
                    continue
                cloud_source = self.progress.get_cloud_key(orig_key)
                cloud_target = self.progress.get_cloud_key(
                    orig_target or "",
                )

                if not cloud_source or not cloud_target:
                    logger.debug(
                        "  Missing mapping: %s -> %s",
                        orig_key, orig_target,
                    )
                    waiting += 1
                    continue

                # Build unique link ID for dedup
                link_id = (
                    f"{cloud_source}_{link_type}_{cloud_target}"
                )
                if self.progress.is_item_done("links", link_id):
                    skip += 1
                    continue

                payload = {
                    "type": {"name": link_type},
                    "inwardIssue": {"key": cloud_source},
                    "outwardIssue": {"key": cloud_target},
                }

                if dry_run:
                    logger.info(
                        "  [DRY] %s -[%s]-> %s",
                        cloud_source, link_type, cloud_target,
                    )
                    ok += 1
                    continue

                try:
                    self.client.post(
                        "/rest/api/3/issueLink", payload,
                    )
                    self.progress.mark_item_done("links", link_id)
                    logger.info(
                        "  Linked: %s -[%s]-> %s",
                        cloud_source, link_type, cloud_target,
                    )
                    ok += 1
                except JiraApiError as exc:
                    logger.error("  Link failed: %s", exc)
                    fail += 1

        logger.info(
            "  Done — Linked: %d, Skipped: %d, Failed: %d",
            ok, skip, fail,
        )
        self._note_missing("links", fail, waiting)

    # ------------------------------------------------------------------
    # Phase 3 — Comments
    # ------------------------------------------------------------------

    def _phase_restore_comments(
        self, backup_dir: str, dry_run: bool,
    ) -> None:
        """Restore comments with author attribution text."""
        logger.info("\n[PHASE 3] Restoring comments...")

        issues_path = os.path.join(backup_dir, "issues.json")
        if not os.path.exists(issues_path):
            logger.warning("  issues.json not found — skipping.")
            return

        issues = load_json(issues_path)
        ok = fail = waiting = 0

        for issue in issues:
            orig_key = issue["key"]
            comments = (
                ((issue.get("fields", {}) or {})
                 .get("comment") or {})
                .get("comments") or []
            )
            cloud_key = self.progress.get_cloud_key(orig_key)
            if not cloud_key:
                waiting += len(comments)
                continue

            for i, comment in enumerate(comments):
                comment_id = f"{orig_key}_comment_{i}"
                if self.progress.is_item_done(
                    "comments", comment_id,
                ):
                    continue

                author = (
                    (comment.get("author") or {})
                    .get("displayName", "Unknown")
                )
                created = comment.get("created", "")[:10]

                # Author attribution — Cloud API doesn't allow setting the
                # comment author, so prepend it as text. The body is ADF
                # (v3 API); preserve it rather than stringifying the dict.
                attribution = f"[Originally by {author} on {created}]"
                payload = {
                    "body": _adf_with_attribution(
                        attribution, comment.get("body"),
                    ),
                    **_restrictions(comment),
                }

                if dry_run:
                    logger.info(
                        "  [DRY] Comment on %s by %s",
                        cloud_key, author,
                    )
                    ok += 1
                    continue

                try:
                    self._post_text(
                        f"/rest/api/3/issue/{cloud_key}/comment",
                        payload, "body",
                    )
                    self.progress.mark_item_done(
                        "comments", comment_id,
                    )
                    ok += 1
                except JiraApiError as exc:
                    logger.error(
                        "  Comment failed on %s: %s",
                        cloud_key, exc,
                    )
                    fail += 1

        logger.info(
            "  Done — Comments: %d, Failed: %d", ok, fail,
        )
        self._note_missing("comments", fail, waiting)

    # ------------------------------------------------------------------
    # Phase 4 — Worklogs
    # ------------------------------------------------------------------

    def _phase_restore_worklogs(
        self, backup_dir: str, dry_run: bool,
    ) -> None:
        """Restore worklogs with author attribution text."""
        logger.info("\n[PHASE 4] Restoring worklogs...")

        worklogs_path = os.path.join(
            backup_dir, "worklogs", "worklogs.json",
        )
        if not os.path.exists(worklogs_path):
            logger.warning("  worklogs.json not found — skipping.")
            return

        worklogs = load_json(worklogs_path)
        ok = fail = waiting = 0

        for orig_key, logs in worklogs.items():
            cloud_key = self.progress.get_cloud_key(orig_key)
            if not cloud_key:
                logger.debug(
                    "  No mapping for %s — skipping worklogs",
                    orig_key,
                )
                waiting += sum(
                    1 for log in logs if log.get("timeSpentSeconds")
                )
                continue

            for i, log in enumerate(logs):
                log_id = f"{orig_key}_worklog_{i}"
                if self.progress.is_item_done("worklogs", log_id):
                    continue

                author = (
                    (log.get("author") or {})
                    .get("displayName", "Unknown")
                )
                # Jira takes only this format: milliseconds, and an offset
                # without a colon.
                started = log.get("started") or datetime.now(
                    timezone.utc,
                ).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
                seconds = log.get("timeSpentSeconds", 0)

                if not seconds:
                    continue

                # Attribution prepended as text; preserve the original ADF
                # worklog comment rather than stringifying the dict.
                attribution = f"[Originally logged by {author}]"
                payload = {
                    "timeSpentSeconds": seconds,
                    "started": started,
                    "comment": _adf_with_attribution(
                        attribution, log.get("comment"),
                    ),
                    **_restrictions(log),
                }

                if dry_run:
                    logger.info(
                        "  [DRY] Worklog on %s: %ds by %s",
                        cloud_key, seconds, author,
                    )
                    ok += 1
                    continue

                try:
                    self._post_text(
                        f"/rest/api/3/issue/{cloud_key}/worklog",
                        payload, "comment",
                    )
                    self.progress.mark_item_done(
                        "worklogs", log_id,
                    )
                    ok += 1
                except JiraApiError as exc:
                    logger.error(
                        "  Worklog failed on %s: %s",
                        cloud_key, exc,
                    )
                    fail += 1

        logger.info(
            "  Done — Worklogs: %d, Failed: %d", ok, fail,
        )
        self._note_missing("worklogs", fail, waiting)

    # ------------------------------------------------------------------
    # Phase 5 — Attachments
    # ------------------------------------------------------------------

    def _phase_restore_attachments(
        self, backup_dir: str, dry_run: bool,
    ) -> None:
        """Upload attachments, skipping files that are already there."""
        logger.info("\n[PHASE 5] Uploading attachments...")

        att_base = os.path.join(backup_dir, "attachments")
        if not os.path.isdir(att_base):
            logger.warning("  attachments/ dir not found — skipping.")
            return

        names = attachment_names(backup_dir)
        ok = fail = skip = waiting = 0

        for orig_key in sorted(os.listdir(att_base)):
            issue_dir = os.path.join(att_base, orig_key)
            if not os.path.isdir(issue_dir):
                continue

            files = sorted(
                f for f in os.listdir(issue_dir)
                if os.path.isfile(os.path.join(issue_dir, f))
            )
            cloud_key = self.progress.get_cloud_key(orig_key)
            if not cloud_key:
                logger.debug(
                    "  No mapping for %s — skipping attachments",
                    orig_key,
                )
                waiting += len(files)
                continue

            recorded = {
                f for f in files
                if self.progress.is_item_done("attachments", f"{orig_key}_{f}")
            }
            skip += len(recorded)
            if len(recorded) == len(files):
                continue

            logger.info(
                "  %s -> %s: %d file(s)",
                orig_key, cloud_key, len(files) - len(recorded),
            )

            # What is on the issue beyond the recorded uploads got there just
            # before a crash, or by hand. Each such file stands for one of ours.
            unrecorded = attached_files(self.client, cloud_key)
            unrecorded.subtract(
                backup_file(os.path.join(issue_dir, f), names) for f in recorded
            )

            for fname in files:
                if fname in recorded:
                    continue
                file_path = os.path.join(issue_dir, fname)
                name_and_size = backup_file(file_path, names)
                clean_name = name_and_size[0]
                att_id = f"{orig_key}_{fname}"

                if unrecorded[name_and_size] > 0:
                    logger.debug(
                        "    Skip (exists): %s", clean_name,
                    )
                    unrecorded[name_and_size] -= 1
                    self.progress.mark_item_done("attachments", att_id)
                    skip += 1
                    continue

                if dry_run:
                    logger.info(
                        "    [DRY] Upload: %s", clean_name,
                    )
                    ok += 1
                    continue

                try:
                    self.client.upload_file(
                        f"/rest/api/3/issue/{cloud_key}/attachments",
                        file_path,
                        filename=clean_name,
                    )
                    self.progress.mark_item_done(
                        "attachments", att_id,
                    )
                    logger.info("    Uploaded: %s", clean_name)
                    ok += 1
                except (JiraApiError, Exception) as exc:
                    logger.error(
                        "    Upload failed %s: %s",
                        clean_name, exc,
                    )
                    fail += 1

        logger.info(
            "  Done — Uploaded: %d, Skipped: %d, Failed: %d",
            ok, skip, fail,
        )
        self._note_missing("attachments", fail, waiting)

    # ------------------------------------------------------------------
    # Phase 6 — Statuses (best-effort, opt-in)
    # ------------------------------------------------------------------

    def _phase_restore_statuses(
        self, backup_dir: str, dry_run: bool,
    ) -> None:
        """Best-effort: move each restored issue to its original status.

        Newly created issues always start at the project's initial status.
        This attempts a single workflow transition whose target status name
        matches the backed-up status. It is deliberately conservative:

          - Only a direct, single-hop transition is used. Statuses that need
            a multi-step path (e.g. To Do -> In Progress -> Done where Done
            is not directly available) are left at the initial status.
          - Transitions gated by a screen with required fields will fail and
            are logged, not forced.

        Because transitions can fire workflow rules and notifications, this
        phase is opt-in (not part of the default phase set).
        """
        logger.info("\n[PHASE 6] Restoring statuses (best-effort)...")

        issues_path = os.path.join(backup_dir, "issues.json")
        if not os.path.exists(issues_path):
            logger.warning("  issues.json not found — skipping.")
            return

        issues = load_json(issues_path)
        ok = skip = fail = waiting = 0

        for issue in issues:
            orig_key = issue["key"]
            desired = (
                ((issue.get("fields") or {}).get("status") or {}).get("name")
            )
            if not desired:
                continue

            cloud_key = self.progress.get_cloud_key(orig_key)
            if not cloud_key:
                waiting += 1
                continue

            item_id = f"{orig_key}_status"
            if self.progress.is_item_done("statuses", item_id):
                skip += 1
                continue

            if dry_run:
                logger.info(
                    "  [DRY] %s -> set status '%s'", cloud_key, desired,
                )
                ok += 1
                continue

            try:
                current = (
                    (self.client.get(
                        f"/rest/api/3/issue/{cloud_key}",
                        params={"fields": "status"},
                    ).get("fields") or {}).get("status") or {}
                ).get("name")

                if current and current.lower() == desired.lower():
                    self.progress.mark_item_done("statuses", item_id)
                    skip += 1
                    continue

                data = self.client.get(
                    f"/rest/api/3/issue/{cloud_key}/transitions",
                )
                match = next(
                    (
                        t for t in data.get("transitions", [])
                        if (t.get("to") or {}).get("name", "").lower()
                        == desired.lower()
                    ),
                    None,
                )
                if not match:
                    logger.warning(
                        "  %s: status '%s' not reachable in one transition "
                        "from '%s' — left as-is.",
                        cloud_key, desired, current,
                    )
                    skip += 1
                    continue

                self.client.post(
                    f"/rest/api/3/issue/{cloud_key}/transitions",
                    {"transition": {"id": match["id"]}},
                )
                self.progress.mark_item_done("statuses", item_id)
                logger.info(
                    "  %s -> '%s'", cloud_key, desired,
                )
                ok += 1
            except JiraApiError as exc:
                logger.error(
                    "  Status transition failed for %s: %s",
                    cloud_key, exc,
                )
                fail += 1

        logger.info(
            "  Done — Transitioned: %d, Skipped: %d, Failed: %d",
            ok, skip, fail,
        )
        self._note_missing("statuses", fail, waiting)
