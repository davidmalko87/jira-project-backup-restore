# progress.py — Resumability and state tracking for restore
# Author: David Malko

"""ProgressTracker persists restore state across runs.

Manages key_mapping.json (old key -> new key), the finished items of each
phase, and user cache for email -> accountId resolution.
"""

import logging
import os
from typing import Any

from jira_tool.utils import load_json, save_json

logger = logging.getLogger("jira_tool")


class RestoreError(Exception):
    """A restore can't start or go on; the message tells the user why."""


class ProgressTracker:
    """Tracks restore progress for resumability."""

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

        if dry_run:
            # Dry run: start with empty state, never write to disk
            self._key_mapping: dict[str, str] = {}
            self._progress: dict[str, Any] = {}
            self._user_cache: dict[str, str | None] = {}
        else:
            self._key_mapping = self._load_state(self._mapping_path)
            self._progress = self._load_state(self._progress_path)
            self._user_cache = self._load_or_empty(
                self._user_cache_path,
            )
        # The same items as sets: a second run looks up every single one.
        self._done = {
            phase: set(items)
            for phase, items in self._progress.get("items", {}).items()
        }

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
        if not self._dry_run:
            save_json(self._key_mapping, self._mapping_path)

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

    def mark_item_done(self, phase: str, item_id: str) -> None:
        """Mark a specific item within a phase as done."""
        if self.is_item_done(phase, item_id):
            return
        self._done.setdefault(phase, set()).add(item_id)
        items = self._progress.setdefault("items", {})
        items.setdefault(phase, []).append(item_id)
        self._save_progress()

    def is_item_done(self, phase: str, item_id: str) -> bool:
        """Check if a specific item was already processed."""
        return item_id in self._done.get(phase, ())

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
        if not self._dry_run:
            save_json(self._user_cache, self._user_cache_path)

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
        if not self._dry_run:
            save_json(self._progress, self._progress_path)

    @staticmethod
    def _load_state(path: str) -> dict:
        """Load a state file, or return an empty dict if there is none yet.

        A damaged file stops the restore: starting over without it would
        create every issue and comment a second time.
        """
        if not os.path.exists(path):
            return {}
        try:
            return load_json(path)
        except ValueError as exc:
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
                return load_json(path)
            except Exception as exc:
                logger.warning(
                    "Could not load %s: %s — starting fresh",
                    path, exc,
                )
        return {}
