"""Offline aiohttp WebSocket handshake tests for Somfy events."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from aiohttp import ClientConnectionError, ClientSession, WSMsgType, web
from yarl import URL
from somfy_protect_api import _async_transport, events, protocol
from somfy_protect_api._async_transport import (
    ProtocolError,
    RateLimitError,
    RequestBudget,
    Token,
)
from somfy_protect_api._async_transport import (
    ConnectionError as SomfyConnectionError,
)
from somfy_protect_api.async_client import SomfyClient

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.allow_hosts(["127.0.0.1"]),
]

TOKEN = Token("fixture-access", "fixture-refresh", 4_000_000_000)


@asynccontextmanager
async def local_server(handler):
    """Run a loopback-only aiohttp server."""
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("checkpoint_error", [None, OSError], ids=["normal", "checkpoint-error"])
async def test_real_handshake_consumes_acknowledges_and_filters(checkpoint_error) -> None:
    acks = []
    ready = Mock()
    handle = Mock()

    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_str("websocket.connection.ready")
        await socket.send_json(
            {
                "key": "alarm.trespass",
                "message_id": "message-1",
                "site_id": "fixture-site",
                "device_type": "pir",
            }
        )
        await socket.send_json(
            {
                "key": "alarm.trespass",
                "message_id": "message-1",
                "site_id": "fixture-site",
                "device_type": "pir",
            }
        )
        await socket.send_json(
            {
                "key": "unapproved",
                "message_id": "message-2",
                "snapshot_url": "sensitive",
            }
        )
        for _ in range(3):
            message = await socket.receive()
            assert message.type is WSMsgType.TEXT
            acks.append(json.loads(message.data))
        await socket.close()
        return socket

    async with local_server(handler) as base_url:
        with patch.object(events, "_ENDPOINT", URL(f"{base_url}/events")):
            async with ClientSession(
                raise_for_status=True,
                trace_configs=[events.event_redirect_trace()],
            ) as session:
                changed = Mock(side_effect=checkpoint_error)
                budget = RequestBudget(changed=changed)
                stream = events.EventStream(AsyncMock(return_value=TOKEN), budget)
                connection = await stream._connect(session, TOKEN)
                async with connection as socket:
                    await stream._consume(socket, ready, handle)
                changed.assert_called_once()
                assert socket.closed
                assert connection._prepared is not None and connection._prepared.closed
                assert not session.closed

    ready.assert_called_once()
    assert [ack["message_id"] for ack in acks] == [
        "message-1",
        "message-1",
        "message-2",
    ]
    assert handle.call_args_list == [
        call(events.Event("alarm.trespass", "fixture-site", None, True))
    ]
    assert budget.diagnostics()["requests"] == 1
    assert budget.diagnostics()["status_codes"] == {"101": 1}


@pytest.mark.parametrize("status", [401, 403])
async def test_real_handshake_preserves_token_rejection_with_raise_for_status(
    status,
) -> None:
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        return web.Response(status=status)

    async with local_server(handler) as base_url:
        with patch.object(events, "_ENDPOINT", URL(f"{base_url}/events")):
            async with ClientSession(raise_for_status=True) as session:
                stream = events.EventStream(AsyncMock(), RequestBudget())
                with pytest.raises(events._RejectedToken):
                    await stream._connect(session, TOKEN)

    assert calls == 1
    assert stream.diagnostics() == {}
    assert stream._budget.diagnostics()["requests"] == 1
    assert stream._budget.diagnostics()["status_codes"] == {str(status): 1}


async def test_websocket_403_leaves_rest_token_usable(monkeypatch) -> None:
    socket_tokens = []
    rest_tokens = []
    oauth_calls = []

    async def handler(request):
        if request.path == "/events":
            socket_tokens.append(request.query["token"])
            return web.Response(status=403)
        if request.path == protocol.SITES_PATH:
            rest_tokens.append(request.headers["Authorization"])
            return web.json_response({"items": []})
        oauth_calls.append(request.path)
        return web.json_response({"error": "invalid_grant"}, status=400)

    async with local_server(handler) as base_url:
        monkeypatch.setattr(events, "_ENDPOINT", URL(f"{base_url}/events"))
        monkeypatch.setattr(events, "_backoff", lambda *_: 0)
        monkeypatch.setattr(_async_transport, "BASE_URL", base_url)
        monkeypatch.setattr(_async_transport, "SOMFY_PROTECT_TOKEN", f"{base_url}/oauth")
        async with ClientSession(trace_configs=[events.event_redirect_trace()]) as session:
            client = SomfyClient(session, TOKEN.store())
            stream = client.event_stream()
            await asyncio.wait_for(stream.run(session, Mock(), Mock()), 2)
            assert not (await client.inventory()).sites

    assert socket_tokens == [TOKEN.access, TOKEN.access]
    assert rest_tokens == [f"Bearer {TOKEN.access}"]
    assert not oauth_calls
    assert stream.diagnostics()["token_rejections"] == 2


@pytest.mark.parametrize("status", [429, 503])
async def test_real_handshake_shares_rate_limit_cooldown(status) -> None:
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        return web.Response(status=status, headers={"Retry-After": "30"})

    budget = RequestBudget()
    async with local_server(handler) as base_url:
        with patch.object(events, "_ENDPOINT", URL(f"{base_url}/events")):
            async with ClientSession(raise_for_status=True) as session:
                stream = events.EventStream(AsyncMock(), budget)
                with pytest.raises(RateLimitError):
                    await stream._connect(session, TOKEN)
                with pytest.raises(RateLimitError):
                    await stream._connect(session, TOKEN)

    assert calls == 1
    assert budget.diagnostics()["status_codes"] == {str(status): 1}
    assert budget.diagnostics()["requests"] == 1


async def test_redirect_is_rejected_before_token_reaches_target() -> None:
    redirected = 0

    async def target_handler(request):
        nonlocal redirected
        redirected += 1
        return web.Response(status=401)

    async with (
        local_server(target_handler) as target_url,
    ):
        async def redirect_handler(request):
            return web.Response(
                status=307,
                headers={"Location": f"{target_url}/events"},
            )

        async with local_server(redirect_handler) as base_url:
            with patch.object(events, "_ENDPOINT", URL(f"{base_url}/events")):
                async with ClientSession(
                    raise_for_status=True,
                    trace_configs=[events.event_redirect_trace()],
                ) as session:
                    stream = events.EventStream(AsyncMock(), RequestBudget())
                    with pytest.raises(ProtocolError, match="redirect"):
                        await stream._connect(session, TOKEN)

    assert redirected == 0
    assert stream._budget.diagnostics()["status_codes"] == {"307": 1}


async def test_listener_reconnects_after_oauth_network_error(monkeypatch) -> None:
    authorize = AsyncMock(
        side_effect=[
            SomfyConnectionError("fixture network error"),
            TOKEN,
            asyncio.CancelledError,
        ]
    )
    stream = events.EventStream(authorize, RequestBudget())
    socket = AsyncMock()
    socket.__aenter__.return_value = socket
    socket.__aiter__.return_value = iter(())
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr(stream, "_connect", connect)
    sleep = AsyncMock()
    monkeypatch.setattr(
        events,
        "asyncio",
        type("AsyncioFixture", (), {
            "sleep": sleep,
            "TimeoutError": asyncio.TimeoutError,
        }),
    )
    monkeypatch.setattr(events, "_backoff", lambda attempt, base, cap: 2**attempt)

    with pytest.raises(asyncio.CancelledError):
        await stream.run(
            Mock(trace_configs=[events.event_redirect_trace()]),
            Mock(),
            Mock(),
        )

    assert authorize.await_count == 3
    connect.assert_awaited_once()
    assert stream.diagnostics()["connection_errors"] == 1
    assert [item.args[0] for item in sleep.await_args_list] == [1, 2]


async def test_real_listener_cancellation_closes_socket() -> None:
    server_closed = asyncio.Event()
    listener_ready = asyncio.Event()

    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_str("websocket.connection.ready")
        try:
            async for _ in socket:
                pass
        finally:
            server_closed.set()
        return socket

    async with local_server(handler) as base_url:
        with patch.object(events, "_ENDPOINT", URL(f"{base_url}/events")):
            async with ClientSession(
                trace_configs=[events.event_redirect_trace()]
            ) as session:
                stream = events.EventStream(AsyncMock(return_value=TOKEN), RequestBudget())
                listener = asyncio.create_task(
                    stream.run(session, listener_ready.set, Mock())
                )
                await asyncio.wait_for(listener_ready.wait(), 2)
                listener.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await listener
                await asyncio.wait_for(server_closed.wait(), 2)


async def test_handshake_network_failure_updates_shared_diagnostics() -> None:
    budget = RequestBudget()
    session = Mock()
    session.ws_connect = Mock(side_effect=ClientConnectionError("fixture"))
    stream = events.EventStream(AsyncMock(), budget)

    with pytest.raises(ClientConnectionError):
        await stream._connect(session, TOKEN)

    assert budget.diagnostics()["requests"] == 1
    assert budget.diagnostics()["network_failures"] == 1


async def test_cancellation_waiting_for_budget_leaves_no_temporary_session():
    budget = RequestBudget()
    stream = events.EventStream(AsyncMock(), budget)
    entered = asyncio.Event()
    temporary_sessions = []
    original_init = ClientSession.__init__

    def observe_init(session, *args, **kwargs):
        original_init(session, *args, **kwargs)
        temporary_sessions.append(session)

    async def connect(session):
        entered.set()
        await stream._connect(session, TOKEN)

    async with ClientSession() as session, budget.lock:
        with patch.object(ClientSession, "__init__", observe_init):
            connection = asyncio.create_task(connect(session))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                connection.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await connection
                assert all(temporary.closed for temporary in temporary_sessions)
                assert not session.closed
                assert budget.requests == budget.network_failures == 0
            finally:
                connection.cancel()
                await asyncio.gather(connection, return_exceptions=True)
                for temporary in temporary_sessions:
                    await temporary.close()


@pytest.mark.parametrize("expire", [True, False], ids=["outer-timeout", "cancelled"])
async def test_admitted_handshake_timeout_accounting(monkeypatch, expire):
    received = asyncio.Event()
    release = asyncio.Event()

    async def handler(request):
        received.set()
        await release.wait()
        return web.Response(status=503)

    async def expire_after_admission(awaitable, timeout):
        assert timeout == 10
        handshake = asyncio.ensure_future(awaitable)
        try:
            await asyncio.wait_for(received.wait(), 2)
            return await asyncio.wait_for(handshake, 0)
        finally:
            handshake.cancel()
            await asyncio.gather(handshake, return_exceptions=True)

    if expire:
        monkeypatch.setattr(
            events,
            "asyncio",
            SimpleNamespace(wait_for=expire_after_admission, TimeoutError=asyncio.TimeoutError),
        )

    budget = RequestBudget()
    stream = events.EventStream(AsyncMock(), budget)
    async with local_server(handler) as base_url:
        with patch.object(events, "_ENDPOINT", URL(f"{base_url}/events")):
            async with ClientSession() as session:
                connection = asyncio.create_task(stream._connect(session, TOKEN))
                try:
                    await asyncio.wait_for(received.wait(), 2)
                    if expire:
                        with pytest.raises(asyncio.TimeoutError):
                            await connection
                    else:
                        connection.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await connection
                finally:
                    release.set()
                    connection.cancel()
                    await asyncio.gather(connection, return_exceptions=True)

    assert budget.requests == 1
    assert budget.network_failures == int(expire)
    assert not budget.status_codes
    assert not budget.lock.locked()


async def test_disconnect_retries_through_listener_not_aiohttp(
    monkeypatch,
) -> None:
    """A failed handshake reaches listener backoff before the next send."""
    sequence = []
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        sequence.append("request")
        if calls == 1:
            request.transport.close()
            return web.Response()
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_str("websocket.connection.ready")
        await socket.close()
        return socket

    sleeps = 0

    async def sleep(delay):
        nonlocal sleeps
        sleeps += 1
        sequence.append("sleep")
        if sleeps == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        events,
        "asyncio",
        SimpleNamespace(
            sleep=sleep,
            wait_for=asyncio.wait_for,
            TimeoutError=asyncio.TimeoutError,
        ),
    )
    monkeypatch.setattr(events, "_backoff", lambda attempt, base, cap: 1)

    budget = RequestBudget()
    async with local_server(handler) as base_url:
        with patch.object(events, "_ENDPOINT", URL(f"{base_url}/events")):
            async with ClientSession(
                trace_configs=[events.event_redirect_trace()]
            ) as session:
                stream = events.EventStream(AsyncMock(return_value=TOKEN), budget)
                with pytest.raises(asyncio.CancelledError):
                    await stream.run(session, Mock(), Mock())

    assert sequence == ["request", "sleep", "request", "sleep"]
    assert budget.diagnostics()["requests"] == 2
    assert budget.diagnostics()["network_failures"] == 1


async def test_client_close_cancels_waiting_listener() -> None:
    session = ClientSession(
        trace_configs=[events.event_redirect_trace()]
    )
    client = SomfyClient(
        session,
        {
            "access_token": TOKEN.access,
            "refresh_token": TOKEN.refresh,
            "expires_at": TOKEN.expires_at,
        },
    )
    stream = client.event_stream()
    connecting = asyncio.Event()

    async def connect(*args, **kwargs):
        connecting.set()
        await asyncio.Event().wait()

    stream._connect = AsyncMock(side_effect=connect)
    listener = asyncio.create_task(stream.run(session, Mock(), Mock()))
    await asyncio.wait_for(connecting.wait(), 2)
    client.close()
    with pytest.raises(asyncio.CancelledError):
        await listener
    await session.close()


async def test_rejected_socket_token_refreshes_only_once(monkeypatch) -> None:
    original = Token("fixture-old", "fixture-refresh", 4_000_000_000)
    refreshed = Token("fixture-new", "fixture-refresh", 4_000_000_000)
    client = SomfyClient(
        Mock(),
        {
            "access_token": original.access,
            "refresh_token": original.refresh,
            "expires_at": original.expires_at,
        },
    )
    client._transport.exchange = AsyncMock(return_value=refreshed)
    stream = client.event_stream()
    stream._connect = AsyncMock(
        side_effect=[events._RejectedToken, events._RejectedToken]
    )
    sleep = AsyncMock()
    monkeypatch.setattr(
        events,
        "asyncio",
        SimpleNamespace(
            sleep=sleep,
            wait_for=asyncio.wait_for,
            TimeoutError=asyncio.TimeoutError,
        ),
    )
    monkeypatch.setattr(events, "_backoff", lambda attempt, base, cap: 1)

    await stream.run(
        Mock(trace_configs=[events.event_redirect_trace()]),
        Mock(),
        Mock(),
    )

    client._transport.exchange.assert_awaited_once()
    assert stream._connect.await_count == 2
    assert [item.args[0] for item in sleep.await_args_list] == [1]
