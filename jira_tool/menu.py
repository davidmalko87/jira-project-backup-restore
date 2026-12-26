# menu.py — Interactive CLI menu for Jira Backup & Restore Tool
# Author: David Malko

"""Interactive menu for guided backup, restore, and utility operations."""

import logging
import os
import re
import sys

from jira_tool import __version__
from jira_tool.api_client import JiraApiError, JiraClient
from jira_tool.attachments import AttachmentUploader
from jira_tool.auth import build_session
from jira_tool.backup import BackupManager, validate_backup
from jira_tool.config import JiraConfig, site_name, without_login
from jira_tool.export import (
    ExportError,
    export_backup_to_csv,
    format_size,
    get_backup_statistics,
)
from jira_tool.folders import (
    find_leftovers,
    find_old_backups,
    is_backup_folder,
    names_of_project,
    read_manifest,
    sub_folders,
)
from jira_tool.progress import ProgressTracker, RestoreError
from jira_tool.restore import RestoreManager

logger = logging.getLogger("jira_tool")


def run_menu(config: JiraConfig) -> None:
    """Main interactive menu loop.

    Args:
        config: Validated JiraConfig instance.
    """
    while True:
        _print_header(config)
        choice = input("  Choice: ").strip()

        if choice == "1":
            _menu_backup(config)
        elif choice == "2":
            _menu_restore(config)
        elif choice == "3":
            _menu_list_backups(config)
        elif choice == "4":
            _menu_validate_backup(config)
        elif choice == "5":
            _menu_upload_attachments(config)
        elif choice == "6":
            _menu_export_csv(config)
        elif choice == "7":
            _menu_inspect_backup(config)
        elif choice == "8":
            _menu_test_connection(config)
        elif choice == "9":
            _menu_show_config(config)
        elif choice == "10":
            _menu_cleanup(config)
        elif choice == "0":
            print("\nGoodbye.")
            sys.exit(0)
        else:
            print("\n  Invalid choice. Try again.\n")


def _print_header(config: JiraConfig) -> None:
    """Display the main menu."""
    auth = "API Token" if config.api_token else "Cookie"
    print(f"\n{'=' * 50}")
    print(f"  Jira Backup & Restore Tool v{__version__}")
    print(f"{'=' * 50}")
    print(f"  Instance : {config.jira_url}")
    print(f"  Auth     : {auth}")
    print(f"  Backups  : {config.backup_root}")
    print()
    print("  --- Backup & Restore ---")
    print("  1) Backup project(s)")
    print("  2) Restore project from backup")
    print()
    print("  --- Browse & Analyze ---")
    print("  3) List existing backups")
    print("  4) Validate backup integrity")
    print("  5) Upload attachments only")
    print("  6) Export backup to CSV")
    print("  7) Inspect backup details")
    print()
    print("  --- Settings & Tools ---")
    print("  8) Test Jira connection")
    print("  9) Show current configuration")
    print("  10) Cleanup incomplete backups")
    print("  0) Exit")
    print()


def _pause() -> None:
    """Pause until user presses Enter."""
    print()
    input("  Press Enter to return to menu...")


def _ask_yes_no(question: str, default: bool = False) -> bool:
    """Ask until the answer is one: a mistyped one must not decide anything.

    Args:
        question: Text of the prompt.
        default: What Enter means.
    """
    while True:
        answer = input(question).strip().lower()
        if answer in ("y", "yes", "n", "no"):
            return answer.startswith("y")
        if not answer:
            return default
        print(f"  Not understood: {answer}")


# ------------------------------------------------------------------
# Menu actions
# ------------------------------------------------------------------

