The asynchronous client adapts the Somfy Protect REST and SSO code published by
Minims and the SomfyProtect2MQTT contributors under the GNU General Public
License version 3. See LICENSE in the repository root.

Upstream source: https://github.com/Minims/SomfyProtect2MQTT/tree/c2de1ac323fefa7d6e14c23c149b8707597724ab
Release: 2026.12.2

The original request paths, OAuth client registration and payload contracts
are used by a reduced aiohttp implementation with caller-owned token persistence and no MQTT or video streaming.

The transport remains derived from the above release. The portable REST
contracts and OAuth client registration follow Minims/somfy-protect-api
development commit 0cc1042ddf5e69f340b38e8e4ceddd4b87295ef3, GPL-3.0-only.

The event client in `events.py` adapts the socket endpoint, acknowledgement
and selected event keys from `somfy_protect/websocket` at the
SomfyProtect2MQTT revision above. The async transport uses aiohttp.
