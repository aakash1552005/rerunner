"""Zero-touch interception for aiohttp.ClientSession._request (Issue #79, #223)."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Callable, Mapping
import json as json_mod
from typing import Any
from urllib.parse import urlencode
import warnings

import httpx

_ORIGINAL_AIOHTTP_REQUEST: Any = None
_SESSION_PROVIDER: Callable[[], Any] | None = None


def _encode_basic_auth(login: str, password: str) -> str:
    token = base64.b64encode(f"{login}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


class _ReplayedStreamReader:
    """Minimal aiohttp-like StreamReader supporting streaming chunked reads."""

    def __init__(self, httpx_resp: httpx.Response) -> None:
        self._resp = httpx_resp
        self._cached: bytes | None = None

    async def read(self, n: int = -1) -> bytes:
        if self._cached is None:
            self._cached = await self._resp.aread()
        if n < 0:
            return self._cached
        return self._cached[:n]

    async def iter_chunked(self, n: int) -> AsyncIterator[bytes]:
        if self._cached is not None:
            for i in range(0, len(self._cached), n):
                yield self._cached[i : i + n]
            return
        async for chunk in self._resp.aiter_bytes(chunk_size=n):
            yield chunk

    async def iter_any(self) -> AsyncIterator[bytes]:
        async for chunk in self.iter_chunked(8192):
            yield chunk


class _ReplayedAiohttpResponse:
    """Minimal async-context-manager response compatible with aiohttp consumers."""

    def __init__(self, httpx_resp: httpx.Response, url: str) -> None:
        self.status = httpx_resp.status_code
        self.reason = httpx_resp.reason_phrase
        self.headers = dict(httpx_resp.headers.items())
        self.url = url
        self._httpx_resp = httpx_resp
        self.content = _ReplayedStreamReader(httpx_resp)

    async def read(self) -> bytes:
        return await self.content.read()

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
                    [f"{k}={v}" for k, v in cookies.items()]
                    if isinstance(cookies, Mapping)
                    else []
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
            if timeout is not None:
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
