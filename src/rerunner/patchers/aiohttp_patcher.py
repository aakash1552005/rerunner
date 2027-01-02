"""Zero-touch interception for aiohttp.ClientSession._request (Issue #79, #223)."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
import json as json_mod
from typing import Any
from urllib.parse import urlencode
import warnings

import httpx

_ORIGINAL_AIOHTTP_REQUEST: Any = None
_SESSION_PROVIDER: Callable[[], Any] | None = None


def _encode_basic_auth(login: str, password: str) -> str:
    token = base64.b64encode(f"{login}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


class _ReplayedStreamReader:
    """Consume replayed bytes lazily, sharing one cursor across aiohttp read APIs."""

    def __init__(self, httpx_resp: httpx.Response) -> None:
        self._iterator = httpx_resp.aiter_bytes()
        self._buffer = bytearray()
        self._eof = False
        self._error: Exception | None = None
        # Buffered HTTPX responses already know the full body; no I/O occurs here.
        # Preserve immediate EOF visibility after consuming their remaining bytes.
        try:
            self._buffer.extend(httpx_resp.content)
        except httpx.ResponseNotRead:
            pass
        else:
            self._eof = True

    def _raise_if_failed(self) -> None:
        if self._error is not None:
            raise self._error

    async def _fill(self) -> None:
        self._raise_if_failed()
        while not self._buffer and not self._eof:
            try:
                self._buffer.extend(await anext(self._iterator))
            except StopAsyncIteration:
                self._eof = True
            except Exception as exc:
                # The iterator may close after a recorded fault. Preserve the
                # failure instead of presenting clean EOF on the next read.
                self._error = exc
                raise

    def _take(self, n: int = -1) -> bytes:
        if n < 0:
            n = len(self._buffer)
        result = bytes(self._buffer[:n])
        del self._buffer[:n]
        return result

    def at_eof(self) -> bool:
        """True once the underlying iterator is exhausted and nothing remains."""
        return self._error is None and self._eof and not self._buffer

    async def read(self, n: int = -1) -> bytes:
        self._raise_if_failed()
        if n == 0:
            return b""
        await self._fill()
        if n > 0:
            return self._take(n)
        chunks: list[bytes] = []
        while self._buffer:
            chunks.append(self._take())
            await self._fill()
        return b"".join(chunks)

    async def readline(self) -> bytes:
        """Read through the next LF, preserving byte delimiters and a final partial line."""
        parts: list[bytes] = []
        await self._fill()
        while self._buffer:
            end = self._buffer.find(b"\n")
            if end >= 0:
                parts.append(self._take(end + 1))
                break
            parts.append(self._take())
            await self._fill()
        return b"".join(parts)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while line := await self.readline():
            yield line

    async def iter_chunked(self, n: int) -> AsyncGenerator[bytes, None]:
        if n <= 0:
            raise ValueError("Chunk size must be positive")
        while chunk := await self.read(n):
            yield chunk

    async def iter_any(self) -> AsyncIterator[bytes]:
        await self._fill()
        while self._buffer:
            yield self._take()
            await self._fill()

    async def iter_chunks(self) -> AsyncIterator[tuple[bytes, bool]]:
        """Yield available bytes; HTTPX does not preserve HTTP wire chunk boundaries."""
        async for chunk in self.iter_any():
            yield chunk, False


class _ReplayedAiohttpResponse:
    """Minimal async-context-manager response compatible with aiohttp consumers."""

    def __init__(self, httpx_resp: httpx.Response, url: str) -> None:
        self.status = httpx_resp.status_code
        self.reason = httpx_resp.reason_phrase
        self.headers = dict(httpx_resp.headers.items())
        self.url = url
        self._httpx_resp = httpx_resp
        self.content = _ReplayedStreamReader(httpx_resp)
        self._body: bytes | None = None

    async def read(self) -> bytes:
        if self._body is None:
            self._body = await self.content.read()
        return self._body

    async def text(self, encoding: str = "utf-8") -> str:
        body = await self.read()
        return body.decode(encoding, errors="replace")

    async def json(self, **kwargs: Any) -> Any:
        body = await self.read()
        return json_mod.loads(body.decode("utf-8"), **kwargs)

    async def release(self) -> None:
        await self._httpx_resp.aclose()

    async def __aenter__(self) -> _ReplayedAiohttpResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.release()


def install_aiohttp_patch(session_provider: Callable[[], Any]) -> None:
    """Patch aiohttp.ClientSession._request if aiohttp is installed."""
    global _ORIGINAL_AIOHTTP_REQUEST, _SESSION_PROVIDER
    try:
        import aiohttp
    except ImportError:
        return

    _SESSION_PROVIDER = session_provider
    if _ORIGINAL_AIOHTTP_REQUEST is not None:
        return

    _ORIGINAL_AIOHTTP_REQUEST = aiohttp.ClientSession._request

    async def _patched_aiohttp_request(
        self: Any,
        method: str,
        str_or_url: Any,
        *,
        params: Any = None,
        data: Any = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        cookies: Any = None,
        auth: Any = None,
        allow_redirects: bool = True,
        timeout: Any = None,
        **kwargs: Any,
    ) -> Any:
        active_session = _SESSION_PROVIDER() if _SESSION_PROVIDER is not None else None
        if active_session is not None and getattr(active_session, "auto_patch", True):
            target_url = str(str_or_url)
            if params:
                query = urlencode(params, doseq=True) if isinstance(params, dict) else str(params)
                sep = "&" if "?" in target_url else "?"
                target_url = f"{target_url}{sep}{query}"

            req_headers = dict(getattr(self, "headers", {}) or {})
            if headers:
                req_headers.update(headers)
            lower_keys = {k.lower() for k in req_headers}

            if cookies:
                cookie_pairs = (
                    [f"{k}={v}" for k, v in cookies.items()] if isinstance(cookies, Mapping) else []
                )
                if cookie_pairs:
                    cookie_hdr = "; ".join(cookie_pairs)
                    if "cookie" in lower_keys:
                        for k in list(req_headers):
                            if k.lower() == "cookie":
                                req_headers[k] = f"{req_headers[k]}; {cookie_hdr}"
                                break
                    else:
                        req_headers["Cookie"] = cookie_hdr

            effective_auth = auth if auth is not None else getattr(self, "_default_auth", None)
            if effective_auth is not None and "authorization" not in lower_keys:
                if hasattr(effective_auth, "encode"):
                    req_headers["Authorization"] = effective_auth.encode()
                elif isinstance(effective_auth, tuple) and len(effective_auth) == 2:
                    req_headers["Authorization"] = _encode_basic_auth(
                        str(effective_auth[0]), str(effective_auth[1])
                    )
                elif hasattr(effective_auth, "login") and hasattr(effective_auth, "password"):
                    req_headers["Authorization"] = _encode_basic_auth(
                        str(effective_auth.login), str(effective_auth.password)
                    )
                else:
                    warnings.warn(
                        f"rerunner aiohttp_patcher does not support auth type {type(effective_auth).__name__}; ignoring auth.",
                        UserWarning,
                        stacklevel=2,
                    )

            content: bytes | None = None
            if json is not None:
                content = json_mod.dumps(json).encode("utf-8")
                if "content-type" not in lower_keys:
                    req_headers["content-type"] = "application/json"
            elif isinstance(data, bytes):
                content = data
            elif isinstance(data, str):
                content = data.encode("utf-8")
            elif isinstance(data, Mapping):
                content = urlencode(data, doseq=True).encode("utf-8")
                if "content-type" not in lower_keys:
                    req_headers["content-type"] = "application/x-www-form-urlencoded"

            extensions: dict[str, Any] = {"allow_redirects": allow_redirects}
            if isinstance(timeout, (float, int)) and timeout == 0:
                # An explicit zero disables aiohttp's timer, unlike HTTPX's
                # zero read timeout. Normalize only at this adapter boundary.
                extensions["timeout"] = {"read": None}
            elif timeout is not None:
                extensions["timeout"] = timeout

            httpx_req = httpx.Request(
                method=method.upper(),
                url=target_url,
                headers=req_headers,
                content=content,
                extensions=extensions,
            )
            httpx_resp = await active_session.async_transport.handle_async_request(httpx_req)
            return _ReplayedAiohttpResponse(httpx_resp, target_url)

        return await _ORIGINAL_AIOHTTP_REQUEST(
            self,
            method,
            str_or_url,
            params=params,
            data=data,
            json=json,
            headers=headers,
            cookies=cookies,
            auth=auth,
            allow_redirects=allow_redirects,
            timeout=timeout,
            **kwargs,
        )

    aiohttp.ClientSession._request = _patched_aiohttp_request  # type: ignore[method-assign]


def uninstall_aiohttp_patch() -> None:
    """Restore original aiohttp.ClientSession._request if patched."""
    global _ORIGINAL_AIOHTTP_REQUEST, _SESSION_PROVIDER
    if _ORIGINAL_AIOHTTP_REQUEST is None:
        return
    try:
        import aiohttp

        aiohttp.ClientSession._request = _ORIGINAL_AIOHTTP_REQUEST
    except ImportError:
        pass
    _ORIGINAL_AIOHTTP_REQUEST = None
    _SESSION_PROVIDER = None
