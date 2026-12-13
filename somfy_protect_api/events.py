"""Portable Somfy event stream, derived from SomfyProtect2MQTT 2026.12.2."""

import asyncio
import json
import time
from asyncio import current_task
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace

from aiohttp import (
    ClientError,
    ClientResponseError,
    ClientSession,
    ClientWebSocketResponse,
    ClientWSTimeout,
    TraceConfig,
    TraceRequestRedirectParams,
    WSMsgType,
    WSServerHandshakeError,
)
from yarl import URL

from ._async_transport import (
    AuthenticationError,
    ConnectionError as SomfyConnectionError,
    ProtocolError,
    RateLimitError,
    RequestBudget,
    Token,
    TokenChangedError,
    _backoff,
    _single_send,
)


_ENDPOINT = URL("wss://websocket.myfox.io/events/websocket")
_READY = "websocket.connection.ready"
_REJECTED = "websocket.error.token"
_KEYS = frozenset(
    {
        "security.level.change",
        "alarm.trespass",
        "alarm.panic",
        "alarm.end",
        "alarm.domestic.fire",
        "alarm.domestic.fire.end",
        "camerastatus.shutter.close",
        "camerastatus.shutter.open",
        "device.status",
    }
)


class _ConnectionContext:
    def __init__(
        self,
        socket: ClientWebSocketResponse,
        prepared: ClientSession | None,
    ) -> None:
        self._socket = socket
        self._prepared = prepared

    async def __aenter__(self) -> ClientWebSocketResponse:
        return self._socket

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        try:
            await self._socket.__aexit__(exc_type, exc, traceback)
        finally:
            if self._prepared is not None:
                await self._prepared.close()


@dataclass(frozen=True, slots=True)
class Event:
    """An allowlisted event without credentials, payloads, or media URLs."""

    kind: str
    site_id: str | None
    device_id: str | None
    pir_alarm: bool


def _identifier(value: object) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= 256 else None


async def _reject_redirect(
    session: ClientSession, context: SimpleNamespace, params: TraceRequestRedirectParams
) -> None:
    params.response.close()
    raise ProtocolError("Unexpected Somfy event redirect")


def event_redirect_trace() -> TraceConfig:
    """Prevent a token-bearing WebSocket handshake from following a redirect."""
    trace = TraceConfig()
    trace.on_request_redirect.append(_reject_redirect)
    return trace


