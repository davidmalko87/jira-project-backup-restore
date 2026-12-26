# api_client.py — HTTP client for Jira REST API with retry and rate limiting
# Author: David Malko

"""JiraClient wraps requests.Session with exponential backoff,
429 rate-limit handling, streaming downloads, and auto-pagination.
"""

import logging
import os
import time
from collections.abc import Callable
from typing import Any

import requests
from requests.exceptions import (
    ChunkedEncodingError,
    ConnectionError,
    ConnectTimeout,
    ContentDecodingError,
    ReadTimeout,
    RequestException,
)
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from jira_tool.config import JiraConfig
from jira_tool.utils import _remove_file, _replace_file, without_query

logger = logging.getLogger("jira_tool")

# Transient HTTP status codes worth retrying
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# These POST requests only read, so like a GET they can be sent again when the
# answer was no good. Any other one may have changed something in Jira by then.
READ_ONLY_POSTS = (
    "/rest/api/3/search/jql",
    "/rest/api/3/search/approximate-count",
    "/rest/api/3/issue/bulkfetch",
)

# Seconds to wait for the answer to an upload. The time that the file takes at a
# low speed (bytes per second) comes on top: a proxy may take all of it at once,
# and then the client waits while the file is still on its way to Jira.
UPLOAD_TIMEOUT = 600
UPLOAD_SPEED = 50_000

# After how many reads in a row without a usable answer a restore gives up.
MAX_FAILED_READS = 5


class JiraApiError(Exception):
    """Raised when Jira API returns a non-retryable error."""

    def __init__(self, status_code: int, url: str, body: str) -> None:
        self.status_code = status_code
        self.url = url
        self.body = body
        super().__init__(
            f"HTTP {status_code} from {url}: {without_query(body[:300])}"
        )


class UnconfirmedError(JiraApiError):
    """A write without a clear answer: Jira may have carried it out or not.

    `status_code` is 0 if there was no answer at all, `attempts` how often it
    was sent. `gave_up` is True after the last attempt: nothing of it is there,
    but it may still arrive.
    """

    attempts = 0
    gave_up = False


def _was_not_sent(error: RequestException) -> bool:
    """True if a request failed before anything of it could reach Jira."""
    reason = getattr(error.args[0] if error.args else None, "reason", None)
    # Behind a proxy the actual reason is one level further down.
    reason = getattr(reason, "original_error", reason)
    return isinstance(error, ConnectTimeout) or isinstance(
        reason, (ConnectTimeoutError, NewConnectionError),
    )


