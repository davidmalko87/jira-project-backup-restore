#!/usr/bin/env python3
# jira_tool/cli.py — Console-script entry point for installed package
# Author: David Malko

"""CLI entry point used by the ``jira-backup`` console script (pyproject.toml).

When running from a clone, use ``python main.py`` instead.
"""

import argparse
import re
import sys

from jira_tool.api_client import JiraClient
from jira_tool.auth import build_session
from jira_tool.backup import BackupManager, _shorten, validate_backup
from jira_tool.config import load_config
from jira_tool.export import ExportError, export_backup_to_csv
from jira_tool.folders import is_backup_folder
from jira_tool.menu import run_menu
from jira_tool.progress import ProgressTracker, RestoreError
from jira_tool.restore import RestoreManager
from jira_tool.utils import setup_logging


# The options that go with one action, and that any other would ignore.
OPTIONS_OF = {
    "backup": ("skip_existing",),
    "restore": ("target", "dry_run", "with_statuses"),
    "export_csv": ("output_dir",),
}


def _parse_args() -> argparse.Namespace:
    """Read the command line, and refuse options that don't go together."""
    parser = argparse.ArgumentParser(
        description="Jira Project Backup & Restore Tool. Without --backup, "
        "--restore, --export-csv or --validate it starts an interactive menu.",
    )
    parser.add_argument(
        "--env", default=None,
        help="Path to .env config file (default: .env in current dir)",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--backup",
        help="Backup project key(s), comma-separated (non-interactive). Exit "
        "code 0: all have a complete backup, 2: at least one doesn't, "
        "1: could not start",
    )
    action.add_argument(
        "--restore",
        help="Restore from backup directory (non-interactive). Exit code 0: "
        "everything is restored, 2: something is missing, 1: could not start "
        "or go on",
    )
    action.add_argument(
        "--export-csv",
        help="Export backup directory to CSV files (non-interactive)",
    )
    action.add_argument(
        "--validate",
        help="Validate a backup directory (files + checksums + counts)",
    )
    parser.add_argument(
        "--target",
        help="With --restore: target project key",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="With --restore: show what would be restored and write nothing. "
        "It still reads from Jira",
    )
    parser.add_argument(
        "--with-statuses", action="store_true",
        help="With --restore: also attempt best-effort status transitions",
    )
    parser.add_argument(
        "--skip-existing", action="store_true",
        help="With --backup: skip projects that already have a complete backup "
        "from this Jira site in BACKUP_ROOT",
    )
    parser.add_argument(
        "--output-dir",
        help="With --export-csv: output directory (default: <backup>/csv_export)",
    )

    args = parser.parse_args()
    for name, options in OPTIONS_OF.items():
        for option in options:
            if getattr(args, name) is None and getattr(args, option) not in (None, False):
                parser.error(
                    f"--{option.replace('_', '-')} works only with "
                    f"--{name.replace('_', '-')}"
                )
    return args