def _menu_backup(config: JiraConfig) -> None:
    """Prompt for project key(s) and run backup."""
    print("\n--- Backup Project(s) ---")
    keys_input = input(
        "  Enter project key(s) (comma-separated): ",
    ).strip()

    if not keys_input:
        print("  No keys entered. Returning to menu.")
        return

    keys = [k.strip().upper() for k in keys_input.split(",") if k.strip()]
    print(f"\n  Projects to backup: {', '.join(keys)}")

    skip_existing = _ask_yes_no(
        "  Skip projects with an existing complete backup? (y/n) [y]: ", default=True,
    )

    if not _ask_yes_no("  Proceed? (y/n): "):
        print("  Cancelled.")
        return

    session = build_session(config)
    client = JiraClient(session, config.jira_url, config)
    manager = BackupManager(client, config)

    results = manager.backup_projects(keys, skip_existing=skip_existing)
    for backup_dir in results:
        _print_backup_summary(backup_dir)

    _pause()


def _menu_restore(config: JiraConfig) -> None:
    """List backups, pick one, and run restore."""
    print("\n--- Restore Project ---")

    backup_dir = _pick_backup(config)
    if backup_dir is None:
        return

    target_key = input(
        "  Target project key in Cloud: ",
    ).strip().upper()
    if not target_key:
        print("  No project key entered. Cancelled.")
        return

    dry_run = _ask_yes_no("  Dry run? (y/n) [n]: ")

    # Ask which phases to run
    phases = _ask_phases()

    print(f"\n  Backup:  {backup_dir}")
    print(f"  Target:  {target_key}")
    print(f"  Dry run: {dry_run}")
    enabled = [name for name, on in phases.items() if on]
    print(f"  Phases:  {', '.join(enabled)}")
    if not _ask_yes_no("  Proceed? (y/n): "):
        print("  Cancelled.")
        return

    session = build_session(config)
    client = JiraClient(session, config.jira_url, config)
    try:
        progress = ProgressTracker(backup_dir, dry_run=dry_run)
        manager = RestoreManager(client, config, progress)
        manager.restore_project(
            backup_dir, target_key,
            dry_run=dry_run, phases=phases,
        )
    except RestoreError as exc:
        logger.debug("Stopped: %s", exc)  # for the log file
        print(f"\n  [!] {exc}")
    _pause()


def _menu_list_backups(config: JiraConfig) -> None:
    """Show existing backups with summary info."""
    print("\n--- Existing Backups ---")

    backups = _list_backup_dirs(config)
    if not backups:
        print("  No backups found in:", config.backup_root)
        _pause()
        return

    # Compute total size
    total_size = 0
    for name, info in backups:
        path = os.path.join(config.backup_root, name)
        for root, _, files in os.walk(path):
            for fname in files:
                try:
                    total_size += os.path.getsize(os.path.join(root, fname))
                except OSError:
                    pass

    print(f"  {'No.':<5} {'Backup Name':<35} {'Details'}")
    print(f"  {'-' * 5} {'-' * 35} {'-' * 40}")
    for i, (name, info) in enumerate(backups, 1):
        print(f"  {i:<5} {name:<35} {info}")

    print(f"\n  Total: {len(backups)} backup(s), {format_size(total_size)}")
    _pause()


def _menu_validate_backup(config: JiraConfig) -> None:
    """Check manifest against actual files."""
    print("\n--- Validate Backup ---")

    backup_dir = _pick_backup(config)
    if backup_dir is None:
        return
    print("\n  Verifying files and checksums...")
    _print_validation_report(backup_dir)
    _pause()


