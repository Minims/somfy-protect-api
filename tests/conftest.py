import json
from importlib.util import find_spec

import pytest
from requests import Response
from requests.adapters import BaseAdapter


class ScriptedAdapter(BaseAdapter):
    """Replace only network I/O; keep requests and OAuth processing real."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append((request, kwargs))
        if not self.replies:
            raise AssertionError(f"Unexpected request: {request.method} {request.url}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, body, *headers = reply
        response = Response()
        response.status_code = status
        response._content = (
            body if isinstance(body, bytes) else json.dumps(body).encode()
        )
        response.headers.update(headers[0] if headers else {})
        response.request = request
        response.url = request.url
        return response

    def close(self):
        pass


@pytest.fixture
def transport():
    def attach(sso, *replies):
        adapter = ScriptedAdapter(replies)
        sso.oauth.mount("https://", adapter)
        return adapter

    return attach


if find_spec("aiohttp") and find_spec("aioresponses"):
    pytest_plugins = ["tests.async_fixtures"]
else:
    collect_ignore_glob = ["test_async_*.py"]
