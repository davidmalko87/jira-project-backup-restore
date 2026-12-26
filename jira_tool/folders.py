# folders.py — Backup folders: names, lock, lookup, cleanup
# Author: David Malko

"""How a backup folder gets its name, how backups are found, what is deleted.

A backup is written into <name>.partial and renamed to <name> once its
manifest is there. Meanwhile the run holds a lock on a file in the folder, so
that other runs can tell a backup in progress from one that was interrupted.
A restore holds the same lock on the folder that it reads from.

Only two things are ever deleted: what an interrupted run left behind, and an
earlier backup of the same name, once a newer one is finished that doesn't
lack what the earlier one has.
"""

import contextlib
import logging
import os
import re
import shutil
import stat
import sys
import time
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import IO

from jira_tool.config import JiraConfig, same_site
from jira_tool.utils import (
    _RESERVED_WINDOWS_NAMES,
    _remove_file,
    _replace_file,
    iter_issues,
    load_json,
    save_json,
)

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger("jira_tool")

PARTIAL = ".partial"
LOCK_FILE = "backup.lock"
# What a restore keeps in the folder of the backup, see progress.py.
RESTORE_STATE = ("key_mapping.json", "restore_progress.json")

# Versions before 1.6.0 wrote straight into a folder of this name, and these
# are the files they put there.
OLD_FOLDER_NAME = "{KEY}_{DATE}_{TIME}"
OLD_CONTENT = re.compile(
    r"(project_meta|components|versions|roles|issues|boards|board_\d+_\w+)\.json(\.tmp)?"
    r"|worklogs|attachments",
)
# How long such a folder has to be left alone before it counts as abandoned:
# those versions had no lock, and one of them may still be writing.
OLD_FOLDER_IDLE = 24 * 60 * 60
# The same for an empty .partial folder: a run that has just made it needs a
# moment to put its lock file there.
EMPTY_FOLDER_IDLE = 60

# What the manifest.json in the folder of a site says, see `mark_site_folder`.
SITE_NOTE = {
    "note": "This folder holds the backups of one Jira site and is no backup "
    "itself. Please leave this file here: versions of the tool before 1.6.0 "
    "delete every folder without a manifest.json.",
}


class BackupError(Exception):
    """A backup can't be written; the message tells the user why."""


# ----------------------------------------------------------------------
# Names
# ----------------------------------------------------------------------

def folder_name(template: str, project_key: str, moment: datetime) -> str:
    """Return the name of the folder for a backup made at this moment.

    Args:
        template: Value of BACKUP_FOLDER_NAME.
        project_key: Jira project key.
        moment: Local time at which the backup starts.

    Raises:
        BackupError: If the key can't be part of a folder name.
    """
    if re.search(r'[\\/:*?"<>|\x00-\x1f]', project_key):
        raise BackupError(f"'{project_key}' is not a project key.")
    name = (
        template.replace("{DATE}", f"{moment:%Y%m%d}")
        .replace("{TIME}", f"{moment:%H%M%S}")
        .replace("{KEY}", project_key)
    )
    # A project may be called NUL or CON, a folder on Windows may not.
    if name.split(".")[0].upper() in _RESERVED_WINDOWS_NAMES:
        name = f"_{name}"
    return name


def _name_pattern(template: str, project_key: str | None = None) -> str:
    """Return a regular expression for the names that a template gives.

    Args:
        template: As for `folder_name`.
        project_key: The project to look for; None for any.
    """
    values = {
        "{KEY}": re.escape(project_key) if project_key else "[A-Z0-9_]+",
        "{DATE}": r"\d{8}",
        "{TIME}": r"\d{6}",
    }
    parts = re.split(r"(\{\w+\})", template)
    return "_?" + "".join(values.get(part) or re.escape(part) for part in parts)


def names_of_project(config: JiraConfig, project_key: str | None = None) -> re.Pattern[str]:
    """Return a pattern for the folders in which a backup of a project is made.

    Without a key it is for the backups of any project.
    """
    own = "|".join(
        _name_pattern(template, project_key)
        for template in (config.backup_folder_name, OLD_FOLDER_NAME)
    )
    return re.compile(
        rf"(?:{own})(?:\.previous_\d{{8}}_\d{{6}})?(?:{re.escape(PARTIAL)})?",
    )


