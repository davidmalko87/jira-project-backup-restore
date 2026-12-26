# tests/test_api_client.py — HTTP client retry, backoff, and 2xx handling
# Author: David Malko

"""Offline tests for JiraClient using a fake session (no real network).

Covers retry/backoff on transient errors, 429 rate-limit handling, and 2xx
answers: 202 and an empty body are fine, a page of HTML is not what was asked
for. A read is repeated until it works; a request that creates something only
if it certainly had no effect.
"""

import contextlib
import socket
import threading
import time

import pytest
import requests
from requests.exceptions import (
    ChunkedEncodingError,
    ConnectionError,
    ConnectTimeout,
    ContentDecodingError,
    ProxyError,
    ReadTimeout,
)
from urllib3.exceptions import MaxRetryError, NewConnectionError
from urllib3.exceptions import ProxyError as BehindProxyError

from jira_tool.api_client import JiraApiError, JiraClient, UnconfirmedError
from jira_tool.config import JiraConfig


class FakeResponse:
    def __init__(self, status_code, body="", json_data=None, headers=None):
        self.status_code = status_code
        self.text = body
        self._json = json_data
        self.headers = headers or {}

    def json(self):
        if self._json is None:
            raise ValueError("No JSON object could be decoded")
        return self._json


class FakeSession:
    """Records calls and returns (or raises) what is queued."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def request(self, *args, **kwargs):
        self.calls += 1
        self.options = kwargs
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    post = request  # what an upload uses


def _client(session, max_retries=3):
    cfg = JiraConfig(
        jira_url="https://x.atlassian.net",
        email="e@x.com", api_token="t",
        max_retries=max_retries, api_delay=0, read_timeout=1,
    )
    return JiraClient(session, "https://x.atlassian.net", cfg)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """Make retry/backoff sleeps instant so tests run fast."""
    monkeypatch.setattr("jira_tool.api_client.time.sleep", lambda *_: None)


def test_get_success_json():
    sess = FakeSession([FakeResponse(200, "{}", {"key": "VAL"})])
    assert _client(sess).get("/x") == {"key": "VAL"}


def test_204_returns_empty_dict():
    sess = FakeSession([FakeResponse(204, "")])
    assert _client(sess).get("/x") == {}


def test_202_accepted_is_success():
    """Regression: 202 must be treated as success, not a hard error."""
    sess = FakeSession([FakeResponse(202, "")])
    assert _client(sess).post("/x", {}) == {}


def test_200_with_an_empty_body_is_an_empty_result():
    assert _client(FakeSession([FakeResponse(200, "")])).get("/x") == {}


READS = [
    lambda client: client.get("/x"),
    lambda client: client.post("/rest/api/3/search/jql", {"jql": "x"}),
    lambda client: client.post("/rest/api/3/search/approximate-count", {"jql": "x"}),
]
HTML = FakeResponse(200, "<html>maintenance</html>")


@pytest.mark.parametrize("read", READS)
def test_read_answered_with_html_is_sent_again(read):
    sess = FakeSession([HTML, HTML, FakeResponse(200, "{}", {"ok": True})])
    assert read(_client(sess)) == {"ok": True}


@pytest.mark.parametrize("read", READS)
def test_read_answered_with_html_every_time_is_an_error(read):
    """Until 1.5.2 it was an empty result, and backups lost data over it."""
    sess = FakeSession([HTML] * 3)
    with pytest.raises(JiraApiError, match="not JSON.*maintenance"):
        read(_client(sess))
    assert sess.calls == 3


def test_write_answered_with_html_is_an_error_and_not_sent_again():
    """It was no answer of Jira, but to be sure it isn't done twice."""
    sess = FakeSession([HTML] * 3)
    with pytest.raises(JiraApiError, match="not JSON"):
        _client(sess).post("/rest/api/3/issueLink", {})
    assert sess.calls == 1


# ----------------------------------------------------------------------
# Requests that create something
# ----------------------------------------------------------------------

@pytest.fixture(params=["post", "upload"])
def write(request, tmp_path):
    """Send a request that creates something."""
    file = tmp_path / "a.txt"
    file.write_bytes(b"a")
    return {
        "post": lambda client: client.post("/rest/api/3/issue", {}),
        "upload": lambda client: client.upload_file("/x/attachments", str(file)),
    }[request.param]


CREATED = FakeResponse(201, "[1]", [1])


