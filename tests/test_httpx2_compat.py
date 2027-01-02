"""Unit tests for httpx2 compatibility adapters, Anthropic wrapper, HTTPXAdapter, and auto-patch."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest

from rerunner.httpx2_compat import (
    AsyncHttpx2TransportAdapter,
    SyncHttpx2TransportAdapter,
)
from rerunner.integrations.anthropic import wrap_anthropic
from rerunner.integrations.base import HTTPXAdapter
from rerunner.patcher import (
    install_auto_patch,
    reset_active_session,
    set_active_session,
    uninstall_auto_patch,
)


def _build_fake_httpx2() -> ModuleType:
    mod = ModuleType("httpx2")

    class SyncByteStream:
        def __iter__(self):
            return iter(())

        def close(self) -> None:
            pass

    class AsyncByteStream:
        async def __aiter__(self):
            if False:
                yield b""

        async def aclose(self) -> None:
            pass

    class FakeResponse:
        def __init__(self, status_code: int, headers: Any, stream: Any, extensions: dict | None = None):
            self.status_code = status_code
            self.headers = headers
            self.stream = stream
            self.extensions = extensions or {}

    class FakeClient:
        def __init__(self, *args: Any, transport: Any = None, mounts: Any = None, **kwargs: Any):
            self._transport = transport
            self._mounts = {} if mounts is None else dict(mounts)

        def send(self, request: Any) -> Any:
            return self._transport.handle_request(request)

    class FakeAsyncClient:
        def __init__(self, *args: Any, transport: Any = None, mounts: Any = None, **kwargs: Any):
            self._transport = transport
            self._mounts = {} if mounts is None else dict(mounts)

        async def send(self, request: Any) -> Any:
            return await self._transport.handle_async_request(request)

    mod.SyncByteStream = SyncByteStream  # type: ignore[attr-defined]
    mod.AsyncByteStream = AsyncByteStream  # type: ignore[attr-defined]
    mod.Response = FakeResponse  # type: ignore[attr-defined]
    mod.Client = FakeClient  # type: ignore[attr-defined]
    mod.AsyncClient = FakeAsyncClient  # type: ignore[attr-defined]
    return mod


class _FakeSyncTransport(httpx.BaseTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/json"}, content=b'{"ok":true}')


class _FakeAsyncTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=b"async-chunk")


def test_sync_httpx2_stream_wrapping(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_httpx2 = _build_fake_httpx2()
    monkeypatch.setitem(sys.modules, "httpx2", fake_httpx2)

    adapter = SyncHttpx2TransportAdapter(_FakeSyncTransport(), fake_httpx2)
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages", content=b"{}")
    resp = adapter.handle_request(req)

    assert resp.status_code == 200
    assert isinstance(resp.stream, fake_httpx2.SyncByteStream)
    assert b"".join(resp.stream) == b'{"ok":true}'
    resp.stream.close()


@pytest.mark.asyncio
async def test_async_httpx2_stream_wrapping(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_httpx2 = _build_fake_httpx2()
    monkeypatch.setitem(sys.modules, "httpx2", fake_httpx2)

    adapter = AsyncHttpx2TransportAdapter(_FakeAsyncTransport(), fake_httpx2)
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages", content=b"{}")
    resp = await adapter.handle_async_request(req)

    assert resp.status_code == 200
    assert isinstance(resp.stream, fake_httpx2.AsyncByteStream)
    chunks = [chunk async for chunk in resp.stream]
    assert b"".join(chunks) == b"async-chunk"
    await resp.stream.aclose()


def test_wrap_anthropic_adapts_sync_and_async_httpx2_clients(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    fake_httpx2 = _build_fake_httpx2()
    monkeypatch.setitem(sys.modules, "httpx2", fake_httpx2)

    cassette = tmp_path / "run.jsonl"

    sync_sdk = SimpleNamespace(_client=fake_httpx2.Client())
    wrap_anthropic(sync_sdk, cassette, mode="replay")
    assert isinstance(sync_sdk._client._transport, SyncHttpx2TransportAdapter)

    async_sdk = SimpleNamespace(_client=fake_httpx2.AsyncClient())
    wrap_anthropic(async_sdk, cassette, mode="replay")
    assert isinstance(async_sdk._client._transport, AsyncHttpx2TransportAdapter)


def test_httpx_adapter_wraps_httpx2_clients(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    fake_httpx2 = _build_fake_httpx2()
    monkeypatch.setitem(sys.modules, "httpx2", fake_httpx2)

    cassette = tmp_path / "run.jsonl"

    sync_client = fake_httpx2.Client()
    assert HTTPXAdapter.can_wrap(sync_client)
    HTTPXAdapter.wrap(sync_client, cassette, mode="replay")
    assert isinstance(sync_client._transport, SyncHttpx2TransportAdapter)

    async_client = fake_httpx2.AsyncClient()
    assert HTTPXAdapter.can_wrap(async_client)
    HTTPXAdapter.wrap(async_client, cassette, mode="replay")
    assert isinstance(async_client._transport, AsyncHttpx2TransportAdapter)


def test_install_auto_patch_intercepts_httpx2_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_httpx2 = _build_fake_httpx2()
    monkeypatch.setitem(sys.modules, "httpx2", fake_httpx2)

    session = SimpleNamespace(
        auto_patch=True,
        transport=_FakeSyncTransport(),
        async_transport=_FakeAsyncTransport(),
    )
    token = set_active_session(session)  # type: ignore[arg-type]
    try:
        sync_client = fake_httpx2.Client()
        async_client = fake_httpx2.AsyncClient()
        assert isinstance(sync_client._transport, SyncHttpx2TransportAdapter)
        assert isinstance(async_client._transport, AsyncHttpx2TransportAdapter)
    finally:
        reset_active_session(token)

    # After uninstall, newly created clients are no longer auto-patched.
    plain_client = fake_httpx2.Client()
    assert plain_client._transport is None
