"""Test on-demand snapshots and safe media diagnostics without live devices."""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientSession

from somfy_protect_api.async_client import RateLimitError, RequestBudget, SomfyClient
from somfy_protect_api.events import EventStream

from .async_fixtures import REFRESH_SNAPSHOT, SITE, SNAPSHOT, mock_shutter, requests

pytestmark = pytest.mark.asyncio

JPEG = b"\xff\xd8fixture-image\xff\xd9"


@pytest.mark.parametrize(
    "initial,first,second",
    [
        (JPEG, JPEG, b"\xff\xd8new\xff\xd9"),
        (JPEG, JPEG, JPEG),
        (JPEG, None, None),
        (None, JPEG, None),
    ],
)
async def test_fresh_snapshot(http, stored_token, initial, first, second, caplog):
    """Refresh once and poll only while the result is unconfirmed."""
    caplog.set_level("DEBUG", logger="somfy_protect_api.async_client")

    def queue(image):
        mock_shutter(http, "opened")
        if image:
            http.post(SNAPSHOT, body=image, content_type="image/jpeg")
            mock_shutter(http, "opened")
        else:
            http.post(SNAPSHOT, status=204)

    queue(initial)
    mock_shutter(http, "opened")
    http.post(REFRESH_SNAPSHOT, status=202)
    queue(first)
    retry = not first or first == initial
    if retry:
        queue(second)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await client.fresh_snapshot("fixture-site", "fixture-device")
    expected = second if retry else first
    assert result == (None if expected == initial else expected)
    assert [args.args[0] for args in sleep.await_args_list] == (
        [4, 2] if retry else [4]
    )
    assert len(requests(http, "POST", REFRESH_SNAPSHOT)) == 1
    assert len(requests(http, "POST", SNAPSHOT)) == (3 if retry else 2)
    if result is None:
        assert "no changed JPEG" in caplog.text
    assert "fixture-image" not in caplog.text


@pytest.mark.parametrize(
    "closed_at,reads,refreshes",
    [
        ("baseline", 0, 0),
        ("baseline_return", 1, 0),
        ("refresh", 1, 0),
        ("read", 1, 1),
        ("return", 2, 1),
    ],
)
async def test_fresh_snapshot_privacy(http, stored_token, closed_at, reads, refreshes):
    """Stop at a blocked baseline, refresh, delayed read or final check."""
    stages = ["baseline", "baseline_return", "refresh", "read", "return"]
    for stage in stages:
        if stage == closed_at:
            mock_shutter(http, "closed")
            break
        mock_shutter(http, "opened")
    http.post(SNAPSHOT, body=JPEG, content_type="image/jpeg")
    http.post(REFRESH_SNAPSHOT, status=202)
    http.post(SNAPSHOT, body=b"\xff\xd8new\xff\xd9", content_type="image/jpeg")
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await client.fresh_snapshot("fixture-site", "fixture-device") is None
    assert len(requests(http, "POST", REFRESH_SNAPSHOT)) == refreshes
    assert len(requests(http, "POST", SNAPSHOT)) == reads


async def test_fresh_snapshot_rate_limit(http, stored_token, caplog):
    """A throttled refresh stops polling and blocks other client operations."""
    caplog.set_level("DEBUG", logger="somfy_protect_api.async_client")
    mock_shutter(http, "opened")
    http.post(SNAPSHOT, status=204)
    mock_shutter(http, "opened")
    http.post(REFRESH_SNAPSHOT, status=429, headers={"Retry-After": "45"})
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        with pytest.raises(RateLimitError):
            await client.fresh_snapshot("fixture-site", "fixture-device")
        with pytest.raises(RateLimitError):
            await client.inventory()
    assert not requests(http, "GET", SITE)
    assert len(requests(http, "POST", SNAPSHOT)) == 1
    assert "Snapshot refresh failed (RateLimitError)" in caplog.text
    assert "fixture-device" not in caplog.text


@pytest.fixture
def stream():
    listener = EventStream(AsyncMock(), RequestBudget())
    listener._socket = AsyncMock()
    listener._ready = True
    return listener


async def test_safe_playback_debug(stream, caplog):
    """Keep identifiers, SDP and exception details out of diagnostics."""
    playback = pytest.importorskip("somfy_protect_api.playback")
    caplog.set_level("DEBUG", logger=playback.__name__)
    player = playback.Playback()
    ready = AsyncMock(side_effect=RuntimeError("private-detail"))
    async with player:
        with pytest.raises(RuntimeError, match="private-detail"):
            await player.run(
                stream, "private-site", "private-camera", ready, "private-sdp", Mock()
            )
    assert "WebRTC failed during camera readiness (RuntimeError)" in caplog.text
    assert "private-" not in caplog.text


async def test_setup_timeout_debug(stream, caplog, monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    caplog.set_level("DEBUG", logger=playback.__name__)
    monkeypatch.setattr(playback, "SETUP_TIMEOUT", 0.05)
    async with playback.Playback() as player:
        with pytest.raises(asyncio.TimeoutError):
            await player.run(
                stream, "site", "camera", AsyncMock(return_value=True), "offer", Mock()
            )
    assert "peers_connected=False first_frame=False" in caplog.text
    assert "WebRTC failed during camera session assignment" in caplog.text
