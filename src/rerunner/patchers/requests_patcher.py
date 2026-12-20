"""Zero-touch interception for requests.Session.request (Issue #79, #223)."""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
import io
import json as json_mod
from typing import Any
from urllib.parse import urlencode
import warnings

import httpx

_ORIGINAL_SESSION_REQUEST: Any = None
_SESSION_PROVIDER: Callable[[], Any] | None = None


def _encode_basic_auth(username: str | bytes, password: str | bytes) -> str:
    user_b = username.encode("utf-8") if isinstance(username, str) else username
    pass_b = password.encode("utf-8") if isinstance(password, str) else password
    token = base64.b64encode(user_b + b":" + pass_b).decode("ascii")
    return f"Basic {token}"


def _format_cookie_header(cookies: Any) -> str | None:
    if not cookies:
        return None
    if isinstance(cookies, Mapping):
        pairs = [f"{k}={v}" for k, v in cookies.items()]
    elif hasattr(cookies, "items"):
        pairs = [f"{k}={v}" for k, v in cookies.items()]
    else:
        return None
    return "; ".join(pairs) if pairs else None


def _build_httpx_request(
    method: str,
    url: str,
    *,
    params: Any = None,
    data: Any = None,
    headers: dict[str, str] | None = None,
    json: Any = None,
    cookies: Any = None,
    files: Any = None,
    auth: Any = None,
    timeout: Any = None,
    allow_redirects: bool = True,
) -> httpx.Request:
    target_url = url
    if params:
        query = urlencode(params, doseq=True) if isinstance(params, dict) else str(params)
        sep = "&" if "?" in target_url else "?"
        target_url = f"{target_url}{sep}{query}"

    req_headers = dict(headers or {})
    lower_keys = {k.lower() for k in req_headers}

    cookie_hdr = _format_cookie_header(cookies)
    if cookie_hdr:
        if "cookie" in lower_keys:
            for k in list(req_headers):
                if k.lower() == "cookie":
                    req_headers[k] = f"{req_headers[k]}; {cookie_hdr}"
                    break
        else:
            req_headers["Cookie"] = cookie_hdr

    if auth is not None and "authorization" not in lower_keys:
        if isinstance(auth, tuple) and len(auth) == 2:
            req_headers["Authorization"] = _encode_basic_auth(auth[0], auth[1])
        elif hasattr(auth, "username") and hasattr(auth, "password"):
            req_headers["Authorization"] = _encode_basic_auth(auth.username, auth.password)
        else:
            warnings.warn(
                f"rerunner requests_patcher does not support custom auth callable {type(auth).__name__}; ignoring auth.",
                UserWarning,
                stacklevel=3,
            )

    extensions: dict[str, Any] = {"allow_redirects": allow_redirects}
    if timeout is not None:
        extensions["timeout"] = timeout

    if files is not None:
        req = httpx.Request(
            method=method.upper(),
            url=target_url,
            headers=req_headers,
            data=data if isinstance(data, Mapping) else None,
            files=files,
            extensions=extensions,
        )
        req.read()
        return req

    content: bytes | str | None = None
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

    return httpx.Request(
        method=method.upper(),
        url=target_url,
        headers=req_headers,
        content=content,
        extensions=extensions,
    )


def _to_requests_response(httpx_resp: httpx.Response, url: str, *, stream: bool = False) -> Any:
    import requests
    from requests.structures import CaseInsensitiveDict

    resp = requests.Response()
    resp.status_code = httpx_resp.status_code
    resp.reason = httpx_resp.reason_phrase
    resp.url = url
    resp.headers = CaseInsensitiveDict(httpx_resp.headers.items())
    resp.encoding = httpx_resp.encoding or "utf-8"

    raw_bytes = httpx_resp.read()
    resp.raw = io.BytesIO(raw_bytes)
    if stream:
        resp._content = False  # type: ignore[assignment]
        resp._content_consumed = False
    else:
        resp._content = raw_bytes
        resp._content_consumed = True
    return resp


def install_requests_patch(session_provider: Callable[[], Any]) -> None:
    """Patch requests.Session.request if requests is installed."""
    global _ORIGINAL_SESSION_REQUEST, _SESSION_PROVIDER
    try:
        import requests
    except ImportError:
        return

    _SESSION_PROVIDER = session_provider
    if _ORIGINAL_SESSION_REQUEST is not None:
        return

    _ORIGINAL_SESSION_REQUEST = requests.Session.request

    def _patched_request(
        self: Any,
        method: str,
        url: str,
        params: Any = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        cookies: Any = None,
        files: Any = None,
        auth: Any = None,
        timeout: Any = None,
        allow_redirects: bool = True,
        proxies: Any = None,
        hooks: Any = None,
        stream: Any = None,
        verify: Any = None,
        cert: Any = None,
        json: Any = None,
    ) -> Any:
        active_session = _SESSION_PROVIDER() if _SESSION_PROVIDER is not None else None
        if active_session is not None and getattr(active_session, "auto_patch", True):
            if proxies:
                warnings.warn(
                    "rerunner requests_patcher ignores 'proxies' during cassette interception.",
                    UserWarning,
                    stacklevel=2,
                )
            if cert:
                warnings.warn(
                    "rerunner requests_patcher ignores 'cert' during cassette interception.",
                    UserWarning,
                    stacklevel=2,
                )
            merged_headers = dict(getattr(self, "headers", {}) or {})
            if headers:
                merged_headers.update(headers)
            merged_cookies: dict[str, Any] = {}
            session_cookies = getattr(self, "cookies", None)
            if session_cookies is not None and hasattr(session_cookies, "items"):
                merged_cookies.update(session_cookies.items())
            if cookies is not None:
                if isinstance(cookies, Mapping):
                    merged_cookies.update(cookies)
                elif hasattr(cookies, "items"):
                    merged_cookies.update(cookies.items())
            effective_auth = auth if auth is not None else getattr(self, "auth", None)
            httpx_req = _build_httpx_request(
                method,
                url,
                params=params,
                data=data,
                headers=merged_headers,
                json=json,
                cookies=merged_cookies or None,
                files=files,
                auth=effective_auth,
                timeout=timeout,
                allow_redirects=allow_redirects,
            )
            httpx_resp = active_session.transport.handle_request(httpx_req)
            return _to_requests_response(httpx_resp, str(httpx_req.url), stream=bool(stream))

        return _ORIGINAL_SESSION_REQUEST(
            self,
            method,
            url,
            params=params,
            data=data,
            headers=headers,
            cookies=cookies,
            files=files,
            auth=auth,
            timeout=timeout,
            allow_redirects=allow_redirects,
            proxies=proxies,
            hooks=hooks,
            stream=stream,
            verify=verify,
            cert=cert,
            json=json,
        )

    requests.Session.request = _patched_request  # type: ignore[method-assign, assignment]


def uninstall_requests_patch() -> None:
    """Restore original requests.Session.request if patched."""
    global _ORIGINAL_SESSION_REQUEST, _SESSION_PROVIDER
    if _ORIGINAL_SESSION_REQUEST is None:
        return
    try:
        import requests

        requests.Session.request = _ORIGINAL_SESSION_REQUEST  # type: ignore[method-assign]
    except ImportError:
        pass
    _ORIGINAL_SESSION_REQUEST = None
    _SESSION_PROVIDER = None
