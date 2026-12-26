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
a second run skips those and tries the rest again. Nothing is created twice:
if the answer to a request gets lost, the restore looks into Jira before it
sends it again, in the same run or in the next one.

Known Jira Cloud API limitations:
  - Cannot set created/updated timestamps
  - Cannot set original author on comments/worklogs
  - Issue keys are reassigned by Cloud (tracked in key_mapping.json)
  - Status resets to project default on create
  - Changelog/history cannot be imported
"""

import contextlib
import json
import logging
import os
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timezone
from typing import Any

from requests.exceptions import ReadTimeout, RequestException

from jira_tool.adf import text_to_adf
from jira_tool.api_client import (
    MAX_FAILED_READS,
    JiraApiError,
    JiraClient,
    UnconfirmedError,
)
from jira_tool.attachments import IssueFiles, backup_file
from jira_tool.backup import _problems, _shorten, is_left_out, lost_attachments
from jira_tool.config import JiraConfig
from jira_tool.export import (
    EPIC_LINK_ID,
    STORY_POINTS_ID,
    _epic_link,
    _story_points,
    find_field_ids,
)
from jira_tool.folders import locked, read_manifest, replaced_backups
from jira_tool.progress import (
    ProgressTracker,
    RestoreError,
    check_mapping,
    check_target,
)
from jira_tool.utils import attachment_names, issue_summary, iter_issues, load_json

logger = logging.getLogger("jira_tool")

# Fields an issue can do without. Components and versions are not among them:
# they have to exist in the target project, and a second run adds the issue
# once they do.
OPTIONAL_FIELDS = ("assignee", "reporter", "priority", "labels")

METADATA_TITLE = "--- Backup Metadata ---"

# What tells whose an issue is if the answer to its creation got lost.
LOOK_AT = ["summary", "description", "issuetype", "parent", "labels"]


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


def _parent_key(issue: dict) -> str | None:
    """Return the key of the issue that a sub-task of the backup belongs to."""
    fields = issue.get("fields") or {}
    parent = (fields.get("parent") or {}).get("key")
    # Try epic link custom field as fallback
    epic_field = fields.get("customfield_10008")
    if not parent and isinstance(epic_field, dict):
        parent = epic_field.get("key")
    return parent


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


def _plain(node: object) -> str:
    """Return the text of an ADF body without white space, to compare two.

    Jira needn't give a body back as it was sent: nodes can get ids, and a
    mention the name that the person has now. The text nodes stay.
    """
    if isinstance(node, list):
        return "".join(_plain(child) for child in node)
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return "".join((node.get("text") or "").split())
    return _plain(node.get("content"))


def _is_metadata_of(orig_key: str, comment: dict) -> bool:
    """True if this is the comment in which a restore notes an issue's metadata.

    If the backup is of a project that was restored itself, its issues have
    such comments, too. Those begin with "[Originally by" now.
    """
    begin = "".join(f"{METADATA_TITLE}Original Key: {orig_key}".split())
    return _plain(comment.get("body")).startswith(begin)


def _minute(started: str | None) -> int | str | None:
    """Return the start of a worklog in minutes, to compare two of them.

    Jira gives it in its own time zone, whatever zone it was sent in.
    """
    try:
        moment = datetime.strptime(started or "", "%Y-%m-%dT%H:%M:%S.%f%z")
    except ValueError:
        return started
    return int(moment.timestamp()) // 60


def _number(issue_key: str) -> int:
    """Return the number in an issue key."""
    return int(issue_key.rsplit("-", 1)[1])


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


def _description(issue: dict) -> dict:
    """Return an issue's description as ADF, which a v3 backup already has."""
    description = (issue.get("fields") or {}).get("description")
    if isinstance(description, dict) and description.get("type") == "doc":
        return description
    return text_to_adf(description or "")


def _comment_payload(comment: dict) -> dict:
    """Build the request that restores a comment.

    The Cloud API doesn't allow setting the author, so the name is prepended
    as text. The body is ADF (v3 API); preserve it rather than stringifying
    the dict.
    """
    author = (comment.get("author") or {}).get("displayName", "Unknown")
    created = comment.get("created", "")[:10]
    return {
        "body": _adf_with_attribution(
            f"[Originally by {author} on {created}]", comment.get("body"),
        ),
        **_restrictions(comment),
    }


