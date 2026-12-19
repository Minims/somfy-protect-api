import asyncio
from unittest.mock import AsyncMock

import pytest

from somfy_protect_api.video import VideoSession


def test_ownership_and_privacy():
    v = VideoSession(AsyncMock(), "site", "device")
    v.receive(
        {
            "key": "video.webrtc.session",
            "session_id": "other",
            "request_session_id": None,
        }
    )
    assert not v.session
    v.receive(
        {
            "key": "video.webrtc.session",
            "session_id": "ours",
            "request_session_id": v.request,
        }
    )
    v.receive({"key": "video.webrtc.offer", "session_id": "other"})
    assert v.queue.empty()
    v.receive({"key": "camerastatus.shutter.close"})
    assert v.closed.is_set()


def test_answer_trickles_candidates():
    async def run():
        v = VideoSession(AsyncMock(), "site", "device")
        v.session = "ours"
        await v.answer("m=video\r\na=mid:0\r\na=candidate:synthetic\r\n")
        assert v.socket.send_json.await_count == 2
        assert (
            "candidate"
            not in v.socket.send_json.await_args_list[0].args[0]["answer"]["sdp"]
        )

    asyncio.run(run())


def test_conflicting_request_and_device_are_rejected():
    video = VideoSession(AsyncMock(), "site", "device")
    frame = {"key": "video.webrtc.session", "session_id": video.request}
    for extra in (
        {"request_session_id": "foreign"},
        {"request_session_id": None},
        {"device_id": "other"},
        {"site_id": "other"},
    ):
        video.receive({**frame, **extra})
        assert video.session is None
    video.receive(frame)
    assert video.session == video.request


def test_flat_and_nested_status_must_agree():
    for value in (None, "closed", "unknown"):
        for flat, nested in [(value, "opened"), ("opened", value)]:
            v = VideoSession(AsyncMock(), "site", "device")
            frame = {
                "key": "device.status",
                "shutter_state": flat,
                "status": {"shutter_state": nested},
            }
            v.receive(dict(frame, device_id="other"))
            v.receive(dict(frame, device_id="device", site_id="foreign"))
            assert not v.closed.is_set()
            v.receive(dict(frame, device_id="device"))
            assert v.closed.is_set()


def test_turn_scope_expiry_and_ownership():
    cache = {}
    v = VideoSession(AsyncMock(), "site", "camera", turn_cache=cache)
    v.session = "ours"
    config = dict(url="turn:example.invalid", username="fake", password="fake")
    frame = {"key": "video.webrtc.turn.config", "session_id": "ours"}
    for expiry in ("bad", "2000-01-01T00:00:00.000Z"):
        v.receive(dict(frame, turn=dict(config, expires_at=expiry)))
        assert not cache and v.queue.empty()
    config["expires_at"] = "2099-01-01T00:00:00.000Z"
    v.receive(dict(frame, session_id="other", turn=config))
    assert not cache and v.queue.empty()
    v.receive(dict(frame, turn=config))
    assert VideoSession(None, "other", "camera", turn_cache=cache).cached_turn() is None
    assert VideoSession(None, "site", "camera", turn_cache=cache).cached_turn() == config


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_hang_up", [False, True])
async def test_keep_alive_reply_and_remote_hang_up(remote_hang_up):
    video = VideoSession(AsyncMock(), "site", "camera")
    video.session = "ours"
    messages = video.messages()
    item = asyncio.create_task(anext(messages))
    await asyncio.sleep(0)
    frame = {"key": "video.webrtc.keep_alive", "session_id": "ours"}
    video.receive(dict(frame, session_id="unrelated"))
    video.receive(frame)
    if remote_hang_up:
        video.receive(dict(frame, key="video.webrtc.hang_up"))
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(item, 1)
        assert video.remote_ended
        video.socket.send_json.assert_not_awaited()
    else:
        video.receive(dict(frame, key="video.webrtc.candidate", candidate=None))
        assert await asyncio.wait_for(item, 1) == ("candidate", None)
        video.socket.send_json.assert_awaited_once_with(
            {
                "key": "video.webrtc.keep_alive",
                "forward": True,
                "session_id": "ours",
                "site_id": "site",
                "device_id": "camera",
            }
        )
    await messages.aclose()


def test_privacy_event_with_null_site_matches_device():
    video = VideoSession(AsyncMock(), "site", "camera")
    close = {"key": "camerastatus.shutter.close", "device_id": "camera"}
    video.receive(dict(close, site_id="foreign"))
    assert not video.closed.is_set()
    video.receive(dict(close, site_id=None))
    assert video.closed.is_set()


@pytest.mark.asyncio
async def test_hangup_wakes_empty_signalling_queue():
    video = VideoSession(AsyncMock(), "site", "camera")
    video.session = "ours"
    consumer = asyncio.create_task(anext(video.messages()))
    await asyncio.sleep(0)
    assert not consumer.done()
    video.receive({"key": "video.webrtc.hang_up", "session_id": "ours"})
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(consumer, 1)
