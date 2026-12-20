"""Exercise the playback lifecycle without network, codecs or media."""

import asyncio
from fractions import Fraction
from unittest.mock import AsyncMock, Mock, call

import pytest

from somfy_protect_api.async_client import RateLimitError, RequestBudget, SomfyClient
from somfy_protect_api.events import EventStream

from .async_fixtures import DEVICE, DEVICE_PAYLOAD

pytestmark = pytest.mark.asyncio


@pytest.fixture
def stream():
    listener = EventStream(AsyncMock(), RequestBudget())
    listener._socket = AsyncMock()
    listener._ready = True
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
        stream._ready = True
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


def viewer_offer(*sections):
    return "".join(
        f"m={kind} 9 UDP/TLS/RTP/SAVPF {96 if kind == 'video' else 111}\r\n"
        f"a=mid:{mid}\r\na={direction}\r\n"
        for kind, mid, direction in sections
    )


VIDEO_OFFER = viewer_offer(("video", "v", "recvonly"))
AV_OFFER = VIDEO_OFFER + viewer_offer(("audio", "a", "recvonly"))


class Peer:
    def __init__(self):
        self.connectionState = "connecting"
        self.close = AsyncMock()
        self.setRemoteDescription = AsyncMock()
        self.setLocalDescription = AsyncMock()
        self.createAnswer = AsyncMock(return_value=Mock(sdp=""))
        self.localDescription = Mock(sdp="")
        self.transceivers = [Mock(kind="video", mid="v")]
        self.sources = [Mock(track=Mock(kind="video", recv=asyncio.Event().wait))]

    def getTransceivers(self):
        return self.transceivers

    def getReceivers(self):
        return self.sources

    def on(self, name):
        def register(callback):
            self.changed = callback
            return callback

        return register


@pytest.mark.parametrize(
    "end",
    [
        "unavailable",
        "no_assignment",
        "no_offer",
        "connecting",
        "closed",
        "cancel",
        "cancel_close_error",
        "cancel_close_timeout",
        "privacy",
        "socket",
        "remote",
    ],
)
async def test_playback(stream, monkeypatch, caplog, end):
    pytest.importorskip("aiortc")
    from somfy_protect_api import playback

    peers = [Peer(), Peer()]
    monkeypatch.setattr(playback, "RTCPeerConnection", Mock(side_effect=peers))
    monkeypatch.setattr(
        playback, "SETUP_TIMEOUT", 0.1 if end in ("no_assignment", "no_offer", "connecting") else 2
    )
    if end == "no_assignment":
        monkeypatch.setattr("somfy_protect_api.events._ASSIGNMENT_GRACE", 0.01)
    sent = []
    answered = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()

    async def pause_close():
        closing.set()
        await release.wait()
        if end == "cancel_close_error":
            raise OSError("fixture")
        if end == "cancel_close_timeout":
            raise asyncio.TimeoutError

    async def send(data):
        sent.append(data["key"].removeprefix("video.webrtc."))
        if sent[-1] == "start" and end != "no_assignment":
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
            VIDEO_OFFER,
            lambda _: answered.set(),
        )
    )
    if end == "unavailable":
        with pytest.raises(RuntimeError):
            await task
        assert not sent
        return
    if end in ("no_assignment", "no_offer", "connecting"):
        with pytest.raises(asyncio.TimeoutError):
            await task
        assert answered.is_set() == (end == "connecting")
        assert player.stage == {
            "no_assignment": "camera session assignment",
            "no_offer": "camera offer",
            "connecting": "media connection",
        }[end]
    else:
        await asyncio.wait_for(answered.wait(), 1)
        for peer in peers:
            peer.connectionState = "connected"
            peer.changed()
        assert player._connected.is_set()
        if end == "closed":
            peers[1].connectionState = "closed"
            peers[1].changed()
        elif end.startswith("cancel"):
            peers[0].close.side_effect = pause_close
            task.cancel("original cancellation")
            await asyncio.wait_for(closing.wait(), 1)
            if end != "cancel_close_error":
                task.cancel("during cleanup")
                await asyncio.sleep(0)
                task.cancel("during cleanup again")
                await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await task
            if end != "cancel":
                error_name = (
                    "OSError" if end == "cancel_close_error" else asyncio.TimeoutError.__name__
                )
                assert f"WebRTC cleanup failed during cancellation ({error_name})" in caplog.messages
        elif end == "remote":
            stream._video.receive({"key": "video.webrtc.hang_up", "session_id": "ours"})
        elif end == "socket":
            stream._socket = None
            stream._video.closed.set()
        else:
            stream.stop_video("site", "device")
        if not end.startswith("cancel"):
            assert await asyncio.wait_for(task, 1) is {
                "remote": playback.PlaybackEnd.CAMERA_DISCONNECTED,
                "privacy": playback.PlaybackEnd.SHUTTER_CLOSED,
                "socket": playback.PlaybackEnd.SIGNAL_LOST,
                "closed": playback.PlaybackEnd.VIEWER_DISCONNECTED,
            }[end]
    assert stream._video is None
    assert sent.count("start") == 1
    assert sent.count("hang_up") == int(end not in ("remote", "socket", "no_assignment"))
    for peer in peers:
        assert peer.close.await_count == int(end not in ("no_assignment", "no_offer"))


