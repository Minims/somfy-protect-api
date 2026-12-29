"""One receive-only Somfy call relayed to one WebRTC viewer in process.

The camera-side negotiation follows SomfyProtect2MQTT 2026.12.2
by Minims and contributors, GPL-3.0. See ASYNC_NOTICE.md.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from fractions import Fraction
from math import ceil

from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.sdp import SessionDescription, candidate_from_sdp

from .video import PlaybackEnd, finish_cleanup

_LOGGER = logging.getLogger(__name__)

SETUP_TIMEOUT = 25
MEDIA_TIMEOUT = 10
AUDIO_QUEUE_SIZE = 8


class _ViewerTrack(MediaStreamTrack):
    """Buffer brief audio bursts and keep only the latest video frame."""

    def __init__(self, kind):
        super().__init__()
        self.kind = kind
        self.frames = asyncio.Queue(maxsize=AUDIO_QUEUE_SIZE if kind == "audio" else 1)
        self._next_timestamp = None

    async def relay(self, source, on_frame=None):
        offset = None
        while True:
            frame = await source.recv()
            if frame.pts is not None and frame.time_base is not None:
                if offset is None:
                    offset = (
                        0 if self._next_timestamp is None
                        else ceil(self._next_timestamp / frame.time_base) - frame.pts
                    )
                frame.pts += offset
                duration = (
                    Fraction(frame.samples, frame.sample_rate)
                    if self.kind == "audio" else frame.time_base
                )
                self._next_timestamp = frame.pts * frame.time_base + duration
            if self.frames.full():
                self.frames.get_nowait()
            self.frames.put_nowait(frame)
            if on_frame is not None:
                on_frame()

    def clear(self):
        while not self.frames.empty():
            self.frames.get_nowait()

    async def recv(self):
        return await self.frames.get()


async def _discard(track):
    while True:
        await track.recv()


def _candidate(sdp, mid, index):
    if sdp is None or sdp == "":
        return None
    if not isinstance(sdp, str) or (mid is None and index is None):
        raise ValueError("Invalid ICE candidate")
    try:
        candidate = candidate_from_sdp(sdp.removeprefix("candidate:"))
    except (AssertionError, IndexError, ValueError):
        raise ValueError("Invalid ICE candidate") from None
    candidate.sdpMid = mid
    candidate.sdpMLineIndex = index
    return candidate


async def _add_candidate(peer, candidate):
    try:
        await peer.addIceCandidate(candidate)
    except (ValueError, TypeError):
        # A bad trickled candidate does not invalidate the other paths.
        return


def _server(config):
    return RTCIceServer(
        urls=config["url"],
        username=config["username"],
        credential=config["password"],
    )


class Playback:
    """Own both peers for a single viewer. Never send media to the camera."""

    def __init__(
        self,
        *,
        viewer_ice_servers: Sequence[RTCIceServer] = (),
        camera_ice_servers: Sequence[RTCIceServer] = (),
    ) -> None:
        self._viewer_servers = list(viewer_ice_servers)
        self._camera_servers = list(camera_ice_servers)
        self._ice_lock = asyncio.Lock()
        self._viewer_ready = False
        self._camera = None
        self._tracks = {}
        self._workers = []
        self._camera_ended = asyncio.Event()
        self._viewer_lost = False
        self._keep_viewer = False
        self._connected = asyncio.Event()
        self._first_frame = asyncio.Event()
        self._last_frame = 0.0
        self._viewer = None
        self._pending = []
        self._stopped = asyncio.Event()
        self.stage = "camera readiness"

    def stop(self) -> None:
        self._stopped.set()

    async def wait_stopped(self) -> None:
        """Wait for unsubscribe or loss of the viewer during a retry delay."""
        await self._stopped.wait()

    async def __aenter__(self):
        """Keep the viewer connected across caller-initiated camera attempts."""
        self._keep_viewer = True
        return self

    async def __aexit__(self, exc_type, error, traceback):
        self.stop()
        if self._viewer:
            cancellation = error if isinstance(error, asyncio.CancelledError) else None
            await finish_cleanup(asyncio.wait_for(self._viewer.close(), 5), cancellation)

    async def candidate(self, sdp: str, mid: str | None, index: int | None) -> None:
        if self._stopped.is_set():
            return
        try:
            candidate = _candidate(sdp, mid, index)
        except ValueError:
            return
        async with self._ice_lock:
            if self._stopped.is_set():
                return
            if self._viewer_ready:
                await _add_candidate(self._viewer, candidate)
            elif len(self._pending) < 64:
                self._pending.append(candidate)

    async def run(
        self,
        stream,
        site: str,
        device: str,
        ready: Callable[[str, str], Awaitable[bool]],
        offer: str,
        answer: Callable[[str], None],
    ) -> PlaybackEnd:
        """Start one camera session, returning the reason it ended."""
        if self._stopped.is_set():
            return PlaybackEnd.STOPPED
        self.stage = "camera readiness"
        self._connected.clear()
        self._first_frame.clear()
        self._camera_ended.clear()
        try:
            async with stream.video(site, device, self._stopped) as video:
                reason = await self._call(video, ready, offer, answer)
        except Exception as error:
            _LOGGER.debug("WebRTC failed during %s (%s)", self.stage, type(error).__name__)
            raise
        _LOGGER.debug("WebRTC ended during %s (%s)", self.stage, reason.value)
        return reason

    async def _call(self, video, ready, offer, answer):
        tasks = [
            asyncio.create_task(self._play(video, ready, offer, answer)),
            asyncio.create_task(video.closed.wait()),
            asyncio.create_task(self._stopped.wait()),
            asyncio.create_task(self._camera_ended.wait()),
        ]
        media_ready = asyncio.gather(self._connected.wait(), self._first_frame.wait())
        cancellation = None
        try:
            done, _ = await asyncio.wait(
                [*tasks, media_ready],
                timeout=SETUP_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                _LOGGER.debug(
                    "WebRTC setup timeout: peers_connected=%s first_frame=%s",
                    self._connected.is_set(), self._first_frame.is_set(),
                )
                raise asyncio.TimeoutError
            stalled = None
            if done == {media_ready}:
                stalled = asyncio.create_task(self._watch_media())
                tasks.append(stalled)
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if video.closed.is_set():
                return video.end_reason
            if self._stopped.is_set():
                return PlaybackEnd.VIEWER_DISCONNECTED if self._viewer_lost else PlaybackEnd.STOPPED
            if tasks[0] in done:
                tasks[0].result()
            return (
                PlaybackEnd.MEDIA_STALLED if stalled in done
                else PlaybackEnd.CAMERA_DISCONNECTED
            )
        except asyncio.CancelledError as error:
            cancellation = error
            raise
        finally:
            await finish_cleanup(self._cleanup([*tasks, media_ready]), cancellation)

    def _received_frame(self):
        self._last_frame = asyncio.get_running_loop().time()
        self._first_frame.set()

    async def _watch_media(self):
        clock = asyncio.get_running_loop().time
        deadline = clock() + MEDIA_TIMEOUT
        while (remaining := deadline - clock()) > 0:
            await asyncio.sleep(remaining)
            deadline = max(deadline, self._last_frame + MEDIA_TIMEOUT)

    async def _cleanup(self, tasks):
        camera, self._camera = self._camera, None
        viewer = None
        if not self._keep_viewer:
            self.stop()
        if not self._keep_viewer or not self._viewer_ready:
            viewer, self._viewer = self._viewer, None
            self._viewer_ready = False
        tasks.extend(self._workers)
        self._workers.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for track in self._tracks.values():
            track.clear()
        if viewer is not None:
            self._tracks.clear()
        results = await asyncio.gather(
            *(asyncio.wait_for(peer.close(), 5) for peer in (camera, viewer) if peer),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                raise result

    async def _play(self, video, ready, offer, answer) -> None:
        camera = None
        servers = []
        pending = []
        if self._stopped.is_set() or video.closed.is_set():
            return
        if not await ready(video.site, video.device):
            raise RuntimeError("Camera unavailable")
        if self._stopped.is_set() or video.closed.is_set():
            return
        self.stage = "camera session assignment"
        await video.control("start")
        await video.assigned.wait()
        self.stage = "camera offer"
        async for kind, value in video.messages():
            if kind == "turn.config" and camera is None and value and len(servers) < 2:
                servers.append(_server(value))
            elif kind == "candidate":
                if value is None:
                    candidate = None
                elif isinstance(value, dict) and "sdp" in value:
                    try:
                        candidate = _candidate(
                            value["sdp"], value.get("sdpMid"), value.get("sdpMLineIndex")
                        )
                    except ValueError:
                        continue
                else:
                    continue
                if camera:
                    await _add_candidate(camera, candidate)
                elif len(pending) < 64:
                    pending.append(candidate)
            elif kind == "offer" and camera is None:
                self.stage = "camera answer"
                if not servers:
                    cached = video.cached_turn()
                    if cached:
                        servers.append(_server(cached))
                camera = RTCPeerConnection(
                    RTCConfiguration(iceServers=servers or self._camera_servers)
                )
                self._camera = camera
                self._watch(camera)
                await camera.setRemoteDescription(
                    RTCSessionDescription(sdp=_camera_sdp(value), type="offer")
                )
                for transceiver in camera.getTransceivers():
                    transceiver.direction = "recvonly"
                for candidate in pending:
                    await _add_candidate(camera, candidate)
                await camera.setLocalDescription(await camera.createAnswer())
                await video.answer(camera.localDescription.sdp)
                self.stage = "viewer answer"
                if video.closed.is_set() or self._stopped.is_set():
                    return
                if self._viewer is None:
                    await self._answer_viewer(camera, offer, answer)
                else:
                    self._relay(camera)
                self.stage = "media connection"

    async def _answer_viewer(self, camera, offer, answer) -> None:
        viewer = self._viewer = RTCPeerConnection(
            RTCConfiguration(iceServers=self._viewer_servers)
        )
        self._watch(viewer)
        await viewer.setRemoteDescription(
            RTCSessionDescription(sdp=offer, type="offer")
        )
        receiving = {
            media.rtp.muxId for media in SessionDescription.parse(offer).media
            if media.port and media.direction in (None, "sendrecv", "recvonly")
        }
        offered = {}
        for transceiver in viewer.getTransceivers():
            transceiver.direction = "inactive"
            if transceiver.mid in receiving:
                offered.setdefault(transceiver.kind, transceiver)
        self._relay(camera, offered)
        await viewer.setLocalDescription(await viewer.createAnswer())
        async with self._ice_lock:
            for candidate in self._pending:
                await _add_candidate(viewer, candidate)
            answer(viewer.localDescription.sdp)
            self._pending.clear()
            self._viewer_ready = True

    def _relay(self, camera, offered=None):
        kinds = self._tracks if offered is None else offered
        required = "video" if "video" in kinds else "audio"
        sources = [receiver.track for receiver in camera.getReceivers() if receiver.track]
        if not any(source.kind == required for source in sources) or required not in kinds:
            raise RuntimeError(f"Missing {required} track")
        remaining = dict(kinds)
        for source in sources:
            target = remaining.pop(source.kind, None)
            if target is None:
                task = asyncio.create_task(_discard(source))
            else:
                track = target
                if offered is not None:
                    track = self._tracks[source.kind] = _ViewerTrack(source.kind)
                    target.sender.replaceTrack(track)
                    target.direction = "sendonly"
                on_frame = self._received_frame if source.kind == required else None
                task = asyncio.create_task(track.relay(source, on_frame))
            if source.kind == required and target is not None:
                task.add_done_callback(self._relay_done)
            else:
                task.add_done_callback(self._discard_done)
            self._workers.append(task)

    @staticmethod
    def _discard_done(task):
        if not task.cancelled():
            task.exception()

    def _relay_done(self, task):
        if not task.cancelled():
            task.exception()
            self._camera_ended.set()

    def _watch(self, peer):
        role = "camera" if peer is self._camera else "viewer"

        @peer.on("iceconnectionstatechange")
        def ice_changed():
            _LOGGER.debug("WebRTC %s ICE state: %s", role, peer.iceConnectionState)

        @peer.on("connectionstatechange")
        def connection_changed():
            _LOGGER.debug("WebRTC %s connection state: %s", role, peer.connectionState)
            if peer.connectionState in ("failed", "closed"):
                if peer is self._camera:
                    self._camera_ended.set()
                elif peer is self._viewer:
                    self._viewer_lost = True
                    self.stop()
            elif all(
                item and item.connectionState == "connected"
                for item in (self._camera, self._viewer)
            ):
                self._connected.set()


def _camera_sdp(sdp: str) -> str:
    """Apply the upstream H.264 fallback only when the camera omits a profile."""
    lines = sdp.splitlines()
    h264 = {
        line.split(":", 1)[1].split()[0]
        for line in lines
        if line.startswith("a=rtpmap:") and " H264/" in line
    }
    for index, line in enumerate(lines):
        if (
            line.startswith("a=fmtp:")
            and line.split(":", 1)[1].split()[0] in h264
            and "profile-level-id" not in line
        ):
            lines[index] = line.rstrip() + ";profile-level-id=42e01f"
    return "\r\n".join(lines) + "\r\n"
