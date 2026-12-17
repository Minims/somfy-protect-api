"""Synchronized Somfy authentication; file persistence is opt-in."""

import base64
import json
import logging
import os
import tempfile
import threading
import time
from json import JSONDecodeError
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from oauthlib.oauth2 import (
    LegacyApplicationClient,
    MissingTokenError,
    TokenExpiredError,
)
from oauthlib.oauth2.rfc6749.errors import OAuth2Error
from requests import RequestException, Response
from requests.adapters import HTTPAdapter
from requests_oauthlib import OAuth2Session
from urllib3.util.retry import Retry

LOGGER = logging.getLogger(__name__)
REQUEST_TIMEOUT = 10

SOMFY_PROTECT_TOKEN = "https://sso.myfox.io/oauth/oauth/v2/token/jwt"

CLIENT_ID = (
    "ODRlZGRmNDgtMmI4ZS0xMWU1LWIyYTUtMTI0Y2ZhYjI1NTk1XzQ3NWJ1cXJmOHY4a2d3"
    "b280Z293MDhna2tjMGNrODA0ODh3bzQ0czhvNDhzZzg0azQw"
)
CLIENT_SECRET = "NGRzcWZudGlldTB3Y2t3d280MGt3ODQ4Z3c0bzBjOGs0b3djODBrNGdvMGNzMGs4NDQ="

DEFAULT_CACHE_FILENAME = "token.json"


def read_token_from_file(cache_path: str = DEFAULT_CACHE_FILENAME) -> Dict[str, Any]:
    """Read a cache, returning an empty dictionary on I/O or JSON decoding errors."""
    try:
        with open(file=cache_path, mode="r", encoding="utf8") as cache:
            return json.loads(cache.read())
    except (IOError, JSONDecodeError):
        return {}


def write_token_to_file(
    token: Dict[str, Any], cache_path: str = DEFAULT_CACHE_FILENAME
) -> None:
    """Replace the cache atomically with owner-only permissions."""
    cache_dir = os.path.dirname(os.path.abspath(cache_path))
    if cache_dir:
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".token-", dir=cache_dir or None, text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, mode="w", encoding="utf8") as cache:
            cache.write(json.dumps(token))
        os.replace(tmp_path, cache_path)
        os.chmod(cache_path, 0o600)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