@pytest.mark.parametrize("first_video_frame", [False, True])
async def test_connected_playback_waits_for_first_video_frame(
    stream, monkeypatch, first_video_frame
):
    pytest.importorskip("aiortc")
    from somfy_protect_api import playback

    camera, viewer = Peer(), Peer()
    audio_frames, video_frames = asyncio.Queue(), asyncio.Queue()
    audio_frames.put_nowait(Mock(pts=0, samples=960, sample_rate=48000, time_base=Fraction(1, 48000)))
    if first_video_frame:
        video_frames.put_nowait(Mock(pts=0, time_base=Fraction(1, 90000)))
    camera.getReceivers = lambda: [
        Mock(track=Mock(kind="audio", recv=audio_frames.get)),
        Mock(track=Mock(kind="video", recv=video_frames.get)),
    ]
    viewer.transceivers.append(Mock(kind="audio", mid="a"))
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
            stream, "site", "camera", AsyncMock(return_value=True), AV_OFFER,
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
            stream, "site", "camera", AsyncMock(return_value=True), VIDEO_OFFER,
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
    from .test_async_events import LiveSocket, start_listener

    frame = {"key": "camerastatus.shutter.close", "device_id": "device"}
    if with_id:
        frame["message_id"] = "fixture"
    socket = LiveSocket("websocket.connection.ready")
    listener = await start_listener(stream, socket)
    try:
        async with stream.video("site", "device") as video:
            async def ack(data):
                assert video.closed.is_set()

            socket.send_json.side_effect = ack
            socket.incoming.put_nowait(frame)
            await asyncio.wait_for(video.closed.wait(), 1)
    finally:
        await socket.close()
        await listener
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
    camera.sources.append(Mock(track=Mock(kind="audio", recv=recv)))
    player._relay(camera, {"video": Mock()})
    await asyncio.wait_for(read.wait(), 1)
    await player._cleanup([])
    assert cancelled.is_set()


@pytest.mark.parametrize("video_offered", [True, False])
async def test_only_required_track_ends_playback(video_offered):
    playback = pytest.importorskip("somfy_protect_api.playback")
    from aiortc.mediastreams import MediaStreamError

    player = playback.Playback()
    camera = Peer()
    audio_ended = asyncio.Event()
    video_ended = asyncio.Event()

    async def audio_recv():
        audio_ended.set()
        raise MediaStreamError

    async def video_recv():
        await video_ended.wait()
        raise MediaStreamError

    camera.sources = [
        Mock(track=Mock(kind="audio", recv=audio_recv)),
        Mock(track=Mock(kind="video", recv=video_recv)),
    ]
    offered = {"audio": Mock()}
    if video_offered:
        offered["video"] = Mock()
    player._relay(camera, offered)
    try:
        await asyncio.wait_for(audio_ended.wait(), 1)
        await asyncio.sleep(0)
        if video_offered:
            assert not player._camera_ended.is_set()
            video_ended.set()
        await asyncio.wait_for(player._camera_ended.wait(), 1)
    finally:
        await player._cleanup([])


@pytest.mark.parametrize("kind", ["audio", "video"])
async def test_audio_buffers_bursts_while_video_keeps_latest_frame(kind):
    playback = pytest.importorskip("somfy_protect_api.playback")
    from aiortc.mediastreams import MediaStreamError

    timestamps = [0, 960, 1920]
    source = Mock(recv=AsyncMock(side_effect=[
        *(Mock(pts=pts, samples=960, sample_rate=48000, time_base=Fraction(1, 48000))
          for pts in timestamps),
        MediaStreamError,
    ]))
    track = playback._ViewerTrack(kind)
    with pytest.raises(MediaStreamError):
        await track.relay(source)
    received = [(await track.recv()).pts for _ in range(track.frames.qsize())]
    assert received == (timestamps if kind == "audio" else timestamps[-1:])


