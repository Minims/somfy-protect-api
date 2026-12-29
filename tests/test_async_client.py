"""Somfy HTTP, OAuth, and privacy behavior."""

import asyncio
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


@pytest.mark.parametrize("has_session", [False, True])
@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"status": 403}, AuthenticationError),
        ({"payload": {}}, ProtocolError),
        ({"payload": {"items": [SITE_PAYLOAD, {}]}}, ProtocolError),
    ],
)
async def test_failed_login_keeps_candidate_inactive(
    http, stored_token, fresh_token, has_session, response, error
):
    http.post(OAUTH, payload=fresh_token)
    http.get(SITE, **response)
    if has_session:
        http.get(SITE, payload={"items": []})

    async with ClientSession() as session:
        client = SomfyClient(session, stored_token if has_session else None)
        with pytest.raises(error):
            await client.login("fixture-user", "fixture-password")
        if has_session:
            assert not (await client.inventory()).sites
        else:
            with pytest.raises(AuthenticationError, match="session is missing"):
                await client.inventory()

    assert len(requests(http, "POST", OAUTH)) == 1
    headers = [call.kwargs["headers"]["Authorization"] for call in requests(http, "GET", SITE)]
    assert headers == ["Bearer fixture-rotated-access"] + ["Bearer fixture-access"] * has_session


@pytest.mark.parametrize("failure_at", [2, 3], ids=["response", "lifetime"])
async def test_checkpoint_failure_preserves_rotation(http, stored_token, fresh_token, failure_at):
    stored_token["expires_at"] = 0
    http.post(OAUTH, payload=fresh_token)
    http.get(SITE, payload={"items": []})
    save_token = Mock()

    def checkpoint():
        if changed.call_count == failure_at:
            raise OSError

    changed = Mock(side_effect=checkpoint)

    async with ClientSession() as session:
        budget = RequestBudget(changed=changed)
        client = SomfyClient(session, stored_token, save_token, budget=budget)
        await client.inventory()

    save_token.assert_called_once()
    assert save_token.call_args.args[0]["refresh_token"] == fresh_token["refresh_token"]
    assert len(requests(http, "POST", OAUTH)) == 1


async def test_failed_save_is_retried_before_using_rotated_token(http, stored_token, fresh_token):
    stored_token["expires_at"] = time.time() - 1
    http.post(OAUTH, payload=fresh_token)
    http.get(SITE, payload={"items": []}, repeat=2)
    save_token = Mock(side_effect=[OSError("fixture save failure"), OSError, None])

    async with ClientSession() as session:
        client = SomfyClient(session, stored_token, save_token)
        for _ in range(2):
            with pytest.raises(OSError):
                await client.inventory()
            assert not requests(http, "GET", SITE)
        await client.inventory()
        await client.inventory()

    assert len(requests(http, "POST", OAUTH)) == 1
    assert [call.kwargs["headers"]["Authorization"] for call in requests(http, "GET", SITE)] == [
        "Bearer fixture-rotated-access",
        "Bearer fixture-rotated-access",
    ]
    assert save_token.call_count == 3
    assert save_token.call_args_list == [save_token.call_args] * 3
    assert save_token.call_args.args[0]["refresh_token"] == fresh_token["refresh_token"]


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


async def test_reboot_device(http, stored_token):
    url = f"{DEVICE}/action"
    http.post(url, status=204)
    async with ClientSession() as session:
        await SomfyClient(session, stored_token).reboot_device(
            "fixture-site", "fixture-device"
        )

    (reboot,) = requests(http, "POST", url)
    assert reboot.kwargs["json"] == {"action": "reboot"}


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
async def test_reboot_device_is_never_retried(http, stored_token, response, error):
    url = f"{DEVICE}/action"
    http.post(url, **response)
    async with ClientSession() as session:
        with pytest.raises(error):
            await SomfyClient(session, stored_token).reboot_device(
                "fixture-site", "fixture-device"
            )

    assert len(requests(http, "POST", url)) == 1
    assert not requests(http, "POST", OAUTH)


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