def _print_validation_report(backup_dir: str) -> None:
    """Run validate_backup and print a human-readable report."""
    result = validate_backup(backup_dir)

    if not result["manifest_found"]:
        print("  manifest.json not found - backup is incomplete.")
        return
    if result["manifest_damaged"]:
        print("  manifest.json is damaged - move the folder and make a new backup.")
        return

    print(f"\n  Project: {result['project_key']}")
    print(f"  Created: {result['created_at']}")

    flag = result["complete_flag"]
    if flag is False:
        print("  Completeness flag: INCOMPLETE (see counts below)")
    elif flag is True:
        print("  Completeness flag: complete")
    else:
        print("  Completeness flag: (legacy backup, not recorded)")

    print(
        f"  Files present : {result['files_present']}/{result['files_total']}"
    )
    print(
        f"  Checksums OK  : {result['checksum_ok']}/{result['checksum_total']}"
    )

    ver = result["verification"]
    if ver.get("issues_expected") is not None:
        print(
            f"  Issues        : {ver.get('issues_actual', 0)} stored / "
            f"~{ver['issues_expected']} reported by Jira"
        )
    if ver.get("attachments_expected") is not None:
        print(
            f"  Attachments   : {ver.get('attachments_actual', 0)} stored / "
            f"{ver['attachments_expected']} referenced"
        )

    if result["left_out"]:
        print(f"  Left out by settings: {', '.join(result['left_out'])}")

    missing = result["missing"]
    failed = result["checksum_failed"]
    cut = result["cut_issues"]
    problems = result["problems"]
    for note in result["notes"]:
        print(f"\n  NOTE: {note}")
    for problem in problems:
        print(f"\n  PROBLEM: {problem}")
    if cut:
        print(
            f"\n  CUT SHORT: {cut} issue(s) hold only part of their comments "
            "or history.\n  Make a new backup to get the rest."
        )
    if missing:
        print(f"\n  MISSING files ({len(missing)}):")
        for f in missing[:20]:
            print(f"    - {f}")
        if len(missing) > 20:
            print(f"    ... and {len(missing) - 20} more")
    if failed:
        print(f"\n  CHECKSUM MISMATCH ({len(failed)}) - files changed/corrupt:")
        for f in failed[:20]:
            print(f"    - {f}")
        if len(failed) > 20:
            print(f"    ... and {len(failed) - 20} more")

    if not missing and not failed and not cut and not problems:
        print("\n  Backup is intact and complete.")
    elif not missing and not failed:
        print("\n  Files intact, but the backup is not complete.")


def _menu_upload_attachments(config: JiraConfig) -> None:
    """Standalone attachment upload."""
    print("\n--- Upload Attachments Only ---")

    backup_dir = _pick_backup(config)
    if backup_dir is None:
        return

    target_key = input(
        "  Target project key in Cloud: ",
    ).strip().upper()
    if not target_key:
        print("  No project key entered. Cancelled.")
        return

    dry_run = _ask_yes_no("  Dry run? (y/n) [n]: ")

    try:
        earlier = ProgressTracker(backup_dir, dry_run=True).target_project
    except RestoreError as exc:
        print(f"\n  [!] {exc}")
        _pause()
        return
    if earlier:
        issues = f"restored into {earlier} earlier (key_mapping.json)"
    elif config.legacy_key_jql_template:
        issues = f"found with the query {config.legacy_key_jql_template}"
    else:
        issues = "unknown: there is no key_mapping.json, and LEGACY_KEY_JQL_TEMPLATE is not set"
    print(f"\n  Backup:  {backup_dir}")
    print(f"  Target:  {target_key}")
    print(f"  Dry run: {dry_run}")
    print(f"  Issues:  {issues}")
    if not _ask_yes_no("  Proceed? (y/n): "):
        print("  Cancelled.")
        return

    session = build_session(config)
    client = JiraClient(session, config.jira_url, config)
    uploader = AttachmentUploader(client, config)

    try:
        uploader.upload_from_backup(
            backup_dir, target_key, dry_run=dry_run,
        )
    except RestoreError as exc:
        logger.debug("Stopped: %s", exc)  # for the log file
        print(f"\n  [!] {exc}")
    _pause()


def _menu_export_csv(config: JiraConfig) -> None:
    """Export backup data to CSV files."""
    print("\n--- Export Backup to CSV ---")

    backup_dir = _pick_backup(config)
    if backup_dir is None:
        return
    default_output = os.path.join(backup_dir, "csv_export")

    output_input = input(
        f"  Output directory [{default_output}]: ",
    ).strip()
    output_dir = output_input if output_input else default_output

    print(f"\n  Source:  {backup_dir}")
    print(f"  Output:  {output_dir}")
    if not _ask_yes_no("  Proceed? (y/n): "):
        print("  Cancelled.")
        return

    print("\n  Exporting...")
    try:
        results = export_backup_to_csv(backup_dir, output_dir)
    except (ExportError, OSError) as exc:
        print(f"\n  [!] {exc}")
        _pause()
        return

    print(f"\n  Export complete! Files written to: {output_dir}")
    print()
    for filename, count in results.items():
        print(f"    {filename:<20} {count:>6} rows")
    print(f"\n  Total: {len(results)} CSV file(s)")
    _pause()