class SomfyProtectSso:
    """Somfy Protect Sso"""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        token: Optional[Dict[str, Any]] = None,
        token_cache_path: str | None = None,
        token_updater: Optional[Callable[[Dict[str, Any]], None]] = None,
        *,
        allow_password_fallback: bool = True,
    ):
        self.username = username
        self.password = password
        self.allow_password_fallback = allow_password_fallback
        self.token_cache_path = token_cache_path
        self._oauth_lock = threading.RLock()
        self.client_id = base64.b64decode(CLIENT_ID).decode("utf-8")
        self.client_secret = base64.b64decode(CLIENT_SECRET).decode("utf-8")
        self._token_retry_after_seconds = 0
        self._token_rate_limit_deadline = 0.0
        if token_updater is None and token_cache_path is not None:
            token_updater = lambda token: write_token_to_file(token, token_cache_path)
        self.token_updater = token_updater

        extra = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }

        if token is None and token_cache_path is not None:
            token = read_token_from_file(token_cache_path)
        self._oauth = OAuth2Session(
            client=LegacyApplicationClient(client_id=self.client_id),
            token=token,
            auto_refresh_kwargs=extra,
            token_updater=token_updater,
        )
        self._oauth.headers["User-Agent"] = "Somfy Protect"
        self._oauth.register_compliance_hook(
            "access_token_response", self._capture_token_response
        )
        self._oauth.register_compliance_hook(
            "refresh_token_response", self._capture_token_response
        )
        # Only retry explicit transient responses to reads, never ambiguous command failures.
        adapter = HTTPAdapter(
            max_retries=Retry(
                total=3,
                connect=0,
                read=0,
                other=0,
                status=3,
                backoff_factor=0.5,
                status_forcelist=[429, 500, 502, 503, 504],
                allowed_methods=frozenset(["HEAD", "GET", "OPTIONS"]),
                raise_on_status=False,
            )
        )
        self._oauth.mount("https://", adapter)
        self._oauth.mount("http://", adapter)

    def _capture_token_response(self, response: Response) -> Response:
        if response.status_code != 429:
            return response

        retry_after_header = response.headers.get("X-RateLimit-Retry-After")
        remaining = response.headers.get("X-RateLimit-Remaining", "?")
        limit = response.headers.get("X-RateLimit-Limit", "?")

        retry_after_seconds = 0
        if retry_after_header is not None:
            try:
                retry_after_seconds = max(int(retry_after_header), 0)
            except (TypeError, ValueError):
                retry_after_seconds = 0

        self._token_retry_after_seconds = retry_after_seconds
        if retry_after_seconds > 0:
            self._token_rate_limit_deadline = time.monotonic() + retry_after_seconds

        LOGGER.warning(
            "Somfy token rate-limited (429): remaining={} limit={} retry_after={}s".format(
                remaining,
                limit,
                retry_after_seconds,
            )
        )
        return response

    def _has_active_rate_limit_locked(self) -> bool:
        return self._token_rate_limit_deadline > time.monotonic()

    def _wait_for_rate_limit_reset_locked(self) -> None:
        wait_seconds = self._token_rate_limit_deadline - time.monotonic()
        if wait_seconds <= 0:
            return
        LOGGER.warning(
            "Somfy token requests paused for {:.1f}s due to rate limit (retry_after={}s)".format(
                wait_seconds,
                self._token_retry_after_seconds,
            )
        )
        # Release the lock while sleeping so that other threads (WebSocket,
        # API loop) are not blocked for the full backoff duration.
        self._oauth_lock.release()
        try:
            time.sleep(wait_seconds)
        finally:
            self._oauth_lock.acquire()

    @property
    def oauth(self) -> OAuth2Session:
        """Expose the underlying OAuth2 session."""
        return self._oauth

    def get_token(self) -> Dict[str, Any]:
        """Return a shallow copy of the current token."""
        with self._oauth_lock:
            token = self._oauth.token or {}
            return dict(token)

    def set_token(self, token: Dict[str, Any]) -> Dict[str, Any]:
        """Replace the shared session token without invoking the cache callback."""
        with self._oauth_lock:
            self._oauth.token = token
        return token

    def request(
        self,
        method: str,
        url: str,
        retry_on_auth_error: bool = True,
        **kwargs: Any,
    ) -> tuple[Response, bool]:
        """Run a synchronized OAuth request.

        Args:
            method (str): HTTP method name.
            url (str): Fully qualified URL.
            retry_on_auth_error (bool): Retry once after token refresh on 401/403.
            **kwargs: Extra request arguments.

        Returns:
            tuple[Response, bool]: Response and whether a refresh happened.
        """
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        refreshed = False
        with self._oauth_lock:
            response, expired_refresh = self._request_locked(method, url, **kwargs)
            refreshed = refreshed or expired_refresh
            if retry_on_auth_error and response.status_code in (401, 403):
                self._refresh_tokens_locked()
                refreshed = True
                response, expired_refresh = self._request_locked(method, url, **kwargs)
                refreshed = refreshed or expired_refresh
        return response, refreshed

    def _request_locked(
        self, method: str, url: str, **kwargs: Any
    ) -> tuple[Response, bool]:
        try:
            return self._send_request_locked(method, url, **kwargs), False
        except TokenExpiredError:
            self._refresh_tokens_locked()
            return self._send_request_locked(method, url, **kwargs), True

    def _send_request_locked(self, method: str, url: str, **kwargs: Any) -> Response:
        # The video API requires the token in the URL as well as the OAuth header.
        parsed = urlsplit(url)
        if "access_token=" in parsed.query:
            query = [
                (
                    key,
                    (
                        self._oauth.token["access_token"]
                        if key == "access_token"
                        else value
                    ),
                )
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            ]
            url = urlunsplit(parsed._replace(query=urlencode(query)))
        return getattr(self._oauth, method)(url, **kwargs)

    def _request_token_locked(self) -> Dict[str, Any]:
        if self.username is None or self.password is None:
            raise ValueError("A username and password are required for an explicit password grant")
        LOGGER.info("Requesting Token")
        for attempt in range(2):
            self._wait_for_rate_limit_reset_locked()
            try:
                token = self._oauth.fetch_token(
                    SOMFY_PROTECT_TOKEN,
                    username=self.username,
                    password=self.password,
                    client_id=self.client_id,
                    client_secret=self.client_secret,
                    include_client_id=True,
                    timeout=REQUEST_TIMEOUT,
                )
            except MissingTokenError:
                if attempt == 0 and self._has_active_rate_limit_locked():
                    LOGGER.warning(
                        "Token request failed due to rate limit. Retrying after backoff"
                    )
                    continue
                raise
            self._oauth.token = token
            if self.token_updater is not None:
                self.token_updater(token)
            return token

        raise MissingTokenError(description="Missing access token parameter.")

    def _refresh_tokens_locked(
        self, rejected_access_token: str | None = None
    ) -> Dict[str, Any]:
        LOGGER.info("Refreshing Token")
        try:
            token = None
            for attempt in range(2):
                self._wait_for_rate_limit_reset_locked()
                if rejected_access_token is not None:
                    current = self._oauth.token or {}
                    if (
                        current.get("access_token")
                        and current["access_token"] != rejected_access_token
                    ):
                        return dict(current)
                try:
                    token = self._oauth.refresh_token(
                        SOMFY_PROTECT_TOKEN, timeout=REQUEST_TIMEOUT
                    )
                    break
                except MissingTokenError:
                    if attempt == 0 and self._has_active_rate_limit_locked():
                        LOGGER.warning(
                            "Token refresh failed due to rate limit. Retrying after backoff"
                        )
                        continue
                    raise
            if token is None:
                raise MissingTokenError(description="Missing access token parameter.")
        except (
            RequestException,
            TokenExpiredError,
            ValueError,
            MissingTokenError,
            OAuth2Error,
        ) as e:
            if (
                self._has_active_rate_limit_locked()
                or not self.allow_password_fallback
                or self.username is None
                or self.password is None
            ):
                raise
            LOGGER.warning(
                "Token refresh failed (%s), requesting a new token", type(e).__name__
            )
            return self._request_token_locked()
        else:
            self._oauth.token = token

        if self.token_updater is not None:
            self.token_updater(token)

        LOGGER.info("New Token: ****")
        return token

    def request_token(
        self,
    ) -> Dict[str, Any]:
        """Generic method for fetching a Somfy Protect access token.

        Returns:
            Dict[str, Any]: Token
        """
        with self._oauth_lock:
            return self._request_token_locked()

    def refresh_tokens(self) -> Dict[str, Any]:
        """Refresh and return new Somfy tokens.

        Returns:
            Dict[str, Any]: Token
        """
        with self._oauth_lock:
            return self._refresh_tokens_locked()

    def refresh_rejected_token(self, rejected_access_token: str) -> Dict[str, Any]:
        """Refresh only if the WebSocket rejected the token still in use.

        Args:
            rejected_access_token (str): Access token used by the rejected connection.

        Returns:
            Dict[str, Any]: Current token, refreshed over the network when needed.
        """
        with self._oauth_lock:
            return self._refresh_tokens_locked(rejected_access_token)
