"""Exercise the playback lifecycle without network, codecs or media."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from somfy_protect_api.async_client import RateLimitError, RequestBudget, SomfyClient
from somfy_protect_api.events import EventStream

from .async_fixtures import DEVICE, DEVICE_PAYLOAD

pytestmark = pytest.mark.asyncio


@pytest.fixture
def stream():
    listener = EventStream(AsyncMock(), RequestBudget())
    listener._socket = AsyncMock()
    return listener


@pytest.mark.parametrize(
    "reason", ["close", "unknown", "overflow", "remote", "command"]
)
async def test_end_and_reservation(stream, reason):
    async def hang_up(data):
        assert data["key"] == "video.webrtc.hang_up"
        assert data["session_id"] == "ours"
        with pytest.raises(RuntimeError):
            async with stream.video("site", "other"):
                pytest.fail("Released before hang-up")

    stream._socket.send_json.side_effect = hang_up
    async with stream.video("site", "device") as video:
        video.session = "ours"
        stream.stop_video("site", "other")
        assert not video.closed.is_set()
        if reason == "remote":
            video.receive({"key": "video.webrtc.hang_up", "session_id": "ours"})
        elif reason == "command":
            stream.stop_video("site", "device")
        elif reason == "overflow":
            for _ in range(video.queue.maxsize + 1):
                video.receive({"key": "video.webrtc.candidate", "session_id": "ours"})
        elif reason == "close":
            video.receive({"key": "camerastatus.shutter.close"})
        else:
            video.receive(
                {
                    "key": "device.status",
                    "device_id": "device",
                    "status": {"shutter_state": None},
                }
            )
        assert video.closed.is_set()
    assert stream._socket.send_json.await_count == int(reason != "remote")
    async with stream.video("site", "device") as reopened:
        assert reopened.request != video.request


@pytest.mark.parametrize("state", [None, "closed", "opened", "limited"])
async def test_fresh_privacy_and_budget(http, stored_token, state):
    from aiohttp import ClientSession

    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        stream = client.event_stream()
        stream._socket = AsyncMock()
        key = ("fixture-site", "fixture-device")
        if state == "limited":
            http.get(DEVICE, status=429, headers={"X-RateLimit-Retry-After": "120"})
            with pytest.raises(RateLimitError):
                await client.video_ready(*key)
            assert stream._budget.cooldown > 110
            with pytest.raises(RuntimeError):
                async with stream.video(*key):
                    pytest.fail("Started during cooldown")
        else:
            data = {
                **DEVICE_PAYLOAD,
                "video_backend": "webrtc",
                "status": {"device_lost": False, "shutter_state": state},
            }
            http.get(DEVICE, payload=data)
            assert await client.video_ready(*key) is (state == "opened")
        stream._socket.send_json.assert_not_awaited()
        client.close()


class Peer:
    def __init__(self):
        self.connectionState = "connecting"
        self.close = AsyncMock()
        self.setRemoteDescription = AsyncMock()
        self.setLocalDescription = AsyncMock()
        self.createAnswer = AsyncMock(return_value=Mock(sdp=""))
        self.localDescription = Mock(sdp="")

    def getTransceivers(self):
        return []

    def getReceivers(self):
        return []

    def on(self, name):
        def register(callback):
            self.changed = callback
            return callback

        return register


@pytest.mark.parametrize(
    "end",
    [
        "unavailable",
        "no_offer",
        "connecting",
        "closed",
        "cancel",
        "privacy",
        "socket",
        "remote",
    ],
)
async def test_playback(stream, monkeypatch, end):
    pytest.importorskip("aiortc")
    from somfy_protect_api import playback

    peers = [Peer(), Peer()]
    monkeypatch.setattr(playback, "RTCPeerConnection", Mock(side_effect=peers))
    monkeypatch.setattr(
        playback, "SETUP_TIMEOUT", 0.1 if end in ("no_offer", "connecting") else 2
    )
    sent = []
    answered = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()

    async def pause_close():
        closing.set()
        await release.wait()

    async def send(data):
        sent.append(data["key"].removeprefix("video.webrtc."))
        if sent[-1] == "start":
            video = stream._video
            video.receive(
                {
                    "key": "video.webrtc.session",
                    "request_session_id": video.request,
                    "session_id": "ours",
                }
            )
            if end != "no_offer":
                video.receive(
                    {
                        "key": "video.webrtc.offer",
                        "session_id": "ours",
                        "offer": {"type": "offer", "sdp": ""},
                    }
                )

    stream._socket.send_json.side_effect = send
    player = playback.Playback()
    task = asyncio.create_task(
        player.run(
            stream,
            "site",
            "device",
            AsyncMock(return_value=end != "unavailable"),
            "",
            lambda _: answered.set(),
        )
    )
    if end == "unavailable":
        with pytest.raises(RuntimeError):
            await task
        assert not sent
        return
    if end in ("no_offer", "connecting"):
        with pytest.raises(asyncio.TimeoutError):
            await task
        assert answered.is_set() == (end == "connecting")
    else:
        await asyncio.wait_for(answered.wait(), 1)
        for peer in peers:
            peer.connectionState = "connected"
            peer.changed()
        assert player._connected.is_set()
        if end == "closed":
            peers[1].connectionState = "closed"
            peers[1].changed()
        elif end == "cancel":
            peers[0].close.side_effect = pause_close
            task.cancel()
            await asyncio.wait_for(closing.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif end == "remote":
            stream._video.receive({"key": "video.webrtc.hang_up", "session_id": "ours"})
        elif end == "socket":
            stream._socket = None
            stream._video.closed.set()
        else:
            stream.stop_video("site", "device")
        if end != "cancel":
            await asyncio.wait_for(task, 1)
    assert stream._video is None
    assert sent.count("hang_up") == int(end not in ("remote", "socket"))
    for peer in peers:
        assert peer.close.await_count == int(end != "no_offer")


@pytest.mark.parametrize("first_video_frame", [False, True])
async def test_connected_playback_waits_for_first_video_frame(
    stream, monkeypatch, first_video_frame
):
    pytest.importorskip("aiortc")
    from somfy_protect_api import playback

    camera, viewer = Peer(), Peer()
    audio_frames, video_frames = asyncio.Queue(), asyncio.Queue()
    audio_frames.put_nowait(Mock(pts=0, samples=960))
    if first_video_frame:
        video_frames.put_nowait(Mock(pts=0))
    camera.getReceivers = lambda: [
        Mock(track=Mock(kind="audio", recv=audio_frames.get)),
        Mock(track=Mock(kind="video", recv=video_frames.get)),
    ]
    viewer.getTransceivers = lambda: [Mock(kind="video"), Mock(kind="audio")]
    viewer.addTrack = Mock()
    monkeypatch.setattr(playback, "RTCPeerConnection", Mock(side_effect=[camera, viewer]))
    monkeypatch.setattr(playback, "SETUP_TIMEOUT", 0.1)

    async def send(data):
        if data["key"] == "video.webrtc.start":
            video = stream._video
            video.receive({"key": "video.webrtc.session", "session_id": video.request})
            video.receive(
                {
                    "key": "video.webrtc.offer",
                    "session_id": video.session,
                    "offer": {"type": "offer", "sdp": ""},
                }
            )

    stream._socket.send_json.side_effect = send
    answered = asyncio.Event()
    player = playback.Playback()
    task = asyncio.create_task(
        player.run(
            stream, "site", "camera", AsyncMock(return_value=True), "",
            lambda _: answered.set(),
        )
    )
    try:
        await asyncio.wait_for(answered.wait(), 1)
        for peer in (camera, viewer):
            peer.connectionState = "connected"
            peer.changed()
        assert player._connected.is_set() and audio_frames.empty()
        if first_video_frame:
            assert player._first_frame.is_set()
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), 0.2)
            assert not task.done()
        else:
            assert not player._first_frame.is_set()
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(task, 1)
            assert task.done() and not task.cancelled()
            assert stream._video is None
    finally:
        player.stop()
        await asyncio.gather(task, return_exceptions=True)
    camera.close.assert_awaited_once()
    viewer.close.assert_awaited_once()


@pytest.mark.parametrize("turn", ["fresh", "cached", "missing"])
async def test_camera_ice_fallback_is_independent_of_viewer(stream, monkeypatch, turn):
    pytest.importorskip("aiortc")
    from somfy_protect_api import playback

    config = {
        "url": "turn:provider.invalid",
        "username": "fixture",
        "password": "fixture",
        "expires_at": "2099-01-01T00:00:00.000Z",
    }
    camera_server = playback.RTCIceServer(urls="stun:camera.invalid")
    viewer_server = playback.RTCIceServer(urls="stun:viewer.invalid")
    peer = Mock(side_effect=[Peer(), Peer()])
    monkeypatch.setattr(playback, "RTCPeerConnection", peer)

    async def send(data):
        if data["key"] != "video.webrtc.start":
            return
        video = stream._video
        video.receive({"key": "video.webrtc.session", "session_id": video.request})
        if turn == "fresh":
            video.receive(
                {"key": "video.webrtc.turn.config", "session_id": video.session, "turn": config}
            )
        elif turn == "cached":
            video._remember_turn(config)
        video.receive(
            {
                "key": "video.webrtc.offer",
                "session_id": video.session,
                "offer": {"type": "offer", "sdp": ""},
            }
        )

    stream._socket.send_json.side_effect = send
    player = playback.Playback(
        viewer_ice_servers=[viewer_server], camera_ice_servers=[camera_server]
    )
    await asyncio.wait_for(
        player.run(
            stream, "site", "camera", AsyncMock(return_value=True), "",
            lambda _: player.stop(),
        ),
        1,
    )
    assert peer.call_args_list[0].args[0].iceServers == [
        camera_server if turn == "missing" else playback._server(config)
    ]
    assert peer.call_args_list[1].args[0].iceServers == [viewer_server]


@pytest.mark.parametrize("with_id", [False, True])
async def test_privacy_precedes_ack(stream, with_id):
    from .test_async_events import Socket

    frame = {"key": "camerastatus.shutter.close", "device_id": "device"}
    if with_id:
        frame["message_id"] = "fixture"
    socket = stream._socket = Socket(frame)
    async with stream.video("site", "device") as video:

        async def ack(data):
            assert video.closed.is_set()

        socket.send_json.side_effect = ack
        await stream._consume(socket, Mock(), Mock())
        assert video.closed.is_set()
        assert socket.send_json.await_count == int(with_id)


async def test_cancel_during_late_assignment_and_hangup(stream):
    started = asyncio.Event()
    hanging_up = asyncio.Event()
    release = asyncio.Event()

    async def send(data):
        if data["key"] == "video.webrtc.hang_up":
            assert data["session_id"] == "ours"
            hanging_up.set()
            await release.wait()

    async def call():
        async with stream.video("site", "device") as video:
            await video.control("start")
            started.set()
            await asyncio.Event().wait()

    stream._socket.send_json.side_effect = send
    task = asyncio.create_task(call())
    await asyncio.wait_for(started.wait(), 1)
    video = stream._video
    task.cancel()
    await asyncio.wait_for(video.closed.wait(), 1)
    for request, sid in [("other", "foreign"), (video.request, "ours")]:
        video.receive(
            {
                "key": "video.webrtc.session",
                "request_session_id": request,
                "session_id": sid,
            }
        )
    await asyncio.wait_for(hanging_up.wait(), 1)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert stream._video is video
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream._video is None
    assert stream._socket.send_json.await_count == 2


async def test_camera_connection_leaves_feedback_to_receiver():
    pytest.importorskip("aiortc")
    from somfy_protect_api.playback import Playback

    player = Playback()
    camera = player._camera = Peer()
    player._watch(camera)
    camera.connectionState = "connected"
    camera.changed()
    assert not player._workers
    assert not player._connected.is_set()


@pytest.mark.parametrize(
    "reason", ["unsubscribe", "privacy", "limit", "unknown", "budget", "stable"]
)
async def test_recover_camera_only(stream, monkeypatch, reason):
    pytest.importorskip("aiortc")
    from somfy_protect_api import playback

    peers = []
    calls = []
    answers = []
    player = playback.Playback()
    monkeypatch.setattr(playback, "RETRY_DELAYS", (0.02, 0.02, 0.02))

    def peer(*args):
        p = Peer()
        p.getTransceivers = lambda: [Mock(kind="video"), Mock(kind="audio")]
        receivers = [
            Mock(track=Mock(kind=k, recv=asyncio.Event().wait))
            for k in ("video", "audio")
        ]
        p.getReceivers = lambda: receivers
        p.addTrack = Mock()
        peers.append(p)
        return p

    async def send(data):
        if data["key"] != "video.webrtc.start":
            return
        if calls:
            assert asyncio.get_running_loop().time() - ended_at >= 0.019
        calls.append(data["session_id"])
        v = stream._video
        sid = str(len(calls))
        v.receive(
            {
                "key": "video.webrtc.session",
                "request_session_id": v.request,
                "session_id": sid,
            }
        )
        v.receive(
            {
                "key": "video.webrtc.offer",
                "session_id": sid,
                "offer": {"type": "offer", "sdp": ""},
            }
        )

    monkeypatch.setattr(playback, "RTCPeerConnection", peer)
    stream._socket.send_json.side_effect = send
    ready = AsyncMock(side_effect=lambda *_: not calls or reason != "unknown")
    task = asyncio.create_task(
        player.run(stream, "site", "device", ready, "", answers.append)
    )

    async def wait_until(condition):
        while not condition() and not task.done():
            await asyncio.sleep(0)
        assert condition()

    try:
        for i in range(5 if reason == "stable" else 4):
            await asyncio.wait_for(
                wait_until(
                    lambda i=i: (
                        len(calls) == i + 1
                        and player._viewer
                        and len(player._workers) >= 2
                    )
                ),
                1,
            )
            camera = player._camera
            if reason != "budget" or i != 1:
                camera.connectionState = "connected"
                camera.changed()
            if i == 0:
                viewer = player._viewer
                viewer.connectionState = "connected"
                viewer.changed()
            assert player._viewer is viewer
            assert len(answers) == 1
            v = stream._video
            v.receive({"key": "video.webrtc.hang_up", "session_id": str(i)})
            assert not v.closed.is_set()
            if reason == "stable" and i == 3:
                # ICE setup consumes part of a stable camera session.
                v.assigned_at -= 60
            if reason == "budget" and i == 0:
                camera.connectionState = "closed"
                camera.changed()
                await asyncio.sleep(0)
                assert not player._stopped.is_set()
            ended_at = asyncio.get_running_loop().time()
            v.receive({"key": "video.webrtc.hang_up", "session_id": v.session})
            if reason in ("unsubscribe", "privacy", "limit"):
                await asyncio.wait_for(
                    wait_until(lambda v=v: stream._video is not v), 1
                )
                with pytest.raises(RuntimeError):
                    async with stream.video("site", "other"):
                        pytest.fail("Released while recovering")
                if reason == "unsubscribe":
                    player.stop()
                elif reason == "privacy":
                    stream.stop_video("site", "device")
                else:
                    monkeypatch.setattr(
                        type(stream._budget), "cooldown", property(lambda _: 10)
                    )
                break
            if reason == "unknown":
                break
        if reason == "stable":
            player.stop()
        if reason in ("limit", "unknown"):
            with pytest.raises(RuntimeError):
                await asyncio.wait_for(task, 1)
        else:
            await asyncio.wait_for(task, 1)
        assert (
            len(set(calls)) == len(calls) == {"budget": 4, "stable": 5}.get(reason, 1)
        )
        assert stream._video is None
        assert all(p.close.await_count == 1 for p in peers)
    finally:
        player.stop()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("kind", ["audio", "video"])
async def test_track_clock_survives_replacement(kind):
    pytest.importorskip("aiortc")
    from somfy_protect_api.playback import _ViewerTrack

    track = _ViewerTrack(kind)
    for pts in (9000, 0):
        q = asyncio.Queue()
        q.put_nowait(Mock(pts=pts, samples=960))
        relay = asyncio.create_task(track.relay(Mock(recv=q.get)))
        try:
            frame = await asyncio.wait_for(track.recv(), 1)
            assert frame.pts >= 9000
            if pts == 0:
                assert frame.pts > 9000
        finally:
            relay.cancel()
            await asyncio.gather(relay, return_exceptions=True)


async def test_unused_receiver_is_drained_and_cancelled():
    playback = pytest.importorskip("somfy_protect_api.playback")
    player = playback.Playback()
    read, cancelled = asyncio.Event(), asyncio.Event()

    async def recv():
        read.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    camera = Peer()
    camera.getReceivers = lambda: [Mock(track=Mock(kind="audio", recv=recv))]
    player._relay(camera)
    await asyncio.wait_for(read.wait(), 1)
    await player._cleanup([])
    assert cancelled.is_set() and not player._workers


async def test_track_end_without_hangup_stops_viewer(monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    monkeypatch.setattr(playback, "HANG_UP_GRACE", 0.01)
    player = playback.Playback()
    task = asyncio.create_task(asyncio.sleep(0))
    player._workers.append(task)
    await task
    player._relay_done(task)
    await player._wait_camera_end(Mock(closed=asyncio.Event()))
    assert player._stopped.is_set()


@pytest.mark.parametrize("value", [None, {"sdp": ""}])
async def test_ice_completion_before_and_after_offer(stream, monkeypatch, value):
    playback = pytest.importorskip("somfy_protect_api.playback")
    camera, viewer = Peer(), Peer()
    camera.addIceCandidate = AsyncMock()
    viewer.addIceCandidate = AsyncMock()
    viewer.remoteDescription = True
    factory = Mock(side_effect=[camera, viewer])
    monkeypatch.setattr(playback, "RTCPeerConnection", factory)
    player = playback.Playback()
    await player.candidate("", None, None)
    async with stream.video("site", "device") as video:
        video.start = AsyncMock()
        video.cached_turn = Mock(return_value=dict(
            url="turn:example.invalid", username="fake", password="fake"
        ))

        async def messages():
            yield "candidate", value
            yield "offer", ""
            yield "candidate", value

        video.messages = messages
        await player._play(video, AsyncMock(return_value=True), "", Mock())
        assert factory.call_args_list[0].args[0].iceServers[0].username == "fake"
        await player.candidate("", None, None)
        for peer in (camera, viewer):
            assert [c.args for c in peer.addIceCandidate.await_args_list] == [(None,), (None,)]


async def test_viewer_candidate_order_and_directions(monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    relay = playback.RTCIceServer(urls="turn:example.invalid")
    player = playback.Playback(viewer_ice_servers=[relay])
    viewer = Peer()
    factory = Mock(return_value=viewer)
    monkeypatch.setattr(playback, "RTCPeerConnection", factory)
    video, audio = Mock(kind="video"), Mock(kind="audio")
    audio.sender.track = None
    viewer.getTransceivers = lambda: [video, audio]
    blocked, resume = asyncio.Event(), asyncio.Event()
    order = []

    async def add(candidate):
        order.append(candidate.port if candidate else None)
        if len(order) == 1:
            blocked.set()
            await resume.wait()
            raise ValueError

    viewer.addIceCandidate = add
    for port in (5001, 5002):
        await player.candidate(f"1 1 UDP 1 127.0.0.1 {port} typ host", "0", 0)
    answer = asyncio.create_task(player._answer_viewer(Peer(), "", Mock()))
    await asyncio.wait_for(blocked.wait(), 1)
    end = asyncio.create_task(player.candidate("", None, None))
    await asyncio.sleep(0)
    resume.set()
    await asyncio.gather(answer, end)
    assert order == [5001, 5002, None]
    assert (video.direction, audio.direction) == ("sendonly", "inactive")
    assert factory.call_args.args[0].iceServers == [relay]


async def test_bad_camera_candidates_do_not_abort_negotiation(stream, monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    camera, viewer = Peer(), Peer()
    camera.addIceCandidate = AsyncMock(side_effect=[ValueError, None])
    monkeypatch.setattr(playback, "RTCPeerConnection", Mock(side_effect=[camera, viewer]))
    async with stream.video("site", "device") as video:
        video.start = AsyncMock()

        async def messages():
            candidate = {"sdp": "1 1 UDP 1 127.0.0.1 5001 typ host"}
            yield "candidate", candidate
            yield "candidate", {"sdp": "invalid", "sdpMid": "0"}
            yield "candidate", dict(candidate, sdpMid="0")
            yield "offer", ""
            yield "candidate", {"sdp": 1, "sdpMid": "0"}
            yield "candidate", None

        video.messages = messages
        await playback.Playback()._play(video, AsyncMock(return_value=True), "", Mock())
        assert camera.addIceCandidate.await_count == 2
        camera.addIceCandidate.assert_awaited_with(None)
