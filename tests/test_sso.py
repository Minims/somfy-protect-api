import json
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs

import pytest
from oauthlib.oauth2 import MissingTokenError
from requests import ConnectionError

from somfy_protect_api.sso import (
    SomfyProtectSso,
    read_token_from_file,
    write_token_to_file,
)

FRESH = {
    "access_token": "fresh",
    "refresh_token": "refresh",
    "token_type": "Bearer",
    "expires_in": 3600,
}


def test_constructor_has_no_implicit_cache_io(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "token.json").write_text('{"access_token": "unrelated"}')
    sso = SomfyProtectSso("user", "password")
    assert sso.get_token() == {}
    assert sso.token_updater is None


def test_password_grant_uses_jwt_timeout_and_callback(transport):
    saved = []
    sso = SomfyProtectSso("user", "password", token_updater=saved.append)
    wire = transport(sso, (200, FRESH))
    token = sso.request_token()
    request, options = wire.requests[0]
    assert request.url == "https://sso.myfox.io/oauth/oauth/v2/token/jwt"
    assert parse_qs(request.body)["grant_type"] == ["password"]
    assert options["timeout"] == 10
    assert token["access_token"] == "fresh"
    assert saved == [token]


@pytest.mark.parametrize(
    "credentials",
    [
        {},
        {"username": "user"},
        {"password": "password"},
    ],
)
def test_password_grant_rejects_incomplete_credentials_before_request(
    credentials, transport
):
    sso = SomfyProtectSso(**credentials)
    wire = transport(sso)

    with pytest.raises(
        ValueError, match="A username and password are required"
    ):
        sso.request_token()

    assert wire.requests == []


@pytest.mark.parametrize("status", [401, 403])
def test_auth_refusal_refreshes_once_and_shares_token(status, transport):
    sso = SomfyProtectSso(
        "user", "password", token={"access_token": "old", "refresh_token": "refresh"}
    )
    wire = transport(sso, (status, {}), (200, FRESH), (200, {"ok": True}))
    response, refreshed = sso.request("get", "https://api.myfox.io/v3/site")
    assert response.json() == {"ok": True}
    assert refreshed is True
    assert wire.requests[0][0].headers["Authorization"] == "Bearer old"
    assert wire.requests[2][0].headers["Authorization"] == "Bearer fresh"
    assert sso.get_token()["access_token"] == "fresh"


def test_expired_token_refreshes_before_sending_command(transport):
    sso = SomfyProtectSso(
        "user",
        "password",
        token={
            "access_token": "expired",
            "refresh_token": "refresh",
            "expires_at": 1,
        },
    )
    wire = transport(sso, (200, FRESH), (200, {"task": "id"}))
    response, refreshed = sso.request(
        "post", "https://api.myfox.io/action", json={"action": "reboot"}
    )
    assert response.json() == {"task": "id"}
    assert refreshed
    assert [r.method for r, _ in wire.requests] == ["POST", "POST"]
    assert wire.requests[1][0].headers["Authorization"] == "Bearer fresh"


def test_refused_refresh_falls_back_to_password_grant(transport):
    saved = []
    sso = SomfyProtectSso(
        "user",
        "password",
        token={"access_token": "old", "refresh_token": "bad"},
        token_updater=saved.append,
    )
    wire = transport(sso, (400, {"error": "invalid_grant"}), (200, FRESH))
    assert sso.refresh_tokens()["access_token"] == "fresh"
    assert [parse_qs(r.body)["grant_type"] for r, _ in wire.requests] == [
        ["refresh_token"],
        ["password"],
    ]
    assert len(saved) == 1


def test_websocket_reuses_token_renewed_by_another_thread(transport):
    sso = SomfyProtectSso(
        "user", "password", token={"access_token": "old", "refresh_token": "refresh"}
    )
    wire = transport(sso, (200, FRESH))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(sso.refresh_rejected_token, ["old", "old"]))
    assert [token["access_token"] for token in results] == ["fresh", "fresh"]
    assert len(wire.requests) == 1
    copy = sso.get_token()
    copy["access_token"] = "changed"
    assert sso.get_token()["access_token"] == "fresh"


@pytest.mark.parametrize("grant", ["password", "refresh"])
def test_rate_limit_wait_releases_lock_and_retries_once(grant, transport, monkeypatch):
    import somfy_protect_api.sso as module

    sso = SomfyProtectSso(
        "user", "password", token={"access_token": "old", "refresh_token": "refresh"}
    )
    wire = transport(sso, (429, {}, {"X-RateLimit-Retry-After": "2"}), (200, FRESH))
    waits = []

    def sleep(seconds):
        acquired = []

        def other_thread():
            locked = sso._oauth_lock.acquire(timeout=0.5)
            acquired.append(locked)
            if locked:
                sso._oauth_lock.release()

        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join(timeout=1)
        assert acquired == [True]
        waits.append(seconds)
        sso._token_rate_limit_deadline = 0

    monkeypatch.setattr(module.time, "sleep", sleep)
    token = sso.request_token() if grant == "password" else sso.refresh_tokens()
    assert token["access_token"] == "fresh"
    assert len(waits) == 1 and 0 < waits[0] <= 2
    assert len(wire.requests) == 2


