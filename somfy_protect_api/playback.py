"""One receive-only Somfy call relayed to one WebRTC viewer in process.

The camera-side negotiation follows SomfyProtect2MQTT 2026.12.2
by Minims and contributors, GPL-3.0. See ASYNC_NOTICE.md.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence

from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.sdp import candidate_from_sdp

from .video import finish_cleanup

SETUP_TIMEOUT = 25
HANG_UP_GRACE = 1


RETRY_DELAYS = (1, 2, 5)
STABLE_SECONDS = 60


class _ViewerTrack(MediaStreamTrack):
    """Keep the sender and its clock alive when the camera changes peers."""

    def __init__(self, kind):
        super().__init__()
        self.kind = kind
        self.frames = asyncio.Queue(maxsize=1)
        self.last = None

    async def relay(self, source, first_frame: asyncio.Event | None = None):
        offset = None
        while True:
            frame = await source.recv()
            if offset is None:
                offset = 0 if self.last is None else max(0, self.last - frame.pts)
            frame.pts += offset
            self.last = frame.pts + (frame.samples if self.kind == "audio" else 1)
            if self.frames.full():
                self.frames.get_nowait()
            self.frames.put_nowait(frame)
            if first_frame is not None:
                first_frame.set()
                first_frame = None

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
        self._camera_ended = asyncio.Event()
        self._camera = None
        self._tracks = {}
        self._workers = []
        self._delay = 0
        self._connected = asyncio.Event()
        self._first_frame = asyncio.Event()
        self._viewer = None
        self._pending = []
        self._stopped = asyncio.Event()
        self.stage = "camera readiness"

    def stop(self) -> None:
        self._stopped.set()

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
    ) -> None:
        async with stream.video(site, device, self._stopped) as video:
            attempt = 0
            try:
                while not self._stopped.is_set():
                    await self._call(video, ready, offer, answer)
                    if (
                        not video.remote_ended
                        or video.revoked
                        or self._stopped.is_set()
                        or not self._tracks
                        or not self._viewer
                        or self._viewer.connectionState != "connected"
                    ):
                        return
                    if video.duration >= STABLE_SECONDS:
                        attempt = 0
                    if attempt >= len(RETRY_DELAYS):
                        return
                    video = stream.renew_video(video)
                    self._camera_ended.clear()
                    self._connected.clear()
                    self._first_frame.clear()
                    self._delay = RETRY_DELAYS[attempt]
                    attempt += 1
            finally:
                self.stop()
                if self._viewer:
                    await finish_cleanup(self._viewer.close())

    async def _wait_camera_end(self, video):
        # A camera track can finish just before the matching signalling frame.
        await self._camera_ended.wait()
        try:
            await asyncio.wait_for(video.closed.wait(), HANG_UP_GRACE)
        except asyncio.TimeoutError:
            self.stop()

    async def _call(self, video, ready, offer, answer):
        tasks = [
            asyncio.create_task(self._play(video, ready, offer, answer)),
            asyncio.create_task(video.closed.wait()),
            asyncio.create_task(self._stopped.wait()),
            asyncio.create_task(self._wait_camera_end(video)),
        ]
        media_ready = asyncio.gather(self._connected.wait(), self._first_frame.wait())
        try:
            done, _ = await asyncio.wait(
                [*tasks, media_ready],
                timeout=SETUP_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise asyncio.TimeoutError
            if done == {media_ready}:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if tasks[0] in done:
                tasks[0].result()
        finally:
            await finish_cleanup(self._cleanup([*tasks, media_ready]))

    async def _cleanup(self, tasks):
        camera, self._camera = self._camera, None
        tasks.extend(self._workers)
        self._workers.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for track in self._tracks.values():
            if not track.frames.empty():
                track.frames.get_nowait()
        if camera:
            await camera.close()

    async def _play(self, video, ready, offer, answer) -> None:
        camera = None
        servers = []
        pending = []
        if self._delay:
            self.stage = "camera recovery"
            await asyncio.sleep(self._delay)
        self.stage = "camera readiness"
        if self._stopped.is_set() or video.closed.is_set():
            return
        if not await ready(video.site, video.device):
            raise RuntimeError("Camera unavailable")
        self.stage = "camera offer"
        if self._stopped.is_set() or video.closed.is_set():
            return
        await video.start(ready, self._stopped)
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
                local = await camera.createAnswer()
                local.sdp = local.sdp.replace("a=setup:active", "a=setup:passive")
                await camera.setLocalDescription(local)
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
        offered = {transceiver.kind for transceiver in viewer.getTransceivers()}
        for receiver in camera.getReceivers():
            track = receiver.track
            if track and track.kind in offered and track.kind not in self._tracks:
                relay = self._tracks[track.kind] = _ViewerTrack(track.kind)
                viewer.addTrack(relay)
        self._relay(camera)
        for transceiver in viewer.getTransceivers():
            transceiver.direction = "sendonly" if transceiver.sender.track else "inactive"
        async with self._ice_lock:
            for candidate in self._pending:
                await _add_candidate(viewer, candidate)
            self._pending.clear()
            self._viewer_ready = True
        await viewer.setLocalDescription(await viewer.createAnswer())
        answer(viewer.localDescription.sdp)

    def _relay(self, camera):
        sources = [r.track for r in camera.getReceivers() if r.track]
        if not self._tracks.keys() <= {source.kind for source in sources}:
            raise RuntimeError("Missing camera track")
        required = self._tracks.get("video") or self._tracks.get("audio")
        remaining = self._tracks.copy()
        for source in sources:
            track = remaining.pop(source.kind, None)
            if track is None:
                task = asyncio.create_task(_discard(source))
            else:
                first_frame = self._first_frame if track is required else None
                task = asyncio.create_task(track.relay(source, first_frame))
                task.add_done_callback(self._relay_done)
            self._workers.append(task)

    def _relay_done(self, task):
        if task in self._workers and not task.cancelled():
            self._camera_ended.set()

    def _watch(self, peer):
        @peer.on("connectionstatechange")
        def connection_changed():
            if peer is not self._viewer and peer is not self._camera:
                return
            if peer.connectionState in ("failed", "closed"):
                if peer is self._camera:
                    self._camera_ended.set()
                else:
                    self.stop()
            elif not self._connected.is_set() and all(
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
