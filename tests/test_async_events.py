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


@pytest.mark.parametrize("allowed", [True, False])
async def test_silent_video_reconnects_once(monkeypatch, allowed):
    stream = events.EventStream(AsyncMock(), RequestBudget())
    old = stream._socket = AsyncMock()
    new = AsyncMock()

    async def connected():
        stream._socket = new
        stream._connected.set()

    old.close.side_effect = connected
    async with stream.video("site", "camera") as video:
        first = video.request
        monkeypatch.setattr(video.assigned, "wait", AsyncMock(side_effect=asyncio.TimeoutError))
        ready = AsyncMock(return_value=allowed)
        if allowed:
            await video.start(ready, asyncio.Event())
        else:
            with pytest.raises(RuntimeError):
                await video.start(ready, asyncio.Event())
        ready.assert_awaited_once_with("site", "camera")
        assert video.request != first
        old.close.assert_awaited_once()
        old.send_json.assert_awaited_once()
        assert new.send_json.await_count == int(allowed)
        video.receive(
            {"key": "video.webrtc.session", "request_session_id": first, "session_id": "late"}
        )
        assert not video.session
        with pytest.raises(RuntimeError):
            async with stream.video("site", "camera"):
                pytest.fail("concurrent start")
    assert stream._video is None


async def test_no_reconnect_during_cooldown():
    budget = RequestBudget()
    stream = events.EventStream(AsyncMock(), budget)
    socket = stream._socket = AsyncMock()
    async with stream.video("site", "camera") as video:
        budget.deadline = events.time.time() + 120
        with pytest.raises(RuntimeError):
            await stream._reconnect(video)
        socket.close.assert_not_awaited()


async def test_video_reconnect_through_event_listener(monkeypatch):
    """The listener must keep the reservation alive across the intentional close."""

    class LiveSocket(Socket):
        def __init__(self):
            super().__init__()
            self.done = asyncio.Event()

        async def close(self):
            self.done.set()

        async def __aiter__(self):
            yield SimpleNamespace(type=WSMsgType.TEXT, data="websocket.connection.ready")
            await self.done.wait()

    old, new = LiveSocket(), LiveSocket()
    stream = events.EventStream(AsyncMock(), RequestBudget())
    monkeypatch.setattr(stream, "_connect", AsyncMock(side_effect=[old, new]))
    monkeypatch.setattr(events, "_backoff", lambda *args: 60)
    connected = asyncio.Event()
    listener = asyncio.create_task(stream.run(Socket(), connected.set, Mock()))
    try:
        await asyncio.wait_for(connected.wait(), 1)
        async with stream.video("site", "camera") as video:
            monkeypatch.setattr(video.assigned, "wait", AsyncMock(side_effect=asyncio.TimeoutError))
            await asyncio.wait_for(video.start(AsyncMock(return_value=True), asyncio.Event()), 1)
            assert old.closed and not video.closed.is_set()
            assert stream._socket is new and video.socket is new
            new.send_json.assert_awaited_once()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
    assert new.closed and stream._socket is None


async def test_cancel_pending_start_does_not_retry():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = stream._socket = AsyncMock()
    async with stream.video("site", "camera") as video:
        started = asyncio.Event()
        socket.send_json.side_effect = lambda data: started.set()
        task = asyncio.create_task(video.start(AsyncMock(), asyncio.Event()))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        socket.close.assert_not_awaited()
        socket.send_json.assert_awaited_once()
    assert stream._video is None


async def test_idle_socket_rotates_and_viewer_waits():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    old, new = AsyncMock(), AsyncMock()
    stream._mark_ready(old)
    stream._last_message = events.time.monotonic() - 1801
    await stream._watch_idle(old)
    old.close.assert_awaited_once()
    assert stream._socket is None and not stream._connected.is_set()

    async def open_viewer():
        async with stream.video("site", "camera") as video:
            assert video.socket is new

    viewer = asyncio.create_task(open_viewer())
    await asyncio.sleep(0)
    assert not viewer.done()
    stream._mark_ready(new)
    await asyncio.wait_for(viewer, 1)


@pytest.mark.parametrize("reason", ["active", "cooldown", "recent"])
async def test_idle_watch_preserves_socket(reason):
    budget = RequestBudget()
    stream = events.EventStream(AsyncMock(), budget)
    socket = AsyncMock()
    stream._mark_ready(socket)
    stream._last_message = events.time.monotonic() - 1801
    if reason == "active":
        stream._video = Mock()
    elif reason == "cooldown":
        budget.deadline = events.time.time() + 120
    else:
        await stream._consume(Socket("websocket.connection.ready"), Mock(), Mock())
    watcher = asyncio.create_task(stream._watch_idle(socket))
    await asyncio.sleep(0)
    watcher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await watcher
    socket.close.assert_not_awaited()


async def test_stop_during_idle_rotation():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    stream._rotating = True
    stopped = asyncio.Event()

    async def open_viewer():
        async with stream.video("site", "camera", stopped):
            pytest.fail("stopped viewer acquired a session")

    viewer = asyncio.create_task(open_viewer())
    await asyncio.sleep(0)
    stopped.set()
    with pytest.raises(RuntimeError, match="Viewer left"):
        await asyncio.wait_for(viewer, 1)
    assert stream._video is None