OUTDOOR_CAMERA = {
    **DEVICE_PAYLOAD,
    "device_definition": {"type": "camera", "label": "Somfy Outdoor Camera"},
    "video_backend": "webrtc",
    "status": {"device_lost": False},
}


async def test_media_without_shutter(http, stored_token):
    key = ("fixture-site", "fixture-device")
    http.get(DEVICE, payload=OUTDOOR_CAMERA, repeat=True)
    http.post(SNAPSHOT, body=JPEG, content_type="image/jpeg")
    http.post(REFRESH_SNAPSHOT, status=204)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        assert await client.snapshot(*key) == JPEG
        assert await client.refresh_snapshot(*key)
        assert await client.video_ready(*key)


@pytest.mark.parametrize(("lost", "backend"), [(True, "webrtc"), (False, None)])
async def test_video_without_shutter_requires_available_webrtc(http, stored_token, lost, backend):
    data = {**OUTDOOR_CAMERA, "video_backend": backend, "status": {"device_lost": lost}}
    http.get(DEVICE, payload=data)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        assert not await client.video_ready("fixture-site", "fixture-device")


@pytest.mark.parametrize("model", ["Indoor Camera", "Somfy Outdoor Camera", "Unknown Camera"])
async def test_missing_state_after_closed_blocks_media(http, stored_token, model):
    key = ("fixture-site", "fixture-device")
    data = {**OUTDOOR_CAMERA, "device_definition": {"type": "camera", "label": model}}
    closed = {**data, "status": {"device_lost": False, "shutter_state": "closed"}}
    http.get(DEVICE, payload=closed)
    http.get(DEVICE, payload=data, repeat=True)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        assert not await client.video_ready(*key)
        assert await client.snapshot(*key) is None
        assert not await client.refresh_snapshot(*key)
        assert not await client.video_ready(*key)
    assert not requests(http, "POST", SNAPSHOT)
    assert not requests(http, "POST", REFRESH_SNAPSHOT)


async def test_unknown_shutter_capability_blocks_media(http, stored_token):
    data = {**OUTDOOR_CAMERA, "device_definition": {"type": "camera"}}
    http.get(DEVICE, payload=data, repeat=True)
    key = ("fixture-site", "fixture-device")
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        assert await client.snapshot(*key) is None
        assert not await client.refresh_snapshot(*key)
        assert not await client.video_ready(*key)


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


@pytest.mark.parametrize("refresh", [False, True])
async def test_external_open_restores_media_after_local_close(
    http, stored_token, monkeypatch, refresh
):
    """Only fresh Somfy state governs access once the command finishes."""
    monkeypatch.setattr("somfy_protect_api.async_client.SHUTTER_CONFIRM_DELAYS", (0,))
    http.post(f"{DEVICE}/action", status=204)
    mock_shutter(http, "closed")  # confirmation for the local command
    mock_shutter(http, "closed")  # deny the first media request
    mock_shutter(http, "opened")  # the Somfy app opened the shutter
    if refresh:
        http.post(REFRESH_SNAPSHOT, status=204)
    else:
        http.post(SNAPSHOT, body=JPEG, content_type="image/jpeg")
        mock_shutter(http, "opened")

    key = ("fixture-site", "fixture-device")
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        media = client.refresh_snapshot if refresh else client.snapshot
        assert await client.set_shutter(*key, closed=True)
        assert not await media(*key)
        assert await media(*key) == (True if refresh else JPEG)

    assert len(requests(http, "POST", f"{DEVICE}/action")) == 1
    assert len(requests(http, "POST", REFRESH_SNAPSHOT if refresh else SNAPSHOT)) == 1