def main() -> None:
    """Parse args and launch menu or direct action."""
    # Names from Jira can hold letters that the code page of a pipe or a log
    # file on Windows doesn't have. Better a "?" than the end of the program.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    args = _parse_args()

    config = load_config(args.env)
    try:
        logger = setup_logging(log_dir=config.backup_root)
    except OSError as exc:
        print(f"[!] Can't write to BACKUP_ROOT {config.backup_root}: {exc}")
        sys.exit(1)
    if not config.verify_ssl:
        logger.warning(
            "[!] JIRA_VERIFY_SSL is off: nothing checks that the server is Jira.",
        )
    if re.search(r"\{\w+\}", config.backup_root):
        logger.warning(
            "[!] In BACKUP_ROOT only {SITE} is replaced, so this is the name of a "
            "folder: %s", config.backup_root,
        )

    # Non-interactive: validate backup
    if args.validate is not None:
        import os
        backup_dir = args.validate
        if not os.path.isdir(backup_dir):
            print(f"[!] Backup directory not found: {backup_dir}")
            sys.exit(1)
        if not is_backup_folder(backup_dir):
            print(f"[!] {backup_dir} is no backup folder.")
            sys.exit(1)
        result = validate_backup(backup_dir)
        if not result["manifest_found"]:
            print("[!] manifest.json not found - backup is incomplete.")
            sys.exit(1)
        if result["manifest_damaged"]:
            print("[!] manifest.json is damaged - move the folder and make a new backup.")
            sys.exit(2)
        print(f"Project: {result['project_key']}")
        print(f"Created: {result['created_at']}")
        print(
            f"Files present: {result['files_present']}/{result['files_total']}"
        )
        print(
            f"Checksums OK : {result['checksum_ok']}/{result['checksum_total']}"
        )
        ver = result["verification"]
        if ver.get("issues_expected") is not None:
            print(
                f"Issues       : {ver.get('issues_actual', 0)} stored / "
                f"~{ver['issues_expected']} reported"
            )
        if ver.get("attachments_expected") is not None:
            print(
                f"Attachments  : {ver.get('attachments_actual', 0)} stored / "
                f"{ver['attachments_expected']} referenced"
            )
        if result["left_out"]:
            print(f"Left out by settings: {', '.join(result['left_out'])}")
        ok = (
            not result["missing"]
            and not result["checksum_failed"]
            and not result["cut_issues"]
            and not result["problems"]
        )
        for note in result["notes"]:
            print(f"NOTE: {note}")
        for problem in result["problems"]:
            print(f"PROBLEM: {problem}")
        for what, names in (
            ("MISSING files", result["missing"]),
            ("CHECKSUM mismatches", result["checksum_failed"]),
        ):
            if names:
                print(f"{what}: {len(names)} ({_shorten(names)})")
        if result["cut_issues"]:
            print(
                f"CUT SHORT: {result['cut_issues']} issue(s) hold only part of "
                "their comments or history - make a new backup"
            )
        print("Result: " + ("OK - intact and complete" if ok else "PROBLEMS FOUND"))
        sys.exit(0 if ok else 2)

    # Non-interactive: CSV export
    if args.export_csv is not None:
        import os
        backup_dir = args.export_csv
        if not os.path.isdir(backup_dir):
            print(f"[!] Backup directory not found: {backup_dir}")
            sys.exit(1)
        output_dir = args.output_dir or os.path.join(
            backup_dir, "csv_export",
        )
        try:
            results = export_backup_to_csv(backup_dir, output_dir)
        except (ExportError, OSError) as exc:
            print(f"[!] {exc}")
            sys.exit(1)
        print(f"\nExport complete - {len(results)} CSV file(s):")
        for filename, count in results.items():
            print(f"  {filename}: {count} rows")
        print(f"\nOutput: {output_dir}")
        return

    # Non-interactive: backup
    if args.backup is not None:
        keys = [
            k.strip().upper()
            for k in args.backup.split(",")
            if k.strip()
        ]
        if not keys:
            print("[!] --backup needs at least one project key")
            sys.exit(1)
        session = build_session(config)
        client = JiraClient(session, config.jira_url, config)
        manager = BackupManager(client, config)
        manager.backup_projects(keys, skip_existing=args.skip_existing)
        sys.exit(2 if manager.problems else 0)

    # Non-interactive: restore
    if args.restore is not None:
        if not args.target:
            print("[!] --target is required with --restore")
            sys.exit(1)

        phases = None
        if args.with_statuses:
            phases = {
                "issues": True, "links": True, "comments": True,
                "worklogs": True, "attachments": True, "statuses": True,
            }

        session = build_session(config)
        client = JiraClient(session, config.jira_url, config)
        try:
            progress = ProgressTracker(
                args.restore, dry_run=args.dry_run,
            )
            manager = RestoreManager(client, config, progress)
            restored = manager.restore_project(
                args.restore,
                args.target.upper(),
                dry_run=args.dry_run,
                phases=phases,
            )
        except RestoreError as exc:
            logger.debug("Restore stopped: %s", exc)  # for the log file
            print(f"[!] {exc}")
            sys.exit(1)
        sys.exit(0 if restored else 2)

    # Interactive mode
    run_menu(config)
