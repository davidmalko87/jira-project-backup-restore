# progress.py — Resumability and state tracking for restore
# Author: David Malko

"""ProgressTracker persists restore state across runs.

Manages key_mapping.json (old key -> new key), restore_progress.json (the
target project, the finished items of each phase, and those that Jira may have
created or not), and user cache for email -> accountId resolution.
"""

import itertools
import json
import logging
import os
from datetime import datetime
from typing import Any

from requests.exceptions import RequestException

from jira_tool.api_client import JiraApiError, JiraClient
from jira_tool.config import same_site
from jira_tool.utils import issue_summary, iter_issues, load_json, save_json

logger = logging.getLogger("jira_tool")


class RestoreError(Exception):
    """A restore can't start or go on; the message tells the user why."""


class ProgressTracker:
    """Tracks restore progress for resumability.

    A dry run reads the state, to show what a real run would do next, and
    writes nothing.
    """

    def __init__(
        self, backup_dir: str, *, dry_run: bool = False,
    ) -> None:
        self.backup_dir = backup_dir
        self._dry_run = dry_run
        self._mapping_path = os.path.join(backup_dir, "key_mapping.json")
        self._progress_path = os.path.join(
            backup_dir, "restore_progress.json",
        )
        self._user_cache_path = os.path.join(
            backup_dir, "user_cache.json",
        )
        self.load()

    def load(self) -> None:
        """Read the state files, which another run may have changed by now."""
        # 1.5.1 wrote an empty key if the answer to a creation was no JSON.
        self._key_mapping: dict[str, str] = {
            orig_key: cloud_key
            for orig_key, cloud_key in self._load_state(self._mapping_path).items()
            if cloud_key
        }
        self._progress: dict[str, Any] = self._load_state(self._progress_path)
        self._user_cache: dict[str, str | None] = self._load_or_empty(
            self._user_cache_path,
        )
        # `map_key` writes the mapping first. If the program ended right after
        # that, the other file still calls the issue open.
        open_issues = self.unconfirmed("issues")
        for orig_key in [key for key in open_issues if key in self._key_mapping]:
            del open_issues[orig_key]
        # The same items as sets: a second run looks up every single one.
        self._done = {
            phase: set(items)
            for phase, items in self._progress.get("items", {}).items()
        }

    # ------------------------------------------------------------------
    # Target
    # ------------------------------------------------------------------

    @property
    def target(self) -> dict[str, str] | None:
        """Where the state belongs: jira_url, project and project_id.

        None if it doesn't say. Versions before 1.6.0 didn't record it.
        """
        return self._progress.get("target")

    def set_target(self, jira_url: str, project: str, project_id: str | None) -> None:
        """Say where the state belongs. Saved with the first item."""
        self._progress["target"] = {
            "jira_url": jira_url, "project": project, "project_id": project_id,
        }

    def belongs_to(self, jira_url: str, project: str, project_id: str | None) -> bool:
        """True if the state is from a restore into this project on this site.

        State from versions before 1.6.0 tells only the key of the project.
        """
        saved = self.target or {"project": self.target_project}
        if "jira_url" in saved and not same_site(saved["jira_url"], jira_url):
            return False
        if saved.get("project_id") and project_id:
            # The id outlives a change of the key, and a new project has a new one.
            return saved["project_id"] == project_id
        return saved.get("project") == project

    @property
    def has_state(self) -> bool:
        """True if something was restored, or may have been."""
        return bool(
            self._key_mapping or self._progress.get("items")
            or any(self._progress.get("unconfirmed", {}).values())
        )

    @property
    def is_old(self) -> bool:
        """True if a restore before 1.6.0 wrote it, and not somebody by hand."""
        return bool(self._key_mapping and self._progress) and self.target is None

    @property
    def is_mapping_missing(self) -> bool:
        """True if items were restored, but nothing says into which issues."""
        return bool(self._progress.get("items")) and not self._key_mapping

    # ------------------------------------------------------------------
    # Key mapping (original issue key -> cloud issue key)
    # ------------------------------------------------------------------

    @property
    def key_mapping(self) -> dict[str, str]:
        """Current original -> cloud key mapping."""
        return self._key_mapping

    @property
    def target_project(self) -> str | None:
        """Project that the issues created so far are in, if there are any."""
        for cloud_key in self._key_mapping.values():
            return cloud_key.rsplit("-", 1)[0]
        return None

    def map_key(self, orig_key: str, cloud_key: str) -> None:
        """Record a key mapping and persist immediately."""
        self._key_mapping[orig_key] = cloud_key
        self._save(self._key_mapping, self._mapping_path)
        self.clear_unconfirmed("issues", orig_key)

    def get_cloud_key(self, orig_key: str) -> str | None:
        """Look up cloud key for an original key."""
        return self._key_mapping.get(orig_key)

    def is_issue_created(self, orig_key: str) -> bool:
        """Check if an issue was already created in Cloud."""
        return bool(self._key_mapping.get(orig_key))

    # ------------------------------------------------------------------
    # Per-item tracking within a phase
    #
    # Only items are recorded, never "this phase is complete": versions
    # before 1.5.2 did that, and then skipped the comments and files of an
    # issue that could only be created by a later run.
    # ------------------------------------------------------------------

    def mark_item_done(self, phase: str, *item_ids: str) -> None:
        """Mark specific items within a phase as done."""
        new = [i for i in item_ids if not self.is_item_done(phase, i)]
        if not new:
            return
        self._done.setdefault(phase, set()).update(new)
        items = self._progress.setdefault("items", {})
        items.setdefault(phase, []).extend(new)
        for item_id in new:
            self.unconfirmed(phase).pop(item_id, None)
        self._save_progress()

    def is_item_done(self, phase: str, item_id: str) -> bool:
        """Check if a specific item was already processed."""
        return item_id in self._done.get(phase, ())

    # ------------------------------------------------------------------
    # Items that Jira may have created or not
    #
    # An item is recorded here before it is sent. If the answer gets lost, or
    # the program ends right then, the next run knows that it has to look for
    # the item before it creates another one.
    # ------------------------------------------------------------------

    def unconfirmed(self, phase: str) -> dict[str, Any]:
        """Return the open items of a phase, each with its note."""
        return self._progress.get("unconfirmed", {}).get(phase, {})

    def mark_unconfirmed(self, phase: str, item_id: str, note: Any = None) -> None:
        """Record that an item is about to be created.

        Args:
            phase: Phase that creates the item.
            item_id: The same id as for `mark_item_done`.
            note: Whatever helps to find the item later.
        """
        items = self._progress.setdefault("unconfirmed", {})
        items.setdefault(phase, {})[item_id] = note
        self._save_progress()

    def is_unconfirmed(self, phase: str, item_id: str) -> bool:
        """Check if it is open whether an item was created."""
        return item_id in self.unconfirmed(phase)

    def clear_unconfirmed(self, phase: str, item_id: str) -> None:
        """Record that an item is settled: it exists, or it certainly doesn't."""
        if self.is_unconfirmed(phase, item_id):
            del self.unconfirmed(phase)[item_id]
            self._save_progress()

    # ------------------------------------------------------------------
    # User cache (email -> accountId)
    # ------------------------------------------------------------------

    @property
    def user_cache(self) -> dict[str, str | None]:
        """Cached email -> accountId mappings."""
        return self._user_cache

    def cache_user(self, email: str, account_id: str | None) -> None:
        """Cache a user lookup result and persist."""
        self._user_cache[email] = account_id
        self._save(self._user_cache, self._user_cache_path)

    def forget_users(self) -> None:
        """Empty the cache, which may be from another site: people have other ids there."""
        if self._user_cache:
            self._user_cache = {}
            self._save(self._user_cache, self._user_cache_path)

    def get_cached_user(self, email: str) -> tuple[bool, str | None]:
        """Check user cache.

        Returns:
            (found, account_id) — found is True if email is in cache
            (even if account_id is None, meaning user doesn't exist).
        """
        if email in self._user_cache:
            return True, self._user_cache[email]
        return False, None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _save_progress(self) -> None:
        """Persist progress state to disk."""
        self._save(self._progress, self._progress_path)

    def _save(self, data: dict, path: str) -> None:
        """Write a state file, unless this is a dry run.

        Raises:
            RestoreError: If that fails. Whatever the restore did from then on
                would be done again by the next run.
        """
        if self._dry_run:
            return
        try:
            save_json(data, path)
        except OSError as exc:
            raise RestoreError(
                f"Can't write {path}: {exc}. The restore records there what it has "
                "done, so it can't go on. Make sure that the folder can be written, "
                "then run the same restore again."
            ) from exc

    @staticmethod
    def _load_state(path: str) -> dict:
        """Load a state file, or return an empty dict if there is none yet.

        A damaged file stops the restore: starting over without it would
        create every issue and comment a second time.
        """
        if not os.path.exists(path):
            return {}
        try:
            state = load_json(path)
            if not isinstance(state, dict):
                raise ValueError(f"it holds a {type(state).__name__}")
            return state
        except (OSError, ValueError) as exc:
            raise RestoreError(
                f"{path} is damaged ({exc}). It records what was already "
                "restored, so going on without it would create everything a "
                "second time. Put back an intact copy of the file. Delete it "
                "only to start over in an empty project."
            ) from exc

    @staticmethod
    def _load_or_empty(path: str) -> dict:
        """Load JSON file or return empty dict if not found."""
        if os.path.exists(path):
            try:
                cache = load_json(path)
                if isinstance(cache, dict):
                    return cache
            except (OSError, ValueError) as exc:
                logger.warning(
                    "Could not load %s: %s - starting fresh",
                    path, exc,
                )
        return {}


