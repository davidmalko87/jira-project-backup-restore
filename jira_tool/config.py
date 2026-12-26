# config.py — Load and validate configuration from .env
# Author: David Malko

"""Configuration loader for Jira Backup & Restore Tool.

Reads settings from .env file using python-dotenv.
All credentials and tunables are centralized here.
"""

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from dotenv import load_dotenv

from jira_tool.utils import sanitize_filename

# What BACKUP_FOLDER_NAME can contain, each with an example.
FOLDER_PLACEHOLDERS = {"{KEY}": "DEV", "{DATE}": "20260102", "{TIME}": "100000"}


def _split(url: str) -> SplitResult:
    """Split an address into its parts. One that can't be read has none."""
    try:
        return urlsplit(url)
    except ValueError:
        return urlsplit("")


def without_login(url: str) -> str:
    """Return an address without a user name and a password in front of the host."""
    address = _split(url)
    if "@" not in address.netloc:
        return url
    return address._replace(netloc=address.netloc.rpartition("@")[2]).geturl()


def site_name(jira_url: str) -> str:
    """Return what {SITE} stands for: "acme" if Jira is at acme.atlassian.net.

    Any other address keeps its host and port, made safe as a folder name.
    """
    address = _split(jira_url)
    host = address.hostname or ""
    name = host.removesuffix(".atlassian.net")
    if name == host:
        name = address.netloc.rpartition("@")[2].lower()
    return sanitize_filename(name)


def same_site(url: object, jira_url: str) -> bool:
    """Tell whether an address, for example from a manifest, is this Jira site."""
    def normal(text: str) -> str:
        address = _split(text)
        return address.netloc.rpartition("@")[2].lower() + address.path.rstrip("/")

    return isinstance(url, str) and url != "" and normal(url) == normal(jira_url)


@dataclass
class JiraConfig:
    """All configuration for the Jira Backup & Restore tool."""

    # Jira instance
    jira_url: str = ""
    email: str = ""
    api_token: str = ""
    cookie_header: str = ""
    verify_ssl: bool = True

    # Backup settings
    backup_root: str = "./backups/{SITE}"
    # Set if the root names the site: the folder above it, which was the
    # default before 1.6.0 and may still hold backups of this site.
    old_backup_root: str = field(default="", init=False)
    backup_folder_name: str = "{KEY}_{DATE}_{TIME}"
    page_size: int = 100
    max_retries: int = 3
    read_timeout: int = 30  # seconds per request; 0 = no timeout
    api_delay: float = 0.2
    chunk_size: int = 8192

    # Backup toggles
    include_attachments: bool = True
    include_changelog: bool = True
    include_worklogs: bool = True
    include_rendered_html: bool = True

    # Standalone attachment uploader
    legacy_key_jql_template: str = ""

    def __post_init__(self) -> None:
        """Put the site into the path, so that everyone else sees a real one."""
        if "{SITE}" in self.backup_root:
            self.backup_root = self.backup_root.replace(
                "{SITE}", site_name(self.jira_url),
            )
            self.old_backup_root = (
                os.path.dirname(self.backup_root.rstrip("/" + os.sep)) or "."
            )

    def validate(self) -> list[str]:
        """Return list of validation errors, empty if config is valid."""
        errors: list[str] = []

        address = _split(self.jira_url)
        is_local = address.hostname in ("localhost", "127.0.0.1", "::1")
        if not self.jira_url:
            errors.append("JIRA_URL is required")
        elif not address.hostname or "@" in self.jira_url or not (
            address.scheme == "https" or (address.scheme == "http" and is_local)
        ):
            # Without https the API token would travel unencrypted. An @ is from a
            # password that hides where the host begins, see `without_login`.
            errors.append(
                "JIRA_URL must start with https:// and name a host, like "
                "https://your-domain.atlassian.net"
            )
        self.jira_url = self.jira_url.rstrip("/")

        if not self.api_token and not self.cookie_header:
            errors.append(
                "Either JIRA_API_TOKEN or JIRA_COOKIE_HEADER must be set"
            )

        if self.api_token and not self.email:
            errors.append(
                "JIRA_EMAIL is required when using API token auth"
            )
        if not self.api_token and re.search(r"[\r\n]", self.cookie_header):
            # requests would refuse it with an error that shows the whole cookie.
            errors.append("JIRA_COOKIE_HEADER must be one line, without a line break")

        if self.page_size < 1 or self.page_size > 100:
            errors.append("PAGE_SIZE must be between 1 and 100")
        if self.max_retries < 1:
            errors.append("MAX_RETRIES must be 1 or more (the first attempt counts)")
        if self.read_timeout < 0:
            errors.append("READ_TIMEOUT must be 0 (no timeout) or more")
        if not 0 <= self.api_delay < float("inf"):
            errors.append("API_DELAY must be 0 or more")
        if self.chunk_size < 1:
            errors.append("CHUNK_SIZE must be 1 or more")

        errors.extend(self._folder_name_errors())
        return errors

    def _folder_name_errors(self) -> list[str]:
        """Check that BACKUP_FOLDER_NAME gives every project a folder name."""
        if "{KEY}" not in self.backup_folder_name:
            return ["BACKUP_FOLDER_NAME must contain {KEY}"]
        name = self.backup_folder_name
        for placeholder, example in FOLDER_PLACEHOLDERS.items():
            name = name.replace(placeholder, example)
        if "{" in name or "}" in name:
            return [
                "BACKUP_FOLDER_NAME can contain only the placeholders "
                + ", ".join(FOLDER_PLACEHOLDERS)
            ]
        # Windows drops a dot or a blank at the end; .partial is the name of a
        # backup that isn't finished, and .previous_... of one that was replaced.
        if re.search(
            r'[\\/:*?"<>|\x00-\x1f]|[. ]$|\.partial$|\.previous_\d{8}_\d{6}$', name,
        ):
            return [(
                "BACKUP_FOLDER_NAME must be the name of one folder: no path, "
                "none of \\ / : * ? \" < > | and no dot, blank, .partial or "
                ".previous_{DATE}_{TIME} at the end"
            )]
        return []