def _menu_inspect_backup(config: JiraConfig) -> None:
    """Show detailed statistics for a backup."""
    print("\n--- Inspect Backup Details ---")

    backup_dir = _pick_backup(config)
    if backup_dir is None:
        return
    _print_detailed_stats(backup_dir)
    _pause()


def _menu_test_connection(config: JiraConfig) -> None:
    """Test Jira connectivity and permissions."""
    print("\n--- Test Jira Connection ---")
    print(f"  Connecting to {config.jira_url} ...")

    try:
        session = build_session(config)
        client = JiraClient(session, config.jira_url, config)

        # Test 1: Basic connectivity (myself endpoint)
        print("\n  [1/3] Testing authentication...")
        try:
            myself = client.get("/rest/api/3/myself")
            display_name = myself.get("displayName", "Unknown")
            email = myself.get("emailAddress", "")
            print(f"         Authenticated as: {display_name} ({email})")
        except JiraApiError as exc:
            print(f"         FAILED: {exc}")
            _pause()
            return

        # Test 2: Project access
        print("  [2/3] Testing project access...")
        try:
            projects = client.get(
                "/rest/api/3/project/search",
                params={"maxResults": 5},
            )
            project_list = projects.get("values", [])
            print(f"         Accessible projects: {len(project_list)} shown")
            for p in project_list[:5]:
                print(f"           - {p.get('key', '?')}: {p.get('name', '?')}")
            total = projects.get("total", len(project_list))
            if total > 5:
                print(f"           ... and {total - 5} more")
        except JiraApiError as exc:
            print(f"         Warning: {exc}")

        # Test 3: Server info
        print("  [3/3] Fetching server info...")
        try:
            info = client.get("/rest/api/3/serverInfo")
            print(f"         Server title: {info.get('serverTitle', '?')}")
            print(f"         Version: {info.get('version', '?')}")
            print(f"         Deployment: {info.get('deploymentType', '?')}")
        except JiraApiError:
            print("         Server info not available (non-critical).")

        print("\n  Connection test PASSED.")

    except Exception as exc:
        print(f"\n  Connection test FAILED: {exc}")

    _pause()


def _menu_show_config(config: JiraConfig) -> None:
    """Display current configuration settings."""
    print("\n--- Current Configuration ---")
    auth = "API Token" if config.api_token else "Cookie"
    print("\n  Jira Instance")
    print(f"    URL            : {config.jira_url}")
    print(f"    Email          : {config.email or '(not set)'}")
    print(f"    Auth method    : {auth}")
    print(f"    SSL verify     : {config.verify_ssl}")
    print("\n  Backup Settings")
    print(f"    Backup root    : {os.path.abspath(config.backup_root)}")
    print(f"    Folder name    : {config.backup_folder_name}")
    print(f"    Page size      : {config.page_size}")
    print(f"    Max retries    : {config.max_retries}")
    print(f"    Read timeout   : {config.read_timeout}s")
    print(f"    API delay      : {config.api_delay}s")
    print(f"    Chunk size     : {format_size(config.chunk_size)}")
    print("\n  Data Toggles")
    print(f"    Attachments    : {'Enabled' if config.include_attachments else 'Disabled'}")
    print(f"    Changelog      : {'Enabled' if config.include_changelog else 'Disabled'}")
    print(f"    Worklogs       : {'Enabled' if config.include_worklogs else 'Disabled'}")
    print(f"    Rendered HTML  : {'Enabled' if config.include_rendered_html else 'Disabled'}")

    if config.legacy_key_jql_template:
        print("\n  Legacy")
        print(f"    JQL template   : {config.legacy_key_jql_template}")

    _pause()


