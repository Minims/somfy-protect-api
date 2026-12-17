import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from requests import Response

from somfy_protect_api import protocol
from somfy_protect_api.api.model import Device, Site
from somfy_protect_api.api.somfy_protect_api import SomfyProtectApi


SITE_ID = "site/with space?query#fragment"
DEVICE_ID = "device/with space?query#fragment"
ENCODED_SITE_ID = "site%2Fwith%20space%3Fquery%23fragment"
ENCODED_DEVICE_ID = "device%2Fwith%20space%3Fquery%23fragment"


@pytest.mark.parametrize(
    ("builder", "args", "kwargs", "expected"),
    [
        pytest.param(
            protocol.list_sites,
            (),
            {},
            protocol.Request("GET", "/v3/site"),
            id="list-sites",
        ),
        pytest.param(
            protocol.get_site,
            (SITE_ID,),
            {},
            protocol.Request("GET", f"/v3/site/{ENCODED_SITE_ID}"),
            id="get-site",
        ),
        pytest.param(
            protocol.list_devices,
            (SITE_ID,),
            {},
            protocol.Request("GET", f"/v3/site/{ENCODED_SITE_ID}/device"),
            id="list-devices",
        ),
        pytest.param(
            protocol.get_device,
            (SITE_ID, DEVICE_ID),
            {},
            protocol.Request(
                "GET",
                f"/v3/site/{ENCODED_SITE_ID}/device/{ENCODED_DEVICE_ID}",
            ),
            id="get-device",
        ),
        pytest.param(
            protocol.set_security,
            (SITE_ID, "partial"),
            {},
            protocol.Request(
                "PUT",
                f"/v3/site/{ENCODED_SITE_ID}/security",
                {"status": "partial"},
            ),
            id="set-security",
        ),
        pytest.param(
            protocol.device_action,
            (SITE_ID, DEVICE_ID, "stream_start"),
            {},
            protocol.Request(
                "POST",
                f"/v3/site/{ENCODED_SITE_ID}/device/{ENCODED_DEVICE_ID}/action",
                {"action": "stream_start"},
            ),
            id="device-action",
        ),
        pytest.param(
            protocol.device_action,
            (SITE_ID, DEVICE_ID, "change_video_backend", "webrtc"),
            {},
            protocol.Request(
                "POST",
                f"/v3/site/{ENCODED_SITE_ID}/device/{ENCODED_DEVICE_ID}/action",
                {
                    "action": "change_video_backend",
                    "video_backend": "webrtc",
                },
            ),
            id="device-action-video-backend",
        ),
        pytest.param(
            protocol.snapshot,
            (SITE_ID, DEVICE_ID),
            {},
            protocol.Request(
                "POST",
                f"/video/site/{ENCODED_SITE_ID}/device/{ENCODED_DEVICE_ID}/snapshot",
                {"refresh": 10},
            ),
            id="snapshot",
        ),
        pytest.param(
            protocol.snapshot,
            (SITE_ID, DEVICE_ID),
            {"refresh": True},
            protocol.Request(
                "POST",
                f"/video/site/{ENCODED_SITE_ID}/device/{ENCODED_DEVICE_ID}/refresh-snapshot",
                {},
            ),
            id="refresh-snapshot",
        ),
    ],
)
def test_shared_request_contract(builder, args, kwargs, expected):
    assert builder(*args, **kwargs) == expected


def _response(body):
    response = Response()
    response.status_code = 200
    response._content = json.dumps(body).encode()
    return response


def test_sync_transport_consumes_complete_request_contract():
    request = protocol.Request("PATCH", "/contract/path", {"value": 1})
    client = SomfyProtectApi(Mock())
    client._request = Mock(return_value=Mock())

    client._send_protocol_request(request)

    client._request.assert_called_once_with(
        "patch", "/contract/path", json={"value": 1}
    )


@pytest.mark.parametrize(
    (
        "builder_name",
        "builder_args",
        "client_call",
        "body",
        "expected_type",
    ),
    [
        ("list_sites", (), lambda client: client.get_sites(), {"items": []}, list),
        (
            "get_site",
            ("site",),
            lambda client: client.get_site("site"),
            {
                "site_id": "site",
                "label": "Site",
                "security_level": "disarmed",
                "diagnosis_status": "ok",
                "alarm": [],
                "services": {},
            },
            Site,
        ),
        (
            "list_devices",
            ("site",),
            lambda client: client.get_devices("site"),
            {"items": []},
            list,
        ),
        (
            "get_device",
            ("site", "device"),
            lambda client: client.get_device("site", "device"),
            {
                "device_id": "device",
                "site_id": "site",
                "label": "Device",
                "version": "1",
                "device_definition": {},
                "status": {},
                "diagnosis": {},
                "settings": {},
            },
            Device,
        ),
        (
            "set_security",
            ("site", "partial"),
            lambda client: client.update_security_level("site", "partial"),
            {},
            dict,
        ),
        (
            "device_action",
            ("site", "device", "stream_start", None),
            lambda client: client.action_device("site", "device", "stream_start"),
            {},
            dict,
        ),
        (
            "snapshot",
            ("site", "device"),
            lambda client: client.camera_snapshot("site", "device"),
            {},
            Response,
        ),
        (
            "snapshot",
            ("site", "device", True),
            lambda client: client.camera_refresh_snapshot("site", "device"),
            {},
            dict,
        ),
    ],
)
def test_sync_client_uses_shared_builder(
    monkeypatch,
    builder_name,
    builder_args,
    client_call,
    body,
    expected_type,
):
    request = protocol.Request("TRACE", f"/contract/{builder_name}", {"synthetic": 1})
    builder = Mock(return_value=request)
    monkeypatch.setattr(protocol, builder_name, builder)
    response = _response(body)
    client = SomfyProtectApi(Mock())
    client._send_protocol_request = Mock(return_value=response)

    result = client_call(client)

    builder.assert_called_once()
    if builder_name == "snapshot" and len(builder_args) == 3:
        builder.assert_called_once_with("site", "device", refresh=True)
    else:
        builder.assert_called_once_with(*builder_args)
    client._send_protocol_request.assert_called_once_with(request)
    assert isinstance(result, expected_type)


def test_async_transport_consumes_complete_request_contract():
    async_client = pytest.importorskip("somfy_protect_api.async_client")
    request = protocol.Request("PATCH", "/contract/path", {"value": 1})
    client = object.__new__(async_client.SomfyClient)
    token = object()
    client._authorize = AsyncMock(return_value=token)
    client._transport = Mock()
    client._transport.rest = AsyncMock(return_value=b"body")
    client._check_open = Mock()
    client._token = token
    client._rejected_token = None
    client._operations = set()

    result = asyncio.run(client._rest(request, image=True))

    assert result == b"body"
    client._transport.rest.assert_awaited_once()
    call = client._transport.rest.await_args
    assert call.args == (token, "PATCH", "/contract/path")
    assert call.kwargs["payload"] == {"value": 1}
    assert call.kwargs["image"] is True
    assert callable(call.kwargs["validate"])
    assert callable(call.kwargs["rejected"])
