"""Offline aiohttp transport semantics for async Somfy requests."""

import asyncio
from contextlib import asynccontextmanager
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientSession, TCPConnector, TraceConfig, web
from somfy_protect_api import _async_transport as transport_module
from somfy_protect_api import protocol
from somfy_protect_api._async_transport import (
    CommandError,
    RateLimitError,
    RequestBudget,
)
from somfy_protect_api._async_transport import (
    ConnectionError as SomfyConnectionError,
)
from somfy_protect_api.async_client import SecurityLevel, SomfyClient
from tests.async_fixtures import DEVICE_PAYLOAD

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.allow_hosts(["127.0.0.1"]),
]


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


@pytest.mark.parametrize("status", [401, 403])
async def test_external_raise_for_status_session_still_refreshes(
    stored_token, fresh_token, status
):
    """Per-request status control preserves 401/403 refresh semantics."""
    calls = defaultdict(int)

    async def handler(request):
        calls[(request.method, request.path)] += 1
        if request.path == "/oauth/token":
            return web.json_response(fresh_token)
        if request.path == protocol.SITES_PATH and calls[(request.method, request.path)] == 1:
            return web.Response(status=status)
        return web.json_response({"items": []})

    async with local_server(handler) as base_url:
        with (
            patch.object(transport_module, "BASE_URL", base_url),
            patch.object(
                transport_module, "SOMFY_PROTECT_TOKEN", f"{base_url}/oauth/token"
            ),
        ):
            async with ClientSession(raise_for_status=True) as session:
                await SomfyClient(session, stored_token).inventory()

    assert calls[("GET", protocol.SITES_PATH)] == 2
    assert calls[("POST", "/oauth/token")] == 1


async def test_403_on_non_root_endpoint_is_not_an_auth_failure(stored_token):
    """Only the established root-site 403 maps to token refresh."""
    calls = defaultdict(int)

    async def handler(request):
        calls[(request.method, request.path)] += 1
        if request.path == "/oauth/token":
            return web.json_response({})
        return web.Response(status=403)

    async with local_server(handler) as base_url:
        with (
            patch.object(transport_module, "BASE_URL", base_url),
            patch.object(
                transport_module, "SOMFY_PROTECT_TOKEN", f"{base_url}/oauth/token"
            ),
        ):
            async with ClientSession(raise_for_status=True) as session:
                client = SomfyClient(session, stored_token)
                with pytest.raises(CommandError):
                    await client._rest(protocol.get_site("fixture-site"))

    assert calls[("POST", "/oauth/token")] == 0
    assert calls[("GET", "/v3/site/fixture-site")] == 1


@pytest.mark.parametrize("status", [429, 503])
async def test_external_session_honors_shared_retry_after_cooldown(
    stored_token, status
):
    """Actual aiohttp responses populate the shared cross-client deadline."""
    calls = defaultdict(int)

    async def handler(request):
        calls[(request.method, request.path)] += 1
        return web.Response(status=status, headers={"Retry-After": "30"})

    async with local_server(handler) as base_url:
        budget = RequestBudget()
        with patch.object(transport_module, "BASE_URL", base_url):
            async with ClientSession(raise_for_status=True) as session:
                first = SomfyClient(session, stored_token, budget=budget)
                second = SomfyClient(session, stored_token, budget=budget)
                with pytest.raises(RateLimitError):
                    await first.inventory()
                with pytest.raises(RateLimitError):
                    await second.inventory()

    assert calls[("GET", protocol.SITES_PATH)] == 1
    assert budget.diagnostics()["status_codes"] == {str(status): 1}


async def test_external_session_bounds_get_retries_only(stored_token):
    """Read retries stop at three attempts and commands are sent once."""
    calls = defaultdict(int)

    async def handler(request):
        calls[(request.method, request.path)] += 1
        return web.Response(status=503)

    async with local_server(handler) as base_url:
        with (
            patch.object(transport_module, "BASE_URL", base_url),
            patch.object(
                transport_module,
                "asyncio",
                SimpleNamespace(
                    Lock=asyncio.Lock,
                    sleep=AsyncMock(),
                    TimeoutError=asyncio.TimeoutError,
                ),
            ),
            patch.object(
                transport_module.random,
                "uniform",
                side_effect=lambda low, high: high,
            ),
        ):
            async with ClientSession(raise_for_status=True) as session:
                client = SomfyClient(session, stored_token)
                with pytest.raises(SomfyConnectionError):
                    await client.inventory()
                with pytest.raises(SomfyConnectionError):
                    await client.set_security(
                        "fixture-site", SecurityLevel.PARTIAL
                    )

    assert calls[("GET", protocol.SITES_PATH)] == 3
    assert calls[("PUT", "/v3/site/fixture-site/security")] == 1