def _menu_cleanup(config: JiraConfig) -> None:
    """List and remove what interrupted backups left behind."""
    print("\n--- Cleanup Incomplete Backups ---")

    root = config.backup_root
    if not os.path.isdir(root):
        print("  Backup folder not found:", root)
        _pause()
        return

    incomplete = [
        os.path.basename(folder)
        for folder in find_leftovers(root, own=names_of_project(config))
    ]

    if not incomplete:
        print("  No incomplete backups found. Nothing to clean up.")
        _pause()
        return

    print(f"  Found {len(incomplete)} incomplete backup folder(s):\n")
    for name in incomplete:
        print(f"    - {name}")

    print()
    if not _ask_yes_no(f"  Delete all {len(incomplete)} incomplete folder(s)? (y/n): "):
        print("  Cancelled.")
        return

    session = build_session(config)
    client = JiraClient(session, config.jira_url, config)
    manager = BackupManager(client, config)

    removed = manager.cleanup_all_incomplete()
    print(f"\n  Removed {removed} incomplete backup folder(s).")
    _pause()


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _list_backup_dirs(config: JiraConfig) -> list[tuple[str, str]]:
    """List backup directories with summary info.

    Returns:
        List of (dir_name, summary_string) tuples. A backup of this site that
        still is in the old default folder has its full path as the name, so
        joining the name to BACKUP_ROOT leads to every one of them.
    """
    names = [
        os.path.basename(folder)
        for folder in reversed(sub_folders(config.backup_root))
        if is_backup_folder(folder)
    ]
    names += [
        os.path.abspath(folder) for folder in reversed(find_old_backups(config))
    ]
    return [
        (name, _describe_backup(os.path.join(config.backup_root, name)))
        for name in names
    ]


def _pick_backup(config: JiraConfig) -> str | None:
    """Show the backups and let the user choose one.

    Returns:
        Path of the backup, or None if there is none or none was chosen. The
        user knows about that by then.
    """
    backups = _list_backup_dirs(config)
    if not backups:
        print("  No backups found.")
        _pause()
        return None

    print("  Available backups:")
    for i, (name, info) in enumerate(backups, 1):
        print(f"    {i}) {name}  ({info})")

    pick = input("\n  Select backup number (or 'b' to go back): ").strip()
    if pick.lower() == "b":
        return None
    # Not just int(): 0 and -1 would count from the end of the list.
    if not pick.isdecimal() or not 1 <= int(pick) <= len(backups):
        print("  Invalid selection.")
        _pause()
        return None
    return os.path.join(config.backup_root, backups[int(pick) - 1][0])


def _describe_backup(path: str) -> str:
    """Return a one-line summary of a backup directory."""
    if not os.path.exists(os.path.join(path, "manifest.json")):
        return "incomplete (no manifest)"
    manifest = read_manifest(path)
    if manifest is None:
        return "manifest unreadable"

    dir_size = 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                dir_size += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass

    info = (
        f"project={manifest.get('project_key', '?')}, "
        f"site={site_name(str(manifest.get('source_url', '?')))}, "
        f"files={len(manifest.get('files', []))}, "
        f"size={format_size(dir_size)}, "
        f"date={str(manifest.get('created_at', '?'))[:10]}"
    )
    left_out = [
        name for name, on in (manifest.get("options") or {}).items() if not on
    ]
    if left_out:
        info += f", without {'/'.join(left_out)}"
    if manifest.get("complete") is False:
        info += ", INCOMPLETE"
    return info


PHASES = ("issues", "links", "comments", "worklogs", "attachments", "statuses")


def _parse_phases(text: str) -> set[int]:
    """Read phase numbers like "1,2,3", "1 2 3" or "1-3".

    Raises:
        ValueError: If something else is among them, or no number at all.
    """
    numbers: set[int] = set()
    for part in re.sub(r"\s*-\s*", "-", text).replace(",", " ").split():
        first, dash, last = part.partition("-")
        chosen = range(int(first), int(last if dash else first) + 1)
        if not chosen or chosen[0] < 1 or chosen[-1] > len(PHASES):
            raise ValueError(part)
        numbers.update(chosen)
    if not numbers:
        raise ValueError(text)
    return numbers


