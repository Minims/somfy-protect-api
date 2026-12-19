"""Portable Somfy event protocol tests with no real socket."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiohttp import ClientSession, WSMsgType

from somfy_protect_api import events
from somfy_protect_api._async_transport import (
    ProtocolError,
    RateLimitError,
    RequestBudget,
    Token,
)

pytestmark = pytest.mark.asyncio


class Socket:
    """An async fake socket backed by a finite list of frames."""

    def __init__(self, *frames: dict | str) -> None:
        self.frames = frames
        self.send_json = AsyncMock()
        self.closed = False
        self.trace_configs = [events.event_redirect_trace()]

    async def __aiter__(self):
        for frame in self.frames:
            yield SimpleNamespace(
                type=WSMsgType.TEXT, data=json.dumps(frame) if isinstance(frame, dict) else frame
            )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True


async def test_events_ack_duplicates_and_filter_telemetry() -> None:
    stream = events.EventStream(AsyncMock(), RequestBudget())
    ready, handle = Mock(), Mock()
    socket = Socket(
        "malformed",
        {"key": "websocket.connection.ready"},
        {"message_id": "id1", "key": "device.status", "site_id": "fixture"},
        {"message_id": "id1", "key": "device.status", "site_id": "fixture"},
        {"message_id": "id2", "key": "alarm.trespass", "device_type": "pir", "device_id": "pir"},
        {"message_id": "id3", "key": "camerastatus.shutter.close", "device_id": "camera"},
        {"message_id": "id4", "key": "ignored", "snapshot_url": "fixture-sensitive"},
    )
    await stream._consume(socket, ready, handle)
    ready.assert_called_once()
    assert stream.diagnostics() == {
        "ready": 1,
        "acknowledged": 5,
        "device.status": 1,
        "alarm.trespass": 1,
        "camerastatus.shutter.close": 1,
    }
    assert [a.args[0]["message_id"] for a in socket.send_json.await_args_list] == [
        "id1",
        "id1",
        "id2",
        "id3",
        "id4",
    ]
    assert socket.send_json.await_args_list[-1] == call(
        {"ack": True, "message_id": "id4", "client": "Android"}
    )
    assert handle.call_args_list == [
        call(events.Event("device.status", "fixture", None, False)),
        call(events.Event("alarm.trespass", None, "pir", True)),
        call(events.Event("camerastatus.shutter.close", None, "camera", False)),
    ]


async def test_reconnect_reconciles_and_forces_at_most_one_refresh(monkeypatch) -> None:
    original = Token("fixture-old", "fixture-refresh", 8)
    refreshed = Token("fixture-new", "fixture-refresh", 9)
    authorize = AsyncMock(side_effect=[original, refreshed, refreshed, refreshed])
    sockets = [
        Socket(
            "websocket.connection.ready",
            {"key": "alarm.end", "message_id": 1},
            "websocket.error.token",
        ),
        Socket({"key": "websocket.connection.ready"}, {"key": "websocket.error.token"}),
    ]
    stream = events.EventStream(authorize, RequestBudget())
    monkeypatch.setattr(
        stream, "_connect", AsyncMock(side_effect=sockets)
    )
    sleep = AsyncMock()
    monkeypatch.setattr(events, "sleep", sleep)
    monkeypatch.setattr(events, "_backoff", lambda attempt, base, cap: 2**attempt)
    ready, handle = Mock(), Mock()
    await stream.run(Socket(), ready, handle)
    handle.assert_called_once_with(events.Event("alarm.end", None, None, False))
    assert authorize.await_args_list == [call(None), call(original)]
    assert ready.call_count == 2
    assert [args.args[0] for args in sleep.await_args_list] == [1]
    assert all(socket.closed for socket in sockets)


async def test_socket_waits_for_shared_rate_limit(monkeypatch) -> None:
    budget = RequestBudget(deadline=events.time.time() + 120)
    authorize = AsyncMock()
    session = Socket()
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(events, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await events.EventStream(authorize, budget).run(session, Mock(), Mock())
    assert sleep.await_args.args[0] > 115
    authorize.assert_not_called()
    assert not session.closed


async def test_redirect_is_closed_before_forwarding_credentials() -> None:
    redirected = SimpleNamespace(close=Mock())
    async with ClientSession(trace_configs=[events.event_redirect_trace()]) as session:
        redirect = session.trace_configs[0].on_request_redirect
        with pytest.raises(ProtocolError, match="redirect"):
            await redirect.send(session, SimpleNamespace(), SimpleNamespace(response=redirected))
    redirected.close.assert_called_once()


async def test_listener_validates_real_aiohttp_session() -> None:
    budget = RequestBudget(deadline=events.time.time() + 120)
    authorize = AsyncMock()
    stream = events.EventStream(authorize, budget)
    async with ClientSession() as session:
        with pytest.raises(ValueError, match="reject redirects"):
            await stream.run(session, Mock(), Mock())
    async with ClientSession(trace_configs=[events.event_redirect_trace()]) as session:
        listener = asyncio.create_task(stream.run(session, Mock(), Mock()))
        await asyncio.sleep(0)
        assert not listener.done()
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener
    authorize.assert_not_called()


class LiveSocket(Socket):
    """Keep receiving until the test closes the socket."""

    def __init__(self, *frames):
        super().__init__(*frames)
        self.incoming = asyncio.Queue()
        self.close = AsyncMock(side_effect=lambda: self.incoming.put_nowait(None))

    async def __aiter__(self):
        async for message in super().__aiter__():
            yield message
        while (frame := await self.incoming.get()) is not None:
            data = json.dumps(frame) if isinstance(frame, dict) else frame
            yield SimpleNamespace(type=WSMsgType.TEXT, data=data)


async def start_listener(stream, socket, handle=None):
    ready = asyncio.Event()
    task = asyncio.create_task(stream._consume(socket, ready.set, handle or Mock()))
    await asyncio.wait_for(ready.wait(), 1)
    return task


@pytest.mark.parametrize("initially_ready", [False, True])
async def test_idle_listener_renews_a_silent_connection(monkeypatch, initially_ready):
    monkeypatch.setattr(events, "_IDLE_SECONDS", 0.02)
    monkeypatch.setattr(events, "_backoff", lambda *args: 0)
    old = LiveSocket(*(events._READY,) if initially_ready else ())
    new = LiveSocket(events._READY)
    stream = events.EventStream(AsyncMock(), RequestBudget())
    monkeypatch.setattr(stream, "_connect", AsyncMock(side_effect=[old, new]))
    reconnected = asyncio.Event()

    def ready():
        if stream._socket is new:
            reconnected.set()

    listener = asyncio.create_task(stream.run(Socket(), ready, Mock()))
    try:
        await asyncio.wait_for(reconnected.wait(), 1)
        old.close.assert_awaited_once()
        async with stream.video("site", "camera") as video:
            assert video.socket is new
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


@pytest.mark.parametrize("reason", ["active", "cooldown", "recent"])
async def test_idle_watch_preserves_socket(reason):
    budget = RequestBudget()
    stream = events.EventStream(AsyncMock(), budget)
    socket = stream._socket = AsyncMock()
    stream._last_message = events.time.monotonic() - 1801
    if reason == "active":
        stream._video = Mock()
    elif reason == "cooldown":
        budget.deadline = events.time.time() + 120
    else:
        stream._last_message = events.time.monotonic()
    watcher = asyncio.create_task(stream._watch_idle(socket))
    await asyncio.sleep(0)
    watcher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await watcher
    socket.close.assert_not_awaited()


@pytest.mark.parametrize("termination", [None, events._REJECTED])
async def test_reader_disconnect_ends_video_before_draining_acks(termination):
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = LiveSocket(events._READY)
    ack_started, release_ack = asyncio.Event(), asyncio.Event()
    handle = Mock()

    async def ack(_):
        ack_started.set()
        await release_ack.wait()

    socket.send_json.side_effect = ack
    listener = await start_listener(stream, socket, handle)
    try:
        async with stream.video("site", "camera") as video:
            socket.incoming.put_nowait({"message_id": 1, "key": "alarm.end"})
            await asyncio.wait_for(ack_started.wait(), 1)
            socket.incoming.put_nowait(termination)
            await asyncio.wait_for(video.closed.wait(), 1)
            assert not listener.done()
        with pytest.raises(RuntimeError, match="Video unavailable"):
            async with stream.video("site", "other"):
                pytest.fail("admitted playback while draining the disconnected socket")
    finally:
        release_ack.set()
        if termination is not None:
            with pytest.raises(events._RejectedToken):
                await listener
        else:
            await listener
    assert stream._socket is None and not stream._ready
    handle.assert_called_once_with(events.Event("alarm.end", None, None, False))


async def test_rejected_token_is_refreshed_when_pending_ack_fails(monkeypatch):
    original = Token("fixture-old", "fixture-refresh", 8)
    refreshed = Token("fixture-new", "fixture-refresh", 9)
    authorize = AsyncMock(side_effect=[original, refreshed])
    stream = events.EventStream(authorize, RequestBudget())
    socket = LiveSocket(events._READY)
    ack_started, rejection_read = asyncio.Event(), asyncio.Event()

    async def ack(_):
        ack_started.set()
        await rejection_read.wait()
        raise OSError("fixture")

    disconnect = stream._disconnect

    def disconnected(closing_socket):
        disconnect(closing_socket)
        rejection_read.set()

    socket.send_json.side_effect = ack
    monkeypatch.setattr(stream, "_disconnect", disconnected)
    monkeypatch.setattr(stream, "_connect", AsyncMock(side_effect=[socket, Socket(events._REJECTED)]))
    monkeypatch.setattr(events, "sleep", AsyncMock())
    listener = asyncio.create_task(stream.run(Socket(), Mock(), Mock()))
    try:
        socket.incoming.put_nowait({"message_id": 1})
        await asyncio.wait_for(ack_started.wait(), 1)
        socket.incoming.put_nowait(events._REJECTED)
        await asyncio.wait_for(listener, 1)
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
    assert authorize.await_args_list == [call(None), call(original)]
    assert stream.diagnostics()["token_rejections"] == 2


async def test_acks_after_eof_do_not_mark_socket_ready():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    ready, handle = Mock(), Mock()
    await stream._consume(Socket({"message_id": 1, "key": "alarm.end"}), ready, handle)
    ready.assert_not_called()
    handle.assert_called_once()
    assert not stream._ready


async def test_stalled_ack_stops_video(monkeypatch):
    monkeypatch.setattr(events, "_ACK_TIMEOUT", 0.01)
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = LiveSocket(events._READY)

    async def blocked(_):
        await asyncio.Event().wait()

    socket.send_json.side_effect = blocked
    listener = await start_listener(stream, socket)
    async with stream.video("site", "camera") as video:
        socket.incoming.put_nowait({"message_id": 1})
        with pytest.raises(asyncio.TimeoutError):
            await listener
        assert video.closed.is_set()
    assert not stream._ready


@pytest.mark.parametrize("kind", ["camerastatus.shutter.close", "device.status"])
async def test_blocked_ack_does_not_delay_privacy(kind):
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = LiveSocket(events._READY)
    ack_started, release_ack = asyncio.Event(), asyncio.Event()

    async def ack(data):
        if data["message_id"] == 1:
            ack_started.set()
            await release_ack.wait()

    socket.send_json.side_effect = ack
    listener = await start_listener(stream, socket)
    try:
        async with stream.video("site", "camera") as video:
            socket.incoming.put_nowait({"message_id": 1})
            await asyncio.wait_for(ack_started.wait(), 1)
            socket.incoming.put_nowait(
                {"key": kind, "message_id": 2, "device_id": "camera",
                 "status": {"shutter_state": "closed"}}
            )
            await asyncio.wait_for(video.closed.wait(), 1)
            assert not release_ack.is_set()
    finally:
        release_ack.set()
        await socket.close()
        await listener
    assert [entry.args[0]["message_id"] for entry in socket.send_json.await_args_list] == [1, 2]


async def test_duplicate_privacy_does_not_stop_new_playback():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    frame = {"key": "camerastatus.shutter.close", "device_id": "camera", "message_id": 1}
    socket = LiveSocket(events._READY)
    acknowledged = asyncio.Queue()
    socket.send_json.side_effect = lambda data: acknowledged.put_nowait(data["message_id"])
    listener = await start_listener(stream, socket)
    try:
        async with stream.video("site", "camera") as video:
            socket.incoming.put_nowait(frame)
            assert await asyncio.wait_for(acknowledged.get(), 1) == 1
            assert video.closed.is_set()
        async with stream.video("site", "camera") as video:
            socket.incoming.put_nowait(frame)
            assert await asyncio.wait_for(acknowledged.get(), 1) == 1
            assert not video.closed.is_set()
            socket.incoming.put_nowait(dict(frame, message_id=2))
            await asyncio.wait_for(video.closed.wait(), 1)
    finally:
        await socket.close()
        await listener


async def test_ack_backpressure_blocks_video_without_losing_alarm_events(monkeypatch):
    monkeypatch.setattr(events, "_ACK_QUEUE_SIZE", 1)
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = LiveSocket(events._READY)
    handle = Mock()
    release = asyncio.Event()

    async def ack(_):
        await release.wait()

    socket.send_json.side_effect = ack
    listener = await start_listener(stream, socket, handle)
    try:
        async with stream.video("site", "camera") as video:
            for i in range(1, 4):
                socket.incoming.put_nowait({"message_id": i, "key": "alarm.end"})
            await asyncio.wait_for(video.closed.wait(), 1)
        assert stream._socket is socket
        with pytest.raises(RuntimeError, match="Video unavailable"):
            async with stream.video("site", "other"):
                pytest.fail("admitted playback while privacy reads were blocked")
    finally:
        release.set()
        await socket.close()
        await listener
    assert handle.call_count == socket.send_json.await_count == 3


@pytest.mark.parametrize("late_assignment", [False, True])
async def test_pending_video_cleanup_is_bounded_during_cooldown(monkeypatch, late_assignment):
    monkeypatch.setattr(events, "_ASSIGNMENT_GRACE", 0.1)
    budget = RequestBudget()
    stream = events.EventStream(AsyncMock(), budget)
    socket = LiveSocket(events._READY)
    handle = Mock()
    listener = await start_listener(stream, socket, handle)
    started = asyncio.Event()

    async def start_then_stop():
        async with stream.video("site", "camera") as video:
            await video.control("start")
            with pytest.raises(RateLimitError):
                budget.record(429, {"X-RateLimit-Retry-After": "120"})
            started.set()

    try:
        task = asyncio.create_task(start_then_stop())
        await asyncio.wait_for(started.wait(), 1)
        if late_assignment:
            video = stream._video
            socket.incoming.put_nowait(
                {"key": "video.webrtc.session", "message_id": 1,
                 "request_session_id": video.request, "session_id": "ours"}
            )
        await asyncio.wait_for(task, 1)
        assert stream._video is None and stream._ready
        socket.close.assert_not_awaited()
        socket.incoming.put_nowait({"key": "alarm.end", "message_id": 2})
    finally:
        await socket.close()
        await listener
    commands = [entry.args[0] for entry in socket.send_json.await_args_list if "key" in entry.args[0]]
    assert [entry["key"] for entry in commands] == ["video.webrtc.start"] + (
        ["video.webrtc.hang_up"] if late_assignment else []
    )
    if late_assignment:
        assert commands[-1]["session_id"] == "ours"
    handle.assert_called_once_with(events.Event("alarm.end", None, None, False))


@pytest.mark.parametrize("error", [OSError, asyncio.TimeoutError])
async def test_failed_hang_up_preserves_cancellation(error):
    stream = events.EventStream(AsyncMock(), RequestBudget())
    stream._socket = AsyncMock()
    stream._ready = True
    stream._socket.send_json.side_effect = error
    with pytest.raises(asyncio.CancelledError):
        async with stream.video("site", "camera") as video:
            video.session = "ours"
            raise asyncio.CancelledError
    assert stream._video is None
    assert stream.diagnostics()["hang_up_errors"] == 1


async def test_assignment_after_grace_is_hung_up_without_interrupting_events(monkeypatch):
    monkeypatch.setattr(events, "_ASSIGNMENT_GRACE", 0)
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = LiveSocket(events._READY)
    hung_up, alarm_delivered = asyncio.Event(), asyncio.Event()

    def sent(frame):
        if frame.get("key") == "video.webrtc.hang_up":
            assert frame["session_id"] == "late"
            hung_up.set()

    socket.send_json.side_effect = sent
    listener = await start_listener(stream, socket, lambda _: alarm_delivered.set())
    try:
        async with stream.video("site", "camera") as old:
            await old.control("start")
        async with stream.video("site", "camera") as new:
            socket.incoming.put_nowait({
                "key": "video.webrtc.session", "message_id": 1,
                "request_session_id": old.request, "session_id": "late",
            })
            socket.incoming.put_nowait({"key": "alarm.end", "message_id": 2})
            await asyncio.wait_for(hung_up.wait(), 1)
            await asyncio.wait_for(alarm_delivered.wait(), 1)
            assert not new.closed.is_set() and new.session is None
            socket.close.assert_not_awaited()
    finally:
        await socket.close()
        await listener


async def test_unexpected_video_cleanup_failure_preserves_cancellation(caplog):
    stream = events.EventStream(AsyncMock(), RequestBudget())
    stream._socket = AsyncMock()
    stream._ready = True
    stream._socket.send_json.side_effect = RuntimeError("fixture")
    cancellation = asyncio.CancelledError("video caller cancelled")

    with pytest.raises(asyncio.CancelledError) as caught:
        async with stream.video("site", "camera") as video:
            video.session = "ours"
            raise cancellation

    assert caught.value is cancellation
    assert stream._video is None
    assert "WebRTC cleanup failed during cancellation (RuntimeError)" in caplog.messages
