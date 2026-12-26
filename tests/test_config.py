# tests/test_config.py — Configuration validation
# Author: David Malko

"""Offline tests for JiraConfig.validate and for reading a .env file."""

import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from jira_tool.auth import build_session
from jira_tool.config import JiraConfig, load_config, same_site, site_name, without_login


def test_valid_api_token_config():
    cfg = JiraConfig(
        jira_url="https://x.atlassian.net",
        email="e@x.com",
        api_token="tok",
    )
    assert cfg.validate() == []


def test_missing_url():
    cfg = JiraConfig(email="e@x.com", api_token="tok")
    errors = cfg.validate()
    assert any("JIRA_URL" in e for e in errors)


def test_trailing_slash_stripped():
    cfg = JiraConfig(
        jira_url="https://x.atlassian.net/",
        email="e@x.com",
        api_token="tok",
    )
    cfg.validate()
    assert cfg.jira_url == "https://x.atlassian.net"


def test_no_auth_method():
    cfg = JiraConfig(jira_url="https://x.atlassian.net")
    errors = cfg.validate()
    assert any("API_TOKEN" in e or "COOKIE" in e for e in errors)


def test_api_token_requires_email():
    cfg = JiraConfig(jira_url="https://x.atlassian.net", api_token="tok")
    errors = cfg.validate()
    assert any("EMAIL" in e for e in errors)


def test_cookie_auth_without_email_ok():
    cfg = JiraConfig(
        jira_url="https://x.atlassian.net",
        cookie_header="JSESSIONID=abc",
    )
    assert cfg.validate() == []


def test_page_size_bounds():
    too_big = JiraConfig(
        jira_url="https://x.atlassian.net",
        email="e@x.com", api_token="t", page_size=500,
    )
    assert any("PAGE_SIZE" in e for e in too_big.validate())

    too_small = JiraConfig(
        jira_url="https://x.atlassian.net",
        email="e@x.com", api_token="t", page_size=0,
    )
    assert any("PAGE_SIZE" in e for e in too_small.validate())


# ----------------------------------------------------------------------
# Reading a .env file
# ----------------------------------------------------------------------

ENV = {"JIRA_URL": "https://acme.atlassian.net", "JIRA_EMAIL": "me@x.com", "JIRA_API_TOKEN": "t"}


@pytest.fixture
def load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., JiraConfig]:
    """Load a .env file that holds the required settings and the given ones."""
    def run(**settings: str) -> JiraConfig:
        # load_dotenv leaves alone what is set already, and what it sets stays.
        monkeypatch.setattr(os, "environ", {})
        path = tmp_path / "test.env"
        lines = [f"{name}={value}" for name, value in {**ENV, **settings}.items()]
        path.write_text("\n".join(lines), encoding="utf-8")
        return load_config(str(path))
    return run


@pytest.fixture
def refused(load: Callable, capsys: pytest.CaptureFixture) -> Callable[..., str]:
    """Load settings that must stop the program, and return what it says."""
    def run(**settings: str) -> str:
        with pytest.raises(SystemExit) as stop:
            load(**settings)
        assert stop.value.code == 1
        return capsys.readouterr().out
    return run


def test_defaults(load: Callable) -> None:
    assert load() == JiraConfig(
        jira_url="https://acme.atlassian.net", email="me@x.com", api_token="t",
    )


def test_missing_file_stops_the_program(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        load_config(str(tmp_path / "missing.env"))


@pytest.mark.parametrize("value", ["", ".", "missing.env"])
def test_env_option_that_names_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, value: str,
) -> None:
    """--env "$SANDBOX_ENV" with an unset variable must not mean the .env of production."""
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("\n".join(f"{k}={v}" for k, v in ENV.items()))
    assert load_config().jira_url == ENV["JIRA_URL"]
    with pytest.raises(SystemExit) as stop:
        load_config(value)
    assert stop.value.code == 1
    assert f"--env '{value}'" in capsys.readouterr().out


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "cp1251"])
def test_file_that_is_not_utf_8(
    tmp_path: Path, capsys: pytest.CaptureFixture, encoding: str,
) -> None:
    """The first one is what ">" writes in Windows PowerShell 5.1."""
    path = tmp_path / "test.env"
    lines = ["# \u0422\u0435\u0441\u0442", *(f"{k}={v}" for k, v in ENV.items())]
    path.write_text("\n".join(lines), encoding=encoding)
    with pytest.raises(SystemExit) as stop:
        load_config(str(path))
    assert stop.value.code == 1
    out = capsys.readouterr().out
    assert "UTF-8" in out and str(path) in out


