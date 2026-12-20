"""Compatibility adapters and auto-patch hooks for httpx2 clients."""

from __future__ import annotations

import importlib
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx


def _get_httpx2() -> Any | None:
    try:
        return importlib.import_module("httpx2")
    except ImportError:
        return None


def is_httpx2_async_client(client: Any) -> bool:
    """Return True if *client* is an httpx2.AsyncClient instance."""
    httpx2 = _get_httpx2()
    if httpx2 is None:
        return False
    async_cls = getattr(httpx2, "AsyncClient", None)
    return async_cls is not None and isinstance(client, async_cls)


def is_httpx2_sync_client(client: Any) -> bool:
    """Return True if *client* is an httpx2.Client instance."""
    httpx2 = _get_httpx2()
    if httpx2 is None:
        return False
    sync_cls = getattr(httpx2, "Client", None)
    return sync_cls is not None and isinstance(client, sync_cls)


def is_httpx2_client(client: Any) -> bool:
    """Return True if *client* is an httpx2.Client or httpx2.AsyncClient."""
    return is_httpx2_sync_client(client) or is_httpx2_async_client(client)


def _to_httpx_request(request: Any) -> httpx.Request:
    if isinstance(request, httpx.Request):
        return request
    content = request.read() if hasattr(request, "read") else getattr(request, "content", b"")
    headers = list(request.headers.raw) if hasattr(request.headers, "raw") else dict(request.headers)
    return httpx.Request(
        method=request.method,
        url=str(request.url),
        headers=headers,
        content=content,
    )


async def _to_httpx_request_async(request: Any) -> httpx.Request:
    if isinstance(request, httpx.Request):
        return request
    content = await request.aread() if hasattr(request, "aread") else getattr(request, "content", b"")
    headers = list(request.headers.raw) if hasattr(request.headers, "raw") else dict(request.headers)
    return httpx.Request(
        method=request.method,
        url=str(request.url),
        headers=headers,
        content=content,
    )


def _make_sync_stream(httpx2: Any, response: httpx.Response) -> Any:
    base = getattr(httpx2, "SyncByteStream", object)

    class _AdaptedSyncByteStream(base):  # type: ignore[misc,valid-type]
        def __init__(self, resp: httpx.Response) -> None:
            self._resp = resp

        def __iter__(self) -> Iterator[bytes]:
            if self._resp.is_stream_consumed:
                if self._resp.content:
                    yield self._resp.content
            else:
                yield from self._resp.iter_raw()

        def close(self) -> None:
            self._resp.close()

    return _AdaptedSyncByteStream(response)


def _make_async_stream(httpx2: Any, response: httpx.Response) -> Any:
    base = getattr(httpx2, "AsyncByteStream", object)

    class _AdaptedAsyncByteStream(base):  # type: ignore[misc,valid-type]
        def __init__(self, resp: httpx.Response) -> None:
            self._resp = resp

        async def __aiter__(self) -> AsyncIterator[bytes]:
            if self._resp.is_stream_consumed:
                if self._resp.content:
                    yield self._resp.content
            else:
                async for chunk in self._resp.aiter_raw():
                    yield chunk

        async def aclose(self) -> None:
            await self._resp.aclose()

    return _AdaptedAsyncByteStream(response)


class SyncHttpx2TransportAdapter:
    """Adapt an httpx.BaseTransport (e.g. CassetteTransport) for httpx2.Client."""

    def __init__(self, inner: httpx.BaseTransport, httpx2_mod: Any | None = None) -> None:
        self._inner = inner
        self._httpx2 = httpx2_mod or _get_httpx2()

    def handle_request(self, request: Any) -> Any:
        httpx_req = _to_httpx_request(request)
        resp = self._inner.handle_request(httpx_req)
        if self._httpx2 is None:
            return resp
        return self._httpx2.Response(
            status_code=resp.status_code,
            headers=list(resp.headers.raw),
            stream=_make_sync_stream(self._httpx2, resp),
            extensions=dict(resp.extensions),
        )

    def close(self) -> None:
        self._inner.close()


