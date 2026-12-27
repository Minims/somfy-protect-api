"""Device siren sounds and site alarm commands with synthetic HTTP responses."""

import pytest
from aiohttp import ClientSession

from somfy_protect_api.async_client import RateLimitError, SomfyClient

from .async_fixtures import DEVICE, DEVICE_PAYLOAD, SITE, SITE_PAYLOAD, requests

pytestmark = pytest.mark.asyncio


async def test_siren_capability_and_sound_test(http, stored_token):
    """Detect an actual siren and send one selected sound exactly once."""
    http.get(SITE, payload={"items": [SITE_PAYLOAD]})
    site_url = f"{SITE}/fixture-site"
    http.get(site_url, payload=SITE_PAYLOAD)
    siren = {
        **DEVICE_PAYLOAD,
        "device_definition": {"type": "siren", "label": "Indoor Siren"},
    }
    http.get(f"{site_url}/device", payload={"items": [siren]})
    http.post(f"{DEVICE}/sound/siren1s", status=204)

    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        inventory = await client.inventory()
        device = inventory.devices["fixture-site", "fixture-device"]
        assert device.siren
        await client.test_siren("fixture-site", "fixture-device", "siren1s")

    calls = requests(http, "POST", f"{DEVICE}/sound/siren1s")
    assert len(calls) == 1


async def test_siren_rate_limit_does_not_send_another_command(http, stored_token):
    """Honor provider cooldown without retrying an audible command."""
    sound_url = f"{DEVICE}/sound/siren1s"
    http.post(sound_url, status=429, headers={"Retry-After": "45"})
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        for _ in range(2):
            with pytest.raises(RateLimitError):
                await client.test_siren("fixture-site", "fixture-device", "siren1s")

    assert len(requests(http, "POST", sound_url)) == 1


async def test_somfy_one_exposes_integrated_siren(http, stored_token):
    """Recognize the Somfy One's built-in siren as a supported capability."""
    http.get(SITE, payload={"items": [SITE_PAYLOAD]})
    site_url = f"{SITE}/fixture-site"
    http.get(site_url, payload=SITE_PAYLOAD)
    one = {
        **DEVICE_PAYLOAD,
        "device_definition": {"type": "allinone", "label": "Somfy One"},
    }
    http.get(f"{site_url}/device", payload={"items": [one]})

    async with ClientSession() as session:
        inventory = await SomfyClient(session, stored_token).inventory()

    assert inventory.devices["fixture-site", "fixture-device"].siren


async def test_siren_rejects_unknown_sound_before_request(http, stored_token):
    """Reject unknown sound names before building a request path."""
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        with pytest.raises(ValueError, match="Unsupported siren test sound"):
            await client.test_siren("fixture-site", "fixture-device", "unknown")
    assert not http.requests


@pytest.mark.parametrize("silent,mode", [(False, "alarm"), (True, "silent")])
async def test_trigger_alarm_mode(http, stored_token, silent, mode):
    """Send the selected panic mode once to the site endpoint."""
    http.post(f"{SITE}/fixture-site/panic", status=204)
    async with ClientSession() as session:
        await SomfyClient(session, stored_token).trigger_alarm("fixture-site", silent=silent)

    calls = requests(http, "POST", f"{SITE}/fixture-site/panic")
    assert len(calls) == 1
    assert calls[0].kwargs["json"] == {"type": mode}


async def test_trigger_and_stop_alarm(http, stored_token):
    """Stop the active alarm on the same site without changing its arming level."""
    panic_url = f"{SITE}/fixture-site/panic"
    stop_url = f"{SITE}/fixture-site/alarm/stop"
    http.post(panic_url, status=204)
    http.put(stop_url, status=204)
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        await client.trigger_alarm("fixture-site")
        await client.stop_alarm("fixture-site")

    assert [(method, str(url)) for method, url in http.requests] == [
        ("POST", panic_url),
        ("PUT", stop_url),
    ]
    (start,) = requests(http, "POST", panic_url)
    (stop,) = requests(http, "PUT", stop_url)
    assert start.kwargs["json"] == {"type": "alarm"}
    assert stop.kwargs["json"] == {}


async def test_stop_alarm_propagates_rate_limit(http, stored_token):
    """Surface the failed stop and respect the server's cooldown."""
    stop_url = f"{SITE}/fixture-site/alarm/stop"
    http.put(stop_url, status=429, headers={"Retry-After": "45"})
    async with ClientSession() as session:
        client = SomfyClient(session, stored_token)
        for _ in range(2):
            with pytest.raises(RateLimitError):
                await client.stop_alarm("fixture-site")

    assert len(requests(http, "PUT", stop_url)) == 1
