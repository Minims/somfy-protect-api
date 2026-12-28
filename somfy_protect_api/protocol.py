"""Pure REST contracts extracted from the Minims 0.2.0 development API.

Source: somfy_protect_api/api/somfy_protect_api.py at
0cc1042ddf5e69f340b38e8e4ceddd4b87295ef3 (GPL-3.0-only).
"""

from enum import Enum
from typing import NamedTuple
from urllib.parse import quote

BASE_URL = "https://api.myfox.io"
SITES_PATH = "/v3/site"


class SirenSound(str, Enum):
    """Supported device test sounds."""

    SMOKE = "smokeExtended"
    ALARM = "siren1s"
    ARMING = "armed"
    DISARMING = "disarmed"
    INTRUSION = "intrusion"
    CONFIRMATION = "ok"


SIREN_TEST_SOUNDS = tuple(sound.value for sound in SirenSound)


class Request(NamedTuple):
    """A Somfy request without credentials or transport policy."""

    method: str
    path: str
    payload: dict[str, str | int] | None = None


def list_sites() -> Request:
    return Request("GET", SITES_PATH)


def get_site(site_id: str) -> Request:
    return Request("GET", f"{SITES_PATH}/{quote(site_id, safe='')}")


def list_devices(site_id: str) -> Request:
    return Request("GET", f"{get_site(site_id).path}/device")


def get_device(site_id: str, device_id: str) -> Request:
    return Request("GET", f"{list_devices(site_id).path}/{quote(device_id, safe='')}")


def set_security(site_id: str, status: str) -> Request:
    return Request("PUT", f"{get_site(site_id).path}/security", {"status": status})


def test_siren(site_id: str, device_id: str, sound: str) -> Request:
    if sound not in SIREN_TEST_SOUNDS:
        raise ValueError("Unsupported siren test sound")
    return Request(
        "POST",
        f"{get_device(site_id, device_id).path}/sound/{SirenSound(sound).value}",
        {},
    )


def trigger_alarm(site_id: str, mode: str = "alarm") -> Request:
    if mode not in ("alarm", "silent"):
        raise ValueError("Unsupported alarm mode")
    return Request("POST", f"{get_site(site_id).path}/panic", {"type": mode})


def stop_alarm(site_id: str) -> Request:
    return Request("PUT", f"{get_site(site_id).path}/alarm/stop", {})


def device_action(
    site_id: str, device_id: str, action: str, video_backend: str | None = None
) -> Request:
    payload: dict[str, str | int] = {"action": action}
    if video_backend:
        payload["video_backend"] = video_backend
    return Request("POST", f"{get_device(site_id, device_id).path}/action", payload)


def snapshot(site_id: str, device_id: str, *, refresh: bool = False) -> Request:
    action = "refresh-snapshot" if refresh else "snapshot"
    path = f"/video/site/{quote(site_id, safe='')}/device/{quote(device_id, safe='')}/{action}"
    return Request("POST", path, {} if refresh else {"refresh": 10})
