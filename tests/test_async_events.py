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
        Socket("websocket.connection.ready", "websocket.error.token"),
        Socket({"key": "websocket.connection.ready"}, {"key": "websocket.error.token"}),
        Socket({"key": "websocket.connection.ready"}),
    ]
    stream = events.EventStream(authorize, RequestBudget())
    monkeypatch.setattr(
        stream, "_connect", AsyncMock(side_effect=[*sockets, asyncio.CancelledError])
    )
    sleep = AsyncMock()
    monkeypatch.setattr(
        events, "asyncio", SimpleNamespace(sleep=sleep, TimeoutError=asyncio.TimeoutError)
    )
    monkeypatch.setattr(events, "_backoff", lambda attempt, base, cap: 2**attempt)
    ready = Mock()
    with pytest.raises(asyncio.CancelledError):
        await stream.run(Socket(), ready, Mock())
    assert authorize.await_args_list == [call(None), call(original), call(None), call(None)]
    assert ready.call_count == 3
    assert [args.args[0] for args in sleep.await_args_list] == [1, 2, 4]
    assert all(socket.closed for socket in sockets)


async def test_socket_waits_for_shared_rate_limit(monkeypatch) -> None:
    budget = RequestBudget(deadline=events.time.time() + 120)
    authorize = AsyncMock()
    session = Socket()
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(
        events, "asyncio", SimpleNamespace(sleep=sleep, TimeoutError=asyncio.TimeoutError)
    )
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
