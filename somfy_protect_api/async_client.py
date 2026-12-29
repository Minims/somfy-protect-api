"""Typed async interface to Somfy Protect for Home Assistant."""

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from aiohttp import ClientSession

from . import protocol
from ._async_transport import (
    AuthenticationError,
    CommandError,
    ProtocolError,
    RequestBudget,
    SomfyError,
    Token,
    Transport,
    TokenChangedError,
    items_payload,
    object_payload,
)
from ._async_transport import (
    ConnectionError as ConnectionError,
)
from ._async_transport import (
    RateLimitError as RateLimitError,
)
from .events import EventStream


_LOGGER = logging.getLogger(__name__)

SIREN_TEST_SOUNDS = protocol.SIREN_TEST_SOUNDS
SirenSound = protocol.SirenSound


class _StringEnum(str, Enum):
    __str__ = str.__str__


class SecurityLevel(_StringEnum):
    """Alarm levels available via the Somfy REST API."""

    DISARMED = "disarmed"
    ARMED = "armed"
    PARTIAL = "partial"


class PrivacyGuardError(SomfyError):
    """Media access is blocked by a local privacy-shutter intent."""


class ShutterState(_StringEnum):
    """Known physical shutter positions."""

    OPEN = "opened"
    CLOSED = "closed"


# Fields mapped by the upstream device models and capability definitions.
PERCENT_METRICS = (
    "battery_level",
    "rlink_quality_percent",
    "lora_quality_percent",
    "wifi_level_percent",
)
DB_METRICS = ("rlink_quality", "wifi_level")
METRICS = PERCENT_METRICS + DB_METRICS
SHUTTER_CONFIRM_DELAYS = (1, 3, 6, 10)


@dataclass(frozen=True, slots=True)
class Site:
    """A discovered Somfy location and its polled alarm mode."""

    id: str
    name: str
    level: SecurityLevel | None


@dataclass(frozen=True, slots=True)
class Device:
    """The subset of device properties exposed as native entities."""

    site_id: str
    id: str
    name: str
    model: str | None
    version: str | None
    camera: bool
    has_shutter: bool | None
    shutter: ShutterState | None
    online: bool | None
    battery_low: bool | None
    metrics: dict[str, int | float]
    siren: bool = False


@dataclass(frozen=True, slots=True)
class Inventory:
    """One consistent poll of the account's accessible inventory."""

    sites: dict[str, Site]
    devices: dict[tuple[str, str], Device]