async def test_stalled_track_can_restart_without_another_viewer_answer(stream, monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    monkeypatch.setattr(playback, "MEDIA_TIMEOUT", 0.05)
    camera, viewer, replacement = Peer(), Peer(), Peer()
    factory = Mock(side_effect=[camera, viewer, replacement])
    monkeypatch.setattr(playback, "RTCPeerConnection", factory)
    viewer.connectionState = "connected"
    for peer, pts, base in ((camera, 9000, 90000), (replacement, 90, 1000)):
        peer.connectionState = "connected"
        queue = asyncio.Queue()
        queue.put_nowait(Mock(pts=pts, time_base=Fraction(1, base)))
        peer.sources = [Mock(track=Mock(kind="video", recv=queue.get))]
    starts = []

    async def send(message):
        if message["key"] == "video.webrtc.start":
            video = stream._video
            starts.append(video.request)
            video.receive({"key": "video.webrtc.session", "session_id": video.request})
            video.receive({
                "key": "video.webrtc.offer", "session_id": video.session,
                "offer": {"type": "offer", "sdp": ""},
            })

    stream._socket.send_json.side_effect = send
    ready = AsyncMock(return_value=True)
    answered = asyncio.Event()
    answer = Mock(side_effect=lambda _: answered.set())
    player = playback.Playback()

    async def run():
        return await player.run(stream, "site", "camera", ready, VIDEO_OFFER, answer)

    async with player:
        first = asyncio.create_task(run())
        await asyncio.wait_for(answered.wait(), 1)
        camera.changed()
        track = viewer.transceivers[0].sender.replaceTrack.call_args.args[0]
        before = await asyncio.wait_for(track.recv(), 1)
        assert await asyncio.wait_for(first, 1) is playback.PlaybackEnd.MEDIA_STALLED
        viewer.close.assert_not_awaited()

        second = asyncio.create_task(run())
        after = await asyncio.wait_for(track.recv(), 1)
        assert after.pts * after.time_base > before.pts * before.time_base
        stream._video.receive({"key": "video.webrtc.hang_up", "session_id": starts[-1]})
        assert await asyncio.wait_for(second, 1) is playback.PlaybackEnd.CAMERA_DISCONNECTED
        assert len(set(starts)) == 2

    assert factory.call_count == 3
    viewer.transceivers[0].sender.replaceTrack.assert_called_once()
    viewer.close.assert_awaited_once()
    ready.assert_has_awaits([call("site", "camera")] * 2)
    answer.assert_called_once()


async def test_retry_renegotiates_viewer_and_replays_ice_after_interruption(stream, monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    camera, incomplete, replacement, viewer = Peer(), Peer(), Peer(), Peer()
    monkeypatch.setattr(
        playback, "RTCPeerConnection", Mock(side_effect=[camera, incomplete, replacement, viewer])
    )
    incomplete.addIceCandidate = AsyncMock()
    viewer.addIceCandidate = AsyncMock()
    gathering = asyncio.Event()
    answered = asyncio.Event()

    async def gather_then_wait(_):
        gathering.set()
        await asyncio.Event().wait()

    incomplete.setLocalDescription.side_effect = gather_then_wait

    async def send(message):
        if message["key"] == "video.webrtc.start":
            video = stream._video
            video.receive({"key": "video.webrtc.session", "session_id": video.request})
            video.receive({
                "key": "video.webrtc.offer", "session_id": video.session,
                "offer": {"type": "offer", "sdp": ""},
            })

    def hang_up():
        video = stream._video
        video.receive({"key": "video.webrtc.hang_up", "session_id": video.session})

    stream._socket.send_json.side_effect = send
    player = playback.Playback()
    ready = AsyncMock(return_value=True)
    answer = Mock(side_effect=lambda _: answered.set())

    async def run():
        return await player.run(stream, "site", "camera", ready, VIDEO_OFFER, answer)

    async with player:
        await player.candidate("1 1 UDP 1 127.0.0.1 5001 typ host", "v", 0)
        first = asyncio.create_task(run())
        await asyncio.wait_for(gathering.wait(), 1)
        await player.candidate("2 1 UDP 1 127.0.0.1 5002 typ host", "v", 0)
        hang_up()
        assert await asyncio.wait_for(first, 1) is playback.PlaybackEnd.CAMERA_DISCONNECTED
        answer.assert_not_called()
        incomplete.close.assert_awaited_once()

        await player.candidate("", None, None)
        second = asyncio.create_task(run())
        await asyncio.wait_for(answered.wait(), 1)
        assert viewer.setRemoteDescription.await_args.args[0].sdp == VIDEO_OFFER
        candidates = [entry.args[0] for entry in viewer.addIceCandidate.await_args_list]
        assert [candidate.port if candidate else None for candidate in candidates] == [5001, 5002, None]
        answer.assert_called_once_with(viewer.localDescription.sdp)
        hang_up()
        assert await asyncio.wait_for(second, 1) is playback.PlaybackEnd.CAMERA_DISCONNECTED
        viewer.close.assert_not_awaited()

    viewer.close.assert_awaited_once()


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
        video.control = AsyncMock()
        video.cached_turn = Mock(return_value=dict(
            url="turn:example.invalid", username="fake", password="fake"
        ))

        async def messages():
            yield "candidate", value
            yield "offer", ""
            yield "candidate", value

        video.messages = messages
        video.assigned.set()
        await player._play(video, AsyncMock(return_value=True), VIDEO_OFFER, Mock())
        assert factory.call_args_list[0].args[0].iceServers[0].username == "fake"
        await player.candidate("", None, None)
        for peer in (camera, viewer):
            assert [c.args for c in peer.addIceCandidate.await_args_list] == [(None,), (None,)]


async def test_camera_keeps_dtls_role_from_aiortc(stream, monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    camera, viewer = Peer(), Peer()
    camera.createAnswer.return_value = playback.RTCSessionDescription(
        sdp="a=setup:active\r\n", type="answer"
    )
    monkeypatch.setattr(playback, "RTCPeerConnection", Mock(side_effect=[camera, viewer]))

    async def messages():
        yield "offer", "a=setup:passive\r\n"

    async with stream.video("site", "camera") as video:
        video.messages = messages
        video.assigned.set()
        await playback.Playback()._play(video, AsyncMock(return_value=True), VIDEO_OFFER, Mock())

    assert camera.setRemoteDescription.await_args.args[0].sdp == "a=setup:passive\r\n"
    assert camera.setLocalDescription.await_args.args[0].sdp == "a=setup:active\r\n"


async def test_viewer_candidate_order_and_directions(monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    relay = playback.RTCIceServer(urls="turn:example.invalid")
    player = playback.Playback(viewer_ice_servers=[relay])
    viewer = Peer()
    factory = Mock(return_value=viewer)
    monkeypatch.setattr(playback, "RTCPeerConnection", factory)
    inactive = Mock(kind="video", mid="inactive")
    video, audio = Mock(kind="video", mid="v"), Mock(kind="audio", mid="a")
    viewer.transceivers = [inactive, video, audio]
    offer = viewer_offer(("video", "inactive", "inactive")) + AV_OFFER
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
    answer = asyncio.create_task(player._answer_viewer(Peer(), offer, Mock()))
    await asyncio.wait_for(blocked.wait(), 1)
    end = asyncio.create_task(player.candidate("", None, None))
    await asyncio.sleep(0)
    resume.set()
    await asyncio.gather(answer, end)
    assert order == [5001, 5002, None]
    assert (inactive.direction, video.direction, audio.direction) == (
        "inactive", "sendonly", "inactive"
    )
    inactive.sender.replaceTrack.assert_not_called()
    video.sender.replaceTrack.assert_called_once()
    await player._cleanup([])
    assert factory.call_args.args[0].iceServers == [relay]


async def test_bad_camera_candidates_do_not_abort_negotiation(stream, monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    camera, viewer = Peer(), Peer()
    camera.addIceCandidate = AsyncMock(side_effect=[ValueError, None])
    monkeypatch.setattr(playback, "RTCPeerConnection", Mock(side_effect=[camera, viewer]))
    async with stream.video("site", "device") as video:
        video.control = AsyncMock()

        async def messages():
            candidate = {"sdp": "1 1 UDP 1 127.0.0.1 5001 typ host"}
            yield "candidate", candidate
            yield "candidate", {"sdp": "invalid", "sdpMid": "0"}
            yield "candidate", dict(candidate, sdpMid="0")
            yield "offer", ""
            yield "candidate", {"sdp": 1, "sdpMid": "0"}
            yield "candidate", None

        video.messages = messages
        video.assigned.set()
        await playback.Playback()._play(video, AsyncMock(return_value=True), VIDEO_OFFER, Mock())
        assert camera.addIceCandidate.await_count == 2
        camera.addIceCandidate.assert_awaited_with(None)

async def test_audio_only_requires_an_audio_only_viewer(monkeypatch):
    playback = pytest.importorskip("somfy_protect_api.playback")
    camera, viewer = Peer(), Peer()
    camera.sources = [Mock(track=Mock(kind="audio", recv=asyncio.Event().wait))]
    viewer.transceivers.append(Mock(kind="audio", mid="a"))
    monkeypatch.setattr(playback, "RTCPeerConnection", Mock(return_value=viewer))
    player = playback.Playback()
    with pytest.raises(RuntimeError, match="Missing video track"):
        await player._answer_viewer(camera, AV_OFFER, Mock())
    await player._answer_viewer(
        camera, viewer_offer(("video", "v", "sendonly"), ("audio", "a", "recvonly")), Mock()
    )
    assert [t.direction for t in viewer.transceivers] == ["inactive", "sendonly"]
    await player._cleanup([])
