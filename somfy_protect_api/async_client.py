"""Typed async interface to Somfy Protect for Home Assistant."""

import asyncio
import time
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
    items_payload,
    object_payload,
)
from ._async_transport import (
    ConnectionError as ConnectionError,
)
from ._async_transport import (
    RateLimitError as RateLimitError,
)


class _StringEnum(str, Enum):
    __str__ = str.__str__


class SecurityLevel(_StringEnum):
    """Alarm levels available via the Somfy REST API."""

    DISARMED = "disarmed"
    ARMED = "armed"
    PARTIAL = "partial"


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
    has_shutter: bool
    shutter: ShutterState | None
    online: bool | None
    battery_low: bool | None
    metrics: dict[str, int | float]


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


def _device(site_id: str, data: dict[str, Any]) -> Device:
    definition = data.get("device_definition")
    definition = definition if isinstance(definition, dict) else {}
    status = data.get("status")
    status = status if isinstance(status, dict) else {}
    kind = (_text(definition.get("type")) or "").lower()
    model = _text(definition.get("label"))
    one = (model or "").casefold() in {"somfy one", "somfy one plus", "somfy one+"}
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
        _identifier(data, "device_id"),
        _text(data.get("label")) or model or "Somfy Protect",
        model,
        _text(data.get("version")),
        one or "camera" in kind or "allinone" in kind,
        one or "shutter_state" in status,
        ShutterState(shutter) if shutter in tuple(ShutterState) else None,
        _online(status),
        low if isinstance(low, bool) else None,
        metrics,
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
        self._auth_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[Token] | None = None
        self._media_lock = asyncio.Lock()
        self._media_sequence = 0
        self._shutter_intent: dict[tuple[str, str], int] = {}
        self._closing: dict[tuple[str, str], int] = {}
        self._close_sent: dict[tuple[str, str], int] = {}
        self._rejected_token: Token | None = None
        self._closed = False

    def diagnostics(self) -> dict[str, int | dict[str, int]]:
        """Return anonymized aggregate request metrics."""
        return self._budget.diagnostics()

    async def login(self, username: str, password: str) -> dict[str, str | float]:
        """Get a refreshable session without retaining the password."""
        self._check_open()
        async with self._auth_lock:
            self._check_open()
            token = await self._transport.exchange(username=username, password=password)
            self._check_open()
            self._token = token
            self._rejected_token = None
            # Verify credentials against REST as well as OAuth.
        items_payload(await self._rest(protocol.list_sites()))
        assert self._token is not None
        return self._token.store()

    def close(self) -> None:
        """Prevent new calls and writes from requests completing after unload."""
        self._closed = True
        self._token = None
        self._rejected_token = None
        self._save_token = None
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
                token = await self._transport.exchange(previous=current)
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
                self._save_token(token.store())
            return token

    async def _rest(
        self,
        request: protocol.Request,
        *,
        image: bool = False,
        dispatched: Callable[[], None] | None = None,
    ) -> bytes:
        method, path, payload = request
        token = await self._authorize()
        try:
            kwargs = {"dispatched": dispatched} if dispatched is not None else {}
            body = await self._transport.rest(
                token, method, path, payload=payload, image=image, **kwargs
            )
        except AuthenticationError:
            if self._token is token:
                self._rejected_token = token
            if method != "GET":
                # Never repeat a command automatically after it has been sent.
                raise CommandError(
                    "Somfy rejected the operation. Refresh and retry manually."
                ) from None
            token = await self._authorize(rejected=token)
            body = await self._transport.rest(
                token, method, path, payload=payload, image=image, **kwargs
            )
        self._check_open()
        return body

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
            confirmations = {
                key: sequence
                for key, sequence in self._close_sent.items()
                if self._closing.get(key) == sequence
            }
            for raw in items_payload(await self._rest(protocol.list_devices(site_id))):
                device = _device(site_id, raw)
                key = (site_id, device.id)
                devices[key] = device
                self._record_shutter_state(key, device.shutter, confirmations)
        return Inventory(sites, devices)

    async def set_security(self, site_id: str, level: SecurityLevel) -> None:
        """Set a supported alarm mode once."""
        await self._rest(protocol.set_security(site_id, level.value))

    def _reserve_shutter_intent(
        self, key: tuple[str, str], *, closed: bool
    ) -> int:
        self._media_sequence += 1
        sequence = self._media_sequence
        if closed:
            self._closing[key] = sequence
        self._close_sent.pop(key, None)
        self._shutter_intent[key] = sequence
        return sequence

    def _record_shutter_command(
        self, key: tuple[str, str], sequence: int, *, closed: bool
    ) -> None:
        if closed:
            if (
                self._closing.get(key) == sequence
                and self._shutter_intent.get(key) == sequence
            ):
                self._close_sent[key] = sequence
            return
        if self._shutter_intent.get(key) == sequence:
            self._closing.pop(key, None)
            self._close_sent.pop(key, None)

    def _record_shutter_state(
        self,
        key: tuple[str, str],
        shutter: ShutterState | None,
        confirmations: dict[tuple[str, str], int],
    ) -> None:
        pending = confirmations.get(key)
        if (
            shutter is ShutterState.CLOSED
            and pending is not None
            and self._closing.get(key) == pending
            and self._close_sent.get(key) == pending
        ):
            self._closing.pop(key, None)
            self._close_sent.pop(key, None)

    async def set_shutter(self, site_id: str, device_id: str, *, closed: bool) -> None:
        """Move the physical privacy shutter once."""
        key = (site_id, device_id)
        sequence = self._reserve_shutter_intent(key, closed=closed)
        async with self._media_lock:
            await self._rest(
                protocol.device_action(
                    site_id, device_id, "shutter_close" if closed else "shutter_open"
                ),
                dispatched=(
                    lambda: self._record_shutter_command(
                        key, sequence, closed=True
                    )
                )
                if closed
                else None,
            )
            self._record_shutter_command(key, sequence, closed=closed)

    async def _camera(self, site_id: str, device_id: str) -> Device | None:
        key = (site_id, device_id)
        confirmations = {
            key: sequence
            for key, sequence in self._close_sent.items()
            if self._closing.get(key) == sequence
        }
        raw = object_payload(await self._rest(protocol.get_device(site_id, device_id)))
        device = _device(site_id, raw)
        if device.id != device_id or raw.get("site_id") != site_id or not device.camera:
            return None
        self._record_shutter_state(key, device.shutter, confirmations)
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
        device = await self._camera(site_id, device_id)
        if device is None:
            return False
        key = (site_id, device_id)
        return (
            key not in self._closing
            and device.shutter is ShutterState.OPEN
            and device.online is not False
        )

    async def snapshot(self, site_id: str, device_id: str) -> bytes | None:
        """Read a JPEG only when fresh cloud device state confirms the shutter is open."""
        async with self._media_lock:
            if not await self._camera_open(site_id, device_id):
                return None
            image = await self._rest(
                protocol.snapshot(site_id, device_id),
                image=True,
            )
            if image and await self._camera_open(site_id, device_id):
                return image
        return None

    async def refresh_snapshot(self, site_id: str, device_id: str) -> bool:
        """Request a fresh cloud capture if the shutter is open."""
        async with self._media_lock:
            if not await self._camera_open(site_id, device_id):
                return False
            await self._rest(protocol.snapshot(site_id, device_id, refresh=True))
            return True