def _worklog_payload(log: dict) -> dict:
    """Build the request that restores a worklog, with the author as text."""
    author = (log.get("author") or {}).get("displayName", "Unknown")
    # Jira takes only this format: milliseconds, and an offset without a colon.
    started = log.get("started") or datetime.now(
        timezone.utc,
    ).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
    return {
        "timeSpentSeconds": log.get("timeSpentSeconds", 0),
        "started": started,
        "comment": _adf_with_attribution(
            f"[Originally logged by {author}]", log.get("comment"),
        ),
        **_restrictions(log),
    }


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
        # The same for what the backup itself doesn't have.
        self._lacking: dict[str, int] = {}
        # Fields that Jira refused for an issue, by its key in the backup.
        self._refused: dict[str, set[str]] = {}
        self._manifest: dict | None = None
        # Ids of the custom fields for story points and the epic link.
        self._field_ids = [STORY_POINTS_ID], [EPIC_LINK_ID]
        # Number of the first issue whose creation Jira has confirmed in this run.
        self._first_number: int | None = None
        # Addresses without an account. Kept for this run only: the user may
        # have been invited by the time of the next one.
        self._no_account: set[str] = set()
        # Those among them for which Jira refused to look.
        self._not_looked_up: set[str] = set()
        # How often this run got no usable answer about an address.
        self._no_answer: Counter[str] = Counter()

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
            dry_run: If True, log what would be written, and only read.
            phases: Override which phases to run. Keys: "issues",
                "links", "comments", "worklogs", "attachments".
                Default: all enabled.

        Returns:
            True if everything the chosen phases had to do is done, the backup
            had it all, and nobody has deleted an issue of an earlier run.

        Raises:
            RestoreError: If the restore can't start or go on.
        """
        run = phases or {
            "issues": True,
            "links": True,
            "comments": True,
            "worklogs": True,
            "attachments": True,
        }
        if not any(run.values()):
            raise RestoreError("No phase is selected, so there is nothing to restore.")
        if not os.path.exists(os.path.join(backup_dir, "issues.json")):
            raise RestoreError(
                f"{backup_dir} has no issues.json, so it is not a backup folder."
            )
        # Two restores at once would create everything twice, and a new backup
        # of the same name must not take the place of the one that is read here.
        with contextlib.nullcontext(True) if dry_run else locked(backup_dir) as is_free:
            if not is_free:
                raise RestoreError(
                    f"Another backup or restore is using {backup_dir} right now."
                )
            return self._run_phases(backup_dir, target_project_key, dry_run, run)

    def _run_phases(
        self, backup_dir: str, target_project_key: str, dry_run: bool, run: dict[str, bool],
    ) -> bool:
        """Do what `restore_project` says, once nobody else is in the way."""
        self.progress.load()
        self.client.max_failed_reads = MAX_FAILED_READS
        self._check_can_start(target_project_key)
        self._check_replaced(backup_dir)
        self._not_restored = {}
        self._lacking = {}
        self._refused = {}
        self._first_number = None
        self._manifest = read_manifest(backup_dir)

        logger.info("=" * 55)
        logger.info("  Restore to: %s", target_project_key)
        logger.info("  Jira Cloud: %s", self.config.jira_url)
        logger.info("  Backup dir: %s", backup_dir)
        logger.info("  Dry run:    %s", dry_run)
        logger.info("=" * 55)
        self._announce_gaps(backup_dir)

        try:
            self._check_still_there(target_project_key)
            self._settle_issues(backup_dir, target_project_key)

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
            self._report_refused_fields()
            logger.error("\n[!] Connection to Jira lost: %s", exc)
            logger.error(
                "    Run the same restore again to go on from here.",
            )
            return False

        self._report_refused_fields()
        if self._not_restored:
            logger.warning(
                "\n[!] %s:",
                "A restore would leave out" if dry_run else "Restore finished, but not restored",
            )
            for phase, count in self._not_restored.items():
                logger.warning("    %d %s", count, phase)
            logger.warning(
                "    The reasons are above.%s", "" if dry_run else
                " The same command tries again what another run can still restore, "
                "and skips finished items.",
            )
        if self._lacking:
            logger.warning("\n[!] The backup itself lacks something that the project had:")
            for what, count in self._lacking.items():
                logger.warning("    %d %s", count, what)
            logger.warning(
                "    Another run can't bring that back. If the source project "
                "still exists, make a new backup.",
            )
        is_complete = not (self._not_restored or self._lacking)
        if dry_run:
            logger.info("\nDry run finished. Nothing was written.")
        elif is_complete:
            logger.info("\n[OK] Restore complete.")
        return is_complete

    def _report_refused_fields(self) -> None:
        """Say how many issues this run could create only without a field."""
        without = Counter(
            name for orig_key, names in self._refused.items()
            if self.progress.is_issue_created(orig_key) for name in sorted(names)
        )
        if without:
            logger.warning(
                "\n[!] Jira refused some fields. Their values are only in the metadata comments:",
            )
        for name, count in without.items():
            logger.warning("    %d issue(s) without %s", count, name)

    def _check_can_start(self, target_key: str) -> None:
        """Stop before anything is written if the state belongs elsewhere."""
        says_where = self.progress.target is not None
        check_target(self.client, self.progress, target_key)
        if self.progress.key_mapping and not says_where:
            check_mapping(self.client, self.progress)

    def _check_replaced(self, backup_dir: str) -> None:
        """Stop if this backup has replaced one whose restore can go on.

        With BACKUP_FOLDER_NAME={KEY} a new backup gets the path of the old
        one, which is moved aside with the state of its restore. The command
        that is meant to go on with that restore would create it all again.
        """
        if self.progress.has_state:
            return
        for folder in replaced_backups(backup_dir):
            earlier = ProgressTracker(folder, dry_run=True)
            created = list(earlier.key_mapping.values())[:100]
            if not created or not earlier.belongs_to(**self.progress.target):
                continue
            try:
                is_there = self.client.read_issues(created, ["summary"])
            except (JiraApiError, RequestException) as exc:
                raise RestoreError(f"Can't look for earlier issues: {exc}") from exc
            if is_there:
                raise RestoreError(
                    f"The backup that was here before is now {folder}, and it was "
                    f"restored into {earlier.target_project} already. To go on with "
                    "that restore, use that folder. To restore this newer backup as "
                    "well, which creates every issue a second time, move "
                    "key_mapping.json and restore_progress.json out of it first."
                )

    def _check_still_there(self, target_key: str) -> None:
        """Report the issues of earlier runs that somebody has deleted since.

        They are not created again: whoever deleted them had a reason, and the
        state doesn't tell a trial that is over from a mistake.

        Raises:
            RestoreError: If none of them is left, so that nothing would happen.
        """
        orig_keys = {cloud: orig for orig, cloud in self.progress.key_mapping.items()}
        cloud_keys = list(orig_keys)
        gone: list[str] = []
        unclear = 0
        for start in range(0, len(cloud_keys), 100):
            block = cloud_keys[start:start + 100]
            try:
                gone += self._find_gone(block)
            except JiraApiError as exc:
                logger.warning(
                    "  Can't tell whether %s to %s are still there: %s", block[0], block[-1], exc,
                )
                unclear += len(block)
        if gone and len(gone) == len(cloud_keys):
            raise RestoreError(
                f"This backup was already restored into {target_key}, but none of the "
                f"{len(gone)} issue(s) is there any more, or this account can't see them. "
                "To create them again, move key_mapping.json and restore_progress.json out "
                "of the backup folder first."
            )
        if gone:
            logger.warning(
                "  [!] %d issue(s) that were restored earlier are not in %s any more, or this "
                "account can't see them. They are not created again: %s", len(gone), target_key,
                _shorten([f"{orig_keys[key]} ({key})" for key in gone]),
            )
        self._note_missing(f"issues of earlier runs that are gone from {target_key}", len(gone))
        self._note_missing("issues of earlier runs that could not be looked for", unclear)

    def _find_gone(self, keys: list[str]) -> list[str]:
        """Return those of up to 100 issue keys that lead to no issue any more.

        If an issue was moved, or its project has another key now, the answer
        gives only the new one and doesn't say which issue that was.

        Raises:
            JiraApiError: If Jira doesn't say.
        """
        there = {issue["key"] for issue in self.client.read_issues(keys, ["summary"])}
        missing = [key for key in keys if key not in there]
        if len(there) == len(keys):
            return []
        if len(there) + len(missing) == len(keys):
            return missing
        half = len(keys) // 2
        return self._find_gone(keys[:half]) + self._find_gone(keys[half:])

    @staticmethod
    def _load_issues(issues_path: str) -> list[dict]:
        """Read issues.json.

        Raises:
            RestoreError: If it is damaged. That is noticed before anything is
                written, because every phase reads the file first.
        """
        try:
            issues = load_json(issues_path)
            if not all("key" in issue for issue in issues):
                raise ValueError("an issue has no key")
            return issues
        except (TypeError, ValueError) as exc:
            raise RestoreError(
                f"{issues_path} is damaged ({exc}), so this backup can't be "
                "restored. Use another one."
            ) from exc

    # ------------------------------------------------------------------
    # What the backup lacks
    # ------------------------------------------------------------------

    def _announce_gaps(self, backup_dir: str) -> None:
        """Say what the backup itself knows to be missing from it."""
        if self._manifest is None:
            logger.warning(
                "  [!] This backup has no readable manifest.json, so it was "
                "interrupted or damaged. Parts of the project may be missing.",
            )
            return
        for problem in _problems(self._manifest, backup_dir):
            logger.warning("  [!] About this backup: %s", problem)

    def _could_not_read(self, what: str) -> set[str]:
        """Return the issues whose comments or worklogs the backup failed to read."""
        verification = (self._manifest or {}).get("verification") or {}
        gaps = [str(gap).split() for gap in verification.get("not_read") or []]
        return {gap[0] for gap in gaps if gap[1:] == [what]}

    def _note_lacking(self, what: str, count: int) -> None:
        """Remember what a phase could not find in the backup."""
        if count > 0:
            self._lacking[what] = count

    # ------------------------------------------------------------------
    # Nothing is created twice
    # ------------------------------------------------------------------

    def _create_once(
        self,
        phase: str,
        item_id: str,
        send: Callable[[], Any],
        find: Callable[[], Any],
        note: Any = None,
        used: int = 0,
    ) -> Any:
        """Create an item, unless an earlier attempt has done it already.

        The state names the item before it is sent. So however this run ends,
        the next one knows that it has to look first.

        Args:
            phase: Phase of the item.
            item_id: Its id, both as for `ProgressTracker.mark_item_done`.
            send: Sends the item.
            find: Looks for it in Jira; returns something false if it isn't
                there.
            note: What helps to find the item, also in a later run.
            used: Attempts that were made earlier in this run.

        Returns:
            What `send` or `find` returned.

        Raises:
            JiraApiError: If the item isn't there. If nobody can tell, the
                state goes on naming it.
        """
        if self.progress.is_unconfirmed(phase, item_id):
            found = find()
            if found:
                return found
        self.progress.mark_unconfirmed(phase, item_id, note)
        try:
            return self.client.send_once(send, find, used)
        except UnconfirmedError:
            raise
        except JiraApiError:
            self.progress.clear_unconfirmed(phase, item_id)
            raise

    def _settle_issues(self, backup_dir: str, target_key: str) -> None:
        """Find out about issues of which an earlier run couldn't tell.

        This comes first, because everything else goes by the key mapping.
        """
        unclear = set(self.progress.unconfirmed("issues"))
        if not unclear:
            return
        logger.info("\n[+] Looking for issues that the last run may have created...")
        issues = [i for i in iter_issues(backup_dir) if i["key"] in unclear]
        for issue in issues:
            orig_key = issue["key"]
            try:
                cloud_key = self._find_issue(
                    target_key, issue, self._has_rival(issue, issues), is_last_chance=False,
                )
            except JiraApiError as exc:
                logger.warning("  Can't tell yet about %s: %s", orig_key, exc)
                continue
            if cloud_key:
                self.progress.map_key(orig_key, cloud_key)
                logger.info("  Found: %s -> %s", orig_key, cloud_key)
            else:
                self.progress.clear_unconfirmed("issues", orig_key)
                logger.info("  %s was not created", orig_key)

    def _newest_issues(self, project: str, count: int) -> list[dict]:
        """Return the issues with the highest numbers that search knows of."""
        path = "/rest/api/3/search/jql"
        data = self.client.post(path, {
            "jql": f'project = "{project}" ORDER BY key DESC',
            "fields": LOOK_AT, "maxResults": count,
        })
        if "issues" not in data:
            raise JiraApiError(200, path, "the answer has no list of issues")
        return data["issues"]

    def _has_rival(self, issue: dict, issues: list[dict]) -> bool:
        """True if another issue with this summary is an open question as well."""
        return any(
            self.progress.is_unconfirmed("issues", other["key"])
            and other["key"] != issue["key"]
            and issue_summary(other) == issue_summary(issue)
            for other in issues
        )

    def _find_issue(
        self, project: str, issue: dict, has_rival: bool, is_last_chance: bool,
    ) -> str | None:
        """Look for an issue that was created although its answer got lost.

        It has exactly the same summary, a higher number than any issue had
        before it was sent, and no place in the key mapping. A sub-task has the
        same parent, too. Search can be minutes behind, so the numbers that come
        next are read directly.

        Which one comes next is certain only after a run has created an issue.
        Before that, issues with higher numbers may have been deleted, and
        numbers are never used again. Then the issue is close to those that were
        created after it. Search is the last resort.

        Args:
            project: Project to look in.
            issue: The issue in the backup.
            has_rival: True if what is found could be another issue of the
                backup, see `_has_rival`. Then type, text and labels have to be
                the same, too.
            is_last_chance: True if the issue is to be created if it isn't
                found, even if its number could be any.

        Returns:
            Its key, or None if it isn't there.

        Raises:
            JiraApiError: If Jira doesn't say, or if that can't be told.
        """
        sent = self.progress.unconfirmed("issues")[issue["key"]]
        after: int = sent["after"]
        # Numbers, not keys: they stay if the project gets another key.
        known = {_number(key) for key in self.progress.key_mapping.values()}
        fields = issue.get("fields") or {}
        parent = _is_subtask(issue) and self.progress.get_cloud_key(_parent_key(issue) or "")

        def candidates(issues: list[dict]) -> list[dict]:
            return [
                found for found in issues
                if (found.get("fields") or {}).get("summary") == issue_summary(issue)
                and _number(found["key"]) > after and _number(found["key"]) not in known
                and not (
                    parent and _parent_key(found)
                    and _number(_parent_key(found)) != _number(parent)
                )
            ]

        def read(numbers: Sequence[int]) -> tuple[list[dict], bool]:
            """Return the issues with these numbers, and whether any is taken."""
            unknown = [f"{project}-{n}" for n in numbers if n not in known]
            issues = self.client.read_issues(unknown, LOOK_AT) if unknown else []
            return issues, bool(issues) or len(unknown) < len(numbers)

        found: list[dict] = []
        start, is_taken = after + 1, True
        while is_taken and (has_rival or not found):
            issues, is_taken = read(range(start, start + 100))
            found += candidates(issues)
            start += 100
        later = sorted(number for number in known if number > after)
        if later and (has_rival or not found):
            # Numbers may be missing in between: deleted issues had them, and Jira uses
            # one up for each issue that it refuses. The rest is known but for a few.
            free = [
                n for n in range(max(start, later[0] - 100), later[-1] + 101) if n not in known
            ]
            for n in range(0, len(free), 100):
                found += candidates(read(free[n:n + 100])[0])
        if has_rival or not found:
            found += candidates(self._newest_issues(project, 100))
        if not (found or later or sent["exact"] or is_last_chance):
            raise JiraApiError(
                200, f"/rest/api/3/project/{project}",
                "nothing shows yet which number the issue would have",
            )
        if found and has_rival:
            texts = {_plain(body) for body in _body_versions(_description(issue))}
            # Jira may have refused the labels.
            labels = [sorted(fields.get("labels") or []), []]
            same = [
                i for i in found
                if _plain(i["fields"].get("description")) in texts
                and sorted(i["fields"].get("labels") or []) in labels
                and _issue_type(i).get("name") == _issue_type(issue).get("name", "Task")
            ]
            if not same:
                # Not "it isn't there": Jira gives the name of a type in the language
                # of the account, and a rule can have changed the text or the labels.
                raise JiraApiError(
                    200, f"/rest/api/3/issue/{found[0]['key']}",
                    "it can't be told whose it is: it has this summary, but another "
                    "type, text or label",
                )
            found = same
        return min((i["key"] for i in found), key=_number, default=None)

    def _note_missing(self, phase: str, failed: int, waiting: int = 0) -> None:
        """Remember what a phase could not restore, for the final report.

        Args:
            phase: Name of the phase, which is also what it restores, or another
                name for what is missing.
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
            logger.warning("  issues.json not found - skipping.")
            return

        issues = self._load_issues(issues_path)
        ok = skip = fail = no_metadata = 0
        self._announce_losses(issues, target_key)
        counted = (self._manifest or {}).get("verification") or {}
        expected = counted.get("issues_expected") or 0
        # The same slack as in the backup, because Jira's count is approximate.
        if len(issues) < expected * 0.99:
            self._note_lacking("issues", expected - len(issues))
        self._field_ids = find_field_ids(backup_dir, issues)
        self._find_unrecorded_metadata()
        # The highest number in the target: whatever is created now is above it.
        newest: int | None = None
        # Issues that are looked for again at the end of their pass, and how
        # often each was sent before that.
        postponed: dict[str, int] = {}

        # Two-pass: non-subtasks first, then subtasks
        # Why: subtasks need parent key mapping to exist
        for pass_num, pass_label in enumerate(
            ["non-subtask", "subtask"]
        ):
            queue = [
                issue for issue in sorted(issues, key=_issue_sort_key)
                if _is_subtask(issue) == (pass_num == 1)
            ]
            for issue in queue:
                orig_key = issue["key"]
                fields = issue.get("fields", {}) or {}
                is_subtask = _is_subtask(issue)

                # Skip already-created issues
                if self.progress.is_issue_created(orig_key):
                    skip += 1
                    logger.debug(
                        "  Skip (exists): %s -> %s",
                        orig_key,
                        self.progress.get_cloud_key(orig_key),
                    )
                    if not self._restore_metadata(
                        orig_key, fields, dry_run, is_new=False,
                    ):
                        no_metadata += 1
                    continue

                try:
                    payload = self._build_issue_payload(
                        issue, target_key,
                    )
                except JiraApiError as exc:
                    # Without its people it would stay like that, because the next
                    # run skips the issues that are there.
                    logger.error(
                        "  Failed %s: can't look up its people: %s", orig_key, exc,
                    )
                    fail += 1
                    continue

                # Subtask parent linking
                if is_subtask:
                    orig_parent = _parent_key(issue)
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
                    logger.info(
                        "  [DRY] %s - %s", orig_key, issue_summary(issue)[:60],
                    )
                    self.progress.map_key(
                        orig_key, f"DRY-{orig_key}",
                    )
                    ok += 1
                    continue

                if newest is None:
                    newest = self._newest_number(target_key)
                try:
                    cloud_key = self._create_once(
                        "issues", orig_key,
                        send=lambda: self._create_issue(payload, orig_key),
                        find=lambda: self._find_issue(
                            target_key, issue, self._has_rival(issue, issues),
                            is_last_chance=orig_key in postponed,
                        ),
                        note={"after": newest, "exact": self._first_number is not None},
                        used=postponed.get(orig_key, 0),
                    )
                except JiraApiError as exc:
                    if (
                        self.progress.is_unconfirmed("issues", orig_key)
                        and orig_key not in postponed
                        and not getattr(exc, "gave_up", False)
                    ):
                        # The look for it failed. By the end of the pass it may
                        # work, and other issues show which numbers to look at.
                        logger.warning(
                            "  Not clear yet whether %s was created: %s", orig_key, exc,
                        )
                        postponed[orig_key] = getattr(exc, "attempts", 0)
                        queue.append(issue)
                        continue
                    logger.error(
                        "  Failed %s: %s", orig_key, exc,
                    )
                    fail += 1
                    continue

                self.progress.map_key(orig_key, cloud_key)
                newest = max(newest, _number(cloud_key))
                logger.info(
                    "  Created: %s -> %s", orig_key, cloud_key,
                )
                if not self._restore_metadata(
                    orig_key, fields, dry_run, is_new=True,
                ):
                    no_metadata += 1
                ok += 1

        logger.info(
            "  Done - Created: %d, Skipped: %d, Failed: %d",
            ok, skip, fail,
        )
        self._note_missing("issues", fail)
        self._note_missing("metadata comments", no_metadata)

    def _newest_number(self, project: str) -> int:
        """Return the highest issue number in a project, 0 if it has no issues.

        Search may not know yet what the last run has created, or somebody else
        a minute ago. So go on from there and read the next numbers directly.

        Raises:
            RestoreError: If Jira doesn't say. This run has created nothing yet.
        """
        try:
            keys = [issue["key"] for issue in self._newest_issues(project, 1)]
            newest = max(map(_number, [*keys, *self.progress.key_mapping.values()]), default=0)
            start = newest + 1
            while issues := self.client.read_issues(
                [f"{project}-{n}" for n in range(start, start + 100)], ["summary"],
            ):
                # One that was moved to another project has a number of that one.
                newest = max([newest, *(
                    _number(issue["key"]) for issue in issues
                    if issue["key"].startswith(f"{project}-")
                )])
                start += 100
        except JiraApiError as exc:
            raise RestoreError(f"Can't read the issues of {project}: {exc}") from exc
        return newest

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
        """Construct Cloud API v3 issue creation payload.

        Raises:
            JiraApiError: If Jira doesn't say whether a person has an account.
        """
        fields = issue.get("fields", {}) or {}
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
        self._refused.setdefault(issue["key"], set()).update(
            name for name, email in (("reporter", reporter_email), ("assignee", assignee_email))
            if email in self._not_looked_up
        )

        payload: dict = {
            "fields": {
                "project": {"key": target_key},
                "summary": issue_summary(issue),
                "issuetype": {"name": itype},
                "description": _description(issue),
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

        Refused optional fields are dropped (the metadata comment has the value
        of each, and the last lines of the run count them) and a refused
        description gets simpler step by step. Anything else that is refused
        fails the issue.

        Returns:
            The key of the new issue.

        Raises:
            UnconfirmedError: If the answer got lost.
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
                left_out = {
                    name: fields.pop(name) for name in OPTIONAL_FIELDS
                    if name in refused and name in fields
                }
                changed = list(left_out)
                self._refused.setdefault(orig_key, set()).update(
                    name for name, value in left_out.items() if value
                )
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
                raise UnconfirmedError(
                    200, "/rest/api/3/issue", "the answer has no issue key",
                )
            if self._first_number is None:
                self._first_number = _number(result["key"])
            return result["key"]

    def _post_item(self, path: str, payload: dict) -> None:
        """Post a comment or worklog and insist on an answer that names it."""
        if not self.client.post(path, payload).get("id"):
            raise UnconfirmedError(200, path, "the answer has no id")

    def _post_text(self, path: str, payload: dict, field: str) -> None:
        """Post a comment or worklog, with a simpler text if Jira refuses it.

        Only the text changes. If Jira refuses the role or group that may see
        the item, the item fails rather than becoming visible to everyone.

        Args:
            path: API path to post to.
            payload: Request body.
            field: Name of the ADF text in the payload.

        Raises:
            UnconfirmedError: If the answer got lost.
            JiraApiError: If Jira refuses every version.
        """
        refusal = None
        for version in _body_versions(payload[field]):
            try:
                self._post_item(path, {**payload, field: version})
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

    def _post_entry(
        self, kind: str, orig_key: str, cloud_key: str, payloads: list[dict], number: int,
    ) -> None:
        """Restore one comment or worklog of an issue and record it.

        Args:
            kind: "comment" or "worklog".
            orig_key: Issue in the backup.
            cloud_key: Issue in the target.
            payloads: The requests for all of the issue's comments or worklogs.
            number: Which of them to send.

        Raises:
            JiraApiError: If it could not be restored.
        """
        phase = f"{kind}s"
        path = f"/rest/api/3/issue/{cloud_key}/{kind}"
        text = "body" if kind == "comment" else "comment"

        def look(entry: dict, body: dict | None) -> tuple:
            """Return what identifies an entry with this text."""
            return _plain(body), entry.get("timeSpentSeconds"), _minute(entry.get("started"))

        def looks(payload: dict) -> set[tuple]:
            """Return the same for a request, for each text that it may end up with."""
            return {look(payload, version) for version in _body_versions(payload[text])}

        def find() -> bool:
            wanted = looks(payloads[number])
            there = [
                look(entry, entry.get(text))
                for entry in self.client.paginate(path, result_key=phase)
            ]
            # Two comments can be the same word for word. So take away what the
            # recorded ones account for, and that is another one if possible.
            there.sort(key=lambda entry: entry in wanted)
            for n, other in enumerate(payloads):
                if self.progress.is_item_done(phase, f"{orig_key}_{kind}_{n}"):
                    theirs = looks(other)
                    match = next((entry for entry in there if entry in theirs), None)
                    if match:
                        there.remove(match)
            return any(entry in wanted for entry in there)

        item_id = f"{orig_key}_{kind}_{number}"
        self._create_once(
            phase, item_id,
            send=lambda: self._post_text(path, payloads[number], text), find=find,
        )
        self.progress.mark_item_done(phase, item_id)

    def _build_metadata_text(
        self, orig_key: str, fields: dict,
    ) -> str:
        """Build a metadata summary from backup fields.

        Includes original key, status, assignee, and other notable
        fields that cannot be set via the API during restore.
        """
        lines = [METADATA_TITLE]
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
        assignee_name = assignee.get("displayName") or assignee.get("emailAddress")
        if assignee_name:
            lines.append(f"Assignee: {assignee_name}")

        # Reporter
        reporter = fields.get("reporter") or {}
        reporter_name = reporter.get("displayName") or reporter.get("emailAddress")
        if reporter_name:
            lines.append(f"Reporter: {reporter_name}")

        # Priority
        priority = (fields.get("priority") or {}).get("name")
        if priority:
            lines.append(f"Priority: {priority}")

        # Labels
        if fields.get("labels"):
            lines.append(f"Labels: {', '.join(fields['labels'])}")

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

        # Story points
        story_points = _story_points(fields, self._field_ids[0])
        if story_points:
            lines.append(f"Story Points: {story_points}")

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

        # Parent: an epic, if this isn't a sub-task
        parent = fields.get("parent") or {}
        if parent.get("key"):
            line = f"Parent: {parent['key']}"
            if (parent.get("fields") or {}).get("summary"):
                line += f" - {parent['fields']['summary']}"
            if self.progress.get_cloud_key(parent["key"]):
                line += f" (now {self.progress.get_cloud_key(parent['key'])})"
            lines.append(line)

        # Epic link
        epic_key = _epic_link(fields, self._field_ids[1])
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

    def _find_unrecorded_metadata(self) -> None:
        """Record the metadata comments that versions before 1.6.0 have posted.

        They kept no record of them. `_restore_metadata` would ask for each
        issue, which takes hours in a big project; this reads 100 at a time.
        """
        open_keys = {
            cloud_key: orig_key
            for orig_key, cloud_key in self.progress.key_mapping.items()
            if not self.progress.is_item_done("metadata", orig_key)
        }
        cloud_keys = list(open_keys)
        failed = 0
        for start in range(0, len(cloud_keys), 100):
            try:
                issues = self.client.read_issues(
                    cloud_keys[start:start + 100], ["comment"],
                )
            except (JiraApiError, ReadTimeout) as exc:
                logger.debug("  Asking one by one: %s", exc)
                failed += 1
                if failed == 3:  # a few more would end the run, see MAX_FAILED_READS
                    return
                continue
            self.progress.mark_item_done("metadata", *(
                open_keys[issue["key"]] for issue in issues
                if issue["key"] in open_keys and any(
                    _is_metadata_of(open_keys[issue["key"]], comment)
                    for comment in (
                        ((issue.get("fields") or {}).get("comment") or {})
                        .get("comments") or []
                    )
                )
            ))

    def _restore_metadata(
        self, orig_key: str, fields: dict, dry_run: bool, *, is_new: bool,
    ) -> bool:
        """Post a comment with backup metadata, unless the issue has it.

        Args:
            orig_key: Issue in the backup.
            fields: Its fields.
            dry_run: If True, only say that the comment is missing.
            is_new: True if the issue was created right now. An older one may
                have the comment without a record of it: versions before 1.6.0
                kept none.

        Returns:
            False if the comment could not be added.
        """
        if self.progress.is_item_done("metadata", orig_key):
            return True
        cloud_key = self.progress.get_cloud_key(orig_key)
        path = f"/rest/api/3/issue/{cloud_key}/comment"
        # An internal note: in a service project the customer reads any other comment.
        payload = {
            "body": text_to_adf(self._build_metadata_text(orig_key, fields)),
            **_restrictions({"jsdPublic": False}),
        }

        def find() -> bool:
            return any(
                _is_metadata_of(orig_key, comment)
                for comment in self.client.paginate(path, result_key="comments")
            )

        try:
            if is_new or not find():
                if dry_run:
                    logger.info("  [DRY] Metadata comment on %s", cloud_key)
                    return True
                self.client.send_once(
                    lambda: self._post_text(path, payload, "body"), find,
                )
        except JiraApiError as exc:
            logger.warning(
                "  Could not add metadata comment to %s: %s",
                cloud_key, exc,
            )
            return False
        self.progress.mark_item_done("metadata", orig_key)
        return True

    def _resolve_user(self, email: str) -> str | None:
        """Look up Cloud accountId by email, with caching.

        Raises:
            JiraApiError: If Jira doesn't say whether there is an account.
        """
        if not email or email in self._no_account:
            return None

        _, cached_id = self.progress.get_cached_user(email)
        if cached_id:
            return cached_id

        path = "/rest/api/3/user/search"
        if self._no_answer[email] >= 2:
            # Asking for each issue of this person would end the run, see MAX_FAILED_READS.
            raise JiraApiError(0, path, "no usable answer about this address in this run")
        try:
            result = self.client.get(path, params={"query": email})
        except JiraApiError as exc:
            # A refusal (no right to browse users) will not change during the
            # run. After any other failure the next issue asks again.
            if not 400 <= exc.status_code < 500:
                self._no_answer[email] += 1
                raise
            logger.warning("  Could not look up %s: %s", email, exc)
            self._no_account.add(email)
            self._not_looked_up.add(email)
            return None
        if not isinstance(result, list):
            raise JiraApiError(200, path, "the answer has no list of users")

        account_id = _pick_user(result, email)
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
            logger.warning("  issues.json not found - skipping.")
            return

        issues = self._load_issues(issues_path)
        in_backup = {issue["key"] for issue in issues}
        ok = fail = skip = waiting = 0

        for issue in issues:
            orig_key = issue["key"]
            links = (
                (issue.get("fields", {}) or {})
                .get("issuelinks") or []
            )

            for link in links:
                # Process outward only - avoids duplicate links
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
                    self._create_once(
                        "links", link_id,
                        send=lambda: self.client.post(
                            "/rest/api/3/issueLink", payload,
                        ),
                        find=lambda: self._is_linked(
                            cloud_source, link_type, cloud_target,
                        ),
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
            "  Done - Linked: %d, Skipped: %d, Failed: %d",
            ok, skip, fail,
        )
        self._note_missing("links", fail, waiting)

    def _read_field(self, cloud_key: str, name: str) -> Any:
        """Read one field of an issue in the target.

        Raises:
            JiraApiError: If Jira doesn't say.
        """
        path = f"/rest/api/3/issue/{cloud_key}"
        data = self.client.get(path, params={"fields": name})
        if "fields" not in data:
            raise JiraApiError(200, path, "the answer has no fields")
        return data["fields"].get(name)

    def _is_linked(self, source: str, link_type: str, target: str) -> bool:
        """Look whether an issue has this outward link."""
        return any(
            (link.get("type") or {}).get("name") == link_type
            and (link.get("outwardIssue") or {}).get("key") == target
            for link in self._read_field(source, "issuelinks") or []
        )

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
            logger.warning("  issues.json not found - skipping.")
            return

        issues = self._load_issues(issues_path)
        ok = fail = waiting = lacking = 0
        not_read = self._could_not_read("comments")

        for issue in issues:
            orig_key = issue["key"]
            block = (issue.get("fields", {}) or {}).get("comment") or {}
            comments = block.get("comments") or []
            lacking += max(
                (block.get("total") or 0) - len(comments), orig_key in not_read,
            )
            cloud_key = self.progress.get_cloud_key(orig_key)
            if not cloud_key:
                waiting += len(comments)
                continue

            payloads = [_comment_payload(comment) for comment in comments]
            for i, comment in enumerate(comments):
                if self.progress.is_item_done(
                    "comments", f"{orig_key}_comment_{i}",
                ):
                    continue

                if dry_run:
                    logger.info(
                        "  [DRY] Comment on %s by %s",
                        cloud_key,
                        (comment.get("author") or {}).get("displayName", "Unknown"),
                    )
                    ok += 1
                    continue

                try:
                    self._post_entry("comment", orig_key, cloud_key, payloads, i)
                    ok += 1
                except JiraApiError as exc:
                    logger.error(
                        "  Comment failed on %s: %s",
                        cloud_key, exc,
                    )
                    fail += 1

        logger.info(
            "  Done - Comments: %d, Failed: %d", ok, fail,
        )
        self._note_missing("comments", fail, waiting)
        self._note_lacking("comments", lacking)

    # ------------------------------------------------------------------
    # Phase 4 — Worklogs
    # ------------------------------------------------------------------

    def _phase_restore_worklogs(
        self, backup_dir: str, dry_run: bool,
    ) -> None:
        """Restore worklogs with author attribution text."""
        logger.info("\n[PHASE 4] Restoring worklogs...")

        worklogs = self._load_worklogs(backup_dir)
        ok = fail = waiting = 0

        for orig_key, logs in worklogs.items():
            cloud_key = self.progress.get_cloud_key(orig_key)
            if not cloud_key:
                logger.debug(
                    "  No mapping for %s - skipping worklogs",
                    orig_key,
                )
                waiting += sum(
                    1 for log in logs if log.get("timeSpentSeconds")
                )
                continue

            payloads = [_worklog_payload(log) for log in logs]
            for i, log in enumerate(logs):
                if self.progress.is_item_done(
                    "worklogs", f"{orig_key}_worklog_{i}",
                ):
                    continue

                seconds = log.get("timeSpentSeconds", 0)
                if not seconds:
                    continue

                if dry_run:
                    logger.info(
                        "  [DRY] Worklog on %s: %ds by %s",
                        cloud_key, seconds,
                        (log.get("author") or {}).get("displayName", "Unknown"),
                    )
                    ok += 1
                    continue

                try:
                    self._post_entry("worklog", orig_key, cloud_key, payloads, i)
                    ok += 1
                except JiraApiError as exc:
                    logger.error(
                        "  Worklog failed on %s: %s",
                        cloud_key, exc,
                    )
                    fail += 1

        logger.info(
            "  Done - Worklogs: %d, Failed: %d", ok, fail,
        )
        self._note_missing("worklogs", fail, waiting)

    def _load_worklogs(self, backup_dir: str) -> dict[str, list[dict]]:
        """Read worklogs.json, and note what should be in it and isn't."""
        path = os.path.join(backup_dir, "worklogs", "worklogs.json")
        try:
            worklogs = load_json(path)
            self._note_lacking("worklogs", len(self._could_not_read("worklogs")))
            return worklogs
        except FileNotFoundError:
            if is_left_out("worklogs", backup_dir, self._manifest):
                logger.info("  This backup was made without worklogs.")
                return {}
            problem = "missing"
        except ValueError as exc:
            problem = f"damaged ({exc})"
        # The issues say how many worklogs they had, unless the project hides the field.
        totals = [
            ((issue.get("fields") or {}).get("worklog") or {}).get("total")
            for issue in iter_issues(backup_dir)
        ]
        if totals and all(total is None for total in totals):
            logger.warning(
                "  worklogs.json is %s, and nobody knows how many worklogs are lost.", problem,
            )
            self._note_lacking("or more worklogs", 1)
            return {}
        expected = sum(total or 0 for total in totals)
        logger.warning("  worklogs.json is %s, %d worklog(s) are lost.", problem, expected)
        self._note_lacking("worklogs", expected)
        return {}

    # ------------------------------------------------------------------
    # Phase 5 — Attachments
    # ------------------------------------------------------------------

    def _phase_restore_attachments(
        self, backup_dir: str, dry_run: bool,
    ) -> None:
        """Upload attachments, skipping files that are already there."""
        logger.info("\n[PHASE 5] Uploading attachments...")

        if is_left_out("attachments", backup_dir, self._manifest):
            logger.info("  This backup was made without attachments.")
        lost = lost_attachments(backup_dir, self._manifest)
        for name in list(lost)[:20]:
            logger.warning("  Lost in the backup: %s (%s)", name, lost[name])
        if len(lost) > 20:
            logger.warning("  ... and %d more", len(lost) - 20)
        self._note_lacking("attachments", len(lost))

        att_base = os.path.join(backup_dir, "attachments")
        if not os.path.isdir(att_base):
            logger.info("  There are no files to upload.")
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
                    "  No mapping for %s - skipping attachments",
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

            known = {f: backup_file(os.path.join(issue_dir, f), names) for f in files}
            there: set[str] = set()
            # In a dry run the issue may be one that doesn't exist yet.
            if cloud_key != f"DRY-{orig_key}":
                try:
                    on_issue = IssueFiles(self.client, cloud_key)
                except JiraApiError as exc:
                    logger.error(
                        "    Can't tell which files are there already, so none "
                        "are uploaded: %s", exc,
                    )
                    fail += len(files) - len(recorded)
                    continue
                # What is on the issue beyond the recorded uploads got there just
                # before a crash, or by hand. Each such file stands for one of ours,
                # and first of all for one that was sent without a clear answer.
                on_issue.match({f: known[f] for f in recorded})
                missing = sorted(
                    (f for f in files if f not in recorded),
                    key=lambda f: not self.progress.is_unconfirmed(
                        "attachments", f"{orig_key}_{f}",
                    ),
                )
                there = on_issue.match({f: known[f] for f in missing})

            for fname in files:
                if fname in recorded:
                    continue
                file_path = os.path.join(issue_dir, fname)
                clean_name, size = known[fname]
                att_id = f"{orig_key}_{fname}"

                if fname in there:
                    logger.debug(
                        "    Skip (exists): %s", clean_name,
                    )
                    self.progress.mark_item_done("attachments", att_id)
                    skip += 1
                    continue

                if dry_run:
                    logger.info(
                        "    [DRY] Upload: %s", clean_name,
                    )
                    ok += 1
                    continue

                self.progress.mark_unconfirmed("attachments", att_id)
                try:
                    on_issue.upload(file_path, clean_name, size)
                    self.progress.mark_item_done(
                        "attachments", att_id,
                    )
                    logger.info("    Uploaded: %s", clean_name)
                    ok += 1
                except RequestException:
                    raise  # No connection, so all the others would fail as well.
                except (JiraApiError, OSError, MemoryError, ValueError) as exc:
                    logger.error(
                        "    Upload failed %s: %s",
                        clean_name, str(exc) or repr(exc),
                    )
                    if not isinstance(exc, UnconfirmedError):
                        self.progress.clear_unconfirmed("attachments", att_id)
                    fail += 1

        logger.info(
            "  Done - Uploaded: %d, Skipped: %d, Failed: %d",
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
            is not directly available) are left at the initial status and
            count as not restored.
          - Transitions gated by a screen with required fields will fail and
            are logged, not forced.

        Because transitions can fire workflow rules and notifications, this
        phase is opt-in (not part of the default phase set).
        """
        logger.info("\n[PHASE 6] Restoring statuses (best-effort)...")

        issues_path = os.path.join(backup_dir, "issues.json")
        if not os.path.exists(issues_path):
            logger.warning("  issues.json not found - skipping.")
            return

        issues = self._load_issues(issues_path)
        ok = skip = fail = waiting = unreachable = 0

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

            def current_status() -> str:
                return (self._read_field(cloud_key, "status") or {}).get("name") or ""

            try:
                current = current_status()
                if current.lower() == desired.lower():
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
                        "from '%s' - left as-is.",
                        cloud_key, desired, current,
                    )
                    unreachable += 1
                    continue

                self.client.send_once(
                    lambda: self.client.post(
                        f"/rest/api/3/issue/{cloud_key}/transitions",
                        {"transition": {"id": match["id"]}},
                    ),
                    lambda: current_status().lower() == desired.lower(),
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
            "  Done - Transitioned: %d, Skipped: %d, Not reachable: %d, Failed: %d",
            ok, skip, unreachable, fail,
        )
        self._note_missing("statuses", fail, waiting)
        self._note_missing("statuses that no single transition leads to", unreachable)