@pytest.mark.parametrize("answer", [
    *(FakeResponse(status, "gateway") for status in (500, 501, 502, 503, 504)), HTML,
    ReadTimeout("read timed out"), ConnectionError("connection aborted"),
    ChunkedEncodingError("incomplete read"), ContentDecodingError("not gzip"),
])
def test_write_without_a_clear_answer_is_not_sent_again(write, answer):
    """Jira may have carried it out, and a second one would be a duplicate."""
    sess = FakeSession([answer, CREATED])
    with pytest.raises(UnconfirmedError):
        write(_client(sess))
    assert sess.calls == 1


@pytest.mark.parametrize("answer", [
    FakeResponse(429, "slow down", headers={"Retry-After": "0"}),
    ConnectTimeout("timed out"),
    ConnectionError(MaxRetryError(None, "/x", NewConnectionError(None, "refused"))),
    ProxyError(MaxRetryError(None, "/x", BehindProxyError(
        "Unable to connect to proxy", NewConnectionError(None, "refused"),
    ))),
])
def test_write_that_certainly_had_no_effect_is_sent_again(write, answer):
    sess = FakeSession([answer, answer, CREATED])
    assert write(_client(sess)) == [1]


def test_proxy_that_hangs_up_leaves_it_open(write):
    """urllib3 1.26 calls every trouble with a proxy a failure to connect to it."""
    error = ProxyError(MaxRetryError(None, "/x", BehindProxyError(
        "Cannot connect to proxy.", ConnectionResetError(),
    )))
    with pytest.raises(UnconfirmedError):
        write(_client(FakeSession([error, CREATED])))


def test_connection_that_is_always_refused_is_a_lost_connection():
    """With the real library: nothing listens on this port."""
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    client = _client(requests.Session(), max_retries=1)
    client.base_url = f"http://127.0.0.1:{port}"
    with pytest.raises(ConnectionError):
        client.post("/rest/api/3/issue", {})


def test_write_that_never_gets_a_connection_is_a_lost_connection(write):
    """To try each of the other files as well would take hours."""
    with pytest.raises(ConnectTimeout):
        write(_client(FakeSession([ConnectTimeout("timed out")] * 3)))


def test_refused_write_is_no_open_question(write):
    with pytest.raises(JiraApiError) as error:
        write(_client(FakeSession([FakeResponse(400, "bad request")])))
    assert not isinstance(error.value, UnconfirmedError)


def test_upload_without_the_list_of_files_in_the_answer_is_unclear(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"a")
    sess = FakeSession([FakeResponse(200, "")])
    with pytest.raises(UnconfirmedError):
        _client(sess).upload_file("/x/attachments", str(tmp_path / "a.txt"))


def _serve_one_upload(server, pause, answer):
    """Take one request: wait before reading it, then answer or keep silent."""
    connection, _ = server.accept()
    with connection, contextlib.suppress(OSError):
        threading.Event().wait(pause)
        data = b""
        while b"--\r\n" not in data[-8:]:
            data += connection.recv(1 << 20)
        connection.sendall(answer)
        connection.recv(1)  # until the client hangs up