def _identifier(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ProtocolError("Somfy resource identifier is missing")
    return value


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_timestamp(value: str) -> datetime:
    if value.endswith("Z"):
        value = f"{value[:-1]}+00:00"
    return datetime.fromisoformat(value)


def _online(status: dict[str, Any]) -> bool | None:
    lost = status.get("device_lost")
    if isinstance(lost, bool):
        return not lost
    last_online = _text(status.get("last_online_at"))
    last_offline = _text(status.get("last_offline_at"))
    if last_online is None or last_offline is None:
        return None
    try:
        online_at = _parse_timestamp(last_online)
        offline_at = _parse_timestamp(last_offline)
    except ValueError:
        return None
    if online_at.tzinfo is None or offline_at.tzinfo is None or online_at == offline_at:
        return None
    return online_at > offline_at


def _site(data: dict[str, Any]) -> Site:
    site_id = _identifier(data, "site_id")
    level = data.get("security_level")
    return Site(
        site_id,
        _text(data.get("label")) or "Somfy Protect",
        SecurityLevel(level) if level in tuple(SecurityLevel) else None,
    )


def _device(
    site_id: str, data: dict[str, Any], known_shutters: set[tuple[str, str]]
) -> Device:
    definition = data.get("device_definition")
    definition = definition if isinstance(definition, dict) else {}
    status = data.get("status")
    status = status if isinstance(status, dict) else {}
    kind = (_text(definition.get("type")) or "").lower()
    model = _text(definition.get("label"))
    one = (model or "").casefold() in {"somfy one", "somfy one plus", "somfy one+"}
    device_id = _identifier(data, "device_id")
    key = (site_id, device_id)
    # Remember capability, never position. A later partial response must not
    # override a reported shutter with the shutterless model fallback.
    if one or "shutter_state" in status:
        known_shutters.add(key)
    has_shutter = None
    if key in known_shutters:
        has_shutter = True
    elif model == "Somfy Outdoor Camera":
        has_shutter = False
    shutter = status.get("shutter_state")
    low = status.get("battery_low")
    metrics = {}
    for key in METRICS:
        value = status.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        if not -1e6 <= value <= 1e6:
            continue
        if key in PERCENT_METRICS and not 0 <= value <= 100:
            continue
        metrics[key] = value

    return Device(
        site_id,
        device_id,
        _text(data.get("label")) or model or "Somfy Protect",
        model,
        _text(data.get("version")),
        one or "camera" in kind or "allinone" in kind,
        has_shutter,
        ShutterState(shutter) if shutter in tuple(ShutterState) else None,
        _online(status),
        low if isinstance(low, bool) else None,
        metrics,
        siren=one or "siren" in kind or "siren" in (model or "").casefold(),
    )


class SomfyClient:
    """Own account state and serialize token exchanges.

    The caller owns the aiohttp session.
    """

    def __init__(
        self,
        session: ClientSession,
        data: dict[str, Any] | None = None,
        save_token: Callable[[dict[str, str | float]], None] | None = None,
        *,
        budget: RequestBudget | None = None,
    ) -> None:
        self._budget = budget if budget is not None else RequestBudget()
        self._transport = Transport(session, self._budget)
        self._token = Token.load(data) if data is not None else None
        self._save_token = save_token
        self._pending_save: Token | None = None
        self._auth_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[Token] | None = None
        self._media_lock = asyncio.Lock()
        self._pending_capture: tuple[tuple[str, str], asyncio.Task[bytes]] | None = None
        self._known_shutters: set[tuple[str, str]] = set()
        self._closing: Counter[tuple[str, str]] = Counter()
        self._rejected_token: Token | None = None
        self._operations: set[asyncio.Task[object]] = set()
        self._closed = False

    def diagnostics(self) -> dict[str, int | dict[str, int]]:
        """Return anonymized aggregate request metrics."""
        return self._budget.diagnostics()

    def event_stream(self) -> EventStream:
        """Create a socket consumer sharing this account's token rotation."""
        return EventStream(
            self._authorize,
            self._budget,
            validate=self._validate_token,
            rejected=self._reject_token,
            track_operation=self._track_operation,
            untrack_operation=self._untrack_operation,
        )

    def _track_operation(self, task: asyncio.Task[object]) -> None:
        self._check_open()
        self._operations.add(task)

    def _untrack_operation(self, task: asyncio.Task[object]) -> None:
        self._operations.discard(task)

    async def login(self, username: str, password: str) -> dict[str, str | float]:
        """Get a refreshable session without retaining the password."""
        task = asyncio.current_task()
        assert task is not None
        self._operations.add(task)
        try:
            self._check_open()
            async with self._auth_lock:
                self._check_open()
                self._persist_rotated_token()
                token = await self._transport.exchange(
                    username=username,
                    password=password,
                    validate=self._check_open,
                )
                method, path, _ = protocol.list_sites()
                for site in items_payload(
                    await self._transport.rest(token, method, path, validate=self._check_open)
                ):
                    _identifier(site, "site_id")
                self._check_open()
                self._token = token
                self._rejected_token = None
                return token.store()
        finally:
            self._operations.discard(task)

    def close(self) -> None:
        """Prevent new calls and writes from requests completing after unload."""
        self._closed = True
        self._token = None
        self._rejected_token = None
        self._save_token = None
        self._pending_save = None
        current = asyncio.current_task()
        for task in tuple(self._operations):
            if task is not current:
                task.cancel()
        self._operations.clear()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            self._refresh_task = None

    def _check_open(self) -> None:
        if self._closed:
            raise SomfyError("Somfy client was unloaded")

    async def _authorize(self, rejected: Token | None = None) -> Token:
        self._check_open()
        if self._refresh_task is not None and not self._refresh_task.done():
            return await asyncio.shield(self._refresh_task)
        self._persist_rotated_token()
        current = self._token
        if current is None:
            raise AuthenticationError("Somfy session is missing")
        if (
            current is not rejected
            and current is not self._rejected_token
            and current.expires_at > time.time() + 30
        ):
            return current
        task = asyncio.create_task(
            self._refresh(
                current,
                rejected=current is rejected or current is self._rejected_token,
            )
        )
        task.add_done_callback(self._consume_refresh_result)
        self._refresh_task = task
        # A camera proxy or another caller can time out during a token rotation.
        return await asyncio.shield(task)

    def _reject_token(self, token: Token) -> None:
        if self._token is token:
            self._rejected_token = token

    def _validate_token(self, token: Token) -> None:
        self._check_open()
        if self._token is not token or self._rejected_token is token:
            raise TokenChangedError

    @staticmethod
    def _consume_refresh_result(task: asyncio.Task[Token]) -> None:
        if not task.cancelled():
            task.exception()

    async def _refresh(self, current: Token, *, rejected: bool) -> Token:
        async with self._auth_lock:
            self._check_open()
            latest = self._token
            if latest is None:
                raise AuthenticationError("Somfy session is missing")
            if latest is not current:
                if latest.expires_at > time.time() + 30:
                    return latest
                current = latest
                rejected = False
            self._budget.refresh_started(rejected=rejected)
            try:
                token = await self._transport.exchange(
                    previous=current,
                    validate=self._check_open,
                )
            except AuthenticationError:
                if self._token is current:
                    self._token = None
                self._budget.refresh_failed()
                raise
            except SomfyError:
                self._budget.refresh_failed()
                raise
            self._check_open()
            self._token = token
            self._rejected_token = None
            if self._save_token is not None:
                self._pending_save = token
                self._persist_rotated_token()
            return token

    def _persist_rotated_token(self) -> None:
        if self._pending_save is not None and self._save_token is not None:
            self._save_token(self._pending_save.store())
            self._pending_save = None

    async def _rest(
        self,
        request: protocol.Request,
        *,
        image: bool = False,
        validate: Callable[[], None] | None = None,
    ) -> bytes:
        method, path, payload = request
        task = asyncio.current_task()
        assert task is not None
        tracked = task in self._operations
        if not tracked:
            self._operations.add(task)
        try:
            for attempt in range(2):
                token = await self._authorize()
                try:
                    body = await self._transport.rest(
                        token,
                        method,
                        path,
                        payload=payload,
                        image=image,
                        validate=lambda: self._validate_request(token, validate),
                        rejected=lambda rejected: self._reject_token(rejected),
                    )
                except TokenChangedError:
                    continue
                except AuthenticationError:
                    self._reject_token(token)
                    if method != "GET":
                        raise CommandError(
                            "Somfy rejected the operation. Refresh and retry manually."
                        ) from None
                    if attempt:
                        raise
                    continue
                self._check_open()
                return body
            raise AuthenticationError("Somfy rejected the access token")
        finally:
            if not tracked:
                self._operations.discard(task)

    def _validate_request(
        self, token: Token, validate: Callable[[], None] | None
    ) -> None:
        self._validate_token(token)
        if validate is not None:
            validate()

    async def inventory(self) -> Inventory:
        """List sites and devices using the API's stable identifiers."""
        sites = {}
        devices = {}
        for item in items_payload(await self._rest(protocol.list_sites())):
            site_id = _identifier(item, "site_id")
            site = _site(object_payload(await self._rest(protocol.get_site(site_id))))
            if site.id != site_id:
                raise ProtocolError("Somfy returned a different site")
            sites[site_id] = site
            for raw in items_payload(await self._rest(protocol.list_devices(site_id))):
                device = _device(site_id, raw, self._known_shutters)
                key = (site_id, device.id)
                devices[key] = device
        return Inventory(sites, devices)

    async def set_security(self, site_id: str, level: SecurityLevel) -> None:
        """Set a supported alarm mode once."""
        await self._rest(protocol.set_security(site_id, level.value))

    async def test_siren(self, site_id: str, device_id: str, sound: str) -> None:
        """Play one supported siren test sound on a specific device."""
        await self._rest(protocol.test_siren(site_id, device_id, sound))

    async def trigger_alarm(self, site_id: str, *, silent: bool = False) -> None:
        """Trigger the site's alarm or silent panic alert exactly once."""
        await self._rest(protocol.trigger_alarm(site_id, "silent" if silent else "alarm"))

    async def stop_alarm(self, site_id: str) -> None:
        """Stop the site's active alarm."""
        await self._rest(protocol.stop_alarm(site_id))

    async def set_shutter(self, site_id: str, device_id: str, *, closed: bool) -> bool:
        """Move the shutter once and return whether Somfy confirmed the target state."""
        key = (site_id, device_id)
        if closed:
            self._closing[key] += 1
            if self._pending_capture is not None:
                camera, capture = self._pending_capture
                if camera == key:
                    capture.cancel()
        try:
            async with self._media_lock:
                await self._rest(
                    protocol.device_action(
                        site_id, device_id, "shutter_close" if closed else "shutter_open"
                    )
                )
                target = ShutterState.CLOSED if closed else ShutterState.OPEN
                return await self.confirm_shutter(site_id, device_id, target)
        finally:
            if closed:
                self._closing[key] -= 1
                if not self._closing[key]:
                    del self._closing[key]

    async def video_ready(self, site_id: str, device_id: str) -> bool:
        """Check the current device and privacy state before negotiating video."""
        async with self._media_lock:
            raw = object_payload(await self._rest(protocol.get_device(site_id, device_id)))
            device = _device(site_id, raw, self._known_shutters)
            return (
                device.id == device_id
                and raw.get("site_id") == site_id
                and device.camera
                and device.online is not False
                and (device.has_shutter is False or device.shutter is ShutterState.OPEN)
                and (site_id, device_id) not in self._closing
                and raw.get("video_backend") == "webrtc"
                and self._budget.cooldown <= 0
            )

    async def _camera(self, site_id: str, device_id: str) -> Device | None:
        raw = object_payload(await self._rest(protocol.get_device(site_id, device_id)))
        device = _device(site_id, raw, self._known_shutters)
        if device.id != device_id or raw.get("site_id") != site_id or not device.camera:
            return None
        return device

    async def confirm_shutter(self, site_id: str, device_id: str, target: ShutterState) -> bool:
        """Check the device after an acknowledgement without replaying the command."""
        for delay in SHUTTER_CONFIRM_DELAYS:
            await asyncio.sleep(delay)
            device = await self._camera(site_id, device_id)
            if device is not None and device.online is not False and device.shutter is target:
                return True
        return False

    async def _camera_open(self, site_id: str, device_id: str) -> bool:
        key = (site_id, device_id)
        if key in self._closing:
            return False
        device = await self._camera(site_id, device_id)
        if device is None:
            return False
        return (
            key not in self._closing
            and (device.has_shutter is False or device.shutter is ShutterState.OPEN)
            and device.online is not False
        )

    async def _capture(self, site_id: str, device_id: str, *, refresh: bool) -> bytes:
        # The media lock permits one capture task. CLOSE cancels it even while
        # aiohttp is waiting for a connection after middleware validation.
        key = (site_id, device_id)

        def validate_privacy() -> None:
            if key in self._closing:
                raise PrivacyGuardError

        capture = asyncio.create_task(
            self._rest(
                protocol.snapshot(site_id, device_id, refresh=refresh),
                image=not refresh,
                validate=validate_privacy,
            )
        )
        self._pending_capture = (key, capture)
        try:
            # Child cancellation is a result. Caller cancellation still propagates.
            (result,) = await asyncio.gather(capture, return_exceptions=True)
            if (
                isinstance(result, asyncio.CancelledError)
                and key in self._closing
                and not self._closed
            ):
                raise PrivacyGuardError
            if isinstance(result, BaseException):
                raise result
            return result
        finally:
            self._pending_capture = None

    async def _snapshot_request(
        self, site_id: str, device_id: str, *, refresh: bool
    ) -> bytes | None:
        """Reserve None for a blocked request, distinct from an empty response."""
        operation = "refresh" if refresh else "read"
        async with self._media_lock:
            try:
                if not await self._camera_open(site_id, device_id):
                    _LOGGER.debug("Snapshot %s blocked by camera availability or privacy", operation)
                    return None
                body = await self._capture(site_id, device_id, refresh=refresh)
                if not refresh and body and not await self._camera_open(site_id, device_id):
                    _LOGGER.debug("Snapshot discarded after camera state changed")
                    return None
                if not refresh and not body:
                    _LOGGER.debug("Snapshot read returned no JPEG")
                return body
            except PrivacyGuardError:
                _LOGGER.debug("Snapshot %s interrupted by shutter closure", operation)
                return None
            except SomfyError as error:
                _LOGGER.debug("Snapshot %s failed (%s)", operation, type(error).__name__)
                raise

    async def snapshot(self, site_id: str, device_id: str) -> bytes | None:
        """Read a JPEG after checking availability and any privacy shutter."""
        return await self._snapshot_request(site_id, device_id, refresh=False) or None

    async def refresh_snapshot(self, site_id: str, device_id: str) -> bool:
        """Request a fresh cloud capture if any privacy shutter is open."""
        return await self._snapshot_request(site_id, device_id, refresh=True) is not None

    async def fresh_snapshot(self, site_id: str, device_id: str) -> bytes | None:
        """Request one capture and return a changed JPEG, or None if unconfirmed."""
        previous = await self._snapshot_request(site_id, device_id, refresh=False)
        if previous is None or not await self.refresh_snapshot(site_id, device_id):
            return None

        # The refresh acknowledgement can precede publication by several seconds.
        # Leave the media lock free for shutter commands between guarded reads.
        for delay in (4, 2):
            await asyncio.sleep(delay)
            image = await self._snapshot_request(site_id, device_id, refresh=False)
            if image is None:
                return None
            if image and image != previous:
                return image
        _LOGGER.debug("Snapshot refresh produced no changed JPEG within the polling window")
        return None
