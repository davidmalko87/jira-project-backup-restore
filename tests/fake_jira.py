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
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

# Search returns only the first part of long lists; `total` still tells the
# truth. https://community.developer.atlassian.com/t/83027 (RFC-61, comments)
# and https://jira.atlassian.com/browse/JRACLOUD-96459 (history).
SEARCH_MAX_COMMENTS = 20
SEARCH_MAX_HISTORIES = 40
# Largest page of the per-issue endpoints, which is also their default.
PAGE_CAPS = {"/comment": 100, "/changelog": 100, "/worklog": 5000}

STARTED_FORMAT = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d{4}$",
)


@dataclass
class Failure:
    """One injected fault, used up after `times` matching requests."""

    method: str
    pattern: str
    status: int = 500
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    times: int = 1
    contains: str = ""
    drop: bool = False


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
        self.failures: list[Failure] = []
        self.calls: list[tuple[str, str]] = []
        self._next_id = 10000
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
        project = {
            "key": key,
            "name": key.title(),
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
        number = 1 + sum(k.startswith(f"{project}-") for k in self.issues)
        key = f"{project}-{number}"
        self.issues[key] = {
            "id": self.new_id(), "key": key,
            "fields": {
                "summary": summary, "issuetype": dict(issue_type),
                "project": {"key": project}, "labels": [],
                "status": {"name": "To Do"}, "attachment": [], **fields,
            },
            "comments": [], "worklogs": [], "histories": [],
        }
        return key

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

    def fail(self, method: str, pattern: str, **options: Any) -> Failure:
        """Make the next matching request(s) fail; see `Failure`."""
        failure = Failure(method, pattern, **options)
        self.failures.append(failure)
        return failure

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
            if fault:
                fault.times -= 1
                if fault.drop:
                    request.close_connection = True
                    request.connection.close()
                    return
                self._send(request, fault.status, fault.body, fault.headers)
                return
            try:
                status, body = self._route(method, path, parse_qs(url.query), raw, request)
            except JiraError as exc:
                status, body = exc.status, exc.payload
        self._send(request, status, body)

    @staticmethod
    def _send(
        request: BaseHTTPRequestHandler, status: int, body: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Send JSON, raw bytes, text, or an empty answer."""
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
        request.wfile.write(data)

    def _route(
        self, method: str, path: str, query: dict[str, list[str]], raw: bytes,
        request: BaseHTTPRequestHandler,
    ) -> tuple[int, Any]:
        """Dispatch a request to the right behaviour."""
        if path.startswith("/rest/agile/"):
            return 200, {"values": [], "isLast": True}
        if match := re.fullmatch(r"/rest/api/3/attachment/content/(\d+)", path):
            return 200, self.files[match[1]]
        if match := re.fullmatch(r"/rest/api/3/project/([A-Z0-9]+)(/\w+)?", path):
            return 200, self._project(match[1], match[2])
        if path == "/rest/api/3/user/search":
            return 200, self._user_search(query["query"][0])
        if match := re.fullmatch(r"/rest/api/3/issue/([A-Z0-9]+-\d+)(/\w+)?", path):
            issue = self.issues.get(match[1])
            if issue is None:
                raise JiraError(404, None, "Issue does not exist or you do not have permission")
            if method == "GET":
                return 200, self._issue_read(issue, match[2], query)
            return self._issue_write(issue, match[2], raw, request)

        body = json.loads(raw or b"{}")
        if path == "/rest/api/3/issue":
            return 201, self._create_issue(body)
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
        return {"key": key, "name": project["name"]}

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
        """Find a project's issues, optionally by the start of the summary."""
        found = self.project_issues(re.search(r'project = "?(\w+)', jql)[1])
        text = re.search(r'summary ~ "([^"]+)"', jql)
        if text:
            return [i for i in found if i["fields"]["summary"].startswith(text[1])]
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
        if "changelog" in expand:
            view["changelog"] = self._cut(issue["histories"], "histories", histories)
        if "renderedFields" in expand:
            rendered = [{**c, "body": self.html(c["body"])} for c in issue["comments"]]
            view["renderedFields"] = {
                "description": self.html(issue["fields"].get("description")),
                "comment": self._cut(rendered, "comments", comments),
            }
        return view

    def _search(self, body: dict) -> dict:
        found = self._jql(body["jql"])
        start = int(body.get("nextPageToken") or 0)
        end = start + body["maxResults"]
        page: dict = {
            "issues": [
                self._full(
                    i, SEARCH_MAX_COMMENTS, SEARCH_MAX_HISTORIES, body.get("expand", ""),
                )
                for i in found[start:end]
            ],
        }
        if end < len(found):
            page["nextPageToken"] = str(end)
        return page

    def _issue_read(self, issue: dict, part: str | None, query: dict[str, list[str]]) -> dict:
        if part is None:
            return self._full(issue, 5000, 5000)
        if part == "/transitions":
            project = self.projects[issue["fields"]["project"]["key"]]
            targets = project["transitions"].get(issue["fields"]["status"]["name"], [])
            return {"transitions": [{"id": t, "to": {"name": t}} for t in targets]}
        source, name = {
            "/comment": ("comments", "comments"),
            "/changelog": ("histories", "values"),
            "/worklog": ("worklogs", "worklogs"),
        }[part]
        rows = issue[source]
        cap = PAGE_CAPS[part]
        start = int(query.get("startAt", ["0"])[0])
        size = min(int(query.get("maxResults", [cap])[0]), cap)
        if "renderedBody" in query.get("expand", []):
            rows = [{**c, "renderedBody": self.html(c["body"])} for c in rows]
        return {
            name: rows[start:start + size], "startAt": start,
            "maxResults": size, "total": len(rows),
        }

    # ---- writes --------------------------------------------------------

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
        return {"id": self.issues[key]["id"], "key": key}

    def _create_link(self, body: dict) -> tuple[int, None]:
        if body["type"]["name"] not in self.link_types:
            raise JiraError(
                404, None, f"No issue link type with name '{body['type']['name']}' found.",
            )
        self.links.append((
            body["type"]["name"], body["inwardIssue"]["key"], body["outwardIssue"]["key"],
        ))
        return 201, None

    def _issue_write(
        self, issue: dict, part: str | None, raw: bytes, request: BaseHTTPRequestHandler,
    ) -> tuple[int, Any]:
        if part == "/attachments":
            return 200, self._upload(issue, raw, request)
        body = json.loads(raw or b"{}")
        if part == "/transitions":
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
        boundary = re.search(r"boundary=(\S+)", request.headers["Content-Type"])[1]
        head, _, content = raw.split(f"--{boundary}".encode())[1].partition(b"\r\n\r\n")
        disposition = head.decode()
        encoded = re.search(r"filename\*=(?:utf-8|UTF-8)''([^\r\n;]+)", disposition)
        filename = (
            unquote(encoded[1]) if encoded
            else re.search(r'filename="([^"]*)"', disposition)[1]
        )
        return [self.add_attachment(issue["key"], filename, content[:-2])]