# ----------------------------------------------------------------------
# Does the state belong to this target?
# ----------------------------------------------------------------------

def check_target(client: JiraClient, progress: ProgressTracker, project_key: str) -> None:
    """Make sure that the state belongs to this project on this site.

    The mapping leads to issues by their key. On another site, or in a project
    that was deleted and made again, other issues have the same keys.

    Args:
        client: Client for the site.
        progress: State from the backup folder. It is told the target.
        project_key: Project to restore into.

    Raises:
        RestoreError: If the state belongs elsewhere, or if the project can't
            be opened.
    """
    here = client.base_url
    try:
        project_id = client.get(f"/rest/api/3/project/{project_key}").get("id")
    except (JiraApiError, RequestException) as exc:
        raise RestoreError(f"Can't open the project {project_key}: {exc}") from exc

    if progress.is_mapping_missing:
        raise RestoreError(
            "restore_progress.json lists parts of this backup that were restored, "
            "but key_mapping.json, which says into which issues, is missing or "
            "empty. Put it back. To start over, move restore_progress.json "
            "somewhere else as well."
        )
    if progress.has_state and not progress.belongs_to(here, project_key, project_id):
        saved = progress.target or {}
        earlier = str(saved.get("project") or progress.target_project)
        if "jira_url" in saved:
            earlier += f" on {saved['jira_url']}"
            if saved.get("project") == project_key and same_site(saved["jira_url"], here):
                earlier += " (a project that was deleted since)"
        raise RestoreError(
            f"This backup was already restored into {earlier}, and "
            "key_mapping.json and restore_progress.json in its folder "
            f"belong to that restore. To restore into {project_key} on {here}, "
            "move both files (and user_cache.json, if it is there) somewhere else first."
        )
    if progress.target is None or not progress.belongs_to(here, project_key, project_id):
        progress.forget_users()
    progress.set_target(here, project_key, project_id)


