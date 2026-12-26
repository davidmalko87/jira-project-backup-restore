# tests/fake_jira.py — In-memory Jira Cloud stand-in for end-to-end tests
# Author: David Malko

"""A small HTTP server that answers like the parts of Jira Cloud this tool uses.

It listens on 127.0.0.1, so the tests go through the real client: JSON
bodies, multipart uploads, retries and dropped connections, with no network
and no account. Only behaviour that a backup or a restore depends on is
modelled. Where Jira's behaviour isn't obvious, the source is named next to
the rule.
"""

import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

# Search returns only the first part of long lists; `total` still tells the
# truth. https://community.developer.atlassian.com/t/83027 (RFC-61, comments)
# and https://jira.atlassian.com/browse/JRACLOUD-96459 (history).
SEARCH_MAX_COMMENTS = 20
SEARCH_MAX_HISTORIES = 40
# https://jira.atlassian.com/browse/JRACLOUD-34746
SEARCH_MAX_WORKLOGS = 20
# Largest page of the per-issue endpoints, which is also their default.
PAGE_CAPS = {"/comment": 100, "/changelog": 100, "/worklog": 5000}
# The same for boards and sprints.
# https://developer.atlassian.com/cloud/jira/software/rest/api-group-board/
BOARD_PAGE_CAP = 50

# What a request has to bring, one of them: the API token "t" of me@example.com,
# or the cookie of a browser session.
LOGINS = {"Authorization": "Basic bWVAZXhhbXBsZS5jb206dA==", "Cookie": "session=abc"}

STARTED_FORMAT = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d{4}$",
)


@dataclass
class Failure:
    """One injected fault, used up after `times` matching requests.

    Before that it lets `skip` of them pass.

    `drop` closes the connection without an answer, `hang` lets the client wait
    for one until it gives up. `cut` carries the request out and closes the
    connection in the middle of the answer. With `after` the request is carried
    out before anything else goes wrong, so that only the answer is lost. With
    `late` that happens only at the next `FakeJira.finish_late`.
    """

    method: str
    pattern: str
    status: int = 500
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    times: int = 1
    skip: int = 0
    contains: str = ""
    drop: bool = False
    hang: bool = False
    cut: bool = False
    after: bool = False
    late: bool = False


class JiraError(Exception):
    """An error answer, raised by a route and sent by the handler."""

    def __init__(self, status: int, errors: dict | None = None, *messages: str) -> None:
        self.status = status
        self.payload = {"errorMessages": list(messages), "errors": errors or {}}
        super().__init__(str(self.payload))


def media_ids(node: Any) -> list[str]:
    """Return the ids of every uploaded file referenced in an ADF tree."""
    if isinstance(node, list):
        return [i for item in node for i in media_ids(item)]
    if not isinstance(node, dict):
        return []
    attrs = node.get("attrs") or {}
    found = []
    # "external" media point at a URL, not at an uploaded file.
    if node.get("type") in ("media", "mediaInline") and attrs.get("type") != "external":
        found.append(attrs.get("id", ""))
    return found + media_ids(node.get("content") or [])


