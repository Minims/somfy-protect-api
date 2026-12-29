# Somfy Protect API

Somfy Protect REST and authentication client, based on the implementation
in [SomfyProtect2MQTT](https://github.com/Minims/SomfyProtect2MQTT).

Version **0.4.1** requires **Python 3.10 or newer** and adds optional experimental
WebRTC playback alongside native async REST and WebSocket event hints.
The REST API covers sites, devices, users,
security levels, alarm commands, snapshots, scenarios, history, video events,
siren tests and access commands.
See [issue #13](https://github.com/Minims/somfy-protect-api/issues/13) for WebRTC/HLS
and related work.

## Install from this checkout

```sh
python -m pip install .
```

## Usage

Authentication is separate from the REST client. Constructing either object does
not log in. Tokens stay in memory unless a cache path or persistence callback is supplied.
The optional file cache uses atomic replacement and owner-only file permissions.
For token-only sessions, omit the username and password and provide the saved token.
Use `allow_password_fallback=False` to surface refresh failures directly even
when the session has credentials for an explicit login.

```python
import os

from oauthlib.oauth2 import OAuth2Error
from requests import RequestException

from somfy_protect_api.api import SomfyProtectApi
from somfy_protect_api.sso import SomfyProtectSso

sso = SomfyProtectSso(
    username=os.environ["SOMFY_USERNAME"],
    password=os.environ["SOMFY_PASSWORD"],
    token_cache_path="token.json",  # Omit for in-memory tokens only.
)
api = SomfyProtectApi(sso=sso)

try:
    if not sso.get_token():
        sso.request_token()
    for site in api.get_sites():
        print(site.label, site.security_level)
except (RequestException, OAuth2Error) as error:
    # Avoid logging exception bodies or URLs that may contain tokens.
    print(f"Somfy request failed: {type(error).__name__}")
```

`SomfyProtectSso` serializes OAuth requests across threads. It refreshes expired
or rejected tokens, retries authentication once after a Somfy 429 backoff, and
lets WebSocket callers reuse a token already renewed by REST with
`refresh_rejected_token(rejected_access_token)`.
HTTP and token requests use a 10-second timeout. Transient read responses can be
retried; command POST/PUT requests are not automatically replayed on transport
errors or 5xx. A 401/403 permits one retry after refreshing authentication.

Video event requests use the bundled DigiCert root in addition to certifi,
only for `video.myfox.io`. TLS verification stays enabled.
Library logs and exception messages mask access tokens in URLs. Request/response
objects still contain authentication data; avoid logging them or enabling
third-party HTTP/OAuth debug logs when handling real credentials.

## Breaking changes from 0.1.8

- Replace `SomfyProtectApi(username=..., password=..., ...)` with a
  `SomfyProtectSso(...)` instance passed to `SomfyProtectApi(sso=...)`.
- Call `request_token()` and `refresh_tokens()` on the SSO, not the REST client.
  A supplied `token_updater` receives a token dictionary after login or refresh.
- `post()` and `put()` take `payload=`, replacing `json=`.
- Use `AvailableStatus.DISARMED`, `.ARMED`, `.PARTIAL`, or the strings `disarmed`,
  `armed`, `partial`. `armed_away` and `armed_night` are also accepted.
- `Device` follows the MQTT model: `box_id` is removed; `mac`, `update_available`
  and `video_backend` are exposed. Positional constructor arguments changed.
- Use `measure_ambient_light` rather than the old `measure_ambiant_light` action.
- Python below 3.10 and requests-oauthlib below 2.0 are no longer supported.

The existing import `somfy_protect_api.api.somfy_protect_api.SomfyProtectApi`
still resolves to the same REST class.

## Adopting this library in SomfyProtect2MQTT

The REST methods, constants, models and device categories follow the embedded
Somfy API. The main imports become:

```python
from somfy_protect_api.api import (
    ACCESS_LIST, ACTION_LIST, SIREN_TEST_SOUNDS, TEST_SIREN_ACTIONS, SomfyProtectApi,
)
from somfy_protect_api.api.devices.category import Category
from somfy_protect_api.api.model import AvailableStatus, Device, Site, User
from somfy_protect_api.sso import SomfyProtectSso, read_token_from_file, write_token_to_file
```

Keep `init_sso`, configuration validation, cache-path selection and legacy-cache
migration in MQTT. Its initializer should pass the selected `token_cache_path`
to this SSO. Keep the WebSocket, event handlers, MQTT publications and streaming
runtime there as well, sharing the same SSO instance with REST.
Local reexports can preserve `somfy_protect.api`/`somfy_protect.sso` imports while
removing the duplicated implementation. Tests that patch those modules must
patch symbols where they are used after extraction.
This repository does not change or migrate the MQTT application itself.

## Development

```sh
python -m pip install -e . pytest
python -m pytest
```

Tests replace network I/O; no Somfy credentials or devices are required.

## Optional async REST client

Install with `python -m pip install 'somfy-protect-api[async]'`. Inside an async
function, pass an application-owned aiohttp session, stored OAuth data and
a synchronous callback that checkpoints each token rotation:

```python
from somfy_protect_api.async_client import SomfyClient

client = SomfyClient(session, stored_token, save_token)
try:
    inventory = await client.inventory()
finally:
    client.close()
```

The caller closes the HTTP session. Use explicit login for initial sign-in.
Refresh never falls back to a password grant. Share a RequestBudget across
clients when they share a quota. Do not retry a dispatched control command.

For offline testing, install `python -m pip install -e '.[async]' pytest pytest-asyncio aioresponses pytest-socket`
and run
`python -m pytest --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1`.

## WebSocket event hints

Use a separate aiohttp session with redirect protection for the listener.
Reuse the REST client's token and request budget. Inside an async function:

```python
from aiohttp import ClientSession
from somfy_protect_api.events import event_redirect_trace

async with ClientSession(trace_configs=[event_redirect_trace()]) as events:
    await client.event_stream().run(events, on_ready, on_event)
```

Both callbacks are synchronous and must return quickly. Schedule reconciliation
when the connection becomes ready and on relevant hints. The listener only
exposes selected event types. The event callback does not expose media payloads.

To stop the listener, cancel and await its task before closing the client and
the event session. `run()` can also return normally if account authorization
fails or if another token rejection follows before a connection has lasted 30
seconds. A WebSocket HTTP 403 stays local to the listener. It allows one retry
with normal token authorization and does not force an OAuth exchange.

Keep REST polling active when the listener exits. After reauthentication or
once the WebSocket rejection has cleared, start a new task calling `run()` with
the working client and an open, redirect-protected event session. Wait for the
previous task to finish before starting another listener.

## Async snapshots

Use `await client.snapshot(site_id, device_id)` to read the available JPEG.
For an explicit capture, call `await client.fresh_snapshot(site_id, device_id)`.
It reads a baseline, requests one refresh and waits four seconds before reading
again. If the image is empty or unchanged, it waits two more seconds and tries
once more. Each read checks camera availability and privacy. The waits exclude
network time. API errors, including rate limits, propagate to the caller.

The result is a changed JPEG or `None` if access was blocked or no change was
confirmed. Byte comparison cannot establish capture time. An identical new
image can be rejected, and an empty baseline provides no prior image to compare.
Use this operation on demand because it issues several requests.

For diagnostics, enable DEBUG on `somfy_protect_api.async_client` or
`somfy_protect_api.playback` individually. These messages report operation
failures, connection stages and peer states without media or signaling payloads.

## Experimental WebRTC playback

Install the `webrtc` extra for receive-only playback. Use a single
`Playback` per viewer with the existing authenticated event stream and
`SomfyClient.video_ready`. Forward browser ICE candidates to `candidate()`
and call `stop()` on unsubscribe. Call `EventStream.stop_video(site, device)`
before requesting shutter closure and whenever the shutter is no longer
confirmed open, including after a failed status refresh. Only one session per stream is supported.
The viewer peer uses host candidates by default. For remote viewers, pass
`Playback(viewer_ice_servers=[RTCIceServer(urls="stun:example.org")])`
with your own aiortc STUN or TURN configuration. Pass `camera_ice_servers`
to configure a separate fallback for the camera peer when it has no fresh
or unexpired cached Somfy TURN configuration.

Testing so far covers the Somfy One. Long-running playback remains experimental.

The listener renews its connection after 30 minutes without application
messages, deferring renewal during playback and provider cooldowns.
The video call uses the current event connection and makes one start request.
Both peers must connect and relay the first video frame (or the first audio
frame for an audio-only viewer) within 25 seconds. The playback stage
distinguishes waiting for a session assignment from waiting for the offer.
After the first frame, ten seconds without required media ends the attempt.

`Playback.run()` returns a `PlaybackEnd` reason when the attempt ends.
Callers can use `async with Playback() as playback` to retain the viewer
peer across attempts and call `run()` again with the same viewer offer.
The library sends the viewer answer once. Decide whether to retry based on
the end reason and whether the viewer is still subscribed, and use bounded
backoff. Each call checks camera readiness again before starting. Shutter
closure and loss of event monitoring end playback without recovery.
