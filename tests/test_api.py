import json
import logging
import traceback
from urllib.parse import parse_qs, urlparse

import pytest
from requests import ConnectionError, HTTPError

from somfy_protect_api.api.model import AvailableStatus, Device, Site, User
from somfy_protect_api.api.somfy_protect_api import SomfyProtectApi
from somfy_protect_api.sso import SomfyProtectSso

DEVICE = dict(
    device_id="d",
    site_id="s",
    label="Camera",
    version="1.2",
    device_definition={"label": "Somfy One"},
    status={},
    diagnosis={},
    settings={},
)
SITE = dict(
    site_id="s",
    label="Home",
    security_level="disarmed",
    diagnosis_status="ok",
    alarm=[],
    services={},
)
USER = dict(
    user_id="u",
    display_name="User",
    display_my_presence=True,
    present=True,
    activated=True,
    geo_fence={},
)


@pytest.fixture
def api(transport):
    def create(*replies, token=None):
        sso = SomfyProtectSso(
            "user", "password", token=token or {"access_token": "secret"}
        )
        wire = transport(sso, *replies)
        return SomfyProtectApi(sso=sso), wire

    return create


def test_public_api_exports_mqtt_constants():
    from somfy_protect_api.api import ACCESS_LIST, ACTION_LIST, TEST_SIREN_ACTIONS
    from somfy_protect_api.api import SomfyProtectApi as PublicApi

    assert PublicApi is SomfyProtectApi
    assert "stream_start" in ACTION_LIST
    assert "force_lock" in ACCESS_LIST
    assert "test_siren1s" in TEST_SIREN_ACTIONS


@pytest.mark.parametrize(
    "method,args,path,body,expected_type",
    [
        ("get_sites", (), "/v3/site", {"items": [SITE]}, list),
        ("get_site", ("s",), "/v3/site/s", SITE, Site),
        (
            "get_site_scenario",
            ("s",),
            "/v4/api/site/s/device/all/scenario",
            {"scenarios": []},
            dict,
        ),
        ("get_devices", ("s",), "/v3/site/s/device", {"items": [DEVICE]}, list),
        ("get_device", ("s", "d"), "/v3/site/s/device/d", DEVICE, Device),
        ("get_users", ("s",), "/v3/site/s/user", {"items": [USER]}, list),
        ("get_user", ("s", "u"), "/v3/site/s/user/u", USER, dict),
        (
            "get_scenarios_core",
            ("s",),
            "/v3/site/s/scenario-core",
            {"scenarios": []},
            dict,
        ),
        ("get_scenarios", ("s",), "/v3/site/s/scenario", {"scenarios": []}, dict),
        (
            "get_history",
            ("s",),
            "/v3/site/s/history",
            {"items": [{"event": "armed"}]},
            list,
        ),
    ],
)
def test_rest_read_routes_and_return_contracts(
    api, method, args, path, body, expected_type
):
    client, wire = api((200, body))
    result = getattr(client, method)(*args)
    assert isinstance(result, expected_type)
    assert wire.requests[0][0].url == "https://api.myfox.io" + path
    assert wire.requests[0][0].method == "GET"
    assert wire.requests[0][1]["timeout"] == 10
    if method == "get_users":
        assert isinstance(result[0], User) and result[0].geoFence == {}
    if method == "get_devices":
        assert result[0].id == "d"
    if method == "get_sites":
        assert result[0].id == "s"
    if method == "get_history":
        assert result == [{"event": "armed"}]


@pytest.mark.parametrize(
    "method,args,http,path,payload",
    [
        ("stop_alarm", ("s",), "PUT", "/v3/site/s/alarm/stop", {}),
        (
            "trigger_alarm",
            ("s", "silent"),
            "POST",
            "/v3/site/s/panic",
            {"type": "silent"},
        ),
        (
            "action_device",
            ("s", "d", "stream_start"),
            "POST",
            "/v3/site/s/device/d/action",
            {"action": "stream_start"},
        ),
        (
            "action_device",
            ("s", "d", "change_video_backend", "webrtc"),
            "POST",
            "/v3/site/s/device/d/action",
            {"action": "change_video_backend", "video_backend": "webrtc"},
        ),
        (
            "action_user",
            ("s", "u", "checkin"),
            "POST",
            "/v3/site/s/user/u/action",
            {"action": "checkin"},
        ),
        (
            "test_siren",
            ("s", "d", "siren1s"),
            "POST",
            "/v3/site/s/device/d/sound/siren1s",
            {},
        ),
        (
            "trigger_access",
            ("s", "d", "gate"),
            "POST",
            "/v3/site/s/device/d/access/trigger",
            {"type": "gate"},
        ),
        (
            "camera_refresh_snapshot",
            ("s", "d"),
            "POST",
            "/video/site/s/device/d/refresh-snapshot",
            {},
        ),
    ],
)
def test_rest_command_routes_and_payloads(api, method, args, http, path, payload):
    client, wire = api((200, {"task": "id"}))
    assert getattr(client, method)(*args) == {"task": "id"}
    request = wire.requests[0][0]
    assert (request.method, request.url) == (http, "https://api.myfox.io" + path)
    assert json.loads(request.body) == payload


@pytest.mark.parametrize(
    "level,want",
    [
        (AvailableStatus.ARMED, "armed"),
        (" ARMED_NIGHT ", "partial"),
        ("armed_away", "armed"),
        ("disarmed", "disarmed"),
    ],
)
def test_security_levels_are_normalized(api, level, want):
    client, wire = api((200, {}))
    client.update_security_level("s", level)
    assert json.loads(wire.requests[0][0].body) == {"status": want}


