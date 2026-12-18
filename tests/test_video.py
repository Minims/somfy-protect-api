import asyncio
from unittest.mock import AsyncMock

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
