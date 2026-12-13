"""Somfy HTTP, OAuth, and privacy behavior."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from aiohttp import ClientSession
from somfy_protect_api._async_transport import (
    AuthenticationError,
    CommandError,
    ProtocolError,
    RateLimitError,
    RequestBudget,
    SomfyError,
    Transport,
)
from somfy_protect_api._async_transport import (
    ConnectionError as SomfyConnectionError,
)
from somfy_protect_api.async_client import SecurityLevel, ShutterState, SomfyClient

from .async_fixtures import (
    DEVICE,
    DEVICE_PAYLOAD,
    OAUTH,
    REFRESH_SNAPSHOT,
    SITE,
    SITE_PAYLOAD,
    SNAPSHOT,
    mock_inventory,
    mock_shutter,
    requests,
)

pytestmark = pytest.mark.asyncio

JPEG = b"\xff\xd8fixture-image\xff\xd9"


async def test_inventory(http, stored_token):
    """Read site detail and expose only well-typed device fields."""
    mock_inventory(http)
    async with ClientSession() as session:
        inventory = await SomfyClient(session, stored_token).inventory()

    assert tuple(inventory.sites) == ("fixture-site",)
    assert inventory.sites["fixture-site"].level is SecurityLevel.PARTIAL
    device = inventory.devices["fixture-site", "fixture-device"]
    assert device.camera and device.has_shutter
    assert device.shutter is ShutterState.OPEN
    assert device.online is True
    assert device.battery_low is True
    assert device.metrics == {"battery_level": 71, "wifi_level": -58}
    assert [str(url) for method, url in http.requests if method == "GET"] == [
        SITE,
        f"{SITE}/fixture-site",
        f"{SITE}/fixture-site/device",
    ]


@pytest.mark.parametrize(
    ("online_at", "offline_at", "expected"),
    [
        ("2026-01-02T09:30:00Z", "2026-01-02T10:00:00+01:00", True),
        ("2026-01-01T10:30:00Z", "2026-01-02T10:00:00Z", False),
        ("2026-01-02T10:00:00Z", "2026-01-02T10:00:00Z", None),
        ("2026-01-02T10:00:00", "2026-01-01T10:00:00Z", None),
    ],
)
async def test_connectivity_timestamps(http, stored_token, online_at, offline_at, expected):
    """Compare only complete, unambiguous cloud transition timestamps."""
    site_url = f"{SITE}/{SITE_PAYLOAD['site_id']}"
    status = {
        "last_online_at": online_at,
        "last_offline_at": offline_at,
    }
    http.get(SITE, payload={"items": [SITE_PAYLOAD]})
    http.get(site_url, payload=SITE_PAYLOAD)
    http.get(f"{site_url}/device", payload={"items": [{**DEVICE_PAYLOAD, "status": status}]})
    async with ClientSession() as session:
        inventory = await SomfyClient(session, stored_token).inventory()
    assert inventory.devices["fixture-site", "fixture-device"].online is expected


async def test_simultaneous_rejections_refresh_once(http, stored_token, fresh_token):
    """Two reads rejected with the same old access token share one refresh."""
    exchange_saves = Mock()

    http.get(SITE, status=401)
    http.post(OAUTH, payload=fresh_token)
    http.get(SITE, payload={"items": []}, repeat=2)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token, exchange_saves)
        first, second = await asyncio.wait_for(
            asyncio.gather(client.inventory(), client.inventory()), 2
        )

    assert first == second
    assert len(requests(http, "POST", OAUTH)) == 1
    form = requests(http, "POST", OAUTH)[0].kwargs["data"]
    assert form["grant_type"] == "refresh_token"
    assert form["refresh_token"] == stored_token["refresh_token"]
    assert "password" not in form
    assert [call.kwargs["headers"]["Authorization"] for call in requests(http, "GET", SITE)] == [
        "Bearer fixture-access",
        "Bearer fixture-rotated-access",
        "Bearer fixture-rotated-access",
    ]
    exchange_saves.assert_called_once()
    saved = exchange_saves.call_args.args[0]
    assert set(saved) == {"access_token", "refresh_token", "expires_at"}
    assert saved["refresh_token"] == fresh_token["refresh_token"]


async def test_invalid_refresh_does_not_fall_back_to_password(http, stored_token):
    """Only explicit sign-in can send a password grant."""
    stored_token["expires_at"] = time.time() - 1
    http.post(OAUTH, status=400, payload={"error": "invalid_grant"})
    save_token = Mock()
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token, save_token)
        with pytest.raises(AuthenticationError):
            await client.inventory()
        with pytest.raises(AuthenticationError):
            await client.inventory()

    calls = requests(http, "POST", OAUTH)
    assert len(calls) == 1
    assert calls[0].kwargs["data"]["grant_type"] == "refresh_token"
    assert "password" not in calls[0].kwargs["data"]
    assert not requests(http, "GET", SITE)
    save_token.assert_not_called()


async def test_close_rejects_late_token_write(http, stored_token, fresh_token):
    """An OAuth request already in flight cannot write tokens after unloading."""
    started = asyncio.Event()
    release = asyncio.Event()
    save_token = Mock()
    exchange = Transport.exchange

    async def synchronize_exchange(self, *args, **kwargs):
        started.set()
        await release.wait()
        return await exchange(self, *args, **kwargs)

    http.post(OAUTH, payload=fresh_token)
    stored_token["expires_at"] = time.time() - 1
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token, save_token)
        with patch.object(Transport, "exchange", synchronize_exchange):
            task = asyncio.create_task(client.inventory())
            try:
                await asyncio.wait_for(started.wait(), 2)
                client.close()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        with pytest.raises(SomfyError, match="unloaded"):
            await client.inventory()
        assert not session.closed
    save_token.assert_not_called()
    assert not requests(http, "GET", SITE)


async def test_http_429_suppresses_subsequent_io(http, stored_token):
    """Honor provider backoff without further HTTP requests."""
    http.get(SITE, status=429, headers={"Retry-After": "45"})
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        with pytest.raises(RateLimitError) as first:
            await client.inventory()
        with pytest.raises(RateLimitError) as subsequent:
            await client.inventory()

    assert first.value.retry_after == pytest.approx(45, abs=1)
    assert 0 < subsequent.value.retry_after <= 45
    assert len(requests(http, "GET", SITE)) == 1


async def test_get_retries_one_connection_error(http, stored_token):
    """Retry reads once on transient network failures."""
    http.get(SITE, exception=aiohttp.ClientConnectionError("fixture-connection-error"))
    http.get(SITE, payload={"items": []})
    async with ClientSession() as session:
        assert not (await SomfyClient(session, stored_token).inventory()).sites
    assert len(requests(http, "GET", SITE)) == 2


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"status": 401}, CommandError),
        ({"status": 503}, SomfyConnectionError),
        (
            {"exception": aiohttp.ClientConnectionError("fixture-connection-error")},
            SomfyConnectionError,
        ),
    ],
)
async def test_commands_are_never_retried(
    http, stored_token, fresh_token, response, error
):
    """Even ambiguous errors must never repeat an alarm or shutter command."""
    alarm_url = f"{SITE}/fixture-site/security"
    shutter_url = f"{DEVICE}/action"
    http.put(alarm_url, **response)
    http.post(shutter_url, **response)
    if response == {"status": 401}:
        http.post(OAUTH, payload=fresh_token)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        with pytest.raises(error):
            await client.set_security("fixture-site", SecurityLevel.PARTIAL)
        with pytest.raises(error):
            await client.set_shutter("fixture-site", "fixture-device", closed=True)

    alarm = requests(http, "PUT", alarm_url)
    shutter = requests(http, "POST", shutter_url)
    assert len(alarm) == len(shutter) == 1
    assert alarm[0].kwargs["json"] == {"status": "partial"}
    assert shutter[0].kwargs["json"] == {"action": "shutter_close"}
    assert len(requests(http, "POST", OAUTH)) == int(response == {"status": 401})


@pytest.mark.parametrize(("shutter", "lost"), [("closed", False), (None, False), ("opened", True)])
async def test_snapshot_and_capture_require_confirmed_open_shutter(
    http, stored_token, shutter, lost
):
    """Both snapshot reads and captures stop before accessing the image API."""
    mock_shutter(http, shutter, lost=lost)
    mock_shutter(http, shutter, lost=lost)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        assert await client.snapshot("fixture-site", "fixture-device") is None
        assert not await client.refresh_snapshot("fixture-site", "fixture-device")
    assert not requests(http, "POST", SNAPSHOT)
    assert not requests(http, "POST", REFRESH_SNAPSHOT)


async def test_snapshots_are_not_reused_after_closing(http, stored_token):
    """A previously shown JPEG must not survive the next closed-shutter check."""
    mock_shutter(http, "opened")
    http.post(SNAPSHOT, body=JPEG, content_type="image/jpeg")
    mock_shutter(http, "opened")
    mock_shutter(http, "closed")
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        assert await client.snapshot("fixture-site", "fixture-device") == JPEG
        assert await client.snapshot("fixture-site", "fixture-device") is None
    assert len(requests(http, "POST", SNAPSHOT)) == 1


async def test_snapshot_is_discarded_if_shutter_closes_during_request(http, stored_token):
    """Check fresh device state immediately before returning a received JPEG."""
    mock_shutter(http, "opened")
    http.post(SNAPSHOT, body=JPEG, content_type="image/jpeg")
    mock_shutter(http, "closed")
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        assert await client.snapshot("fixture-site", "fixture-device") is None


async def test_invalid_jpeg_cannot_be_returned(http, stored_token):
    """Do not return non-JPEG data received from the snapshot endpoint."""
    mock_shutter(http, "opened")
    http.post(SNAPSHOT, body=b"fixture-invalid-image", content_type="image/jpeg")
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        with pytest.raises(ProtocolError, match="Invalid Somfy JPEG"):
            await client.snapshot("fixture-site", "fixture-device")


@pytest.mark.parametrize(
    "response", [{"status": 204}, {"exception": aiohttp.ServerDisconnectedError()}]
)
async def test_pending_close_blocks_stale_open_state(http, stored_token, response):
    """Treat stale open reports after a close request as unsafe until closed is observed."""
    http.post(f"{DEVICE}/action", **response)
    for shutter in ("opened", "closed", "opened", "opened"):
        mock_shutter(http, shutter)
    http.post(SNAPSHOT, body=JPEG, content_type="image/jpeg")
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        if "exception" in response:
            transport_rest = client._transport.rest

            async def dispatched_failure(*args, **kwargs):
                return await transport_rest(*args, **kwargs)

            with (
                patch.object(client._transport, "rest", dispatched_failure),
                pytest.raises(SomfyConnectionError),
            ):
                await client.set_shutter(
                    "fixture-site", "fixture-device", closed=True
                )
        else:
            await client.set_shutter("fixture-site", "fixture-device", closed=True)
        assert await client.snapshot("fixture-site", "fixture-device") is None
        assert await client.snapshot("fixture-site", "fixture-device") is None
        assert not requests(http, "POST", SNAPSHOT)
        assert await client.snapshot("fixture-site", "fixture-device") is None
    assert not requests(http, "POST", SNAPSHOT)


async def test_single_send_middleware_translates_aiohttp_retryable_errors(http, stored_token):
    """An aiohttp retryable connection error cannot replay the PUT via middleware."""
    alarm_url = f"{SITE}/fixture-site/security"
    http.put(alarm_url, status=204)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        await client.set_security("fixture-site", SecurityLevel.PARTIAL)

    call = requests(http, "PUT", alarm_url)[0]
    (middleware,) = call.kwargs["middlewares"]
    request = Mock()
    handler = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
    with pytest.raises(SomfyConnectionError):
        await middleware(request, handler)
    handler.assert_awaited_once_with(request)


async def test_close_intent_blocks_snapshot_before_media_lock(stored_token):
    """A queued close prevents an in-flight JPEG from escaping."""
    image_started = asyncio.Event()
    release_image = asyncio.Event()
    close_reserved = asyncio.Event()
    client = SomfyClient(Mock(), stored_token)
    camera = Mock(shutter=ShutterState.OPEN, online=True)
    client._camera = AsyncMock(return_value=camera)
    rest = AsyncMock(return_value=b"")

    async def controlled_rest(request, **kwargs):
        if request.path.endswith("/snapshot"):
            image_started.set()
            await release_image.wait()
            return JPEG
        return await rest(request, **kwargs)

    client._rest = controlled_rest
    reserve = client._reserve_shutter_intent

    def observe_reservation(key, *, closed):
        sequence = reserve(key, closed=closed)
        if closed:
            close_reserved.set()
        return sequence

    client._reserve_shutter_intent = observe_reservation
    snapshot = asyncio.create_task(
        client.snapshot("fixture-site", "fixture-device")
    )
    await asyncio.wait_for(image_started.wait(), 2)
    close = asyncio.create_task(
        client.set_shutter("fixture-site", "fixture-device", closed=True)
    )
    await asyncio.wait_for(close_reserved.wait(), 2)

    release_image.set()
    assert await snapshot is None
    await close
    rest.assert_awaited_once()


async def test_newer_queued_close_survives_older_open_command(stored_token):
    """An older open cannot erase a close intent queued behind it."""
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    client._camera = AsyncMock(
        return_value=Mock(shutter=ShutterState.OPEN, online=True)
    )
    client._rest = AsyncMock(return_value=b"")
    reserved = asyncio.Queue()
    reserve = client._reserve_shutter_intent

    def observe_reservation(reserved_key, *, closed):
        sequence = reserve(reserved_key, closed=closed)
        reserved.put_nowait((closed, sequence))
        return sequence

    client._reserve_shutter_intent = observe_reservation
    await client._media_lock.acquire()
    commands = []
    for closed in (True, False, True):
        commands.append(
            asyncio.create_task(
                client.set_shutter(key[0], key[1], closed=closed)
            )
        )
        assert (await asyncio.wait_for(reserved.get(), 2))[0] is closed
    client._media_lock.release()
    await asyncio.gather(*commands)

    assert client._closing == {key}
    assert client._shutter_intent[key] == (3, True)
    assert await client.snapshot(key[0], key[1]) is None
    assert [call.args[0].payload for call in client._rest.await_args_list] == [
        {"action": "shutter_close"},
        {"action": "shutter_open"},
        {"action": "shutter_close"},
    ]


async def test_cancelled_or_failed_close_intent_remains_safe(stored_token):
    """Cancellation and command failure never make the camera implicitly open."""
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    registered = asyncio.Event()
    reserve = client._reserve_shutter_intent

    def observe_reservation(reserved_key, *, closed):
        sequence = reserve(reserved_key, closed=closed)
        registered.set()
        return sequence

    client._reserve_shutter_intent = observe_reservation
    await client._media_lock.acquire()
    close = asyncio.create_task(
        client.set_shutter(key[0], key[1], closed=True)
    )
    await asyncio.wait_for(registered.wait(), 2)
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close
    client._media_lock.release()
    assert key in client._closing

    async def failed_after_dispatch(*args, **kwargs):
        raise SomfyConnectionError("fixture")

    client._rest = AsyncMock(side_effect=failed_after_dispatch)
    with pytest.raises(SomfyConnectionError):
        await client.set_shutter(key[0], key[1], closed=True)
    assert key in client._closing
    assert client._shutter_intent[key] == (2, True)


async def test_failed_open_does_not_clear_close_intent(stored_token):
    """An ambiguous failed open cannot make a pending close look open."""
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    client._rest = AsyncMock(
        side_effect=[b"", SomfyConnectionError("fixture network error")]
    )

    await client.set_shutter(key[0], key[1], closed=True)
    with pytest.raises(SomfyConnectionError):
        await client.set_shutter(key[0], key[1], closed=False)

    assert client._closing == {key}


async def test_pending_open_invalidates_older_close_confirmation(stored_token):
    """A stale CLOSED response cannot clear a close while opening is pending."""
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    open_started = asyncio.Event()
    release_open = asyncio.Event()

    async def rest(request, **kwargs):
        if request.payload == {"action": "shutter_open"}:
            open_started.set()
            await release_open.wait()
            raise SomfyConnectionError("fixture network error")
        return b""

    client._rest = rest
    await client.set_shutter(key[0], key[1], closed=True)
    opening = asyncio.create_task(
        client.set_shutter(key[0], key[1], closed=False)
    )
    await asyncio.wait_for(open_started.wait(), 2)
    assert client._closing == {key}

    release_open.set()
    with pytest.raises(SomfyConnectionError):
        await opening
    client._camera = AsyncMock(
        return_value=Mock(shutter=ShutterState.OPEN, online=True)
    )
    assert await client.snapshot(key[0], key[1]) is None


async def test_close_cancelled_before_dispatch_remains_latched(stored_token):
    """Cancellation before HTTP dispatch cannot create a closed confirmation."""
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    waiting = asyncio.Event()

    async def rest(token, method, path, **kwargs):
        waiting.set()
        await asyncio.Event().wait()

    client._transport.rest = rest
    closing = asyncio.create_task(
        client.set_shutter(key[0], key[1], closed=True)
    )
    await asyncio.wait_for(waiting.wait(), 2)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    assert client._closing == {key}


async def test_stale_closed_response_cannot_clear_newer_close(stored_token):
    """A response fetched for an older close cannot confirm a newer request."""
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    read_started = asyncio.Event()
    release_read = asyncio.Event()

    async def rest(request, **kwargs):
        if request.method == "GET":
            read_started.set()
            await release_read.wait()
            return json.dumps(
                {
                    **DEVICE_PAYLOAD,
                    "status": {
                        **DEVICE_PAYLOAD["status"],
                        "shutter_state": "closed",
                    },
                }
            ).encode()
        return b""

    client._rest = rest
    await client.set_shutter(key[0], key[1], closed=True)
    stale_read = asyncio.create_task(client._camera(key[0], key[1]))
    await asyncio.wait_for(read_started.wait(), 2)
    await client.set_shutter(key[0], key[1], closed=True)
    release_read.set()
    await stale_read

    assert client._closing == {key}
    assert client._shutter_intent[key] == (2, True)


async def test_refresh_rechecks_token_after_auth_lock(stored_token):
    """A refresh queued behind login cannot exchange or overwrite the old token."""
    client = SomfyClient(Mock(), stored_token, Mock())
    old = client._token
    assert old is not None
    fresh = type(old)("login-access", "login-refresh", time.time() + 3600)
    password_exchange_started = asyncio.Event()
    release_login = asyncio.Event()
    exchange = AsyncMock()

    async def controlled_exchange(
        *, username="", password="", previous=None, validate=None
    ):
        if previous is None:
            password_exchange_started.set()
            await release_login.wait()
            return fresh
        raise AssertionError("stale token must not be exchanged")

    exchange.side_effect = controlled_exchange
    client._transport.exchange = exchange
    client._rest = AsyncMock(return_value=b'{"items":[]}')
    login = asyncio.create_task(client.login("fixture-user", "fixture-password"))
    await asyncio.wait_for(password_exchange_started.wait(), 2)
    refresh = asyncio.create_task(client._refresh(old, rejected=True))
    loop = asyncio.get_running_loop()
    refresh_waiting = asyncio.Event()
    loop.call_soon(refresh_waiting.set)
    await refresh_waiting.wait()
    release_login.set()

    assert await refresh is fresh
    await login
    assert client._token is fresh
    exchange.assert_awaited_once_with(
        username="fixture-user",
        password="fixture-password",
        validate=client._check_open,
    )


async def test_refresh_uses_replacement_token_when_it_also_needs_refresh(
    stored_token,
):
    """A replacement token is refreshed instead of reviving the stale credential."""
    client = SomfyClient(Mock(), stored_token)
    old = client._token
    assert old is not None
    replacement = type(old)("replacement-access", "replacement-refresh", 0)
    refreshed = type(old)("refreshed-access", "refreshed-refresh", time.time() + 3600)
    client._token = replacement
    client._transport.exchange = AsyncMock(return_value=refreshed)

    result = await client._refresh(old, rejected=True)

    assert result is refreshed
    assert client._token is refreshed
    client._transport.exchange.assert_awaited_once_with(
        previous=replacement,
        validate=client._check_open,
    )


async def test_rejected_command_refreshes_before_next_dispatch(stored_token):
    """A command 401 refreshes the next operation without replaying the command."""
    client = SomfyClient(Mock(), stored_token)
    rejected = client._token
    assert rejected is not None
    fresh = type(rejected)(
        "fixture-new-access",
        "fixture-new-refresh",
        time.time() + 3600,
    )
    client._transport.rest = AsyncMock(
        side_effect=[AuthenticationError("fixture rejected"), b""]
    )
    client._transport.exchange = AsyncMock(return_value=fresh)

    with pytest.raises(CommandError):
        await client.set_security("fixture-site", SecurityLevel.PARTIAL)
    await client.set_security("fixture-site", SecurityLevel.PARTIAL)

    client._transport.exchange.assert_awaited_once_with(
        previous=rejected,
        validate=client._check_open,
    )
    assert [
        call.args[0] for call in client._transport.rest.await_args_list
    ] == [rejected, fresh]


async def test_budget_wait_revalidates_token_before_command(
    http, stored_token
):
    """A queued command uses the token installed while it waited for admission."""
    budget = RequestBudget()
    old = SomfyClient(Mock(), stored_token)._token
    assert old is not None
    fresh = type(old)("fixture-new-access", "fixture-new-refresh", time.time() + 3600)
    http.put(f"{SITE}/fixture-site/security", status=204)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token, budget=budget)
        await budget.lock.acquire()
        command = asyncio.create_task(
            client.set_security("fixture-site", SecurityLevel.PARTIAL)
        )
        await asyncio.sleep(0)
        client._token = fresh
        budget.lock.release()
        await command

    call = requests(http, "PUT", f"{SITE}/fixture-site/security")[0]
    assert call.kwargs["headers"]["Authorization"] == "Bearer fixture-new-access"


async def test_close_cancels_command_waiting_for_budget(http, stored_token):
    """Unload cancels a request before it can leave the shared queue."""
    budget = RequestBudget()
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token, budget=budget)
        await budget.lock.acquire()
        command = asyncio.create_task(
            client.set_security("fixture-site", SecurityLevel.PARTIAL)
        )
        await asyncio.sleep(0)
        client.close()
        budget.lock.release()
        with pytest.raises(asyncio.CancelledError):
            await command

    assert not requests(http, "PUT", f"{SITE}/fixture-site/security")


async def test_second_get_401_marks_refreshed_token_rejected(
    http, stored_token, fresh_token
):
    """A failed refreshed GET cannot leave a known-bad token usable."""
    http.get(SITE, status=401)
    http.post(OAUTH, payload=fresh_token)
    http.get(SITE, status=401)
    second = {
        "access_token": "fixture-second-access",
        "refresh_token": "fixture-second-refresh",
        "expires_in": 3600,
    }
    http.post(OAUTH, payload=second)
    http.put(f"{SITE}/fixture-site/security", status=204)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        with pytest.raises(AuthenticationError):
            await client.inventory()
        await client.set_security("fixture-site", SecurityLevel.PARTIAL)

    assert len(requests(http, "POST", OAUTH)) == 2
    command = requests(http, "PUT", f"{SITE}/fixture-site/security")[0]
    assert command.kwargs["headers"]["Authorization"] == "Bearer fixture-second-access"


async def test_latest_open_only_releases_matching_camera_guard(stored_token):
    """A successful open clears only its camera and only when still current."""
    first = ("fixture-site", "camera-one")
    second = ("fixture-site", "camera-two")
    client = SomfyClient(Mock(), stored_token)
    client._rest = AsyncMock(return_value=b"")

    await client.set_shutter(*first, closed=True)
    await client.set_shutter(*second, closed=True)
    await client.set_shutter(*first, closed=False)

    assert first not in client._closing
    assert second in client._closing


async def test_blocked_media_skips_device_poll(stored_token):
    """A local close guard avoids unnecessary cloud state polling."""
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    client._camera = AsyncMock()
    client._closing.add(key)

    assert await client.snapshot(*key) is None
    assert await client.refresh_snapshot(*key) is False
    client._camera.assert_not_awaited()


@pytest.mark.parametrize("refresh", [False, True])
async def test_close_reserved_after_camera_check_blocks_media_dispatch(
    stored_token, refresh
):
    """Close intent is rechecked when a media request is admitted."""
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    client._camera = AsyncMock(
        return_value=Mock(shutter=ShutterState.OPEN, online=True)
    )
    checked = False

    async def rest(request, **kwargs):
        if request.method == "POST":
            nonlocal checked
            kwargs["validate"]()
            client._closing.add(key)
            kwargs["validate"]()
            checked = True
        return JPEG

    client._rest = rest
    if refresh:
        assert await client.refresh_snapshot(*key) is False
    else:
        assert await client.snapshot(*key) is None
    assert checked is False
