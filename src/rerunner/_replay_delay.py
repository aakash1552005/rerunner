"""Shared, opt-in response latency calculation for HTTPX replay transports."""

from __future__ import annotations

import httpx


def replay_delay(request: httpx.Request, delay_ms: int) -> tuple[float, bool]:
    """Apply HTTPX's read timeout to a synthetic delay before response headers."""
    seconds = delay_ms / 1000.0
    timeout = request.extensions.get("timeout", {}).get("read")
    if isinstance(timeout, (float, int)) and 0 <= timeout < seconds:
        return float(timeout), True
    return seconds, False