async def test_actual_401_refresh_failure_does_not_replay_command(stored_token):
    """An auth-refused command remains a single-attempt operation."""
    calls = defaultdict(int)

    async def handler(request):
        calls[(request.method, request.path)] += 1
        if request.path == "/oauth/token":
            return web.json_response(
                {"error": "invalid_grant"},
                status=400,
            )
        return web.Response(status=401)

    async with local_server(handler) as base_url:
        with (
            patch.object(transport_module, "BASE_URL", base_url),
            patch.object(
                transport_module, "SOMFY_PROTECT_TOKEN", f"{base_url}/oauth/token"
            ),
        ):
            async with ClientSession(raise_for_status=True) as session:
                client = SomfyClient(session, stored_token)
                with pytest.raises(CommandError):
                    await client.set_security(
                        "fixture-site", SecurityLevel.PARTIAL
                    )

    assert calls[("PUT", "/v3/site/fixture-site/security")] == 1
    assert calls[("POST", "/oauth/token")] == 0


@pytest.mark.parametrize("refresh", [False, True], ids=["snapshot", "refresh-capture"])
async def test_close_cancels_media_queued_in_connector(stored_token, refresh, monkeypatch):
    monkeypatch.setattr("somfy_protect_api.async_client.SHUTTER_CONFIRM_DELAYS", (0,))
    camera = ("fixture-site", "fixture-device")
    media_path = protocol.snapshot(*camera, refresh=refresh).path
    camera_path = protocol.get_device(*camera).path
    close_path = protocol.device_action(*camera, "shutter_close").path
    media_start = asyncio.Event()
    occupying = asyncio.Event()
    release = asyncio.Event()
    queued = asyncio.Event()
    reserved = asyncio.Event()
    posts = []

    async def handler(request):
        if request.path == "/occupy":
            occupying.set()
            await release.wait()
            return web.Response()
        if request.path == camera_path:
            status = dict(DEVICE_PAYLOAD["status"])
            if close_path in posts:
                status["shutter_state"] = "closed"
            return web.json_response({**DEVICE_PAYLOAD, "status": status})
        posts.append(request.path)
        if request.path == close_path:
            assert await request.json() == {"action": "shutter_close"}
        return web.Response(status=204)

    trace = TraceConfig()

    async def wait_for_occupied_slot(session, context, params):
        if params.url.path == media_path:
            media_start.set()
            await occupying.wait()
            context.media = True

    async def observe_queue(session, context, params):
        if getattr(context, "media", False):
            queued.set()

    trace.on_request_start.append(wait_for_occupied_slot)
    trace.on_connection_queued_start.append(observe_queue)

    async with local_server(handler) as base_url:
        with patch.object(transport_module, "BASE_URL", base_url):
            async with ClientSession(
                connector=TCPConnector(limit=1), trace_configs=[trace]
            ) as session:
                client = SomfyClient(session, stored_token)
                async def close_shutter():
                    reserved.set()
                    return await client.set_shutter(*camera, closed=True)

                async def occupy_slot():
                    async with session.get(f"{base_url}/occupy") as response:
                        await response.read()

                operation = client.refresh_snapshot if refresh else client.snapshot
                tasks = [asyncio.create_task(operation(*camera))]
                try:
                    # Let camera state resolve before occupying the only connection.
                    await asyncio.wait_for(media_start.wait(), 2)
                    tasks.append(asyncio.create_task(occupy_slot()))
                    await asyncio.wait_for(queued.wait(), 2)
                    tasks.append(asyncio.create_task(close_shutter()))
                    await asyncio.wait_for(reserved.wait(), 2)
                    release.set()
                    media, _, confirmed = await asyncio.wait_for(asyncio.gather(*tasks), 2)
                finally:
                    release.set()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

    assert posts == [close_path]
    assert confirmed is True
    assert media is (False if refresh else None)