class AsyncHttpx2TransportAdapter:
    """Adapt an httpx.AsyncBaseTransport (e.g. AsyncCassetteTransport) for httpx2.AsyncClient."""

    def __init__(self, inner: httpx.AsyncBaseTransport, httpx2_mod: Any | None = None) -> None:
        self._inner = inner
        self._httpx2 = httpx2_mod or _get_httpx2()

    async def handle_async_request(self, request: Any) -> Any:
        httpx_req = await _to_httpx_request_async(request)
        resp = await self._inner.handle_async_request(httpx_req)
        if self._httpx2 is None:
            return resp
        return self._httpx2.Response(
            status_code=resp.status_code,
            headers=list(resp.headers.raw),
            stream=_make_async_stream(self._httpx2, resp),
            extensions=dict(resp.extensions),
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def adapt_transport_for_client(client: Any, transport: Any, *, is_async: bool) -> Any:
    """Wrap *transport* in an httpx2 adapter when *client* is an httpx2 client."""
    if not is_httpx2_client(client):
        return transport
    if is_async:
        return AsyncHttpx2TransportAdapter(transport)
    return SyncHttpx2TransportAdapter(transport)


_ORIGINAL_HTTPX2_SYNC_INIT: Any = None
_ORIGINAL_HTTPX2_ASYNC_INIT: Any = None
_PATCHED_HTTPX2_MOD: Any = None


def install_httpx2_patch(get_active_session: Callable[[], Any]) -> None:
    """Install auto-patch hooks on httpx2.Client / httpx2.AsyncClient if httpx2 is installed."""
    global _ORIGINAL_HTTPX2_SYNC_INIT, _ORIGINAL_HTTPX2_ASYNC_INIT, _PATCHED_HTTPX2_MOD
    httpx2 = _get_httpx2()
    if httpx2 is None or _PATCHED_HTTPX2_MOD is not None:
        return

    orig_sync = httpx2.Client.__init__
    orig_async = httpx2.AsyncClient.__init__

    def _patched_sync_init(self: Any, *args: Any, **kwargs: Any) -> None:
        is_unpatched = kwargs.pop("_rerunner_unpatched", False)
        session = get_active_session()
        if (
            session is not None
            and getattr(session, "auto_patch", True)
            and not is_unpatched
            and kwargs.get("transport") is None
        ):
            kwargs["transport"] = SyncHttpx2TransportAdapter(session.transport, httpx2)
            kwargs["mounts"] = {}
        orig_sync(self, *args, **kwargs)

    def _patched_async_init(self: Any, *args: Any, **kwargs: Any) -> None:
        is_unpatched = kwargs.pop("_rerunner_unpatched", False)
        session = get_active_session()
        if (
            session is not None
            and getattr(session, "auto_patch", True)
            and not is_unpatched
            and kwargs.get("transport") is None
        ):
            kwargs["transport"] = AsyncHttpx2TransportAdapter(session.async_transport, httpx2)
            kwargs["mounts"] = {}
        orig_async(self, *args, **kwargs)

    _ORIGINAL_HTTPX2_SYNC_INIT = orig_sync
    _ORIGINAL_HTTPX2_ASYNC_INIT = orig_async
    _PATCHED_HTTPX2_MOD = httpx2
    httpx2.Client.__init__ = _patched_sync_init
    httpx2.AsyncClient.__init__ = _patched_async_init


def uninstall_httpx2_patch() -> None:
    """Restore original httpx2.Client / httpx2.AsyncClient constructors if patched."""
    global _ORIGINAL_HTTPX2_SYNC_INIT, _ORIGINAL_HTTPX2_ASYNC_INIT, _PATCHED_HTTPX2_MOD
    if _PATCHED_HTTPX2_MOD is None:
        return
    _PATCHED_HTTPX2_MOD.Client.__init__ = _ORIGINAL_HTTPX2_SYNC_INIT
    _PATCHED_HTTPX2_MOD.AsyncClient.__init__ = _ORIGINAL_HTTPX2_ASYNC_INIT
    _ORIGINAL_HTTPX2_SYNC_INIT = None
    _ORIGINAL_HTTPX2_ASYNC_INIT = None
    _PATCHED_HTTPX2_MOD = None