class EventStream:
    """Consume Somfy events using a shared token provider and cooldown gate."""

    def __init__(
        self,
        authorize: Callable[[Token | None], Awaitable[Token]],
        budget: RequestBudget,
        *,
        validate: Callable[[Token], None] | None = None,
        rejected: Callable[[Token], None] | None = None,
        track_operation: Callable[[asyncio.Task[object]], None] | None = None,
        untrack_operation: Callable[[asyncio.Task[object]], None] | None = None,
    ) -> None:
        self._authorize = authorize
        self._budget = budget
        self._validate = validate
        self._rejected = rejected
        self._track_operation = track_operation
        self._untrack_operation = untrack_operation
        self._seen: deque[str | int] = deque(maxlen=256)
        self._counts: Counter[str] = Counter()

    def diagnostics(self) -> dict[str, int]:
        """Return connection and allowlisted frame counts for this listener."""
        return dict(self._counts)

    async def _connect(
        self, session: ClientSession, token: Token
    ) -> _ConnectionContext:
        recorded = False
        requests = 0

        async def single_handshake(request, handler):
            nonlocal recorded, requests
            if self._validate is not None:
                self._validate(token)
            requests += 1
            self._budget.requests += 1
            try:
                response = await _single_send(request, handler)
                recorded = True
                try:
                    self._budget.record(response.status, response.headers)
                except BaseException:
                    response.close()
                    raise
                return response
            except (
                SomfyConnectionError,
                ClientError,
                OSError,
                asyncio.TimeoutError,
            ):
                self._budget.network_failures += 1
                self._budget.checkpoint()
                raise

        prepared: ClientSession | None = None
        if isinstance(session, ClientSession):
            connector = session.connector
            if connector is None:
                raise ProtocolError("Somfy event session is closed")
            prepared = ClientSession(
                connector=connector,
                connector_owner=False,
                cookie_jar=session.cookie_jar,
                headers=session.headers,
                skip_auto_headers=session.skip_auto_headers,
                auth=session.auth,
                trust_env=session.trust_env,
                raise_for_status=session.raise_for_status,
                timeout=session.timeout,
                trace_configs=session.trace_configs,
                middlewares=(single_handshake,),
            )
            target = prepared
        else:
            target = session
        socket: ClientWebSocketResponse | None = None
        async with self._budget.lock:
            if self._budget.cooldown > 0:
                if prepared is not None:
                    await prepared.close()
                raise RateLimitError(self._budget.cooldown)
            if self._validate is not None:
                try:
                    self._validate(token)
                except BaseException:
                    if prepared is not None:
                        await prepared.close()
                    raise
            if prepared is None:
                self._budget.requests += 1
            try:
                socket = await asyncio.wait_for(
                    target.ws_connect(
                        _ENDPOINT.with_query(token=token.access),
                        heartbeat=15,
                        max_msg_size=262_144,
                        timeout=ClientWSTimeout(ws_close=5),
                    ),
                    timeout=10,
                )
                return _ConnectionContext(socket, prepared)
            except (WSServerHandshakeError, ClientResponseError) as error:
                if not recorded:
                    self._budget.record(error.status, error.headers or {})
                if error.status in (401, 403):
                    if self._rejected is not None:
                        self._rejected(token)
                    raise _RejectedToken from None
                raise ProtocolError("Somfy event handshake failed") from None
            except (
                SomfyConnectionError,
                ClientError,
                OSError,
                asyncio.TimeoutError,
            ):
                if not requests:
                    self._budget.network_failures += 1
                    self._budget.checkpoint()
                raise
            finally:
                if prepared is not None and socket is None:
                    await prepared.close()
                if self._budget.cooldown <= 0:
                    self._budget.checkpoint()

    async def _consume(
        self,
        socket: ClientWebSocketResponse,
        ready: Callable[[], None],
        handle: Callable[[Event], None],
    ) -> None:
        connected = False
        async for message in socket:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(message.data)
            except (ValueError, RecursionError):
                data = message.data.strip()
            if isinstance(data, str) and data in (_READY, _REJECTED):
                data = {"key": data}
            if not isinstance(data, dict):
                continue
            kind = data.get("key")
            if kind == _REJECTED:
                raise _RejectedToken
            if kind == _READY:
                if not connected:
                    connected = True
                    self._counts["ready"] += 1
                    ready()
                continue
            message_id = data.get("message_id")
            if not isinstance(message_id, (str, int)) or not (
                _identifier(message_id) is not None or type(message_id) is int
            ):
                continue
            await socket.send_json({"ack": True, "message_id": message_id, "client": "Android"})
            self._counts["acknowledged"] += 1
            if not connected:
                connected = True
                ready()
            if message_id in self._seen:
                continue
            self._seen.append(message_id)
            if isinstance(kind, str) and kind in _KEYS:
                self._counts[kind] += 1
                handle(
                    Event(
                        kind,
                        _identifier(data.get("site_id")),
                        _identifier(data.get("device_id")),
                        kind == "alarm.trespass" and data.get("device_type") == "pir",
                    )
                )

    async def run(
        self,
        session: ClientSession,
        ready: Callable[[], None],
        handle: Callable[[Event], None],
    ) -> None:
        """Listen until cancelled using a session configured with event_redirect_trace.

        The caller owns the session. Both callbacks must be nonblocking.
        """
        if not any(
            _reject_redirect in trace.on_request_redirect for trace in session.trace_configs
        ):
            raise ValueError("Somfy event sessions must reject redirects")
        failures = 0
        rejected: Token | None = None
        allow_rejection_refresh = True
        task = current_task()
        assert task is not None
        if self._track_operation is not None:
            self._track_operation(task)
        try:
            while True:
                opened_at: float | None = None
                token: Token | None = None

                try:
                    if self._budget.cooldown > 0:
                        raise RateLimitError(self._budget.cooldown)
                    token = await self._authorize(rejected)
                    rejected = None
                    async with await self._connect(session, token) as socket:
                        opened_at = time.monotonic()
                        self._counts["connections"] += 1
                        await self._consume(socket, ready, handle)
                except AuthenticationError:
                    # Let the regular REST coordinator handle account reauthentication.
                    return
                except TokenChangedError:
                    continue
                except _RejectedToken:
                    self._counts["token_rejections"] += 1
                    if self._rejected is not None and token is not None:
                        self._rejected(token)
                    if opened_at is not None and time.monotonic() - opened_at >= 30:
                        allow_rejection_refresh = True
                    if not allow_rejection_refresh:
                        return
                    rejected = token
                    allow_rejection_refresh = False
                except RateLimitError:
                    self._counts["cooldown_waits"] += 1
                except (
                    SomfyConnectionError,
                    ClientError,
                    OSError,
                    asyncio.TimeoutError,
                    ProtocolError,
                ):
                    self._counts["connection_errors"] += 1
                if opened_at is not None and time.monotonic() - opened_at >= 30:
                    failures = 0
                    if rejected is None:
                        allow_rejection_refresh = True
                await asyncio.sleep(max(self._budget.cooldown, _backoff(failures, 2, 120)))
                failures = min(failures + 1, 8)
        finally:
            if self._untrack_operation is not None:
                self._untrack_operation(task)


class _RejectedToken(Exception):
    """The socket server rejected the credential used for this connection."""