async def test_assignment_precedes_blocked_ack():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    frame = {"key": "video.webrtc.session", "message_id": 1, "session_id": "late"}
    socket = stream._socket = Socket("websocket.connection.ready", frame)
    paused, resume = asyncio.Event(), asyncio.Event()

    async def ack(data):
        paused.set()
        await resume.wait()

    socket.send_json.side_effect = ack
    async with stream.video("site", "camera") as video:
        frame["request_session_id"] = video.request
        consumer = asyncio.create_task(stream._consume(socket, Mock(), Mock()))
        await asyncio.wait_for(paused.wait(), 1)

        assert video.session == "late"
        with pytest.raises(RuntimeError):
            await stream._reconnect(video)
        resume.set()
        await consumer


async def test_stalled_ack_revokes_video(monkeypatch):
    monkeypatch.setattr(events, "_ACK_TIMEOUT", 0.01)
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = stream._socket = Socket({"message_id": 1})

    async def blocked(_):
        await asyncio.Event().wait()

    socket.send_json.side_effect = blocked
    async with stream.video("site", "camera") as video:
        with pytest.raises(asyncio.TimeoutError):
            await stream._consume(socket, Mock(), Mock())
        assert video.revoked and video.closed.is_set()


@pytest.mark.parametrize("kind", ["camerastatus.shutter.close", "device.status"])
async def test_blocked_ack_does_not_delay_privacy(kind):
    ack_started = asyncio.Event()
    release_ack = asyncio.Event()
    send_privacy = asyncio.Event()
    privacy = {
        "key": kind,
        "message_id": 2,
        "device_id": "camera",
        "status": {"shutter_state": "closed"},
    }

    class LiveSocket(Socket):
        async def __aiter__(self):
            yield SimpleNamespace(type=WSMsgType.TEXT, data='{"message_id": 1}')
            await send_privacy.wait()
            yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(privacy))

    async def ack(data):
        if data["message_id"] == 1:
            ack_started.set()
            await release_ack.wait()

    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = stream._socket = LiveSocket()
    socket.send_json.side_effect = ack
    async with stream.video("site", "camera") as video:
        consumer = asyncio.create_task(stream._consume(socket, Mock(), Mock()))
        try:
            await asyncio.wait_for(ack_started.wait(), 1)
            send_privacy.set()
            await asyncio.wait_for(video.closed.wait(), 1)
            assert not release_ack.is_set()
        finally:
            release_ack.set()
            await consumer
    assert [call.args[0]["message_id"] for call in socket.send_json.await_args_list] == [1, 2]


async def test_duplicate_privacy_does_not_revoke_new_playback():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    frame = {"key": "camerastatus.shutter.close", "device_id": "camera", "message_id": 1}
    socket = stream._socket = Socket(frame)
    async with stream.video("site", "camera") as video:
        await stream._consume(socket, Mock(), Mock())
        assert video.revoked

    async with stream.video("site", "camera") as video:
        handle = Mock()
        await stream._consume(socket, Mock(), handle)
        assert not video.revoked
        handle.assert_not_called()
        assert socket.send_json.await_count == 2

        socket.frames = [dict(frame, message_id=2)]
        await stream._consume(socket, Mock(), handle)
        assert video.revoked
        handle.assert_called_once()


async def test_ack_backpressure_revokes_video_without_losing_alarm_events(monkeypatch):
    monkeypatch.setattr(events, "_ACK_QUEUE_SIZE", 1)
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = stream._socket = Socket(
        {"message_id": 1}, {"message_id": 2}, {"message_id": 3, "key": "alarm.end"}
    )
    handle = Mock()
    release = asyncio.Event()

    async def ack(_):
        await release.wait()

    socket.send_json.side_effect = ack
    async with stream.video("site", "camera") as video:
        consumer = asyncio.create_task(stream._consume(socket, Mock(), handle))
        try:
            await asyncio.wait_for(video.closed.wait(), 1)
            assert stream._socket is socket and video.revoked
        finally:
            release.set()
            await consumer
    handle.assert_called_once_with(events.Event("alarm.end", None, None, False))
    assert socket.send_json.await_count == 3


async def test_close_timeout_does_not_abort_rotation():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    old = stream._socket = AsyncMock()
    new = AsyncMock()

    async def close():
        stream._mark_ready(new)
        raise asyncio.TimeoutError

    old.close.side_effect = close
    async with stream.video("site", "camera") as video:
        assert await stream._reconnect(video) is new


async def test_late_assignment_holds_reservation():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = stream._socket = AsyncMock()

    async def start():
        async with stream.video("site", "camera") as video:
            await video.control("start")

    task = asyncio.create_task(start())
    await asyncio.sleep(0)
    video = stream._video
    await video.closed.wait()
    await asyncio.sleep(0.55)
    assert stream._video is video
    video.receive({"key": "video.webrtc.session", "session_id": video.request})
    await asyncio.wait_for(task, 1)
    assert socket.send_json.await_args.args[0]["key"] == "video.webrtc.hang_up"


