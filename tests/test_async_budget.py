"""Global Somfy request accounting, cooldowns and bounded retries."""

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from aiohttp import ClientSession
from somfy_protect_api import _async_transport as transport_module
from somfy_protect_api.async_client import RateLimitError, RequestBudget, SomfyClient

from .async_fixtures import DEVICE, OAUTH, SITE, SNAPSHOT, requests


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_provider_cooldown_shared_across_clients_and_operations(http, stored_token, status):
    """Apply the longer provider deadline before any other queued cloud operation."""
    entered = asyncio.Event()
    release = asyncio.Event()
    persist_deadline = Mock()
    budget = RequestBudget(save_deadline=persist_deadline)
    headers = {
        "Retry-After": "30",
        "X-RateLimit-Retry-After": format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=90), usegmt=True
        ),
        "X-RateLimit-Limit": "200",
        "X-RateLimit-Remaining": "0",
    }

    async def hold_response(url, **kwargs):
        entered.set()
        await release.wait()

    http.get(SITE, status=status, headers=headers, callback=hold_response)
    async with ClientSession() as session:
        coordinator_client = SomfyClient(session, stored_token, budget=budget)
        media_client = SomfyClient(session, stored_token, budget=budget)
        login_client = SomfyClient(session, budget=budget)
        first = asyncio.create_task(coordinator_client.inventory())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            media = asyncio.create_task(media_client.snapshot("fixture-site", "fixture-device"))
            login = asyncio.create_task(login_client.login("mock-user", "mock-password"))
            await asyncio.sleep(0)
            assert not media.done()
            assert not login.done()
        finally:
            release.set()
        outcomes = await asyncio.wait_for(
            asyncio.gather(first, media, login, return_exceptions=True), 2
        )

    assert all(isinstance(outcome, RateLimitError) for outcome in outcomes)
    assert all(80 < outcome.retry_after <= 90 for outcome in outcomes)
    assert len(requests(http, "GET", SITE)) == 1
    assert not requests(http, "GET", DEVICE)
    assert not requests(http, "POST", SNAPSHOT)
    assert not requests(http, "POST", OAUTH)
    persist_deadline.assert_called_once_with(budget.deadline)
    assert budget.diagnostics() == {
        "requests": 1,
        "status_codes": {str(status): 1},
        "token_refreshes": 0,
        "network_failures": 0,
        "cooldown_seconds": pytest.approx(90, abs=10),
        "rate_limit": 200,
        "rate_limit_remaining": 0,
    }


@pytest.mark.asyncio
async def test_headerless_rate_limits_use_capped_exponential_jitter(http, stored_token):
    """Back off without headers, cap the ceiling, and reset after success."""
    clock = Mock(return_value=1000.0)
    budget = RequestBudget()
    http.get(SITE, status=429, repeat=5)
    http.get(SITE, payload={"items": []})
    http.get(SITE, status=429, headers={"Retry-After": "fixture-invalid"})
    with (
        patch.object(transport_module, "time", SimpleNamespace(time=clock)),
        patch.object(transport_module.random, "uniform", side_effect=lambda low, high: high) as jitter,
    ):
        async with ClientSession() as session:
            client = SomfyClient(session, stored_token, budget=budget)
            for expected in [120, 240, 480, 900, 900]:
                with pytest.raises(RateLimitError) as limited:
                    await client.inventory()
                assert limited.value.retry_after == expected
                clock.return_value += expected
            await client.inventory()
            with pytest.raises(RateLimitError) as limited:
                await client.inventory()
            assert limited.value.retry_after == 120

    assert [call.args for call in jitter.call_args_list] == [
        (60, 120),
        (120, 240),
        (240, 480),
        (450, 900),
        (450, 900),
        (60, 120),
    ]
    assert len(requests(http, "GET", SITE)) == 7


@pytest.mark.asyncio
async def test_transient_get_retries_stop_after_three_attempts(http, stored_token):
    """Count every attempt and bound retries of transient transport failures."""
    http.get(SITE, exception=aiohttp.ClientConnectionError("fixture-connection"), repeat=3)
    budget = RequestBudget()
    sleep = AsyncMock()
    with (
        patch.object(
            transport_module, "asyncio", SimpleNamespace(sleep=sleep, TimeoutError=asyncio.TimeoutError)
        ),
        patch.object(transport_module.random, "uniform", side_effect=lambda low, high: high),
    ):
        async with ClientSession() as session:
            with pytest.raises(transport_module.ConnectionError):
                await SomfyClient(session, stored_token, budget=budget).inventory()

    assert [call.args for call in sleep.await_args_list] == [(0.5,), (1.0,)]
    assert len(requests(http, "GET", SITE)) == 3
    assert budget.diagnostics() == {
        "requests": 3,
        "status_codes": {},
        "token_refreshes": 0,
        "network_failures": 3,
        "cooldown_seconds": 0,
    }


@pytest.mark.asyncio
async def test_metrics_include_rotated_token_and_http_statuses(http, stored_token, fresh_token):
    """Count one token rotation and the individual HTTP responses it triggered."""
    http.get(SITE, status=401)
    http.post(OAUTH, payload=fresh_token)
    http.get(SITE, payload={"items": []}, headers={"X-RateLimit-Remaining": "77"})
    budget = RequestBudget()
    async with ClientSession() as session:
        await SomfyClient(session, stored_token, budget=budget).inventory()

    assert budget.diagnostics() == {
        "requests": 3,
        "status_codes": {"401": 1, "200": 2},
        "token_refreshes": 1,
        "network_failures": 0,
        "cooldown_seconds": 0,
        "rate_limit_remaining": 77,
        "refresh_rejected": 1,
        "lifetime_count": 1,
        "lifetime_min_seconds": 3600,
        "lifetime_max_seconds": 3600,
    }


@pytest.mark.asyncio
async def test_http_server_failures_are_not_network_failures(http, stored_token, monkeypatch):
    """Count 502 replies in HTTP metrics without double counting them."""
    http.get(SITE, status=502, repeat=3)
    budget = RequestBudget()
    monkeypatch.setattr(
        transport_module, "asyncio", SimpleNamespace(sleep=AsyncMock(), TimeoutError=asyncio.TimeoutError)
    )
    async with ClientSession() as session:
        with pytest.raises(transport_module.ConnectionError):
            await SomfyClient(session, stored_token, budget=budget).inventory()
    assert budget.diagnostics()["requests"] == 3
    assert budget.diagnostics()["status_codes"] == {"502": 3}
    assert budget.diagnostics()["network_failures"] == 0


def test_restored_aggregate_storage_drops_unknown_fields():
    """Only numeric allowlisted data survives a restored checkpoint."""
    budget = RequestBudget(
        aggregates={
            "requests": 4,
            "status_codes": {"200": 3, "429": 1, "unexpected": 10},
            "token_refreshes": True,
            "network_failures": -1,
            "refresh_rejected": 1,
            "extra": "fixture",
        },
    )
    assert budget.aggregates() == {
        "requests": 4,
        "status_codes": {"200": 3, "429": 1},
        "token_refreshes": 0,
        "network_failures": 0,
        "refresh_rejected": 1,
    }
