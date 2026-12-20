"""Unit tests for requests_patcher and aiohttp_patcher (Issue #223)."""

from __future__ import annotations

import base64
from types import SimpleNamespace
import warnings

import httpx
import pytest

from rerunner.patchers.aiohttp_patcher import (
    install_aiohttp_patch,
    uninstall_aiohttp_patch,
)
from rerunner.patchers.requests_patcher import (
    install_requests_patch,
    uninstall_requests_patch,
)


class _RecordingSyncTransport:
    def __init__(self, body: bytes = b'{"ok": true}', status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self._body = body
        self._status = status

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            status_code=self._status,
            headers={"content-type": "application/json"},
            content=self._body,
            request=request,
        )


class _RecordingAsyncTransport:
    def __init__(self, body: bytes = b"hello world stream", status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self._body = body
        self._status = status

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            status_code=self._status,
            headers={"content-type": "text/plain"},
            content=self._body,
            request=request,
        )


def test_requests_patcher_preserves_cookies_auth_timeout_redirects_and_form() -> None:
    requests = pytest.importorskip("requests")
    transport = _RecordingSyncTransport()
    session_obj = SimpleNamespace(auto_patch=True, transport=transport)

    orig = requests.Session.request
    install_requests_patch(lambda: session_obj)
    try:
        with requests.Session() as s:
            s.headers["X-Session"] = "from-session"
            resp = s.post(
                "https://api.example.com/submit",
                params={"q": "1"},
                data={"a": "1", "b": "two"},
                headers={"X-Custom": "val"},
                cookies={"sid": "abc123"},
                auth=("alice", "secret"),
                timeout=12.5,
                allow_redirects=False,
            )
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}

        assert len(transport.requests) == 1
        req = transport.requests[0]
        assert str(req.url) == "https://api.example.com/submit?q=1"
        assert req.headers["x-session"] == "from-session"
        assert req.headers["x-custom"] == "val"
        assert "sid=abc123" in req.headers["cookie"]
        expected_auth = "Basic " + base64.b64encode(b"alice:secret").decode("ascii")
        assert req.headers["authorization"] == expected_auth
        assert req.headers["content-type"] == "application/x-www-form-urlencoded"
        assert req.content == b"a=1&b=two"
        assert req.extensions["timeout"] == 12.5
        assert req.extensions["allow_redirects"] is False
    finally:
        uninstall_requests_patch()

    assert requests.Session.request is orig


def test_requests_patcher_supports_multipart_files_and_streaming() -> None:
    requests = pytest.importorskip("requests")
    transport = _RecordingSyncTransport(body=b"chunk1chunk2")
    session_obj = SimpleNamespace(auto_patch=True, transport=transport)

    install_requests_patch(lambda: session_obj)
    try:
        with requests.Session() as s:
            resp = s.post(
                "https://api.example.com/upload",
                files={"file": ("hello.txt", b"file-bytes", "text/plain")},
                stream=True,
            )
            chunks = list(resp.iter_content(chunk_size=6))
            assert chunks == [b"chunk1", b"chunk2"]

        req = transport.requests[0]
        assert "multipart/form-data" in req.headers["content-type"]
        assert b"file-bytes" in req.content
    finally:
        uninstall_requests_patch()


def test_requests_patcher_warns_on_unsupported_proxies() -> None:
    requests = pytest.importorskip("requests")
    transport = _RecordingSyncTransport()
    session_obj = SimpleNamespace(auto_patch=True, transport=transport)

    install_requests_patch(lambda: session_obj)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with requests.Session() as s:
                s.get("https://api.example.com/ping", proxies={"https": "http://proxy:8080"})
        assert any("proxies" in str(w.message) for w in caught)
    finally:
        uninstall_requests_patch()


@pytest.mark.asyncio
async def test_aiohttp_patcher_preserves_form_cookies_auth_redirects_and_streaming() -> None:
    aiohttp = pytest.importorskip("aiohttp")
    transport = _RecordingAsyncTransport(body=b"abcdef123456")
    session_obj = SimpleNamespace(auto_patch=True, async_transport=transport)

    orig = aiohttp.ClientSession._request
    install_aiohttp_patch(lambda: session_obj)
    try:
        async with (
            aiohttp.ClientSession(headers={"X-Base": "1"}) as client,
            client.post(
                "https://api.example.com/form",
                params={"k": "v"},
                data={"field": "value"},
                headers={"X-Call": "2"},
                cookies={"tok": "xyz"},
                auth=aiohttp.BasicAuth("bob", "pw"),
                allow_redirects=False,
            ) as resp,
        ):
            assert resp.status == 200
            streamed = [chunk async for chunk in resp.content.iter_chunked(6)]
            assert streamed == [b"abcdef", b"123456"]

        assert len(transport.requests) == 1
        req = transport.requests[0]
        assert str(req.url) == "https://api.example.com/form?k=v"
        assert req.headers["x-base"] == "1"
        assert req.headers["x-call"] == "2"
        assert "tok=xyz" in req.headers["cookie"]
        expected_auth = "Basic " + base64.b64encode(b"bob:pw").decode("ascii")
        assert req.headers["authorization"] == expected_auth
        assert req.headers["content-type"] == "application/x-www-form-urlencoded"
        assert req.content == b"field=value"
        assert req.extensions["allow_redirects"] is False
    finally:
        uninstall_aiohttp_patch()

    assert aiohttp.ClientSession._request is orig