def test_file_with_a_byte_order_mark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows PowerShell puts one in front when it is told to write UTF-8."""
    monkeypatch.setattr(os, "environ", {})
    path = tmp_path / "test.env"
    path.write_text("\n".join(f"{k}={v}" for k, v in ENV.items()), encoding="utf-8-sig")
    assert load_config(str(path)).jira_url == ENV["JIRA_URL"]


SWITCHES = {
    "JIRA_VERIFY_SSL": "verify_ssl",
    "INCLUDE_ATTACHMENTS": "include_attachments",
    "INCLUDE_CHANGELOG": "include_changelog",
    "INCLUDE_WORKLOGS": "include_worklogs",
    "INCLUDE_RENDERED_HTML": "include_rendered_html",
}


@pytest.mark.parametrize("variable", SWITCHES)
@pytest.mark.parametrize("text, value", [
    ("true", True), ("True", True), ("1", True), ("yes", True), ("on", True), ("y", True),
    ("false", False), ("FALSE", False), ("0", False), ("no", False), ("off", False), ("n", False),
    ("", True), ("   ", True),
])
def test_switch(load: Callable, variable: str, text: str, value: bool) -> None:
    """A blank one is not set, so it has its default. It used to mean false."""
    assert getattr(load(**{variable: text}), SWITCHES[variable]) is value


@pytest.mark.parametrize("variable", SWITCHES)
def test_switch_with_an_unknown_word(refused: Callable, variable: str) -> None:
    out = refused(**{variable: "enabled"})
    assert f"{variable} must be true or false, not 'enabled'" in out


@pytest.mark.parametrize("variable, good, bad", [
    ("PAGE_SIZE", "50", ["0", "101", "all", "1.5"]),
    ("MAX_RETRIES", "1", ["0", "-1", "three"]),
    ("READ_TIMEOUT", "0", ["-5", "30s"]),
    ("API_DELAY", "0", ["-1", "0,2", "nan", "inf"]),
    ("CHUNK_SIZE", "1", ["0", "8K"]),
])
def test_number(
    load: Callable, refused: Callable, variable: str, good: str, bad: list[str],
) -> None:
    default = getattr(JiraConfig(), variable.lower())
    assert getattr(load(**{variable: ""}), variable.lower()) == default
    assert getattr(load(**{variable: good}), variable.lower()) == float(good)
    for value in bad:
        assert variable in refused(**{variable: value})


@pytest.mark.parametrize("url", [
    "http://localhost:8080", "http://127.0.0.1:5000", "http://[::1]:5000",
])
def test_address_of_this_computer_needs_no_encryption(load: Callable, url: str) -> None:
    assert load(JIRA_URL=url).jira_url == url


@pytest.mark.parametrize("url", ["acme.atlassian.net", "http://acme.atlassian.net", "https://"])
def test_address_that_would_not_work_or_not_be_private(refused: Callable, url: str) -> None:
    assert "JIRA_URL must start with https://" in refused(JIRA_URL=url)


# ----------------------------------------------------------------------
# Logins stay secret
# ----------------------------------------------------------------------

@pytest.mark.parametrize("written", [
    '" session=SECRET"', '"session=SECRET\\n"', "'\tsession=SECRET\n'", "session=SECRET",
])
def test_blanks_around_the_cookie_are_dropped(load: Callable, written: str) -> None:
    """requests refuses such a value, and its error shows all of it."""
    config = load(JIRA_API_TOKEN="", JIRA_COOKIE_HEADER=written)
    assert build_session(config).headers["Cookie"] == "session=SECRET"


def test_cookie_with_a_line_break_is_refused(load: Callable, refused: Callable) -> None:
    written = '"session=SECRET;\nother=SECRET"'
    out = refused(JIRA_API_TOKEN="", JIRA_COOKIE_HEADER=written)
    assert "JIRA_COOKIE_HEADER" in out and "line" in out
    assert "SECRET" not in out
    # With a token nobody looks at the cookie, so that .env has worked so far.
    assert load(JIRA_COOKIE_HEADER=written).api_token == "t"


@pytest.mark.parametrize("url, clean", [
    ("https://me:SECRET@acme.atlassian.net", "https://acme.atlassian.net"),
    ("https://SECRET@acme.atlassian.net/", "https://acme.atlassian.net"),
    ("https://me%40x.com:SECRET@jira.example.com:8443/jira", "https://jira.example.com:8443/jira"),
])
def test_login_in_the_address_is_dropped(
    load: Callable, capsys: pytest.CaptureFixture, url: str, clean: str,
) -> None:
    config = load(JIRA_URL=url)
    assert config.jira_url == clean == without_login(url).rstrip("/")
    out = capsys.readouterr().out
    assert "JIRA_URL" in out and "SECRET" not in out
    assert "SECRET" not in config.backup_root


@pytest.mark.parametrize("url", [
    "https://me:SE/CRET@acme.atlassian.net", "https://me:#SECRET@acme.atlassian.net",
])
def test_login_that_can_not_be_told_from_the_address(refused: Callable, url: str) -> None:
    """Such a password had to be written as %2F or %23. Read as it stands, "me" is the host."""
    out = refused(JIRA_URL=url)
    assert "JIRA_URL must start with https://" in out
    assert "CRET" not in out


@pytest.mark.parametrize("url", ["https://acme.atlassian.net", "http://127.0.0.1:5000/a", "?", ""])
def test_address_without_a_login_stays_as_it_is(url: str) -> None:
    assert without_login(url) == url


def test_all_problems_are_listed_at_once(refused: Callable) -> None:
    out = refused(MAX_RETRIES="many", INCLUDE_WORKLOGS="maybe", PAGE_SIZE="0")
    assert all(name in out for name in ("MAX_RETRIES", "INCLUDE_WORKLOGS", "PAGE_SIZE"))


# ----------------------------------------------------------------------
# Where backups go and what they are called (#30, #31)
# ----------------------------------------------------------------------

@pytest.mark.parametrize("url, name", [
    ("https://acme.atlassian.net", "acme"),
    ("https://Acme.Atlassian.NET", "acme"),
    ("https://jira.example.com", "jira.example.com"),
    ("https://jira.example.com:8443/jira", "jira.example.com_8443"),
    ("http://127.0.0.1:5000", "127.0.0.1_5000"),
    ("https://me:secret@jira.example.com", "jira.example.com"),
    ("https://nul.atlassian.net", "_nul"),
])
def test_site_name(url: str, name: str) -> None:
    assert site_name(url) == name


@pytest.mark.parametrize("value", [None, "", "./backups/{SITE}"])
def test_every_site_has_its_own_folder_by_default(load: Callable, value: str | None) -> None:
    config = load() if value is None else load(BACKUP_ROOT=value)
    assert (config.backup_root, config.old_backup_root) == ("./backups/acme", "./backups")


@pytest.mark.parametrize("value, root, old_root", [
    ("./backups", "./backups", ""),
    ("/srv/jira/", "/srv/jira/", ""),
    ("/srv/{DATE}", "/srv/{DATE}", ""),
    ("/srv/jira/{SITE}/", "/srv/jira/acme/", "/srv/jira"),
    ("/srv/jira-{SITE}", "/srv/jira-acme", "/srv"),
    ("{SITE}", "acme", "."),
])
def test_backup_root(load: Callable, value: str, root: str, old_root: str) -> None:
    """Without the placeholder the value is used as it stands."""
    config = load(BACKUP_ROOT=value)
    assert (config.backup_root, config.old_backup_root) == (root, old_root)


@pytest.mark.parametrize("name", ["{KEY}", "{KEY}_{DATE}", "jira {KEY}-{TIME}", ".{KEY}"])
def test_folder_name(load: Callable, name: str) -> None:
    assert load(BACKUP_FOLDER_NAME=name).backup_folder_name == name


def test_blank_folder_name_is_the_default(load: Callable) -> None:
    assert load(BACKUP_FOLDER_NAME="").backup_folder_name == "{KEY}_{DATE}_{TIME}"


@pytest.mark.parametrize("name", [
    "{DATE}_{TIME}", "backup", "{KEY}_{WEEK}", "{key}", "{KEY}{", "{KEY}/{DATE}", "{KEY}\\x",
    "../{KEY}", "{KEY}:1", "{KEY}?", "{KEY}.", "{KEY}.partial",
    "{KEY}.previous_{DATE}_{TIME}",  # the name of a replaced backup
])
def test_folder_name_that_does_not_work(refused: Callable, name: str) -> None:
    assert "BACKUP_FOLDER_NAME" in refused(BACKUP_FOLDER_NAME=name)


def test_query_template_that_does_not_work_stops_no_backup(load: Callable) -> None:
    """Only "Upload attachments only" needs it, and refuses it, see test_attachments.py."""
    assert load(LEGACY_KEY_JQL_TEMPLATE="key = {KEY}").legacy_key_jql_template == "key = {KEY}"


@pytest.mark.parametrize("name", ["README.md", ".env.example"])
def test_documented_query_asks_for_the_exact_key(load: Callable, name: str) -> None:
    """A text field takes only ~, which without the inner quotes looks for single words.

    See "Search for work items using the text field" on support.atlassian.com.
    """
    text = (Path(__file__).parent.parent / name).read_text(encoding="utf-8")
    examples = re.findall(r"project = \{project_key\} AND [^`\n]+", text)
    assert examples
    for example in examples:
        template = load(LEGACY_KEY_JQL_TEMPLATE=example).legacy_key_jql_template
        query = template.format(orig_key="DEV-1", project_key="NEW")
        assert re.fullmatch(
            r'project = NEW AND ("Original Key"|cf\[\d+\]) ~ "\\"DEV-1\\""', query,
        )


@pytest.mark.parametrize("url, same", [
    ("https://acme.atlassian.net", True),
    ("https://ACME.atlassian.net/", True),
    ("https://me:secret@acme.atlassian.net", True),  # in manifests from before 1.6.0
    ("https://acme2.atlassian.net", False),
    ("https://acme.atlassian.net/other", False),
    ("", False),
    (None, False),
    (5, False),
])
def test_same_site(url: object, same: bool) -> None:
    assert same_site(url, "https://acme.atlassian.net") is same