@pytest.mark.parametrize("error", [OSError, asyncio.TimeoutError])
async def test_failed_hang_up_preserves_cancellation(error):
    stream = events.EventStream(AsyncMock(), RequestBudget())
    stream._socket = AsyncMock()
    stream._socket.send_json.side_effect = error
    with pytest.raises(asyncio.CancelledError):
        async with stream.video("site", "camera") as video:
            video.session = "ours"
            raise asyncio.CancelledError
    assert stream._video is None
    assert stream.diagnostics()["hang_up_errors"] == 1


async def test_assignment_before_socket_close_aborts_rotation(monkeypatch):
    stream = events.EventStream(AsyncMock(), RequestBudget())
    socket = stream._socket = AsyncMock()

    async with stream.video("site", "camera") as video:
        async def send(data):
            if data["key"] == "video.webrtc.hang_up":
                socket.close.assert_not_awaited()
                assert data["session_id"] == "ours"

        socket.send_json.side_effect = send
        await video.control("start")
        rotate = stream._rotate

        async def assign_before_rotating(*args):
            video.receive(
                {
                    "key": "video.webrtc.session",
                    "request_session_id": video.request,
                    "session_id": "ours",
                }
            )
            return await rotate(*args)

        monkeypatch.setattr(stream, "_rotate", assign_before_rotating)
        with pytest.raises(RuntimeError, match="assigned during reconnect"):
            await stream._reconnect(video)

    assert [entry.args[0]["key"] for entry in socket.send_json.await_args_list] == [
        "video.webrtc.start",
        "video.webrtc.hang_up",
    ]
    socket.close.assert_not_awaited()
    assert stream._socket is socket and stream._video is None


@pytest.mark.parametrize("late_assignment", [True, False])
async def test_pending_video_keeps_event_socket_during_cooldown(monkeypatch, late_assignment):
    monkeypatch.setattr(events, "_ASSIGNMENT_GRACE", 0)
    budget = RequestBudget()
    stream = events.EventStream(AsyncMock(), budget)
    socket = stream._socket = Socket({"key": "alarm.end", "message_id": 1})
    socket.close = AsyncMock()
    deferred = asyncio.Event()
    rotate = stream._rotate

    async def observe_rotation(*args):
        rotated = await rotate(*args)
        if not rotated:
            deferred.set()
        return rotated

    monkeypatch.setattr(stream, "_rotate", observe_rotation)

    async def start_then_stop():
        async with stream.video("site", "camera") as video:
            await video.control("start")
            with pytest.raises(RateLimitError):
                budget.record(429, {"X-RateLimit-Retry-After": "120"})
            if not late_assignment:
                budget.deadline = events.time.time() + 0.2

    task = asyncio.create_task(start_then_stop())
    await asyncio.wait_for(deferred.wait(), 1)
    video = stream._video
    assert video is not None and not task.done()
    socket.close.assert_not_awaited()
    handle = Mock()
    if late_assignment:
        socket.frames += (
            {
                "key": "video.webrtc.session",
                "message_id": 2,
                "request_session_id": video.request,
                "session_id": "ours",
            },
        )
    await stream._consume(socket, Mock(), handle)
    handle.assert_called_once_with(events.Event("alarm.end", None, None, False))
    await asyncio.wait_for(task, 1)
    assert stream._video is None
    if late_assignment:
        socket.close.assert_not_awaited()
        assert stream._socket is socket
        assert any(
            sent.args[0].get("key") == "video.webrtc.hang_up"
            and sent.args[0]["session_id"] == "ours"
            for sent in socket.send_json.await_args_list
        )
    else:
        socket.close.assert_awaited_once()
        assert stream._socket is None


async def test_privacy_revokes_pending_rotation():
    stream = events.EventStream(AsyncMock(), RequestBudget())
    stream._rotating = True
    fresh = AsyncMock()

    async def open_viewer():
        async with stream.video("site", "camera"):
            pytest.fail("revoked viewer acquired a session")

    viewer = asyncio.create_task(open_viewer())
    await asyncio.sleep(0)
    stream.stop_video("site", "camera")
    stream._mark_ready(fresh)
    with pytest.raises(RuntimeError, match="Video unavailable"):
        await asyncio.wait_for(viewer, 1)
    assert stream._video is None
    fresh.send_json.assert_not_awaited()


@pytest.mark.parametrize("privacy", [False, True])
async def test_stop_during_retry_preserves_new_socket(privacy):
    stream = events.EventStream(AsyncMock(), RequestBudget())
    old = stream._socket = AsyncMock()
    fresh = AsyncMock()
    stopped = asyncio.Event()

    async def reconnect():
        stream._mark_ready(fresh)
        if privacy:
            stream.stop_video("site", "camera")
        else:
            stopped.set()

    old.close.side_effect = reconnect
    async with stream.video("site", "camera") as video:
        video.assigned.wait = AsyncMock(side_effect=asyncio.TimeoutError)
        await video.start(AsyncMock(), stopped)
    fresh.close.assert_not_awaited()
    fresh.send_json.assert_not_awaited()
    assert stream._socket is fresh and stream._video is None