def _ask_phases() -> dict[str, bool]:
    """Ask user which restore phases to run, until the answer names some.

    Returns:
        Dict of phase name -> enabled.
    """
    print("\n  Restore phases:")
    print("    1) Create issues")
    print("    2) Restore links")
    print("    3) Restore comments")
    print("    4) Restore worklogs")
    print("    5) Upload attachments")
    print("    6) Restore statuses (best-effort, opt-in)")
    print("    A) Core phases 1-5 (default; excludes 6)")

    while True:
        choice = input(
            "  Enter phases to run (e.g. 1,2,3 or 1-3 or A): ",
        ).strip().upper()
        try:
            selected = _parse_phases("1-5" if choice in ("", "A") else choice)
        except ValueError:
            print(f"  Not understood: {choice}")
            continue
        return {name: i in selected for i, name in enumerate(PHASES, 1)}


def _print_backup_summary(backup_dir: str) -> None:
    """Print summary statistics after a backup completes."""
    try:
        stats = get_backup_statistics(backup_dir)
    except ExportError as exc:
        print(f"\n  [!] {exc}")
        return
    print(f"\n  {'-' * 40}")
    print("  Backup Summary")
    print(f"  {'-' * 40}")
    print(f"    Issues       : {stats['issue_count']}")
    print(f"    Comments     : {stats['comment_count']}")
    print(f"    Attachments  : {stats['attachment_count']}")
    print(f"    Worklogs     : {stats['worklog_count']}")
    print(f"    Components   : {stats['component_count']}")
    print(f"    Versions     : {stats['version_count']}")
    print(f"    Total size   : {format_size(stats['total_size_bytes'])}")

    if stats["type_counts"]:
        print("\n    Issue types:")
        for itype, count in stats["type_counts"].most_common():
            print(f"      {itype:<20} {count:>5}")


def _print_detailed_stats(backup_dir: str) -> None:
    """Print comprehensive backup statistics."""
    manifest = read_manifest(backup_dir)
    if manifest:
        print(f"\n  Project     : {manifest.get('project_key', '?')}")
        print(f"  Source      : {without_login(str(manifest.get('source_url', '?')))}")
        print(f"  Created     : {manifest.get('created_at', '?')}")
        print(f"  Tool version: {manifest.get('tool_version', '?')}")
    else:
        print("\n  WARNING: No readable manifest.json - backup may be incomplete.")

    try:
        stats = get_backup_statistics(backup_dir)
    except ExportError as exc:
        print(f"\n  [!] {exc}")
        return

    print(f"\n  {'-' * 45}")
    print("  Overview")
    print(f"  {'-' * 45}")
    print(f"    Total issues     : {stats['issue_count']}")
    print(f"    Total comments   : {stats['comment_count']}")
    print(f"    Total attachments: {stats['attachment_count']}")
    print(f"    Total worklogs   : {stats['worklog_count']}")
    print(f"    Components       : {stats['component_count']}")
    print(f"    Versions         : {stats['version_count']}")
    print(f"    Disk size        : {format_size(stats['total_size_bytes'])}")

    if stats["type_counts"]:
        print(f"\n  {'-' * 45}")
        print("  Issue Types")
        print(f"  {'-' * 45}")
        for itype, count in stats["type_counts"].most_common():
            bar = "#" * min(count, 30)
            print(f"    {itype:<20} {count:>5}  {bar}")

    if stats["status_counts"]:
        print(f"\n  {'-' * 45}")
        print("  Issue Statuses")
        print(f"  {'-' * 45}")
        for status, count in stats["status_counts"].most_common():
            bar = "#" * min(count, 30)
            print(f"    {status:<20} {count:>5}  {bar}")

    if stats["priority_counts"]:
        print(f"\n  {'-' * 45}")
        print("  Priorities")
        print(f"  {'-' * 45}")
        for priority, count in stats["priority_counts"].most_common():
            print(f"    {priority:<20} {count:>5}")

    if stats["assignees"]:
        print(f"\n  {'-' * 45}")
        print("  Top Assignees")
        print(f"  {'-' * 45}")
        for assignee, count in stats["assignees"].most_common(10):
            print(f"    {assignee:<30} {count:>5}")
