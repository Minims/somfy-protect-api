"""Portable Somfy event stream, derived from SomfyProtect2MQTT 2026.12.2."""

import asyncio
import json
import time
from asyncio import current_task, sleep
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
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
from .video import VideoSession, finish_cleanup

_ACK_TIMEOUT = 2
_READY_TIMEOUT = 16  # Five seconds for close and ten for the new handshake.
_IDLE_SECONDS = 30 * 60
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

        self._connected = asyncio.Event()
        self._turn_cache = {}
        self._rotation_socket = None
        self._last_message = 0.0
        self._rotating = False
        self._socket = None
        self._video = None

    def stop_video(self, site: str, device: str) -> None:
        """Revoke playback immediately when a shutter close is requested."""
        video = self._video
        if video and (video.site, video.device) == (site, device):
            video.revoke()

    @asynccontextmanager
    async def video(self, site, device, stopped=None):
        if self._video is not None or self._budget.cooldown > 0:
            raise RuntimeError("Video unavailable")
        # Reserve before waiting so stop_video can revoke a pending start.
        video = self._video = VideoSession(
            self._socket, site, device, self._reconnect, self._budget, self._turn_cache
        )
        try:
            if self._rotating:
                waits = [
                    asyncio.create_task(self._connected.wait()),
                    asyncio.create_task(video.closed.wait()),
                ]
                if stopped is not None:
                    waits.append(asyncio.create_task(stopped.wait()))
                try:
                    await asyncio.wait(
                        waits, timeout=_READY_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    for task in waits:
                        task.cancel()
                    await asyncio.gather(*waits, return_exceptions=True)
            if stopped is not None and stopped.is_set():
                raise RuntimeError("Viewer left")
            if video.closed.is_set() or self._socket is None or self._budget.cooldown > 0:
                raise RuntimeError("Video unavailable")
            video.socket = self._socket
            yield video
        finally:
            video = self._video
            video.closed.set()
            try:
                await finish_cleanup(self._finish_video(video))
            finally:
                self._video = None

    def renew_video(self, video):
        """Keep the reservation while replacing only a server-ended call."""
        if (
            self._video is not video
            or not video.remote_ended
            or video.revoked
            or self._socket is not video.socket
            or self._budget.cooldown > 0
        ):
            raise RuntimeError("Video unavailable")
        self._video = VideoSession(
            video.socket, video.site, video.device, self._reconnect, self._budget, self._turn_cache
        )
        return self._video

    async def _finish_video(self, video: VideoSession) -> None:
        # A cancelled start may already have reached Somfy.
        if video.started and not video.session and self._socket is video.socket:
            try:
                await asyncio.wait_for(video.assigned.wait(), 4)
            except asyncio.TimeoutError:
                if self._socket is video.socket and not video.session:
                    await self._rotate(video.socket)
        if video.session and not video.remote_ended and (
            self._socket is video.socket or video.retiring
        ):
            try:
                await asyncio.wait_for(video.control("hang_up"), 2)
            except (ClientError, OSError, asyncio.TimeoutError):
                self._counts["hang_up_errors"] += 1

    async def _reconnect(self, video):
        """Keep the reservation until the existing listener has a fresh socket."""
        if (
            self._video is not video
            or self._socket is not video.socket
            or video.closed.is_set()
            or video.session
            or self._budget.cooldown > 0
        ):
            raise RuntimeError("Reconnect unavailable")
        await self._rotate(video.socket)
        if video.session:
            raise RuntimeError("Session assigned during reconnect")
        await asyncio.wait_for(self._connected.wait(), _READY_TIMEOUT)
        if self._socket is None or video.session or self._budget.cooldown > 0:
            raise RuntimeError("Reconnect unavailable")
        return self._socket

    async def _watch_idle(self, socket):
        """Rotate quiet event sockets via the regular reconnect and budget gates."""
        while True:
            remaining = _IDLE_SECONDS - (time.monotonic() - self._last_message)
            if remaining > 0:
                await asyncio.sleep(remaining)
            elif self._video is not None or self._budget.cooldown > 0:
                await asyncio.sleep(max(15, self._budget.cooldown))
            else:
                await self._rotate(socket)
                return

    async def _rotate(self, socket):
        self._rotating = True
        self._rotation_socket = socket
        if self._video and self._video.socket is socket:
            self._video.retiring = True
        self._socket = None
        self._connected.clear()
        try:
            await asyncio.wait_for(socket.close(), 5)
        except (ClientError, OSError, asyncio.TimeoutError):
            # The listener owns reconnect and signals when the new socket is ready.
            self._counts["close_errors"] += 1

    def _mark_ready(self, socket):
        self._socket = socket
        self._rotating = False
        self._connected.set()

    def diagnostics(self) -> dict[str, int]:
        """Return connection and allowlisted frame counts for this listener."""
        return dict(self._counts)

    async def _connect(
        self, session: ClientSession, token: Token
    ) -> _ConnectionContext:
        recorded = False

        async def single_handshake(request, handler):
            nonlocal recorded
            if self._validate is not None:
                self._validate(token)
            self._budget.requests += 1
            response = await _single_send(request, handler)
            recorded = True
            try:
                self._budget.record(response.status, response.headers)
            except BaseException:
                response.close()
                raise
            return response

        async with self._budget.lock:
            if (remaining := self._budget.cooldown) > 0:
                raise RateLimitError(remaining)
            if self._validate is not None:
                self._validate(token)

            prepared: ClientSession | None = None
            socket: ClientWebSocketResponse | None = None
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
                if error.status == 403:
                    raise _RejectedToken(refresh=False) from None
                if error.status == 401:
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
                self._budget.network_failures += 1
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
            self._last_message = time.monotonic()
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
                if not connected and socket is not self._rotation_socket:
                    connected = True
                    self._counts["ready"] += 1
                    self._mark_ready(socket)
                    ready()
                continue
            # Never delay shutter revocation behind ACK I/O or message validation.
            privacy = kind in ("camerastatus.shutter.close", "device.status")
            if privacy and self._video:
                self._video.receive(data)
            message_id = data.get("message_id")
            if not isinstance(message_id, (str, int)) or not (
                _identifier(message_id) is not None or type(message_id) is int
            ):
                continue
            duplicate = message_id in self._seen
            if (
                not duplicate
                and not privacy
                and self._video
                and self._video.socket is socket
                and (
                    self._socket is socket
                    or (self._video.retiring and kind == "video.webrtc.session")
                )
            ):
                self._video.receive(data)
            try:
                await asyncio.wait_for(
                    socket.send_json(
                        {"ack": True, "message_id": message_id, "client": "Android"}
                    ),
                    _ACK_TIMEOUT,
                )
            except (ClientError, OSError, asyncio.TimeoutError):
                if self._video and self._video.socket is socket:
                    self._video.revoke()
                raise
            self._counts["acknowledged"] += 1
            if not connected and socket is not self._rotation_socket:
                connected = True
                self._mark_ready(socket)
                ready()
            if duplicate:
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
        """Listen using a session configured with event_redirect_trace.

        Return normally if authorization fails or a second rapid token rejection
        occurs. Start a new run after reauthentication or once the rejection
        clears. To stop the listener, cancel and await its task.
        The caller owns the session. Both callbacks must be nonblocking.
        """
        if not any(
            _reject_redirect in trace.on_request_redirect
            for trace in session.trace_configs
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
                socket = None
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
                        self._last_message = opened_at
                        watcher = asyncio.create_task(self._watch_idle(socket))
                        try:
                            await self._consume(socket, ready, handle)
                        finally:
                            if self._video and self._socket is not None:
                                self._video.revoke()
                            self._socket = None
                            self._connected.clear()
                            watcher.cancel()
                            await asyncio.gather(watcher, return_exceptions=True)
                except AuthenticationError:
                    # Let the regular REST coordinator handle account reauthentication.
                    return
                except TokenChangedError:
                    continue
                except _RejectedToken as error:
                    self._counts["token_rejections"] += 1
                    if error.refresh and self._rejected is not None and token is not None:
                        self._rejected(token)
                    if opened_at is not None and time.monotonic() - opened_at >= 30:
                        allow_rejection_refresh = True
                    if not allow_rejection_refresh:
                        return
                    rejected = token if error.refresh else None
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
                if socket is not None and socket is self._rotation_socket:
                    self._rotation_socket = None
                    if rejected is None and not self._budget.cooldown:
                        failures = 0
                        continue
                await sleep(max(self._budget.cooldown, _backoff(failures, 2, 120)))
                failures = min(failures + 1, 8)
        finally:
            if self._untrack_operation is not None:
                self._untrack_operation(task)


class _RejectedToken(Exception):
    """The socket server rejected the credential used for this connection."""

    def __init__(self, *, refresh: bool = True) -> None:
        super().__init__()
        self.refresh = refresh