def test_rate_limit_wait_rechecks_token_from_rest(transport, monkeypatch):
    sso = SomfyProtectSso("user", "password", token={"access_token": "old"})
    wire = transport(sso)
    monkeypatch.setattr(
        sso, "_wait_for_rate_limit_reset_locked", lambda: sso.set_token(FRESH)
    )
    assert sso.refresh_rejected_token("old")["access_token"] == "fresh"
    assert wire.requests == []


def test_missing_token_response_propagates(transport):
    sso = SomfyProtectSso("user", "password")
    transport(sso, (200, {}))
    with pytest.raises(MissingTokenError):
        sso.request_token()


def test_persistent_rate_limit_is_bounded(transport, monkeypatch):
    sso = SomfyProtectSso(
        "user", "password", token={"access_token": "old", "refresh_token": "refresh"}
    )
    wire = transport(
        sso,
        (429, {}, {"X-RateLimit-Retry-After": "2"}),
        (429, {}, {"X-RateLimit-Retry-After": "2"}),
    )
    monkeypatch.setattr(sso, "_wait_for_rate_limit_reset_locked", lambda: None)
    with pytest.raises(MissingTokenError):
        sso.refresh_tokens()
    assert len(wire.requests) == 2


def test_refused_token_retry_stops_after_one_refresh(transport):
    sso = SomfyProtectSso(
        "user", "password", token={"access_token": "old", "refresh_token": "refresh"}
    )
    wire = transport(sso, (401, {}), (200, FRESH), (401, {}))
    response, refreshed = sso.request("get", "https://api.myfox.io/v3/site")
    assert response.status_code == 401 and refreshed
    assert len(wire.requests) == 3


def test_request_transport_error_is_not_replayed(transport):
    sso = SomfyProtectSso("user", "password", token={"access_token": "old"})
    wire = transport(sso, ConnectionError("disconnected"))
    with pytest.raises(ConnectionError):
        sso.request("post", "https://api.myfox.io/action", json={})
    assert len(wire.requests) == 1


def test_explicit_cache_is_atomic_private_and_loadable(
    tmp_path, transport, monkeypatch
):
    cache = tmp_path / "nested" / "token.json"
    write_token_to_file({"access_token": "old"}, str(cache))
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    sso = SomfyProtectSso("user", "password", token_cache_path=str(cache))
    assert sso.get_token() == {"access_token": "old"}
    transport(sso, (200, FRESH))
    sso.request_token()
    assert read_token_from_file(str(cache))["access_token"] == "fresh"

    def fail_replace(*args):
        raise OSError("disk error")

    monkeypatch.setattr("somfy_protect_api.sso.os.replace", fail_replace)
    with pytest.raises(OSError, match="disk error"):
        write_token_to_file({"access_token": "lost"}, str(cache))
    assert json.loads(cache.read_text())["access_token"] == "fresh"
    assert list(cache.parent.iterdir()) == [cache]


def test_retry_policy_never_replays_commands():
    sso = SomfyProtectSso("user", "password")
    retry = sso.oauth.get_adapter("https://").max_retries
    assert not retry.is_retry("POST", 503)
    assert not retry.is_retry("PUT", 503)
    assert retry.is_retry("GET", 503)
    assert retry.read == 0 and retry.connect == 0


def test_token_only_session_can_refresh_and_persist(transport):
    saved = []
    sso = SomfyProtectSso(
        token={"access_token": "old", "refresh_token": "refresh"},
        token_updater=saved.append,
    )
    wire = transport(sso, (200, FRESH))
    assert sso.refresh_tokens()["access_token"] == "fresh"
    assert len(wire.requests) == 1
    assert parse_qs(wire.requests[0][0].body)["grant_type"] == ["refresh_token"]
    assert len(saved) == 1


@pytest.mark.parametrize(
    "credentials",
    [
        {},
        {
            "username": "user",
            "password": "password",
            "allow_password_fallback": False,
        },
    ],
)
def test_refresh_policy_does_not_send_password_on_rejection(transport, credentials):
    from oauthlib.oauth2 import InvalidGrantError

    sso = SomfyProtectSso(
        token={"access_token": "old", "refresh_token": "invalid"}, **credentials
    )
    wire = transport(sso, (400, {"error": "invalid_grant"}))
    with pytest.raises(InvalidGrantError):
        sso.refresh_tokens()
    assert len(wire.requests) == 1
    assert parse_qs(wire.requests[0][0].body)["grant_type"] == ["refresh_token"]