class JiraClient:
    """HTTP client for Jira REST API with retry, rate-limit, and pagination."""

    def __init__(
        self,
        session: requests.Session,
        base_url: str,
        config: JiraConfig,
    ) -> None:
        self.session = session
        self.base_url = base_url.rstrip("/")
        self.config = config
        # The last write got no answer although Jira could be reached.
        self._is_unanswered = False
        # Reads in a row that got no usable answer, and how many of them end in a
        # RequestException, like a lost connection. None for a backup: that goes on
        # and notes what it could not read.
        self._failed_reads = 0
        self.max_failed_reads: int | None = None

    # ------------------------------------------------------------------
    # Core HTTP methods
    # ------------------------------------------------------------------

    def get(self, path: str, params: dict | None = None) -> dict:
        """GET with retry and rate-limit handling.

        Args:
            path: API path (e.g. /rest/api/3/project/KEY).
            params: Query parameters.

        Returns:
            Parsed JSON response.

        Raises:
            JiraApiError: On non-retryable HTTP error.
        """
        return self._request("GET", path, params=params)

    def post(
        self,
        path: str,
        body: dict | None = None,
    ) -> dict:
        """POST with retry and rate-limit handling.

        Unless it only reads, a request is repeated only if it certainly had no
        effect: after a 429, or if there was no connection to send it on.

        Args:
            path: API path.
            body: JSON request body.

        Returns:
            Parsed JSON response (or empty dict for 204).

        Raises:
            UnconfirmedError: If a write got no clear answer, see `send_once`.
            JiraApiError: On non-retryable HTTP error.
        """
        return self._request("POST", path, json_body=body)

    def send_once(
        self, send: Callable[[], Any], find: Callable[[], Any], used: int = 0,
    ) -> Any:
        """Carry out a write that must not happen twice.

        If the answer gets lost, look whether Jira has carried it out, and send
        it again only if it hasn't.

        Args:
            send: Sends the write.
            find: Looks for its result in Jira; returns something false if it
                isn't there.
            used: Attempts that were made earlier in this run.

        Returns:
            What `send` returned, or `find` if the answer got lost.

        Raises:
            UnconfirmedError: If it stays open what became of the write.
            JiraApiError: If it wasn't carried out.
            RequestException: If the connection is lost.
        """
        # Where one write was cut off, the next ones may be as well: a proxy that
        # lets no files through, for example. So they get one chance each until
        # something is answered again.
        attempts = 1 if self._is_unanswered else self.config.max_retries
        self._is_unanswered = False
        if used >= attempts:
            raise JiraApiError(0, self.base_url, "Max retries exceeded")
        for attempt in range(used + 1, attempts + 1):
            try:
                return send()
            except UnconfirmedError as exc:
                lost = exc
            logger.warning(
                "No clear answer, looking whether Jira has done it: %s", lost,
            )
            # Without an answer Jira may still be working on it, so give it time.
            looks = min(attempts, 3) if lost.status_code in (0, 504) else 1
            for pause in range(attempt, attempt + looks):
                time.sleep(min(2 ** pause, 30))
                try:
                    result = find()
                except JiraApiError as exc:
                    if lost.status_code == 0:
                        self._check_connection(lost.url)
                    error = UnconfirmedError(
                        lost.status_code, lost.url,
                        f"{lost.body[:200]} - and looking for the result failed: {exc}",
                    )
                    error.attempts = attempt
                    raise error from exc
                if result:
                    return result
        if lost.status_code == 0:
            self._check_connection(lost.url)
            self._is_unanswered = True
        if lost.status_code in (0, 504):
            lost.gave_up = True
            raise lost
        raise JiraApiError(lost.status_code, lost.url, lost.body)

    def _check_connection(self, url: str) -> None:
        """Raise the connection error if nothing that is sent to a path is answered.

        If something is, only the item in question doesn't get through. This
        request has no effect whatever happens to it, because it isn't JSON.
        """
        self.session.post(
            url, data=b"?", headers={"Content-Type": "application/json"},
            timeout=self.config.read_timeout or None,
        )

    def upload_file(
        self,
        path: str,
        file_path: str,
        filename: str | None = None,
    ) -> dict:
        """Upload a file as multipart form data.

        Requires X-Atlassian-Token: no-check header for Jira attachments.

        Args:
            path: API path (e.g. /rest/api/3/issue/KEY-1/attachments).
            file_path: Local path to file.
            filename: Override filename sent to Jira (default: basename).

        Returns:
            Parsed JSON response.

        Raises:
            UnconfirmedError: If there was no clear answer, see `send_once`.
            JiraApiError: If Jira refuses the file.
        """
        if filename is None:
            filename = os.path.basename(file_path)

        url = f"{self.base_url}{path}"
        headers = {"X-Atlassian-Token": "no-check"}

        for attempt in range(1, self.config.max_retries + 1):
            try:
                limit = UPLOAD_TIMEOUT + os.path.getsize(file_path) // UPLOAD_SPEED
                with open(file_path, "rb") as f:
                    resp = self.session.post(
                        url,
                        headers=headers,
                        files={"file": (filename, f)},
                        # The first limit counts until all is sent, so there is none.
                        timeout=(None, limit),
                    )

                time.sleep(self.config.api_delay)

                if resp.status_code in (200, 201, 202):
                    logger.debug(
                        "UPLOAD %s -> %d (%s)",
                        url, resp.status_code, filename,
                    )
                    try:
                        files = resp.json()
                    except ValueError:
                        files = None
                    if files:
                        self._failed_reads = 0
                        return files
                    raise UnconfirmedError(
                        resp.status_code, url,
                        f"the answer names no file: {resp.text[:200]}",
                    )

                if resp.status_code == 429:
                    self._handle_rate_limit(resp, attempt)
                    continue

                if resp.status_code >= 500:
                    raise UnconfirmedError(resp.status_code, url, resp.text)

                raise JiraApiError(
                    resp.status_code, url, resp.text
                )

            except (ConnectionError, ReadTimeout) as exc:
                if not _was_not_sent(exc):
                    raise UnconfirmedError(0, url, f"no answer: {exc}") from exc
                logger.warning(
                    "Upload connection error %d/%d for %s: %s",
                    attempt, self.config.max_retries, filename, exc,
                )
                if attempt == self.config.max_retries:
                    raise
                time.sleep(min(2 ** attempt, 30))

            except (ChunkedEncodingError, ContentDecodingError) as exc:
                raise UnconfirmedError(
                    0, url, f"the answer broke off: {exc}",
                ) from exc

        raise JiraApiError(0, url, "Max retries exceeded for upload")

    def download_file(
        self, url: str, dest_path: str, expected_size: int | None = None,
    ) -> bool:
        """Stream a file to disk with retries.

        The file is written as <dest_path>.part and renamed when all of it is
        there, so a file under its own name is a whole one.

        Args:
            url: Full URL or relative path to download.
            dest_path: Local destination path.
            expected_size: Size in bytes that Jira gives for the file.

        Returns:
            True on success, False after all retries exhausted.
        """
        if url.startswith("/"):
            url = self.base_url + url
        shown_url = without_query(url)
        part_path = f"{dest_path}.part"

        for attempt in range(1, self.config.max_retries + 1):
            try:
                resp = self.session.get(
                    url, stream=True, timeout=(10, 600),
                )

                if resp.status_code == 429:
                    self._handle_rate_limit(resp, attempt)
                    continue

                if resp.status_code != 200:
                    logger.warning(
                        "Download HTTP %d attempt %d/%d: %s",
                        resp.status_code, attempt,
                        self.config.max_retries, shown_url,
                    )
                    if attempt < self.config.max_retries:
                        time.sleep(min(2 ** attempt, 30))
                    continue

                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                size = 0
                with open(part_path, "wb") as f:
                    for chunk in resp.iter_content(
                        chunk_size=self.config.chunk_size
                    ):
                        if chunk:
                            f.write(chunk)
                            size += len(chunk)
                    f.flush()
                    os.fsync(f.fileno())

                # A sign-in page is a 200 as well, and not every version of
                # urllib3 notices that an answer broke off.
                if expected_size is None or size == expected_size:
                    _replace_file(part_path, dest_path)
                    logger.debug("Downloaded: %s", dest_path)
                    return True
                logger.warning(
                    "Download attempt %d/%d: got %d bytes instead of %d: %s",
                    attempt, self.config.max_retries,
                    size, expected_size, shown_url,
                )

            except RequestException as exc:
                logger.warning(
                    "Download error %d/%d: %s - %s",
                    attempt, self.config.max_retries, shown_url, without_query(exc),
                )
            except OSError as exc:
                # The disk, not the network: another attempt won't help.
                logger.error("Filesystem error downloading %s: %s", shown_url, exc)
                break
            finally:
                try:
                    _remove_file(part_path)
                except OSError as exc:
                    logger.warning("Could not delete %s: %s", part_path, exc)

        return False

    def paginate(
        self,
        path: str,
        params: dict | None = None,
        result_key: str = "values",
        page_size: int | None = None,
        check_total: bool = False,
    ) -> list[dict]:
        """Auto-paginate through a Jira list endpoint.

        Handles both styles of Jira pagination:
        - startAt/maxResults/total (search, components, etc.)
        - startAt/maxResults/isLast (agile endpoints)

        Args:
            path: API path.
            params: Base query parameters (startAt/maxResults added automatically).
            result_key: JSON key containing the list items.
            page_size: Override page size for this request.
            check_total: Don't accept a list that is shorter than the total that
                its own pages give.

        Returns:
            Combined list of all items across pages.

        Raises:
            JiraApiError: If a page can't be read or has no such list.
        """
        all_items: list[dict] = []
        total: int | None = None
        start = 0
        size = page_size or self.config.page_size
        base_params = dict(params or {})

        while True:
            page_params = {
                **base_params,
                "startAt": start,
                "maxResults": size,
            }
            data = self.get(path, params=page_params)

            items = data.get(result_key, data.get("issues"))
            if items is None:
                # An issue without comments has an empty list of them. No list
                # at all means that this is no answer to the question.
                raise JiraApiError(
                    200, f"{self.base_url}{path}",
                    f"the answer has no list of {result_key}",
                )
            all_items.extend(items)

            total = data.get("total", total)
            is_last = data.get("isLast", None)
            # The server may use a smaller page than asked for; stepping by
            # the requested size would then skip items.
            step = data.get("maxResults") or size

            if is_last is True:
                break
            if total is not None and start + step >= total:
                break
            if not items:
                break

            start += step

        if check_total and len(all_items) < (total or 0):
            raise JiraApiError(
                200, f"{self.base_url}{path}",
                f"only {len(all_items)} of {total} {result_key}",
            )
        return all_items

    def read_issues(self, keys: list[str], fields: list[str]) -> list[dict]:
        """Read up to 100 issues at once.

        Unlike a search this doesn't depend on the index, which can be minutes
        behind: https://developer.atlassian.com/cloud/jira/platform/search-and-reconcile/

        Args:
            keys: Issue keys, 1 to 100 of them.
            fields: Fields to return.

        Returns:
            Those that exist. An issue that was moved has another key by now.

        Raises:
            JiraApiError: If Jira can't tell about all of them.
        """
        path = "/rest/api/3/issue/bulkfetch"
        data = self.post(path, {"issueIdsOrKeys": keys, "fields": fields})
        if "issues" not in data:
            raise JiraApiError(200, path, "the answer has no list of issues")
        if data.get("issueErrors"):
            # Not the missing ones, those are just left out: these exist, and
            # Jira could not read them.
            raise JiraApiError(200, path, f"could not read all: {data['issueErrors']}")
        return data["issues"]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        json_body: dict | None = None,
    ) -> dict:
        """Execute HTTP request with retry and rate-limit handling."""
        url = f"{self.base_url}{path}"
        only_reads = method == "GET" or path in READ_ONLY_POSTS
        error = JiraApiError(0, url, "Max retries exceeded")

        for attempt in range(1, self.config.max_retries + 1):
            try:
                resp = self.session.request(
                    method, url,
                    params=params,
                    json=json_body,
                    headers=(
                        {"Content-Type": "application/json"}
                        if json_body is not None else None
                    ),
                    timeout=self.config.read_timeout or None,
                )

                time.sleep(self.config.api_delay)

                logger.debug(
                    "%s %s -> %d", method, path, resp.status_code,
                )

                # 202 Accepted is a success (some endpoints return it for
                # async work), and an empty body is an empty result.
                if resp.status_code in (200, 201, 202, 204):
                    try:
                        is_empty = resp.status_code == 204 or not resp.text
                        answer = {} if is_empty else resp.json()
                        self._failed_reads = 0
                        return answer
                    except ValueError:
                        # A proxy's sign-in or maintenance page. Taken for an
                        # empty result it would cost the backup its data, and
                        # the restore would record an item that isn't there.
                        problem = f"the answer is not JSON: {resp.text[:200]}"
                    if not only_reads:
                        raise UnconfirmedError(resp.status_code, url, problem)
                    error = JiraApiError(resp.status_code, url, problem)
                    logger.warning(
                        "Retry %d/%d: %s %s -> %d, but the answer is not JSON",
                        attempt, self.config.max_retries,
                        method, path, resp.status_code,
                    )
                    time.sleep(min(2 ** attempt, 30))
                    continue

                if resp.status_code == 429:
                    self._handle_rate_limit(resp, attempt)
                    continue

                if resp.status_code >= 500 and not only_reads:
                    # A gateway may give up on a request that Jira completes.
                    raise UnconfirmedError(resp.status_code, url, resp.text)

                if resp.status_code in RETRYABLE_STATUS:
                    wait = min(2 ** attempt, 30)
                    logger.warning(
                        "Retry %d/%d: %s %s -> %d",
                        attempt, self.config.max_retries,
                        method, path, resp.status_code,
                    )
                    time.sleep(wait)
                    continue

                # Non-retryable error
                self._failed_reads = 0
                raise JiraApiError(
                    resp.status_code, url, resp.text,
                )

            except (ConnectionError, ReadTimeout) as exc:
                if not only_reads and not _was_not_sent(exc):
                    raise UnconfirmedError(0, url, f"no answer: {exc}") from exc
                logger.warning(
                    "Connection error %d/%d: %s %s - %s",
                    attempt, self.config.max_retries, method, path, without_query(exc),
                )
                if attempt == self.config.max_retries:
                    # Whoever shows this error must not show the query with it.
                    exc.args = (without_query(exc),)
                    raise
                time.sleep(min(2 ** attempt, 30))

            except (ChunkedEncodingError, ContentDecodingError) as exc:
                if not only_reads:
                    raise UnconfirmedError(
                        0, url, f"the answer broke off: {exc}",
                    ) from exc
                # Jira is there, only this answer broke off. So it ends as an
                # error of this one request, not as a lost connection.
                error = JiraApiError(0, url, f"the answer broke off: {exc}")
                logger.warning(
                    "Retry %d/%d: %s %s broke off - %s",
                    attempt, self.config.max_retries, method, path, exc,
                )
                time.sleep(min(2 ** attempt, 30))

        if only_reads:
            # When a sign-in expires, every answer is a page of HTML. To try each
            # remaining item for half a minute could keep a restore busy for days.
            self._failed_reads += 1
            if self.max_failed_reads and self._failed_reads >= self.max_failed_reads:
                raise RequestException(
                    f"Jira gives no usable answer any more, the last one was: {error}. "
                    "Is the sign-in still valid?"
                ) from error
        raise error

    def _handle_rate_limit(
        self,
        resp: requests.Response,
        attempt: int,
    ) -> None:
        """Sleep according to Retry-After header or exponential backoff."""
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                wait = int(retry_after)
            except ValueError:
                wait = min(2 ** attempt, 60)
        else:
            wait = min(2 ** attempt, 60)

        logger.warning(
            "Rate limited (429). Waiting %ds before retry %d/%d.",
            wait, attempt, self.config.max_retries,
        )
        time.sleep(wait)
