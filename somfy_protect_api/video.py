"""One bounded signalling session on an existing Somfy event socket."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from enum import Enum
from uuid import uuid4


_LOGGER = logging.getLogger(__name__)


class PlaybackEnd(str, Enum):
    """Why a playback attempt ended."""

    STOPPED = "stopped"
    SHUTTER_CLOSED = "shutter_closed"
    SIGNAL_LOST = "signal_lost"
    VIEWER_DISCONNECTED = "viewer_disconnected"
    CAMERA_DISCONNECTED = "camera_disconnected"
    MEDIA_STALLED = "media_stalled"


async def finish_cleanup(coro, cancellation: asyncio.CancelledError | None = None):
    """Finish cleanup before propagating the first cancellation."""
    task = asyncio.create_task(coro)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
        except Exception:
            break

    if cancellation is None:
        return task.result()
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as error:
        _LOGGER.warning("WebRTC cleanup failed during cancellation (%s)", type(error).__name__)
    raise cancellation


class VideoSession:
    """Own only the session correlated to our explicit WebSocket start."""

    def __init__(self, socket, site, device, *, budget=None, turn_cache=None):
        self._turn_cache = turn_cache if turn_cache is not None else {}
        self._budget = budget
        self.socket = socket
        self.site = site
        self.device = device
        self.request = uuid4().hex.upper()
        self.session = None
        self.queue = asyncio.Queue(maxsize=64)
        self.closed = asyncio.Event()
        self.end_reason = PlaybackEnd.SIGNAL_LOST
        self.remote_ended = False
        self.started = False
        self.assigned = asyncio.Event()

    def cached_turn(self):
        entry = self._turn_cache.get(self.site)
        if entry:
            expires, config = entry
            if expires > datetime.now(timezone.utc):
                return config
            del self._turn_cache[self.site]
        return None

    def _remember_turn(self, config):
        if not isinstance(config, dict) or not all(
            isinstance(config.get(k), str) and config[k]
            for k in ("url", "username", "password", "expires_at")
        ):
            return
        try:
            expires = datetime.strptime(
                config["expires_at"], "%Y-%m-%dT%H:%M:%S.%fZ"
            ).replace(tzinfo=timezone.utc)
        except ValueError:
            return
        if expires > datetime.now(timezone.utc):
            self._turn_cache[self.site] = (expires, config.copy())
            return True
        return False

    def close(self, reason=PlaybackEnd.SIGNAL_LOST):
        if reason is PlaybackEnd.SHUTTER_CLOSED:
            self.end_reason = reason
        if not self.closed.is_set():
            self.end_reason = reason
            self.closed.set()
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)

    async def send(self, kind, **payload):
        async def write():
            if self.closed.is_set() and kind != "hang_up":
                raise RuntimeError("Video unavailable")
            if kind == "start":
                if self._budget and self._budget.cooldown > 0:
                    raise RuntimeError("Video unavailable")
                self.started = True
            await self.socket.send_json(
                dict(
                    key="video.webrtc." + kind,
                    forward=True,
                    session_id=self.session or self.request,
                    **payload,
                )
            )

        await asyncio.wait_for(write(), 2)

    async def control(self, kind):
        await self.send(kind, site_id=self.site, device_id=self.device)

    def receive(self, data):
        key = data.get("key")
        status = data.get("status")
        if key == "camerastatus.shutter.close" or (
            key == "device.status"
            and data.get("device_id") == self.device
            and any(
                isinstance(fields, dict) and fields.get("shutter_state", "opened") != "opened"
                for fields in (data, status)
            )
        ):
            if (
                data.get("device_id") not in (None, self.device)
                or data.get("site_id") not in (None, self.site)
            ):
                return
            self.close(PlaybackEnd.SHUTTER_CLOSED)
            return
        if not isinstance(key, str) or not key.startswith("video.webrtc."):
            return
        if (
            data.get("device_id") not in (None, self.device)
            or data.get("site_id") not in (None, self.site)
        ):
            return
        sid = data.get("session_id")
        kind = key.removeprefix("video.webrtc.")
        if kind == "session":
            if (
                data.get("request_session_id", sid) == self.request
                and isinstance(sid, str)
                and sid
                and not self.session
            ):
                self.session = sid
                self.assigned.set()
            return
        if not self.session or sid != self.session or self.closed.is_set():
            return
        if kind == "hang_up":
            self.remote_ended = True
            self.close(PlaybackEnd.CAMERA_DISCONNECTED)
        elif kind in ("offer", "candidate", "turn.config", "keep_alive"):
            if self.queue.full():
                self.close()
                return
            if kind == "turn.config" and not self._remember_turn(data.get("turn")):
                return
            self.queue.put_nowait((kind, data))

    async def answer(self, sdp):
        lines = sdp.splitlines()
        clean = [
            line
            for line in lines
            if not line.startswith(("a=candidate:", "a=end-of-candidates"))
        ]
        await self.send(
            "answer", answer={"type": "answer", "sdp": "\r\n".join(clean) + "\r\n"}
        )
        index = -1
        mid = None
        for line in lines:
            if line.startswith("m="):
                index += 1
                mid = None
            if line.startswith("a=mid:"):
                mid = line[6:]
            if line.startswith("a=candidate:"):
                await self.send(
                    "candidate",
                    candidate={"sdp": line[2:], "sdpMid": mid, "sdpMLineIndex": index},
                )

    async def messages(self):
        while not self.closed.is_set():
            item = await self.queue.get()
            if self.closed.is_set():
                return
            kind, data = item
            if kind == "keep_alive":
                await self.control(kind)
            elif kind == "candidate" and "candidate" not in data:
                continue
            elif kind == "offer":
                offer = data["offer"]
                if isinstance(offer, str):
                    offer = json.loads(offer)
                if offer["type"] != "offer":
                    raise ValueError("Invalid offer")
                yield kind, offer["sdp"]
            else:
                yield kind, data.get("turn" if kind == "turn.config" else "candidate")
