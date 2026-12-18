"""One bounded signalling session on an existing Somfy event socket."""

import asyncio
import json
import time
from datetime import datetime, timezone
from uuid import uuid4


async def finish_cleanup(coro):
    """Keep the reservation until cleanup finishes, even on repeated cancellation."""
    task = asyncio.create_task(coro)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        task.result()
        raise asyncio.CancelledError
    return task.result()


class VideoSession:
    """Own only the session correlated to our explicit WebSocket start."""

    def __init__(self, socket, site, device, reconnect=None, budget=None, turn_cache=None):
        self._turn_cache = turn_cache if turn_cache is not None else {}
        self._budget = budget
        self._reconnect = reconnect
        self.socket = socket
        self.site = site
        self.device = device
        self.request = uuid4().hex.upper()
        self.session = None
        self.queue = asyncio.Queue(maxsize=64)
        self.closed = asyncio.Event()
        self.remote_ended = False
        self.assigned_at = 0.0
        self.duration = 0.0
        self.revoked = False
        self.retiring = False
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

    def revoke(self):
        self.revoked = True
        self.closed.set()

    async def start(self, ready, stopped):
        """Retry once on a fresh socket only if no session was assigned."""
        await self.control("start")
        if self._reconnect is None:
            return
        try:
            await asyncio.wait_for(self.assigned.wait(), timeout=4)
        except asyncio.TimeoutError:
            if stopped.is_set() or self.session or self.closed.is_set():
                return
            self.socket = await self._reconnect(self)
            if stopped.is_set() or self.closed.is_set():
                return
            self.retiring = False
            self.started = False
            self.request = uuid4().hex.upper()
            if not await ready(self.site, self.device):
                raise RuntimeError("Camera unavailable")
            if not stopped.is_set():
                await self.control("start")

    async def send(self, kind, **payload):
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
                data.get("device_id", self.device) != self.device
                or data.get("site_id", self.site) != self.site
            ):
                return
            self.revoke()
            return
        if not isinstance(key, str) or not key.startswith("video.webrtc."):
            return
        if (
            data.get("device_id", self.device) != self.device
            or data.get("site_id", self.site) != self.site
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
                self.assigned_at = time.monotonic()
                self.assigned.set()
            return
        if not self.session or sid != self.session:
            return
        if kind == "hang_up" and not self.closed.is_set():
            self.duration = time.monotonic() - self.assigned_at
            self.remote_ended = True
            self.closed.set()
        elif self.queue.full():
            self.revoke()
        elif kind in ("offer", "candidate", "turn.config", "keep_alive"):
            if kind == "turn.config" and (
                self.closed.is_set() or not self._remember_turn(data.get("turn"))
            ):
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
            kind, data = await self.queue.get()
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