class FakeJira:
    """Projects, issues and users in memory, served over HTTP."""

    def __init__(self) -> None:
        self.projects: dict[str, dict] = {}
        self.issues: dict[str, dict] = {}
        self.users: list[dict] = []
        self.link_types = {"Blocks", "Relates"}
        self.links: list[tuple[str, str, str]] = []
        self.files: dict[str, bytes] = {}
        self.media_of_me: set[str] = set()
        # False: search reports the length of a cut list as its total.
        self.honest_total = True
        # False: search leaves the comments in renderedFields as ADF, as Jira
        # did for years: https://jira.atlassian.com/browse/JRACLOUD-71136
        self.search_renders_comments = True
        # A page may hold fewer issues than asked for (reference of /search/jql).
        self.search_page_cap = 5000
        # True: search doesn't know the issues yet that are created through the API
        # from now on. That can take seconds or minutes, see
        # https://developer.atlassian.com/cloud/jira/platform/search-and-reconcile/
        # and hours after many creations:
        # https://jira.atlassian.com/browse/JRACLOUD-97427
        self.search_is_behind = False
        # Issues that exist, but that Jira can't read at the moment.
        self.unreadable: set[str] = set()
        # Old keys of issues that have another one now, see `move_issue`.
        self.moved: dict[str, str] = {}
        # What the account that asks sees instead of the name of an issue type. Names
        # come in the language of its profile: https://support.atlassian.com/jira/kb/
        # translated-name-and-description-set-for-a-status-reflects-differently-for-users/
        # and https://jira.atlassian.com/browse/JRACLOUD-76699
        self.type_names: dict[str, str] = {}
        # Hours by which this site is ahead of UTC. Worklogs come back in its time
        # zone, whatever they were sent in, as reported in
        # https://jira.atlassian.com/browse/JRACLOUD-72404
        self.utc_offset = 0
        # True: a comment or worklog doesn't come back as it was sent, but with ids
        # in its nodes and with the name that a mentioned person has now. No source
        # for this one: it is there to keep the restore from relying on the opposite.
        self.rewrites_text = False
        # True: comments come with the newest first. The reference of
        # /issue/{key}/comment names no order.
        self.newest_first = False
        self.time_tracking = True
        # Issues whose worklogs the search index doesn't know (yet):
        # https://community.developer.atlassian.com/t/102607
        self.worklogs_not_indexed: set[str] = set()
        # Fields hidden in the field configuration, which search leaves out: see
        # "Unable to view worklog information of a Jira project issue via API"
        # on support.atlassian.com.
        self.hidden_fields: set[str] = set()
        self.boards: list[dict] = []
        self.failures: list[Failure] = []
        self.calls: list[tuple[str, str]] = []
        self._late: list[Callable[[], Any]] = []
        self._next_id = 10000
        self._projects_made = 0
        self._lock = threading.RLock()

        fake = self

        class Handler(BaseHTTPRequestHandler):
            """Bridges HTTP requests to `FakeJira.handle`."""

            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True  # saves 40 ms per request

            def _serve(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                fake.handle(self, self.rfile.read(size))

            do_GET = do_POST = _serve

            def log_message(self, *args: Any) -> None:
                """Keep the test output clean."""

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        # The poll interval is how long close() takes.
        threading.Thread(
            target=self._server.serve_forever, args=(0.01,), daemon=True,
        ).start()

    def close(self) -> None:
        """Stop the server."""
        self._server.shutdown()
        self._server.server_close()

    # ------------------------------------------------------------------
    # Test-side helpers
    # ------------------------------------------------------------------

    def new_id(self) -> str:
        """Return the next numeric id as a string."""
        self._next_id += 1
        return str(self._next_id)

    def add_project(self, key: str, **overrides: Any) -> dict:
        """Create an empty project with the usual issue types."""
        self._projects_made += 1
        project = {
            "id": str(self._projects_made),
            "key": key,
            "name": key.title(),
            "last_number": 0,
            "types": [
                {"name": "Epic", "subtask": False, "hierarchyLevel": 1},
                {"name": "Story", "subtask": False, "hierarchyLevel": 0},
                {"name": "Task", "subtask": False, "hierarchyLevel": 0},
                {"name": "Sub-task", "subtask": True, "hierarchyLevel": -1},
            ],
            "components": [],
            "versions": [],
            "off_screen": [],
            "roles": ["Administrators"],
            "transitions": {"To Do": ["In Progress"], "In Progress": ["Done"]},
        }
        project.update(overrides)
        self.projects[key] = project
        return project

    def delete_project(self, key: str) -> None:
        """Delete a project with its issues. Its key can be used again."""
        del self.projects[key]
        for issue in self.project_issues(key):
            del self.issues[issue["key"]]

    def add_user(self, name: str, email: str, show_email: bool = True) -> str:
        """Create a user and return the accountId."""
        account_id = f"acc-{self.new_id()}"
        self.users.append({
            "accountId": account_id, "displayName": name,
            "email": email, "show_email": show_email,
        })
        return account_id

    def add_issue(self, project: str, type_name: str, summary: str, **fields: Any) -> str:
        """Create an issue directly, bypassing the API's checks."""
        issue_type = next(
            t for t in self.projects[project]["types"] if t["name"] == type_name
        )
        # The number of a deleted issue is never used again.
        self.projects[project]["last_number"] += 1
        key = f"{project}-{self.projects[project]['last_number']}"
        self.issues[key] = {
            "id": self.new_id(), "key": key,
            "fields": {
                "summary": summary, "issuetype": dict(issue_type),
                "project": {"key": project}, "labels": [],
                "status": {"name": "To Do"}, "attachment": [], **fields,
            },
            "comments": [], "worklogs": [], "histories": [], "indexed": True,
        }
        return key

    def move_issue(self, key: str, new_key: str) -> None:
        """Give an issue another key, as a move or a new key of its project does.

        The old one still leads to it ("check for moved issues" in the reference of
        /issue/{issueIdOrKey} and of /issue/bulkfetch), but the answer has the new one.
        """
        issue = self.issues.pop(key)
        issue["key"] = new_key
        issue["fields"]["project"] = {"key": new_key.rsplit("-", 1)[0]}
        self.issues[new_key] = issue
        self.moved[key] = new_key
        self.links = [
            (t, self.moved.get(a, a), self.moved.get(b, b)) for t, a, b in self.links
        ]
        for child in self.issues.values():
            if (child["fields"].get("parent") or {}).get("key") == key:
                child["fields"]["parent"] = {"key": new_key}

    def add_comment(self, key: str, body: Any, **extra: Any) -> dict:
        """Append a comment to an issue."""
        comment = {
            "id": self.new_id(), "author": {"displayName": "Ann Source"},
            "body": body, "created": "2026-01-02T10:00:00.000+0000",
            "jsdPublic": True, **extra,
        }
        self.issues[key]["comments"].append(comment)
        return comment

    def add_attachment(self, key: str, filename: str, content: bytes) -> dict:
        """Attach a file to an issue."""
        att_id = self.new_id()
        self.files[att_id] = content
        attachment = {
            "id": att_id, "filename": filename, "size": len(content),
            "content": f"{self.url}/rest/api/3/attachment/content/{att_id}",
        }
        self.issues[key]["fields"]["attachment"].append(attachment)
        return attachment

    def add_board(self, project: str, kind: str = "scrum", sprints: int = 0) -> dict:
        """Create a board of a project, with numbered sprints."""
        board = {
            "id": int(self.new_id()), "name": f"Board of {project}", "type": kind,
            "project": project,
            "sprints": [{"id": n, "name": f"Sprint {n}"} for n in range(1, sprints + 1)],
        }
        self.boards.append(board)
        return board

    def fail(self, method: str, pattern: str, **options: Any) -> Failure:
        """Make the next matching request(s) fail; see `Failure`."""
        failure = Failure(method, pattern, **options)
        self.failures.append(failure)
        return failure

    def finish_late(self) -> None:
        """Carry out what was asked for by requests that ended with a `late` fault."""
        while self._late:
            self._late.pop(0)()

    def project_issues(self, project: str) -> list[dict]:
        """Return a project's issues in creation order."""
        return [i for k, i in self.issues.items() if k.startswith(f"{project}-")]

    def by_summary(self, project: str, summary: str) -> dict:
        """Return the only issue in a project with this summary."""
        found = [
            i for i in self.project_issues(project)
            if i["fields"]["summary"] == summary
        ]
        assert len(found) == 1, f"{len(found)} issues called {summary!r} in {project}"
        return found[0]

    def restored_comments(self, issue: dict) -> list[dict]:
        """Return an issue's comments without the tool's metadata comment."""
        return [
            c for c in issue["comments"]
            if "--- Backup Metadata ---" not in json.dumps(c["body"])
        ]

    # ------------------------------------------------------------------
    # HTTP side
    # ------------------------------------------------------------------

    def handle(self, request: BaseHTTPRequestHandler, raw: bytes) -> None:
        """Answer one HTTP request."""
        url = urlsplit(request.path)
        method, path = request.command, unquote(url.path)
        with self._lock:
            self.calls.append((method, path))
            fault = next(
                (
                    f for f in self.failures
                    if f.times > 0 and f.method == method
                    and re.search(f.pattern, path)
                    and f.contains.encode() in raw
                ),
                None,
            )
            answer = None
            if fault and fault.skip:
                fault.skip -= 1
                fault = None
            if fault:
                fault.times -= 1
                answer = fault.status, fault.body, fault.headers
            work = partial(self._route, method, path, parse_qs(url.query), raw, request)
            if fault and fault.late:
                self._late.append(work)
            if not fault or fault.cut or fault.after:
                try:
                    real = work()
                except JiraError as exc:
                    real = exc.status, exc.payload
                if not fault or fault.cut:
                    answer = real
        if fault and fault.hang:
            # The connection stays open, and the client closes it. If that doesn't
            # happen, a test should fail and not wait for ever.
            request.connection.settimeout(10)
            return
        if fault and fault.drop:
            request.close_connection = True
            request.connection.close()
            return
        self._send(request, *answer, cut=fault is not None and fault.cut)

    @staticmethod
    def _send(
        request: BaseHTTPRequestHandler, status: int, body: Any,
        headers: dict[str, str] | None = None, cut: bool = False,
    ) -> None:
        """Send JSON, raw bytes, text, or an empty answer, whole or half of it."""
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode()
        else:
            data = b"" if body is None else json.dumps(body).encode()
        request.send_response(status)
        for name, value in (headers or {}).items():
            request.send_header(name, value)
        request.send_header("Content-Length", str(len(data)))
        request.end_headers()
        if cut:
            data = data[:len(data) // 2]
            request.close_connection = True
        request.wfile.write(data)

    def _route(
        self, method: str, path: str, query: dict[str, list[str]], raw: bytes,
        request: BaseHTTPRequestHandler,
    ) -> tuple[int, Any] | tuple[int, Any, dict[str, str]]:
        """Dispatch a request to the right behaviour."""
        # The files are on another host, whose addresses need no login.
        if not path.startswith("/media/") and not any(
            request.headers.get(name) == value for name, value in LOGINS.items()
        ):
            raise JiraError(401, None, "Client must be authenticated to access this resource.")
        if match := re.fullmatch(r"/rest/agile/1.0/board(?:/(\d+)/(\w+))?", path):
            return 200, self._agile(match[1], match[2], query)
        if match := re.fullmatch(r"/rest/api/3/attachment/content/(\d+)", path):
            if match[1] not in self.files:
                raise JiraError(404, None, f"The attachment with id '{match[1]}' does not exist")
            # The file is somewhere else (303 in the reference of this path).
            return 303, None, {"Location": f"{self.url}/media/{match[1]}"}
        if match := re.fullmatch(r"/media/(\d+)", path):
            return 200, self.files[match[1]]
        if path == "/rest/api/3/configuration":
            return 200, {"attachmentsEnabled": True, "timeTrackingEnabled": self.time_tracking}
        if match := re.fullmatch(r"/rest/api/3/project/([A-Z0-9]+)(/\w+)?", path):
            return 200, self._project(match[1], match[2])
        if path == "/rest/api/3/user/search":
            return 200, self._user_search(query["query"][0])
        if match := re.fullmatch(r"/rest/api/3/issue/([A-Z0-9]+-\d+)(/\w+)?", path):
            issue = self.issues.get(self.moved.get(match[1], match[1]))
            if issue is None:
                raise JiraError(404, None, "Issue does not exist or you do not have permission")
            if method == "GET":
                return 200, self._issue_read(issue, match[2], query)
            return self._issue_write(issue, match[2], raw, request)

        body = self._json(raw)
        if path == "/rest/api/3/issue":
            return 201, self._create_issue(body)
        if path == "/rest/api/3/issue/bulkfetch":
            return 200, self._bulk_fetch(body)
        if path == "/rest/api/3/issueLink":
            return self._create_link(body)
        if path == "/rest/api/3/search/approximate-count":
            return 200, {"count": len(self._jql(body["jql"]))}
        if path == "/rest/api/3/search/jql":
            return 200, self._search(body)
        raise JiraError(404, None, f"No route for {method} {path}")

    # ---- reads ---------------------------------------------------------

    def _project(self, key: str, part: str | None) -> Any:
        project = self.projects.get(key)
        if project is None:
            raise JiraError(404, None, f"No project could be found with key '{key}'.")
        if part in ("/components", "/versions"):
            return [{"name": n} for n in project[part[1:]]]
        if part == "/role":
            return {r: f"{self.url}/role/{r}" for r in project["roles"]}
        return {"id": project["id"], "key": key, "name": project["name"]}

    def _agile(self, board_id: str | None, part: str | None, query: dict[str, list[str]]) -> dict:
        """List boards, or show the configuration or the sprints of one."""
        if board_id is None:
            shown = ("id", "name", "type")
            rows = [
                {name: board[name] for name in shown} for board in self.boards
                if board["project"] == query["projectKeyOrId"][0]
            ]
        else:
            board = next(b for b in self.boards if b["id"] == int(board_id))
            if part == "configuration":
                return {"id": board["id"], "name": board["name"], "columnConfig": {"columns": []}}
            if board["type"] != "scrum":
                raise JiraError(400, None, "The board does not support sprints")
            rows = board["sprints"]
        start = int(query.get("startAt", ["0"])[0])
        size = min(int(query.get("maxResults", [BOARD_PAGE_CAP])[0]), BOARD_PAGE_CAP)
        return {
            "maxResults": size, "startAt": start, "total": len(rows),
            "isLast": start + size >= len(rows), "values": rows[start:start + size],
        }

    def _user_search(self, query: str) -> list[dict]:
        """Match the start of the name or of the address, as Jira does."""
        wanted = query.lower()
        return [
            {
                "accountId": u["accountId"], "displayName": u["displayName"],
                **({"emailAddress": u["email"]} if u["show_email"] else {}),
            }
            for u in self.users
            if u["email"].lower().startswith(wanted)
            or u["displayName"].lower().startswith(wanted)
        ]

    def _jql(self, jql: str) -> list[dict]:
        """Find issues by the clauses this tool uses, joined with AND.

        Everything else is refused, the way Jira refuses what it can't read.
        Otherwise a new query would pass its test with half of it ignored.
        """
        conditions, *order = re.split(r"\s+ORDER BY\s+", jql, flags=re.IGNORECASE)
        found = [i for i in self.issues.values() if i["indexed"]]
        if order:
            match = re.fullmatch(r"(?:created|key)(?: (ASC|DESC))?", order[0], re.IGNORECASE)
            if match is None:
                raise JiraError(400, None, f"Error in the JQL Query: ORDER BY {order[0]}")
            if (match[1] or "").upper() == "DESC":
                found.reverse()
        for clause in re.split(r"\s+AND\s+", conditions, flags=re.IGNORECASE):
            if match := re.fullmatch(r'project = "?(\w+)"?', clause):
                if match[1] not in self.projects:
                    # https://jira.atlassian.com/browse/JRACLOUD-36370
                    raise JiraError(
                        400, None,
                        f"The value '{match[1]}' does not exist for the field 'project'.",
                    )
                found = [i for i in found if i["fields"]["project"]["key"] == match[1]]
            elif match := re.fullmatch(r'summary ~ "([^"]+)"', clause):
                found = [i for i in found if i["fields"]["summary"].startswith(match[1])]
            elif re.fullmatch(r"worklogDate is not EMPTY", clause, re.IGNORECASE):
                # Only there while time tracking is on, see "Worklog date" in
                # https://support.atlassian.com/jira-software-cloud/docs/jql-fields/
                if not self.time_tracking:
                    raise JiraError(
                        400, None, "Field 'worklogDate' does not exist or you do not "
                        "have permission to view it.",
                    )
                found = [
                    i for i in found
                    if i["worklogs"] and i["key"] not in self.worklogs_not_indexed
                ]
            else:
                raise JiraError(400, None, f"Error in the JQL Query: {clause}")
        return found

    def _cut(self, rows: list[dict], name: str, limit: int) -> dict:
        """Render a nested list, cut to the first `limit` entries."""
        shown = rows[:limit]
        return {
            name: shown, "startAt": 0, "maxResults": len(shown),
            "total": len(rows if self.honest_total else shown),
        }

    @staticmethod
    def html(body: Any) -> str:
        """Render a rich-text body the way `renderedFields` shows it."""
        return f"<p>{json.dumps(body, ensure_ascii=False)}</p>"

    def _full(self, issue: dict, comments: int, histories: int, expand: str = "changelog") -> dict:
        """Render an issue with its nested lists cut to the given sizes."""
        key = issue["key"]
        links = [
            {"type": {"name": t}, "outwardIssue": {"key": b}}
            for t, a, b in self.links if a == key
        ] + [
            {"type": {"name": t}, "inwardIssue": {"key": a}}
            for t, a, b in self.links if b == key
        ]
        view: dict = {
            "id": issue["id"], "key": key,
            "fields": {
                **issue["fields"], "issuelinks": links,
                "comment": self._cut(issue["comments"], "comments", comments),
            },
        }
        kind = issue["fields"]["issuetype"]
        view["fields"]["issuetype"] = {
            **kind, "name": self.type_names.get(kind["name"], kind["name"]),
        }
        if self.time_tracking:
            view["fields"]["worklog"] = self._cut(
                issue["worklogs"], "worklogs", SEARCH_MAX_WORKLOGS,
            )
        for name in self.hidden_fields:
            view["fields"].pop(name, None)
        if "changelog" in expand:
            # The most recent entry comes first (`expand` in the reference of
            # /search/jql); the issue's own /changelog begins with the oldest.
            view["changelog"] = self._cut(issue["histories"][::-1], "histories", histories)
        if "renderedFields" in expand:
            rendered = [
                {**c, "body": self.html(c["body"])} if self.search_renders_comments else c
                for c in issue["comments"]
            ]
            view["renderedFields"] = {
                "description": self.html(issue["fields"].get("description")),
                "comment": self._cut(rendered, "comments", comments),
            }
        return view

    def _search(self, body: dict) -> dict:
        found = self._jql(body["jql"])
        start = int(body.get("nextPageToken") or 0)
        end = start + min(body.get("maxResults", 50), self.search_page_cap)
        page: dict = {
            "issues": [
                self._full(
                    i, SEARCH_MAX_COMMENTS, SEARCH_MAX_HISTORIES, body.get("expand", ""),
                )
                # Without `fields` an answer holds nothing but ids.
                if body.get("fields") == ["*all"] else self._only(i, body.get("fields") or [])
                for i in found[start:end]
            ],
            "isLast": end >= len(found),
        }
        if end < len(found):
            page["nextPageToken"] = str(end)
        return page

    def _only(self, issue: dict, names: list[str]) -> dict:
        """Render an issue with these fields and no others."""
        fields = self._full(issue, 5000, 5000)["fields"]
        return {
            "id": issue["id"], "key": issue["key"],
            "fields": {name: fields[name] for name in names if name in fields},
        }

    def _bulk_fetch(self, body: dict) -> dict:
        """Read up to 100 issues by key ("Bulk fetch issues" in the reference).

        They come sorted by id. A key without an issue is left out silently;
        `issueErrors` is for an issue that Jira "can't return [...] due to a
        retriable error or payload constraint" (schema BulkIssueResults).
        """
        keys = body["issueIdsOrKeys"]
        if not 0 < len(keys) <= 100:
            raise JiraError(400, None, f"{len(keys)} issues requested")
        keys = [self.moved.get(key, key) for key in keys]
        found = [self.issues[key] for key in keys if key in self.issues]
        return {
            "issues": [
                self._only(i, body["fields"]) for i in sorted(found, key=lambda i: int(i["id"]))
                if i["key"] not in self.unreadable
            ],
            "issueErrors": [
                {"id": i["id"], "errorMessage": "Try again later"}
                for i in found if i["key"] in self.unreadable
            ],
        }

    def _issue_read(self, issue: dict, part: str | None, query: dict[str, list[str]]) -> dict:
        if part is None:
            if "fields" in query:
                return self._only(issue, query["fields"][0].split(","))
            return self._full(issue, 5000, 5000)
        if part == "/transitions":
            project = self.projects[issue["fields"]["project"]["key"]]
            targets = project["transitions"].get(issue["fields"]["status"]["name"], [])
            return {"transitions": [{"id": t, "to": {"name": t}} for t in targets]}
        if part == "/worklog" and not self.time_tracking:
            # One of the reasons the reference gives for a 404 here.
            raise JiraError(404, None, "Time tracking is not enabled")
        source, name = {
            "/comment": ("comments", "comments"),
            "/changelog": ("histories", "values"),
            "/worklog": ("worklogs", "worklogs"),
        }[part]
        rows = issue[source]
        if part == "/comment" and self.newest_first:
            rows = rows[::-1]
        cap = PAGE_CAPS[part]
        start = int(query.get("startAt", ["0"])[0])
        size = min(int(query.get("maxResults", [cap])[0]), cap)
        if "renderedBody" in query.get("expand", []):
            rows = [{**c, "renderedBody": self.html(c["body"])} for c in rows]
        if part == "/worklog":
            rows = [
                {**w, "started": self._local(w["started"])} if "started" in w else w
                for w in rows
            ]
        if self.rewrites_text:
            rows = [self._rewritten(row) for row in rows]
        return {
            name: rows[start:start + size], "startAt": start,
            "maxResults": size, "total": len(rows),
        }

    def _rewritten(self, node: Any) -> Any:
        """Copy a text the way `rewrites_text` describes."""
        if isinstance(node, list):
            return [self._rewritten(child) for child in node]
        if not isinstance(node, dict):
            return node
        copy = {name: self._rewritten(value) for name, value in node.items()}
        if "type" in node and node["type"] not in ("doc", "text", "role", "group"):
            copy["attrs"] = {**(copy.get("attrs") or {}), "localId": self.new_id()}
            if node["type"] == "mention":
                copy["attrs"]["text"] = "@Somebody Else"
        return copy

    def _local(self, started: str) -> str:
        """Write a time the way this site does."""
        zone = timezone(timedelta(hours=self.utc_offset))
        moment = datetime.strptime(started, "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(zone)
        return f"{moment:%Y-%m-%dT%H:%M:%S}.{moment.microsecond // 1000:03}{moment:%z}"

    # ---- writes --------------------------------------------------------

    @staticmethod
    def _json(raw: bytes) -> dict:
        """Read a request body. One that isn't JSON is a 400 on every path."""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            raise JiraError(400, None, "Unexpected character in the request") from None

    def _known_account(self, value: dict) -> bool:
        return any(u["accountId"] == value.get("id") for u in self.users)

    def _create_issue(self, body: dict) -> dict:
        fields = body["fields"]
        project = self.projects.get(fields["project"]["key"])
        if project is None:
            raise JiraError(400, {"project": "valid project is required"})
        errors: dict[str, str] = {}
        issue_type = next(
            (t for t in project["types"] if t["name"] == fields["issuetype"]["name"]), None,
        )
        if issue_type is None:
            errors["issuetype"] = "Specify a valid issue type"
        elif issue_type["subtask"] and not fields.get("parent"):
            errors["parentId"] = (
                "Issue type is a sub-task but parent issue key or id not specified."
            )
        for name in ("reporter", "assignee"):
            if name in fields and not self._known_account(fields[name]):
                errors[name] = f"Specify a valid value for {name}"
        for name in project["off_screen"]:
            if name in fields:
                errors[name] = (
                    f"Field '{name}' cannot be set. "
                    "It is not on the appropriate screen, or unknown."
                )
        for name, known in (("components", "components"), ("fixVersions", "versions")):
            for item in fields.get(name) or []:
                if item["name"] not in project[known]:
                    errors[name] = f"'{item['name']}' is not valid"
        # A file from another person's upload is refused, and the whole issue
        # with it: https://jira.atlassian.com/browse/JRACLOUD-93305
        if set(media_ids(fields.get("description"))) - self.media_of_me:
            errors["description"] = (
                "We don't recognise the format of a file you added or the data in it. "
                "Remove and try again."
            )
        if errors:
            raise JiraError(400, errors)
        key = self.add_issue(project["key"], issue_type["name"], fields["summary"])
        self.issues[key]["fields"].update(
            {k: v for k, v in fields.items() if k not in ("project", "issuetype")},
        )
        self.issues[key]["indexed"] = not self.search_is_behind
        return {"id": self.issues[key]["id"], "key": key}

    def _create_link(self, body: dict) -> tuple[int, None]:
        if body["type"]["name"] not in self.link_types:
            raise JiraError(
                404, None, f"No issue link type with name '{body['type']['name']}' found.",
            )
        ends = [
            self.moved.get(key, key)
            for key in (body["inwardIssue"]["key"], body["outwardIssue"]["key"])
        ]
        # One of the reasons that the reference of /issueLink gives for a 404.
        if not all(key in self.issues for key in ends):
            raise JiraError(404, None, "Issue does not exist")
        self.links.append((body["type"]["name"], *ends))
        return 201, None

    def _issue_write(
        self, issue: dict, part: str | None, raw: bytes, request: BaseHTTPRequestHandler,
    ) -> tuple[int, Any]:
        if part == "/attachments":
            return 200, self._upload(issue, raw, request)
        body = self._json(raw)
        if part == "/transitions":
            # Only what GET offers, so a transition can't be carried out twice.
            offered = self._issue_read(issue, part, {})["transitions"]
            if body["transition"]["id"] not in [t["id"] for t in offered]:
                raise JiraError(400, None, "The transition is not valid for this issue")
            issue["fields"]["status"] = {"name": body["transition"]["id"]}
            return 204, None

        text = body.get("body") if part == "/comment" else body.get("comment")
        # https://community.developer.atlassian.com/t/74367
        if set(media_ids(text)) - self.media_of_me:
            raise JiraError(400, None, "ATTACHMENT_VALIDATION_ERROR")
        limit = body.get("visibility") or {}
        project = self.projects[issue["fields"]["project"]["key"]]
        if limit.get("type") == "role" and limit.get("value") not in project["roles"]:
            raise JiraError(
                400, {"commentLevel": f"Role '{limit.get('value')}' does not exist."},
            )
        if part == "/worklog":
            if not STARTED_FORMAT.match(body["started"]):
                raise JiraError(400, None, "Invalid date format for 'started'")
            row = {**body, "id": self.new_id()}
            issue["worklogs"].append(row)
            return 201, row
        # Internal notes are a comment property, not `visibility`:
        # https://community.developer.atlassian.com/t/59983
        internal = any(
            p["key"] == "sd.public.comment" and p["value"].get("internal")
            for p in body.get("properties") or []
        )
        extra = {"visibility": limit} if limit else {}
        return 201, self.add_comment(
            issue["key"], text, jsdPublic=not internal, **extra,
        )

    def _upload(self, issue: dict, raw: bytes, request: BaseHTTPRequestHandler) -> list[dict]:
        if request.headers.get("X-Atlassian-Token") != "no-check":
            raise JiraError(403, None, "XSRF check failed")
        if "multipart/form-data" not in request.headers["Content-Type"]:
            raise JiraError(415)  # the reference takes nothing else
        boundary = re.search(r"boundary=(\S+)", request.headers["Content-Type"])[1]
        head, _, content = raw.split(f"--{boundary}".encode())[1].partition(b"\r\n\r\n")
        disposition = head.decode()
        encoded = re.search(r"filename\*=(?:utf-8|UTF-8)''([^\r\n;]+)", disposition)
        filename = (
            unquote(encoded[1]) if encoded
            else re.search(r'filename="([^"]*)"', disposition)[1]
        )
        return [self.add_attachment(issue["key"], filename, content[:-2])]