def _created(issue: dict) -> datetime | None:
    """Return when an issue was created. Jira writes that in the account's time zone."""
    try:
        return datetime.strptime(
            (issue.get("fields") or {}).get("created") or "", "%Y-%m-%dT%H:%M:%S.%f%z",
        )
    except ValueError:
        return None


def check_mapping(client: JiraClient, progress: ProgressTracker) -> None:
    """Make sure that a mapping without a target leads to the right issues.

    Versions before 1.6.0 didn't record the site. So compare issues with the
    backup: most of them must have the summary that they were restored with, or
    the first one the metadata comment, if somebody has renamed them.

    In the project that the backup was made of, the original issues have the
    same summaries, and also the same keys if the restore was into a project of
    that name on another site. A copy is always younger than its original. If
    the times are not known, only the comment counts for the same keys.

    Raises:
        RestoreError: If the mapping doesn't fit, or if that can't be checked.
    """
    names = dict(itertools.islice(progress.key_mapping.items(), 100))
    orig_keys = {cloud_key: orig_key for orig_key, cloud_key in names.items()}
    originals = {i["key"]: i for i in iter_issues(progress.backup_dir) if i["key"] in names}
    summaries = {key: issue_summary(issue) for key, issue in originals.items()}
    try:
        there = client.read_issues(list(orig_keys), ["summary", "created"])
        found = {issue["key"]: (issue.get("fields") or {}).get("summary") for issue in there}
        matches = sum(
            summary == summaries.get(orig_keys.get(cloud_key, ""))
            for cloud_key, summary in found.items()
        )
        times = [
            (_created(issue), _created(originals[issue["key"]]))
            for issue in there if issue["key"] in originals
        ]
        is_original = any(time and time == original for time, original in times)
        is_unknown = any(None in pair for pair in times)
        if matches * 2 > len(found) and not (is_original or is_unknown):
            return
        first = next((key for key in orig_keys if key in found), None)
        if first and not is_original and any(
            json.dumps(f"Original Key: {orig_keys[first]}") in json.dumps(comment)
            for comment in client.paginate(
                f"/rest/api/3/issue/{first}/comment", result_key="comments",
            )
        ):
            return
    except (JiraApiError, RequestException) as exc:
        raise RestoreError(
            f"Can't check whether key_mapping.json belongs to {client.base_url}: {exc}"
        ) from exc
    if first is None:
        problem = "none of its issues is there"
    elif found[first] == summaries.get(orig_keys[first]):
        problem = f"{first} there seems to be the original issue, not a copy that was restored"
    else:
        problem = (
            f"{orig_keys[first]} was restored as {first}, but {first} is called "
            f"'{found[first]}' there, not '{summaries.get(orig_keys[first])}'"
        )
    raise RestoreError(
        f"key_mapping.json in the backup folder doesn't belong to {client.base_url}: "
        f"{problem}. It is from a restore into another site or project. To restore "
        "into this one, move key_mapping.json and restore_progress.json (and "
        "user_cache.json, if it is there) somewhere else first."
    )