def load_config(env_path: str | None = None) -> JiraConfig:
    """Load configuration from .env file.

    Args:
        env_path: Path to .env file. If None, searches current dir.

    Returns:
        Populated JiraConfig instance.

    Raises:
        SystemExit: If .env not found or validation fails.
    """
    dotenv_path = Path(".env" if env_path is None else env_path)

    # An empty path is the current folder. A script passes that on if its variable
    # isn't set, and the .env there may be for another site.
    if not dotenv_path.exists() or dotenv_path.is_dir():
        option = "" if env_path is None else f" (--env '{env_path}')"
        print(f"[!] Config file not found: {dotenv_path.resolve()}{option}")
        print("    Copy .env.example to .env and fill in your values.")
        sys.exit(1)

    try:
        # "-sig": Windows PowerShell writes UTF-8 with a byte order mark, which
        # not every version of python-dotenv expects.
        load_dotenv(dotenv_path, encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        print(f"[!] Can't read {dotenv_path.resolve()}: {exc}")
        print("    Save it as a text file in UTF-8.")
        sys.exit(1)
    errors: list[str] = []

    def _text(key: str, default: str = "") -> str:
        """Return a setting. One that is there but blank counts as not set."""
        val = os.getenv(key, "")
        return val if val.strip() else default

    def _bool(key: str, default: bool = True) -> bool:
        val = _text(key, str(default)).strip().lower()
        if val not in ("true", "1", "yes", "on", "y", "false", "0", "no", "off", "n"):
            # Not a guess: JIRA_VERIFY_SSL would be off without anyone knowing.
            errors.append(f"{key} must be true or false, not '{_text(key)}'")
        return val in ("true", "1", "yes", "on", "y")

    def _int(key: str, default: int) -> int:
        try:
            return int(_text(key, str(default)))
        except ValueError:
            errors.append(f"{key} must be a whole number, not '{_text(key)}'")
            return default

    def _float(key: str, default: float) -> float:
        try:
            return float(_text(key, str(default)))
        except ValueError:
            errors.append(f"{key} must be a number like {default}, not '{_text(key)}'")
            return default

    jira_url = os.getenv("JIRA_URL", "")
    if without_login(jira_url) != jira_url:
        # It would end up in every log and manifest.
        jira_url = without_login(jira_url)
        print(
            "[!] JIRA_URL contains a user name or password. It is not used, please "
            "remove it: the login comes from the other settings."
        )

    config = JiraConfig(
        jira_url=jira_url,
        email=os.getenv("JIRA_EMAIL", ""),
        api_token=os.getenv("JIRA_API_TOKEN", ""),
        # requests refuses a value with blanks around it, like a line break below.
        cookie_header=os.getenv("JIRA_COOKIE_HEADER", "").strip(),
        verify_ssl=_bool("JIRA_VERIFY_SSL", True),
        backup_root=_text("BACKUP_ROOT", JiraConfig.backup_root),
        backup_folder_name=_text(
            "BACKUP_FOLDER_NAME", JiraConfig.backup_folder_name,
        ),
        page_size=_int("PAGE_SIZE", 100),
        max_retries=_int("MAX_RETRIES", 3),
        read_timeout=_int("READ_TIMEOUT", 30),
        api_delay=_float("API_DELAY", 0.2),
        chunk_size=_int("CHUNK_SIZE", 8192),
        include_attachments=_bool("INCLUDE_ATTACHMENTS", True),
        include_changelog=_bool("INCLUDE_CHANGELOG", True),
        include_worklogs=_bool("INCLUDE_WORKLOGS", True),
        include_rendered_html=_bool("INCLUDE_RENDERED_HTML", True),
        legacy_key_jql_template=os.getenv("LEGACY_KEY_JQL_TEMPLATE", ""),
    )

    errors.extend(config.validate())
    if errors:
        print("[!] Configuration errors:")
        for err in errors:
            print(f"    - {err}")
        sys.exit(1)

    return config