@pytest.mark.parametrize(
    "method,args",
    [
        ("update_security_level", ("s", "invalid")),
        ("update_security_level", ("s", 1)),
        ("trigger_alarm", ("s", "invalid")),
        ("action_device", ("s", "d", "invalid")),
        ("action_user", ("s", "u", "invalid")),
        ("test_siren", ("s", "d", "invalid")),
        ("trigger_access", ("s", "d", "invalid")),
    ],
)
def test_invalid_commands_never_reach_network(api, method, args):
    client, wire = api()
    with pytest.raises(ValueError):
        getattr(client, method)(*args)
    assert wire.requests == []


def test_update_device_does_not_mutate_settings(api):
    client, wire = api((200, {}))
    settings = {"object": "metadata", "global": {"sensitivity": 3}}
    client.update_device("s", "d", "Camera", settings)
    assert settings == {"object": "metadata", "global": {"sensitivity": 3}}
    assert json.loads(wire.requests[0][0].body) == {
        "label": "Camera",
        "settings": {"global": {"sensitivity": 3}},
    }


@pytest.mark.parametrize("status", [200, 202])
def test_snapshot_returns_raw_response_only_when_ready(api, status):
    client, wire = api((status, b"JPEG"))
    result = client.camera_snapshot("s", "d")
    assert (result.content if result is not None else None) == (
        b"JPEG" if status == 200 else None
    )
    assert json.loads(wire.requests[0][0].body) == {"refresh": 10}


def test_device_categories_handle_missing_labels(api):
    from somfy_protect_api.api.devices.category import Category

    unknown = dict(DEVICE, device_id="other", device_definition={"label": None})
    client, _ = api((200, {"items": [unknown, DEVICE]}))
    assert [d.id for d in client.get_devices("s", Category.SOMFY_ONE)] == ["d"]


def test_device_http_errors_are_not_hidden_by_json_parsing(api):
    client, _ = api((503, b"not json"))
    with pytest.raises(HTTPError):
        client.get_devices("s")


def test_successful_invalid_json_is_reported(api):
    client, _ = api((200, b"not json"))
    with pytest.raises(ValueError):
        client.get_devices("s")


def test_device_events_use_video_certificate_and_redact_logs(api, caplog):
    client, wire = api((200, {"events": []}))
    with caplog.at_level(logging.DEBUG, logger="somfy_protect_api"):
        assert client.get_device_events("s", "d") == {"events": []}
    request, options = wire.requests[0]
    assert urlparse(request.url).netloc == "video.myfox.io"
    assert parse_qs(urlparse(request.url).query) == {"access_token": ["secret"]}
    assert "secret" not in caplog.text
    assert "secret" not in repr(client._metrics)
    from pathlib import Path

    assert "DigiCert Global Root" in Path(options["verify"]).read_text()


def test_video_failure_log_does_not_echo_token_from_exception(api, caplog):
    failure = ConnectionError(
        "failed https://video.myfox.io/events?access_token=secret"
    )
    failure.__cause__ = ValueError("underlying URL with access_token=secret")
    client, _ = api(failure)
    with caplog.at_level(logging.DEBUG, logger="somfy_protect_api"):
        with pytest.raises(ConnectionError) as error:
            client.get_device_events("s", "d")
    assert "secret" not in caplog.text
    assert "secret" not in str(error.value)
    assert "secret" not in "".join(traceback.format_exception(error.value))


def test_video_http_error_does_not_expose_token(api):
    client, _ = api((503, {}))
    with pytest.raises(HTTPError) as error:
        client.get_device_events("s", "d")
    assert "secret" not in str(error.value)
    assert error.value.response.status_code == 503


@pytest.mark.parametrize("expired", [False, True])
def test_video_query_uses_refreshed_token(api, expired):
    token = {
        "access_token": "old",
        "refresh_token": "refresh",
        "expires_at": 1 if expired else 9999999999,
    }
    fresh = {
        "access_token": "new",
        "refresh_token": "refresh",
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    replies = [(200, fresh), (200, {"events": []})]
    if not expired:
        replies.insert(0, (401, {}))
    client, wire = api(*replies, token=token)
    assert client.get_device_events("s", "d") == {"events": []}
    sent = wire.requests[-1][0]
    assert parse_qs(urlparse(sent.url).query) == {"access_token": ["new"]}
    assert sent.headers["Authorization"] == "Bearer new"


def test_camera_helpers_use_site_and_device_ids(api):
    from somfy_protect_api.api.devices.indoor_camera import IndoorCamera
    from somfy_protect_api.api.devices.myfox_camera import MyFoxCamera

    client, wire = api((200, {}), (200, {}))
    IndoorCamera(Site(**SITE), Device(**DEVICE), client).open_shutter()
    MyFoxCamera(Site(**SITE), Device(**DEVICE), client).close_shutter()
    assert [json.loads(r.body) for r, _ in wire.requests] == [
        {"action": "shutter_open"},
        {"action": "shutter_close"},
    ]
    assert all(
        r.url == "https://api.myfox.io/v3/site/s/device/d/action"
        for r, _ in wire.requests
    )


def test_device_route_encodes_each_identifier(api):
    client, wire = api((200, DEVICE))
    assert client.get_device("site/one", "camera?two").id == "d"
    request, _ = wire.requests[0]
    assert urlparse(request.url).path == "/v3/site/site%2Fone/device/camera%3Ftwo"
    assert not urlparse(request.url).query