@pytest.mark.parametrize("closed", [False, True])
async def test_unconfirmed_shutter_command_is_reported_without_replay(
    http, stored_token, monkeypatch, closed
):
    monkeypatch.setattr("somfy_protect_api.async_client.SHUTTER_CONFIRM_DELAYS", (0, 0))
    http.post(f"{DEVICE}/action", status=204)
    mock_shutter(http, None)
    mock_shutter(http, "opened" if closed else "closed")
    mock_shutter(http, "opened")
    http.post(REFRESH_SNAPSHOT, status=204)

    key = ("fixture-site", "fixture-device")
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        assert await client.set_shutter(*key, closed=closed) is False
        assert await client.refresh_snapshot(*key) is True

    assert len(requests(http, "POST", f"{DEVICE}/action")) == 1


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


@pytest.mark.parametrize("refresh", [False, True])
async def test_closing_while_open_status_is_in_flight_blocks_media(stored_token, refresh):
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    status_started = asyncio.Event()
    release_status = asyncio.Event()
    close_started = asyncio.Event()
    open_camera = Mock(shutter=ShutterState.OPEN, online=True)

    async def camera(*args):
        status_started.set()
        await release_status.wait()
        return open_camera

    async def close():
        close_started.set()
        return await client.set_shutter(*key, closed=True)

    client._camera = camera
    client.confirm_shutter = AsyncMock(return_value=True)
    client._rest = AsyncMock(return_value=b"")
    media = client.refresh_snapshot if refresh else client.snapshot
    read = asyncio.create_task(media(*key))
    await asyncio.wait_for(status_started.wait(), 2)
    command = asyncio.create_task(close())
    await asyncio.wait_for(close_started.wait(), 2)
    release_status.set()

    assert await read is (False if refresh else None)
    assert await command is True
    client._rest.assert_awaited_once()
    client.confirm_shutter.assert_awaited_once_with(*key, ShutterState.CLOSED)


async def test_older_confirmation_does_not_release_a_queued_close(stored_token):
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    client._rest = AsyncMock(return_value=b"")
    client._camera = AsyncMock(return_value=Mock(shutter=ShutterState.OPEN, online=True))
    confirmations = asyncio.Queue()
    pending_read = asyncio.Event()
    pending_close = asyncio.Event()

    async def confirm(*args):
        release = asyncio.Event()
        confirmations.put_nowait(release)
        await release.wait()
        return True

    async def read():
        pending_read.set()
        return await client.snapshot(*key)

    async def close():
        pending_close.set()
        return await client.set_shutter(*key, closed=True)

    client.confirm_shutter = confirm
    first = asyncio.create_task(client.set_shutter(*key, closed=True))
    release_first = await asyncio.wait_for(confirmations.get(), 2)
    waiting_media = asyncio.create_task(read())
    await asyncio.wait_for(pending_read.wait(), 2)
    second = asyncio.create_task(close())
    await asyncio.wait_for(pending_close.wait(), 2)

    client._camera.assert_not_awaited()
    release_first.set()
    release_second = await asyncio.wait_for(confirmations.get(), 2)
    assert await first is True
    assert await waiting_media is None
    client._camera.assert_not_awaited()
    assert not second.done()
    release_second.set()
    assert await second is True
    assert client._rest.await_count == 2


@pytest.mark.parametrize("cancel", [True, False])
async def test_interrupted_close_does_not_block_a_fresh_open_status(stored_token, cancel):
    key = ("fixture-site", "fixture-device")
    client = SomfyClient(Mock(), stored_token)
    client._camera = AsyncMock(return_value=Mock(shutter=ShutterState.OPEN, online=True))
    dispatch_started = asyncio.Event()

    async def rest(request, **kwargs):
        if request.payload == {"action": "shutter_close"}:
            dispatch_started.set()
            if cancel:
                await asyncio.Event().wait()
            raise SomfyConnectionError("fixture")
        return b""

    client._rest = rest
    command = asyncio.create_task(client.set_shutter(*key, closed=True))
    await asyncio.wait_for(dispatch_started.wait(), 2)
    if cancel:
        command.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else SomfyConnectionError):
        await command
    assert await client.refresh_snapshot(*key) is True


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
    client._transport.rest = AsyncMock(return_value=b'{"items":[]}')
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