def _unused_name(final_dir: str) -> str:
    """Return <name>.previous_<date>_<time> for a folder that is moved aside."""
    moment = datetime.now()
    while os.path.lexists(name := f"{final_dir}.previous_{moment:%Y%m%d_%H%M%S}"):
        moment += timedelta(seconds=1)
    return name


def mark_site_folder(config: JiraConfig) -> None:
    """Put a manifest.json into the folder of the site, if BACKUP_ROOT has one per site.

    Versions before 1.6.0 delete every folder in ./backups that has none. After a
    downgrade that would be the folder of the site, with all backups in it.
    """
    path = os.path.join(config.backup_root, "manifest.json")
    if not config.old_backup_root or os.path.exists(path):
        return
    try:
        save_json(SITE_NOTE, path)
    except OSError as exc:
        logger.debug("Could not write %s: %s", path, exc)


# ----------------------------------------------------------------------
# Finding backups: by their manifest, not by their name
# ----------------------------------------------------------------------

def sub_folders(root: str) -> list[str]:
    """Return the folders directly in root, sorted by name."""
    try:
        with os.scandir(root) as entries:
            return sorted(entry.path for entry in entries if entry.is_dir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("[!] Can't look into %s: %s", root, exc)
        return []


def is_backup_folder(folder: str) -> bool:
    """True if a folder holds a backup, finished or not, and not something else."""
    if "note" in (read_manifest(folder) or {}):
        return False  # the folder of a site, see `mark_site_folder`
    return folder.endswith(PARTIAL) or any(
        os.path.exists(os.path.join(folder, name))
        for name in ("manifest.json", "project_meta.json", "issues.json")
    )


def read_manifest(folder: str) -> dict | None:
    """Return the manifest of a backup, or None if there is no readable one."""
    try:
        manifest = load_json(os.path.join(folder, "manifest.json"))
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def is_from(manifest: dict | None, jira_url: str, project_key: str | None = None) -> bool:
    """Tell by its manifest whether a backup is from this site (and project)."""
    return (
        manifest is not None
        and same_site(manifest.get("source_url"), jira_url)
        and project_key in (None, manifest.get("project_key"))
    )


def find_backups(config: JiraConfig, project_key: str) -> list[str]:
    """Return the finished backups of a project of this site, newest first."""
    dated = []
    for root in filter(None, (config.backup_root, config.old_backup_root)):
        for folder in sub_folders(root):
            manifest = None if folder.endswith(PARTIAL) else read_manifest(folder)
            if manifest and is_from(manifest, config.jira_url, project_key):
                dated.append((str(manifest.get("created_at") or ""), folder))
    return [folder for _, folder in sorted(dated, reverse=True)]


def replaced_backups(folder: str) -> list[str]:
    """Return the backups that were moved aside to make room for this one.

    See `publish` and `claim`: one that was restored is kept, together with its
    state. That goes for the .partial folder of an incomplete backup as well.
    """
    path = os.path.abspath(folder).removesuffix(PARTIAL)
    prefix = os.path.normcase(f"{path}.previous_")
    return [
        other for other in sub_folders(os.path.dirname(path))
        if os.path.normcase(other).startswith(prefix)
    ]


def kept_backups(folder: str) -> list[str]:
    """Return those of them that only the user can delete.

    A run was stopped before it could, or the newer backup lacked something.
    One that was restored is not among them: its restore may go on.
    """
    return [
        other for other in replaced_backups(folder)
        if not other.endswith(PARTIAL) and _is_complete(other)
        and not _has_restore_state(other)
    ]


def find_old_backups(config: JiraConfig) -> list[str]:
    """Return this site's backups in the old default folder, if there is one.

    See `JiraConfig.old_backup_root`. They are used where they are.
    """
    if not config.old_backup_root:
        return []
    return [
        folder for folder in sub_folders(config.old_backup_root)
        if not folder.endswith(PARTIAL)
        and is_from(read_manifest(folder), config.jira_url)
    ]


# ----------------------------------------------------------------------
# Writing a backup: <name>.partial, a lock, and the final name at the end
# ----------------------------------------------------------------------

class FolderLock:
    """Tells other runs that this one is working with a folder.

    It is a lock of the operating system on a file in the folder. It ends with
    the process, whatever ends that, so if it can be taken, nobody is writing.
    A process id in a file can't say that: ids are used again, and on Windows
    os.kill doesn't just ask whether a process is there.
    """

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self.path = os.path.join(folder, LOCK_FILE)
        self._file: IO[bytes] | None = None

    def acquire(self) -> bool:
        """Take the lock.

        Returns:
            False if another run has it.

        Raises:
            OSError: If there can't be a lock, as on some network disks.
        """
        try:
            self._file = open(self.path, "ab")  # noqa: SIM115 - open while locked
        except FileNotFoundError:
            return False  # another run has renamed or deleted the folder just now
        try:
            if sys.platform == "win32":
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            self.release()
            return False
        except OSError:
            self.release()
            raise
        if os.fstat(self._file.fileno()).st_nlink == 0:
            # A cleanup deleted the file right before it was locked here.
            self.release()
            return False
        return True

    def acquire_abandoned(self) -> bool:
        """Take the lock of a run that is over. False if there is any doubt."""
        try:
            return os.path.exists(self.path) and self.acquire()
        except OSError:
            return False

    def release(self) -> None:
        """Give the lock back. Does nothing if this object doesn't hold it."""
        if self._file is None:
            return
        with contextlib.suppress(OSError):
            if sys.platform == "win32":
                # Closing alone is not enough: Windows may unlock later.
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
        self._file.close()
        self._file = None


@contextlib.contextmanager
def locked(folder: str) -> Iterator[bool]:
    """Hold the lock of a folder that is already there, and leave no trace of it.

    Yields:
        False if another run has the lock. A disk without locks counts as free.
    """
    lock = FolderLock(folder)
    # In a .partial folder the file shows that this tool has made it. Anywhere
    # else it can only be from a restore that was killed.
    keep = os.path.abspath(folder).endswith(PARTIAL) and os.path.exists(lock.path)
    try:
        is_free = lock.acquire()
    except OSError as exc:
        logger.debug("No lock on %s: %s", folder, exc)
        is_free = True
    try:
        yield is_free
    finally:
        if is_free and not keep:
            if sys.platform == "win32":
                lock.release()  # an open file can't be deleted there
            with contextlib.suppress(OSError):
                _remove_file(lock.path)
        lock.release()


def _is_in_use(folder: str) -> bool:
    """True if a restore reads from a backup at the moment."""
    lock = FolderLock(folder)
    if not os.path.exists(lock.path):
        return False
    is_over = lock.acquire_abandoned()
    lock.release()
    if not is_over:
        logger.warning(
            "[!] A restore is running from %s, so that can't be replaced now. If "
            "none is, delete %s in it.", folder, LOCK_FILE,
        )
    return not is_over


def check_name(final_dir: str, project_key: str, jira_url: str) -> None:
    """Stop if the name of a new backup belongs to something else.

    Args:
        final_dir: The folder in which the backup will be in the end.
        project_key: Project to back up.
        jira_url: Site to back it up from.

    Raises:
        BackupError: If a folder has the name that the backup can't replace.
    """
    if _is_link(final_dir):
        # Only the link would be replaced, and what is behind it deleted.
        raise BackupError(
            f"{final_dir} is a link to {os.path.realpath(final_dir)}. To have the "
            "backups there, set BACKUP_ROOT to a folder on that disk."
        )
    if os.path.lexists(final_dir) and not is_from(
        read_manifest(final_dir), jira_url, project_key,
    ):
        reason = f"it has no manifest that calls it a backup of {project_key} from {jira_url}"
        if read_manifest(final_dir) is None and os.path.exists(
            os.path.join(final_dir, "manifest.json"),
        ):
            reason = "its manifest.json is damaged, so nothing says whose backup it is"
        raise BackupError(
            f"{final_dir} is already there, and {reason}. Move it, or set another "
            "BACKUP_ROOT or BACKUP_FOLDER_NAME."
        )


def _is_link(folder: str) -> bool:
    """True if a folder is somewhere else: a symbolic link, or a junction on Windows."""
    # os.path.islink doesn't know junctions, and isjunction is new in Python 3.12.
    parent, name = os.path.split(os.path.abspath(folder))
    here = os.path.join(os.path.realpath(parent), name)
    return os.path.normcase(os.path.realpath(folder)) != os.path.normcase(here)


def claim(final_dir: str) -> FolderLock:
    """Prepare the .partial folder for a new backup and take its lock.

    Returns:
        The lock; the backup goes into its `folder`.

    Raises:
        BackupError: If something is in the way that must not be deleted.
    """
    lock = FolderLock(final_dir + PARTIAL)
    if os.path.lexists(lock.folder):
        _take_over(lock)
        if os.path.isdir(lock.folder):
            return lock
    os.makedirs(lock.folder)
    try:
        if lock.acquire():
            return lock
    except OSError as exc:
        logger.warning(
            "    No file locks on this disk, so don't run two backups of a "
            "project at once: %s", exc,
        )
        return lock
    raise BackupError(f"Another run is writing {lock.folder}.")


def _take_over(lock: FolderLock) -> None:
    """Empty a .partial folder that an earlier run left behind.

    Raises:
        BackupError: If that would delete something that is still of use.
    """
    folder = lock.folder
    content = os.listdir(folder)
    if content and LOCK_FILE not in content or _is_link(folder):
        raise BackupError(
            f"{folder} is in the way. It was not made by this tool, so move it."
        )
    try:
        if not lock.acquire():
            raise BackupError(f"Another run is writing {folder}.")
    except OSError as exc:
        raise BackupError(
            f"{folder} is from an earlier run, but this disk has no file locks "
            f"that would show whether it is over ({exc}). Delete it yourself."
        ) from exc
    if _is_complete(folder):
        lock.release()
        raise BackupError(
            f"{folder} holds a complete backup that could not be renamed. Close "
            "the program that uses the folder and run the backup again."
        )
    if _has_restore_state(folder) or read_manifest(folder) is not None:
        # One that is finished, but has gaps, may still be the newest there is.
        # `publish` deletes it when there is a newer one.
        lock.release()
        _move(folder, _unused_name(folder.removesuffix(PARTIAL)))
        return
    _empty(folder)
    if os.listdir(folder) != [LOCK_FILE]:
        lock.release()
        raise BackupError(
            f"{folder} can't be emptied. Close the program that uses it."
        )


def abandon(lock: FolderLock) -> None:
    """Give up an unfinished backup: what is there stays for the next cleanup.

    A folder without content, as a mistyped project key leaves it, is deleted.
    """
    if os.path.isdir(lock.folder) and os.listdir(lock.folder) == [LOCK_FILE]:
        _delete_empty(lock)
    lock.release()


def publish(lock: FolderLock) -> str:
    """Give a finished backup its final name.

    If a folder has the name already, only a backup of the same project takes
    its place, and not while a restore reads from it. A complete one gives way
    only to a complete one. One with gaps doesn't keep the name for good, because
    the same file may be missing every time. The other one is moved aside first
    and deleted last, so there is a good backup with a manifest at every moment.
    Earlier ones with gaps, which `claim` has moved aside, are deleted here as
    well.

    Returns:
        The folder of the backup, which is still the .partial one if the
        folder that has the name stays.

    Raises:
        OSError: If a folder can't be renamed. Both are still there then.
    """
    final_dir = lock.folder.removesuffix(PARTIAL)
    manifest = read_manifest(lock.folder) or {}
    aside = None
    if os.path.lexists(final_dir):
        old = read_manifest(final_dir)
        is_worse = manifest.get("complete") is not True and (
            (old or {}).get("complete") is not False or _losses(final_dir, lock.folder)
        )
        if is_worse or not is_from(
            old, manifest.get("source_url", ""), manifest.get("project_key", ""),
        ) or _is_in_use(final_dir):
            _retire_incomplete(final_dir, lock.folder)
            lock.release()
            return lock.folder
        aside = _unused_name(final_dir)
        _move(final_dir, aside)
    # Windows doesn't rename a folder with an open file in it.
    lock.release()
    try:
        _move(lock.folder, final_dir)
    except OSError:
        # Another run may have done it for us just now, see `finish_renames`.
        if not os.path.isdir(final_dir):
            if aside:
                _move(aside, final_dir)
            raise
    with contextlib.suppress(OSError):
        _remove_file(os.path.join(final_dir, LOCK_FILE))
    if aside:
        _retire(aside, final_dir)
    _retire_incomplete(final_dir, final_dir)
    return final_dir


def _retire_incomplete(final_dir: str, new_dir: str) -> None:
    """Delete the finished backups with gaps that are older than a new one."""
    new = read_manifest(new_dir) or {}
    for folder in replaced_backups(final_dir):
        manifest = read_manifest(folder) or {}
        if (
            manifest.get("complete") is False and not folder.endswith(PARTIAL)
            and is_from(manifest, new.get("source_url", ""), new.get("project_key", ""))
        ):
            _retire(folder, new_dir)


def _content(folder: str) -> Counter[str]:
    """Count what is in a backup. A list that is damaged counts as one entry."""
    content: Counter[str] = Counter()
    for issue in iter_issues(folder):
        content["issues"] += 1
        content["changelog"] += "changelog" in issue
        content["rendered_html"] += "renderedFields" in issue
    for name, path in (("worklogs", "worklogs/worklogs.json"), ("boards", "boards.json")):
        try:
            content[name] = len(load_json(os.path.join(folder, path)))
        except FileNotFoundError:
            pass
        except (ValueError, TypeError):
            content[name] = 1
    for _, _, files in os.walk(os.path.join(folder, "attachments")):
        content["attachments"] += len(files)
    return content


def _gaps(folder: str) -> int:
    """Count what a backup knows that it could not read or download."""
    verification = (read_manifest(folder) or {}).get("verification") or {}
    lists = (verification.get(name) for name in ("not_read", "attachments_failed"))
    return sum(len(gaps) for gaps in lists if isinstance(gaps, list))


def _losses(folder: str, new_dir: str) -> list[str]:
    """Say what a new backup has less of than an earlier one.

    It can be complete all the same: Jira gives no error if a setting leaves
    something out, if a feature was switched off, or if the account may no
    longer see some of the issues.
    """
    old, new = _content(folder), _content(new_dir)
    has_more_gaps = _gaps(new_dir) > _gaps(folder)
    lost = []
    for name, count in old.items():
        if count and not new[name]:
            lost.append(f"no {name}")
        # A few issues less are normal: they were deleted or moved, and what
        # belongs to them went with them. If the new backup has more gaps, the
        # rest may just not have come through.
        elif new[name] < count * 0.9 and (name == "issues" or has_more_gaps):
            lost.append(f"only {new[name]} of {count} {name}")
    return lost


def _retire(folder: str, new_dir: str) -> None:
    """Delete an earlier backup now that there is a new one, if nobody needs it."""
    if _has_restore_state(folder):
        logger.warning(
            "[!] The earlier backup was restored and holds the state of that "
            "restore. It is kept as %s", folder,
        )
        return
    if _is_in_use(folder):
        return
    # Under this name the next cleanup finds what can't be deleted now.
    doomed = FolderLock(folder + PARTIAL)
    try:
        losses = _losses(folder, new_dir)
        if losses:
            logger.warning(
                "[!] The new backup has %s. The earlier one has more, so it is kept as %s",
                ", ".join(losses), folder,
            )
            return
        with open(os.path.join(folder, LOCK_FILE), "ab"):
            pass
        _move(folder, doomed.folder)
    except OSError as exc:
        logger.warning("[!] Could not delete %s: %s", folder, exc)
        return
    delete_leftover(doomed.folder)


# ----------------------------------------------------------------------
# What interrupted runs left behind
# ----------------------------------------------------------------------

def finish_renames(root: str, names: re.Pattern[str] | None = None) -> None:
    """Give backups their final name if the run was stopped right before that.

    Args:
        root: Folder to look in.
        names: If given, only folders with such a name.
    """
    for folder in sub_folders(root):
        lock = FolderLock(folder)
        if (
            not folder.endswith(PARTIAL)
            or _is_doomed(folder)
            or not _has_name(folder, names)
            or read_manifest(folder) is None
            or not lock.acquire_abandoned()
        ):
            continue
        try:
            final_dir = publish(lock)
            if final_dir != folder:
                logger.info("[cleanup] Finished backup renamed: %s", final_dir)
        except OSError as exc:
            logger.warning("[cleanup] Could not rename %s: %s", folder, exc)
        finally:
            lock.release()


def find_leftovers(
    root: str, names: re.Pattern[str] | None = None, own: re.Pattern[str] | None = None,
) -> list[str]:
    """Return the folders in root that nobody is writing and nobody needs.

    That is a .partial folder whose lock is free, unless it holds a finished
    backup that `_retire` has not given up, and a folder as versions before
    1.6.0 made it if it has no manifest and has not changed for a day.
    Everything else is left alone, whatever it contains.

    Args:
        root: Folder to look in.
        names: If given, only folders with such a name.
        own: The names that this tool gives. Nothing else tells whether an
            empty .partial folder is from here, so without this it stays.
    """
    return [
        folder for folder in sub_folders(root)
        if _has_name(folder, names) and _is_leftover(folder, own)
    ]


def _has_name(folder: str, names: re.Pattern[str] | None) -> bool:
    """True if the name of a folder is one of these, or any name will do."""
    return names is None or names.fullmatch(os.path.basename(folder)) is not None


def _is_doomed(folder: str) -> bool:
    """True for the name that `_retire` gives to a backup it is about to delete."""
    return re.search(rf"\.previous_\d{{8}}_\d{{6}}{re.escape(PARTIAL)}$", folder) is not None


def _is_leftover(folder: str, own: re.Pattern[str] | None) -> bool:
    """Decide for `find_leftovers`; in doubt the answer is False."""
    if _is_link(folder) or _has_restore_state(folder):
        return False
    try:
        if folder.endswith(PARTIAL):
            if not os.listdir(folder):
                # Its run was killed before it made the lock file, or after it
                # deleted that.
                return (
                    own is not None and _has_name(folder, own)
                    and time.time() - os.path.getmtime(folder) > EMPTY_FOLDER_IDLE
                )
            lock = FolderLock(folder)
            is_over = lock.acquire_abandoned()
            lock.release()
            return is_over and (_is_doomed(folder) or read_manifest(folder) is None)
        return (
            re.fullmatch(_name_pattern(OLD_FOLDER_NAME), os.path.basename(folder))
            is not None
            and all(OLD_CONTENT.fullmatch(name) for name in os.listdir(folder))
            and time.time() - _last_change(folder) > OLD_FOLDER_IDLE
        )
    except OSError:
        return False


def _last_change(folder: str) -> float:
    """Return the time at which something in a folder last changed."""
    paths = [folder]
    for parent, folders, files in os.walk(folder):
        paths.extend(os.path.join(parent, name) for name in folders + files)
    return max(os.path.getmtime(path) for path in paths)


def delete_leftover(folder: str) -> bool:
    """Delete one of the folders that `find_leftovers` returned.

    Returns:
        False if it is still there: another run has taken it over by now, or
        a program has a file in it open.
    """
    if folder.endswith(PARTIAL):
        lock = FolderLock(folder)
        if lock.acquire_abandoned():
            _empty(folder)
            # Without the lock file the next cleanup would not know the folder.
            if os.listdir(folder) == [LOCK_FILE]:
                _delete_empty(lock)
            lock.release()
        else:
            # Works for an empty one only, so not if another run has it by now.
            with contextlib.suppress(OSError):
                os.rmdir(folder)
    else:
        _force_rmtree(folder)
    return not os.path.isdir(folder)


def _is_complete(folder: str) -> bool:
    """True if a folder has a manifest that calls the backup complete."""
    return (read_manifest(folder) or {}).get("complete") is True


def _has_restore_state(folder: str) -> bool:
    """True if a restore was started from this folder and may be continued."""
    return any(os.path.exists(os.path.join(folder, name)) for name in RESTORE_STATE)


def _move(src: str, dst: str) -> None:
    """Rename a folder, waiting up to 10 s while a program uses it."""
    _replace_file(src, dst, attempts=100)


def _empty(folder: str) -> None:
    """Delete everything in a folder except its lock file."""
    # Without the manifest it is no backup any more, should the rest fail.
    for name in sorted(os.listdir(folder), key=lambda name: name != "manifest.json"):
        path = os.path.join(folder, name)
        if name == LOCK_FILE:
            continue
        if os.path.isdir(path):
            _force_rmtree(path)
            continue
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IWRITE)
            _remove_file(path)


def _delete_empty(lock: FolderLock) -> None:
    """Delete a folder that holds only its lock file, and give up the lock.

    If another run takes the folder over in this moment, it keeps it.
    """
    if sys.platform == "win32":
        # An open file can't be deleted there. Elsewhere it can, and deleting
        # it before the lock is free tells the other run that it is too late.
        lock.release()
    with contextlib.suppress(OSError):
        _remove_file(lock.path)
        os.rmdir(lock.folder)
    lock.release()


def _force_rmtree(path: str) -> None:
    """Remove a directory tree, handling Windows read-only / permission errors."""
    def _on_error(func, p, exc_info):
        # TypeError: some of the functions that can fail need more than a path.
        with contextlib.suppress(OSError, TypeError):
            os.chmod(p, stat.S_IWRITE)
            func(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_error)
    else:
        shutil.rmtree(path, onerror=_on_error)
