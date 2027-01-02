"""Shared, opt-in response latency calculation for HTTPX replay transports."""

from __future__ import annotations

import httpx


def _read_timeout(timeout: object) -> object:
    """Normalize supported timeout values without importing optional SDKs eagerly."""
    if isinstance(timeout, dict):
        return timeout.get("read")
    if isinstance(timeout, httpx.Timeout):
        return timeout.read
    if isinstance(timeout, (float, int)):
        return timeout
    if isinstance(timeout, tuple) and len(timeout) == 2:
        # requests uses (connect, read), not the connect timeout for reads.
        return timeout[1]
    if timeout is None:
        return None
    try:
        from aiohttp import ClientTimeout
    except ImportError:
        return None
    if isinstance(timeout, ClientTimeout):
        # aiohttp considers None and nonpositive values to disable each timer.
        # A synthetic pre-header wait is bounded by both active total and read timers.
        active = [
            value for value in (timeout.total, timeout.sock_read) if value is not None and value > 0
        ]
        return min(active) if active else None
    return None


def replay_delay(request: httpx.Request, delay_ms: int) -> tuple[float, bool]:
    """Apply the supported client read timeout to a synthetic pre-header delay."""
    seconds = delay_ms / 1000.0
    timeout = _read_timeout(request.extensions.get("timeout"))
    if isinstance(timeout, (float, int)) and 0 <= timeout < seconds:
        return float(timeout), True
    return seconds, False
