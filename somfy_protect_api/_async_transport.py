"""Async subset of the SomfyProtect2MQTT REST and SSO implementation.

Derived from Minims/SomfyProtect2MQTT, GPL-3.0. See NOTICE.md
for the upstream revision and the changes made for Home Assistant.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import random
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from aiohttp import (
    ClientError,
    ClientHandlerType,
    ClientOSError,
    ClientRequest,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    ServerDisconnectedError,
)

from .sso import CLIENT_ID, CLIENT_SECRET, SOMFY_PROTECT_TOKEN
from .protocol import BASE_URL, SITES_PATH

TIMEOUT = ClientTimeout(total=12, connect=5)
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_JPEG_BYTES = 8 * 1024 * 1024


class SomfyError(Exception):
    """A sanitized Somfy API error."""


class AuthenticationError(SomfyError):
    """The account must be authenticated again."""


class TokenChangedError(SomfyError):
    """The request token changed while waiting for dispatch."""


class ConnectionError(SomfyError):
    """A transient network or cloud error."""


class _ServerError(ConnectionError):
    """The provider answered with a transient HTTP error."""


class ProtocolError(SomfyError):
    """An unexpected cloud response."""


class CommandError(SomfyError):
    """The cloud rejected an operation."""


class RateLimitError(SomfyError):
    """Request budget is temporarily exhausted."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("Somfy request rate limit reached")
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class Token:
    """Refreshable credentials for a single account."""

    access: str = field(repr=False)
    refresh: str = field(repr=False)
    expires_at: float

    @classmethod
    def load(cls, data: Any) -> Token:
        """Read the minimal token data stored by Home Assistant."""
        try:
            access, refresh, expiry = (
                data["access_token"],
                data["refresh_token"],
                float(data["expires_at"]),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise AuthenticationError("Somfy session is missing") from None
        if not (
            isinstance(access, str)
            and access
            and isinstance(refresh, str)
            and refresh
            and math.isfinite(expiry)
        ):
            raise AuthenticationError("Somfy session is invalid")
        return cls(access, refresh, expiry)

    def store(self) -> dict[str, str | float]:
        """Serialize for Home Assistant's config entry storage."""
        return {
            "access_token": self.access,
            "refresh_token": self.refresh,
            "expires_at": self.expires_at,
        }


def object_payload(body: bytes) -> dict[str, Any]:
    """Decode a JSON object without including the response in error text."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        raise ProtocolError("Invalid Somfy JSON") from None
    if not isinstance(payload, dict):
        raise ProtocolError("Invalid Somfy object")
    return payload


def items_payload(body: bytes) -> list[dict[str, Any]]:
    """Read the REST collection envelope."""
    items = object_payload(body).get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ProtocolError("Invalid Somfy collection")
    return items


def _retry_delay(value: str) -> float | None:
    try:
        delay = float(value)
        if math.isfinite(delay):
            return max(1, delay)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(1, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, OverflowError, TypeError):
            pass
    return None


def _backoff(attempt: int, base: float, cap: float) -> float:
    ceiling = min(cap, base * 2 ** min(attempt, 8))
    return random.uniform(ceiling / 2, ceiling)


class RequestBudget:
    """Share cooldowns and numeric request counters across Somfy clients."""

    def __init__(
        self,
        deadline: float = 0,
        save_deadline: Callable[[float], None] | None = None,
        *,
        aggregates: Mapping[str, Any] | None = None,
        changed: Callable[[], None] | None = None,
    ) -> None:
        self.lock = asyncio.Lock()
        self.deadline = deadline
        self._save_deadline = save_deadline
        self._changed = changed
        self._consecutive_limits = 0
        saved = aggregates or {}
        self.requests = self._count(saved.get("requests"))
        raw_status = saved.get("status_codes")
        self.status_codes: Counter[int] = Counter(
            {
                status: self._count(raw_status.get(str(status)))
                for status in range(100, 600)
                if self._count(raw_status.get(str(status)))
            }
            if isinstance(raw_status, dict)
            else {}
        )
        self.token_refreshes = self._count(saved.get("token_refreshes"))
        self.network_failures = self._count(saved.get("network_failures"))
        self._oauth = {
            key: value
            for key in (
                "refresh_due",
                "refresh_rejected",
                "refresh_failed",
                "lifetime_count",
                "lifetime_min_seconds",
                "lifetime_max_seconds",
            )
            if (value := self._count(saved.get(key)))
        }
        self._quota: dict[str, int] = {}

    @staticmethod
    def _count(value: Any) -> int:
        return value if type(value) is int and value >= 0 else 0

    def checkpoint(self) -> None:
        """Schedule a credential-free aggregate checkpoint."""
        if self._changed is not None:
            try:
                self._changed()
            except Exception:
                # A diagnostics failure must not discard a completed exchange or handshake.
                logging.getLogger(__name__).warning("Somfy diagnostics checkpoint failed")

    def refresh_started(self, *, rejected: bool) -> None:
        """Count a refresh job by the reason selected by the token manager."""
        key = "refresh_rejected" if rejected else "refresh_due"
        self._oauth[key] = self._oauth.get(key, 0) + 1
        self.checkpoint()

    def refresh_failed(self) -> None:
        """Count a refresh job that ended without a usable token."""
        key = "refresh_failed"
        self._oauth[key] = self._oauth.get(key, 0) + 1
        self.checkpoint()

    def record_token_lifetime(self, lifetime: float, *, refreshed: bool) -> None:
        """Track the provider's numeric expires_in without retaining token data."""
        seconds = max(1, round(lifetime))
        minimum, maximum = "lifetime_min_seconds", "lifetime_max_seconds"
        self._oauth["lifetime_count"] = self._oauth.get("lifetime_count", 0) + 1
        self._oauth[minimum] = min(self._oauth.get(minimum, seconds), seconds)
        self._oauth[maximum] = max(self._oauth.get(maximum, seconds), seconds)
        self.token_refreshes += int(refreshed)
        self.checkpoint()

    @property
    def cooldown(self) -> float:
        """Return the remaining server wait after a process restart as well."""
        return max(0, self.deadline - time.time())

    def record(self, status: int, headers: Mapping[str, str]) -> None:
        """Record response metadata and enforce rate limiting before more I/O."""
        self.status_codes[status] += 1
        for header, key in (
            ("X-RateLimit-Limit", "rate_limit"),
            ("X-RateLimit-Remaining", "rate_limit_remaining"),
        ):
            try:
                value = int(headers.get(header, ""))
            except ValueError:
                continue
            if 0 <= value <= 1_000_000_000:
                self._quota[key] = value
        self.limit_from_response(status, headers)

    def limit_from_response(self, status: int, headers: Mapping[str, str]) -> None:
        """Share provider cooldowns across REST and socket handshakes."""
        if status != 429 and status != 503:
            if 200 <= status < 300:
                self._consecutive_limits = 0
            return
        delays = [
            delay
            for name in ("X-RateLimit-Retry-After", "Retry-After")
            if (raw_delay := headers.get(name)) is not None
            and (delay := _retry_delay(raw_delay)) is not None
        ]
        if status == 503 and not delays:
            return
        if delays:
            delay = max(delays)
        else:
            delay = _backoff(self._consecutive_limits, base=120, cap=900)
        self._consecutive_limits += 1
        self.deadline = max(self.deadline, time.time() + delay)
        if self._save_deadline is not None:
            self._save_deadline(self.deadline)
        self.checkpoint()
        raise RateLimitError(self.cooldown)

    def diagnostics(self) -> dict[str, int | dict[str, int]]:
        """Return counters without account, endpoint, or credential data."""
        return {
            **self.aggregates(),
            "cooldown_seconds": math.ceil(self.cooldown),
            **self._quota,
        }

    def aggregates(self) -> dict[str, int | dict[str, int]]:
        """Return the vetted, cumulative data that may be persisted."""
        return {
            "requests": self.requests,
            "status_codes": {str(status): total for status, total in self.status_codes.items()},
            "token_refreshes": self.token_refreshes,
            "network_failures": self.network_failures,
            **self._oauth,
        }


async def _single_send(request: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
    # aiohttp can otherwise resend a PUT on a disconnected keep-alive socket.
    try:
        return await handler(request)
    except (ClientOSError, ServerDisconnectedError):
        raise ConnectionError("Could not communicate with Somfy") from None


class Transport:
    """Somfy REST operations using an externally owned aiohttp session."""

    def __init__(self, session: ClientSession, budget: RequestBudget) -> None:
        self._session = session
        self._budget = budget

    async def _request(
        self,
        method: str,
        url: str,
        *,
        token: Token | None = None,
        payload: dict[str, Any] | None = None,
        form: dict[str, str] | None = None,
        image: bool = False,
        validate: Callable[[], None] | None = None,
        rejected: Callable[[Token], None] | None = None,
    ) -> tuple[int, str, bytes]:
        async with self._budget.lock:
            if (remaining := self._budget.cooldown) > 0:
                raise RateLimitError(remaining)
            if validate is not None:
                validate()
            self._budget.requests += 1
            try:
                return await self._request_locked(
                    method,
                    url,
                    token=token,
                    payload=payload,
                    form=form,
                    image=image,
                    validate=validate,
                    rejected=rejected,
                )
            except _ServerError:
                raise
            except ConnectionError:
                self._budget.network_failures += 1
                raise
            finally:
                if self._budget.cooldown <= 0:
                    self._budget.checkpoint()

    async def _request_locked(
        self,
        method: str,
        url: str,
        *,
        token: Token | None,
        payload: dict[str, Any] | None,
        form: dict[str, str] | None,
        image: bool,
        validate: Callable[[], None] | None,
        rejected: Callable[[Token], None] | None,
    ) -> tuple[int, str, bytes]:
        headers = {"User-Agent": "Somfy Protect"}
        if token:
            headers["Authorization"] = f"Bearer {token.access}"
        async def single_send(
            request: ClientRequest, handler: ClientHandlerType
        ) -> ClientResponse:
            if validate is not None:
                validate()
            return await _single_send(request, handler)
        try:
            async with self._session.request(
                method,
                url,
                headers=headers,
                data=form,
                json=payload,
                timeout=TIMEOUT,
                allow_redirects=False,
                raise_for_status=False,
                middlewares=(single_send,),
            ) as response:
                status = response.status
                self._budget.record(status, response.headers)
                if (
                    token is not None
                    and rejected is not None
                    and (
                        status == 401
                        or (
                            status == 403
                            and method == "GET"
                            and url == f"{BASE_URL}{SITES_PATH}"
                        )
                    )
                ):
                    rejected(token)
                if status >= 500:
                    raise _ServerError("Somfy service is unavailable")
                if 300 <= status < 400:
                    raise ProtocolError("Unexpected Somfy redirect")
                if form is None and not 200 <= status < 300:
                    return status, "", b""
                if status in {202, 204} or (payload is not None and not image):
                    return status, "", b""
                limit = MAX_JPEG_BYTES if image else MAX_JSON_BYTES
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body.extend(chunk)
                    if len(body) > limit:
                        raise ProtocolError("Somfy response exceeds the size limit")
                return status, response.content_type, bytes(body)
        except (ClientError, asyncio.TimeoutError, ValueError):
            raise ConnectionError("Could not communicate with Somfy") from None

    async def exchange(
        self,
        *,
        username: str = "",
        password: str = "",
        previous: Token | None = None,
        validate: Callable[[], None] | None = None,
    ) -> Token:
        """Log in or refresh using the upstream OAuth client registration."""
        form = {
            "client_id": base64.b64decode(CLIENT_ID).decode(),
            "client_secret": base64.b64decode(CLIENT_SECRET).decode(),
        }
        if previous is None:
            form.update(grant_type="password", username=username, password=password)
        else:
            form.update(grant_type="refresh_token", refresh_token=previous.refresh)
        status, _, body = await self._request(
            "POST", SOMFY_PROTECT_TOKEN, form=form, validate=validate
        )
        if status in (401, 403):
            raise AuthenticationError("Somfy rejected the session")
        data = object_payload(body)
        if data.get("error") in ("invalid_grant", "invalid_token", "access_denied"):
            raise AuthenticationError("Somfy rejected the session")
        if not 200 <= status < 300:
            raise ProtocolError("Somfy token request failed")
        try:
            lifetime = float(data["expires_in"])
            expires_at = time.time() + lifetime
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ProtocolError("Somfy token expiration is missing") from None
        try:
            token = Token.load(
                {
                    "access_token": data.get("access_token"),
                    "refresh_token": data.get("refresh_token")
                    or (previous.refresh if previous else None),
                    "expires_at": expires_at,
                }
            )
        except AuthenticationError:
            raise ProtocolError("Somfy returned an incomplete token") from None
        if math.isfinite(lifetime) and lifetime > 0:
            self._budget.record_token_lifetime(lifetime, refreshed=previous is not None)
        elif previous is not None:
            self._budget.token_refreshes += 1
            self._budget.checkpoint()
        return token

    async def rest(
        self,
        token: Token,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        image: bool = False,
        validate: Callable[[], None] | None = None,
        rejected: Callable[[Token], None] | None = None,
    ) -> bytes:
        """Call a fixed Somfy cloud endpoint with bounded read-only retry."""
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                status, content_type, body = await self._request(
                    method,
                    f"{BASE_URL}{path}",
                    token=token,
                    payload=payload,
                    image=image,
                    validate=validate,
                    rejected=rejected,
                )
                break
            except ConnectionError:
                if attempt + 1 == attempts:
                    raise
                await asyncio.sleep(_backoff(attempt, base=0.5, cap=2))
        if status == 401 or (status == 403 and method == "GET" and path == SITES_PATH):
            raise AuthenticationError("Somfy rejected the access token")
        if not 200 <= status < 300:
            raise CommandError(f"Somfy rejected the request (HTTP {status})")
        if (
            image
            and status == 200
            and (
                content_type not in {"image/jpeg", "image/jpg", "application/octet-stream"}
                or not body.startswith(b"\xff\xd8")
                or not body.endswith(b"\xff\xd9")
            )
        ):
            raise ProtocolError("Invalid Somfy JPEG")
        return body if not image or status == 200 else b""