@pytest.mark.parametrize("size, pause, answer", [
    (20_000_000, 0.8, b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n[1]"), (1, 0, b""),
])
def test_limit_of_an_upload_is_for_the_answer_only(tmp_path, monkeypatch, size, pause, answer):
    """A large file takes its time on a slow line. An answer that never comes is another
    matter: up to 1.5.1 the restore waited for it for ever.
    """
    monkeypatch.setattr("jira_tool.api_client.UPLOAD_TIMEOUT", 0.2)
    path = tmp_path / "file.bin"
    path.write_bytes(bytes(size))
    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(
            target=_serve_one_upload, args=(server, pause, answer), daemon=True,
        ).start()
        client = _client(requests.Session())
        client.session.trust_env = False  # no proxy on the way to this computer
        client.base_url = f"http://127.0.0.1:{server.getsockname()[1]}"
        started = time.monotonic()
        if answer:
            assert client.upload_file("/x/attachments", str(path)) == [1]
            assert time.monotonic() - started > 0.6  # it did wait for the server
        else:
            with pytest.raises(UnconfirmedError, match="no answer"):
                client.upload_file("/x/attachments", str(path))
        client.session.close()


@pytest.mark.parametrize("size, seconds", [(1, 600), (100_000_000, 2600)])
def test_upload_waits_ten_minutes_for_the_answer(tmp_path, size, seconds):
    """And longer for a large file, which a proxy may take first and pass on slowly."""
    with open(tmp_path / "a.txt", "wb") as f:
        f.truncate(size)
    sess = FakeSession([CREATED])
    _client(sess).upload_file("/x/attachments", str(tmp_path / "a.txt"))
    assert sess.options["timeout"] == (None, seconds)


@pytest.fixture
def waits(monkeypatch):
    """The pauses that the client made, in seconds."""
    made = []
    monkeypatch.setattr("jira_tool.api_client.time.sleep", made.append)
    return made


NO_ANSWER, REFUSED = UnconfirmedError(0, "/x", "no answer"), UnconfirmedError(503, "/x", "busy")


def _send_once(outcomes, looks, client=None, used=0):
    """Run `send_once` on scripted outcomes; return the result and the order of steps."""
    steps = []

    def play(name, script):
        steps.append(name)
        outcome = script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    try:
        result = (client or _client(FakeSession([]))).send_once(
            lambda: play("send", outcomes), lambda: play("look", looks), used,
        )
    except (JiraApiError, requests.RequestException) as exc:
        result = exc
    return result, steps


def test_lost_answer_is_looked_up(waits):
    assert _send_once([NO_ANSWER], ["found"]) == ("found", ["send", "look"])


def test_nothing_is_looked_up_without_need(waits):
    assert _send_once(["created"], []) == ("created", ["send"])
    refusal = JiraApiError(400, "/x", "bad")
    assert _send_once([refusal], []) == (refusal, ["send"])


def test_without_any_answer_jira_gets_time_to_finish(waits):
    """It may still be working on the request that the client gave up on."""
    result, steps = _send_once([NO_ANSWER, "created"], [None, None, None])
    assert (result, steps) == ("created", ["send", "look", "look", "look", "send"])
    assert waits == [2, 4, 8]


def test_many_retries_do_not_multiply_the_looks(waits):
    client = _client(FakeSession([]), max_retries=10)
    result, steps = _send_once([NO_ANSWER, "created"], [None] * 3, client)
    assert (result, steps) == ("created", ["send", "look", "look", "look", "send"])


def test_attempts_of_earlier_count(waits):
    """The restore comes back to an issue if the look for it has failed."""
    failure = JiraApiError(500, "/y", "broken")
    result, steps = _send_once([REFUSED, REFUSED], [None, failure])
    assert (result.attempts, steps) == (2, ["send", "look"] * 2)
    result, steps = _send_once([REFUSED], [None], used=2)
    assert steps == ["send", "look"]
    result, steps = _send_once([], [], used=3)
    assert steps == [] and isinstance(result, JiraApiError)


def test_error_answer_needs_only_one_look(waits):
    result, steps = _send_once([REFUSED, "created"], [None])
    assert (result, steps) == ("created", ["send", "look", "send"])
    assert waits == [2]


def test_what_is_never_there_was_not_created(waits):
    result, steps = _send_once([REFUSED] * 3, [None] * 3)
    assert steps == ["send", "look"] * 3
    assert result.status_code == 503
    assert not isinstance(result, UnconfirmedError)


def test_connection_is_lost_if_nothing_that_is_sent_gets_an_answer(waits):
    """The last request can't create anything; it only shows whether one comes back."""
    lost = ConnectionError("connection aborted")
    sess = FakeSession([lost])
    result, steps = _send_once([NO_ANSWER] * 3, [None] * 9, _client(sess))
    assert steps == ["send", "look", "look", "look"] * 3
    assert result is lost
    assert sess.calls == 1


def test_connection_is_checked_if_the_look_fails_as_well(waits):
    lost = ConnectionError("connection aborted")
    failure = JiraApiError(500, "/y", "broken")
    result, _ = _send_once([NO_ANSWER], [failure], _client(FakeSession([lost])))
    assert result is lost


def test_item_that_does_not_get_through_costs_only_itself(waits):
    """A file that is too large for a proxy, for example: anything else gets an answer."""
    client = _client(FakeSession([FakeResponse(400, "not JSON")] * 3))
    result, _ = _send_once([NO_ANSWER] * 3, [None] * 9, client)
    assert result is NO_ANSWER and result.gave_up  # open, because it could arrive later
    # The next ones could be of the same kind, so they get one chance each...
    for _ in range(2):
        result, steps = _send_once([NO_ANSWER], [None], client)
        assert steps == ["send", "look"]
    # ...until something gets through.
    assert _send_once(["created"], [], client)[0] == "created"
    result, steps = _send_once([REFUSED] * 3, [None] * 3, client)
    assert steps == ["send", "look"] * 3


def test_look_that_fails_leaves_it_open(waits):
    result, steps = _send_once([REFUSED], [JiraApiError(500, "/y", "broken")])
    assert steps == ["send", "look"]
    assert isinstance(result, UnconfirmedError)
    assert "busy" in str(result) and "broken" in str(result)


# ----------------------------------------------------------------------
# Answers that break off
# ----------------------------------------------------------------------

BROKEN_OFF = [ChunkedEncodingError("incomplete read"), ContentDecodingError("not gzip")]


@pytest.mark.parametrize("error", BROKEN_OFF)
@pytest.mark.parametrize("read", READS)
def test_read_whose_answer_breaks_off_is_sent_again(read, error):
    sess = FakeSession([error, FakeResponse(200, "{}", {"ok": True})])
    assert read(_client(sess)) == {"ok": True}


@pytest.mark.parametrize("error", BROKEN_OFF)
def test_read_whose_answer_always_breaks_off_is_an_error(error):
    sess = FakeSession([error] * 3)
    with pytest.raises(JiraApiError, match=str(error)):
        _client(sess).get("/x")


@pytest.mark.parametrize("answer, problem", [
    ({}, "no list of issues"),
    ({"issues": [], "issueErrors": [{"id": "1", "errorMessage": "x"}]}, "could not read all"),
])
def test_issues_that_jira_does_not_tell_about_are_not_missing(answer, problem):
    sess = FakeSession([FakeResponse(200, "{...}", answer)])
    with pytest.raises(JiraApiError, match=problem):
        _client(sess).read_issues(["X-1"], ["summary"])


# ----------------------------------------------------------------------
# Answers of no use, one after the other
# ----------------------------------------------------------------------

BUSY = [FakeResponse(503, "busy")]


def _read(client, *paths):
    """Read these paths; return for each of them what went wrong."""
    problems = []
    for path in paths:
        try:
            client.get(path)
            problems.append(None)
        except (JiraApiError, requests.RequestException) as exc:
            problems.append(type(exc))
    return problems


def test_restore_gives_up_after_five_reads_without_a_usable_answer():
    client = _client(FakeSession(BUSY * 5), max_retries=1)
    client.max_failed_reads = 5
    assert _read(client, *"12345") == [JiraApiError] * 4 + [requests.RequestException]


@pytest.mark.parametrize("clear", [
    FakeResponse(200, "{}", {}), FakeResponse(204, ""), FakeResponse(404, "not there"),
])
def test_clear_answer_starts_the_count_again(clear):
    client = _client(FakeSession([*BUSY * 4, clear, *BUSY * 4, clear]), max_retries=1)
    client.max_failed_reads = 5
    assert requests.RequestException not in _read(client, *"1234567890")


def test_file_that_arrives_starts_the_count_again(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"a")
    client = _client(FakeSession([*BUSY * 4, CREATED, *BUSY]), max_retries=1)
    client.max_failed_reads = 5
    _read(client, *"1234")
    client.upload_file("/x/attachments", str(tmp_path / "a.txt"))
    assert _read(client, "5") == [JiraApiError]


def test_backup_goes_on_whatever_it_can_not_read():
    """It notes the gap and saves the rest."""
    client = _client(FakeSession(BUSY * 9), max_retries=1)
    assert _read(client, *"123456789") == [JiraApiError] * 9


def test_retries_on_500_then_succeeds():
    sess = FakeSession([
        FakeResponse(500, "err"),
        FakeResponse(503, "err"),
        FakeResponse(200, "{}", {"ok": True}),
    ])
    assert _client(sess).get("/x") == {"ok": True}
    assert sess.calls == 3


def test_non_retryable_error_raises():
    sess = FakeSession([FakeResponse(400, "bad request")])
    with pytest.raises(JiraApiError) as exc:
        _client(sess).get("/x")
    assert exc.value.status_code == 400


def test_429_then_success():
    sess = FakeSession([
        FakeResponse(429, "slow down", headers={"Retry-After": "0"}),
        FakeResponse(200, "{}", {"ok": True}),
    ])
    assert _client(sess).get("/x") == {"ok": True}
    assert sess.calls == 2


@pytest.mark.parametrize("header, pause", [
    ({"Retry-After": "7"}, 7), ({}, 2), ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, 2),
])
def test_pause_after_too_many_requests(write, waits, header, pause):
    """As long as Jira says. A date is not what it sends, but no reason to fail."""
    write(_client(FakeSession([FakeResponse(429, "slow down", headers=header), CREATED])))
    assert [wait for wait in waits if wait] == [pause]


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_read_that_a_gateway_gave_up_is_sent_again(status):
    sess = FakeSession([FakeResponse(status, "err")] * 2 + [FakeResponse(200, "{}", {"ok": True})])
    assert _client(sess).get("/x") == {"ok": True}


def test_exhausts_retries_and_raises():
    sess = FakeSession([FakeResponse(500, "err")] * 3)
    with pytest.raises(JiraApiError):
        _client(sess, max_retries=3).get("/x")
    assert sess.calls == 3
