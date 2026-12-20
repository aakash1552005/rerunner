"""Buffered HTTP response bytes must survive a trip through a cassette."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

import httpx
import pytest

from rerunner.async_transport import AsyncCassetteTransport
from rerunner.cassette import Cassette
from rerunner.proxy_server import RerunnerProxyServer
from rerunner.transport import CassetteTransport

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected", "binary"),
    [
        (b"\x89PNG\r\n\x1a\n", b"\x89PNG\r\n\x1a\n", True),
        (b"\xff\xfe\x00\x01", b"\xff\xfe\x00\x01", True),
        (bytes(range(256)), bytes(range(256)), True),
        (b"\xffuser@example.org\x00", b"\xff[REDACTED_EMAIL]\x00", True),
        ("café".encode(), "café".encode(), False),
    ],
    ids=["png", "invalid-utf8", "all-bytes", "redaction", "text"],
)
async def test_buffered_response_round_trip(
    temp_cassette_path: Path, payload: bytes, expected: bytes, binary: bool
) -> None:
    url = "https://example.org/asset"
    upstream = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
    record = CassetteTransport(temp_cassette_path, mode="record", real_transport=upstream)
    with httpx.Client(transport=record) as client:
        assert client.get(url).content == payload

    stored = Cassette.load(temp_cassette_path).entries[0].response
    assert stored is not None
    assert stored.is_base64 is binary
    assert stored.body == (
        base64.b64encode(expected).decode("ascii") if binary else expected.decode()
    )

    replay = AsyncCassetteTransport(temp_cassette_path, mode="replay")
    async with httpx.AsyncClient(transport=replay) as async_client:
        assert (await async_client.get(url)).content == expected


@pytest.mark.asyncio
async def test_async_record_sync_replay_binary(temp_cassette_path: Path) -> None:
    url = "https://example.org/image"
    payload = b"\x89PNG\r\n\x1a\n\x00\xff"
    upstream = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
    record = AsyncCassetteTransport(temp_cassette_path, mode="record", real_transport=upstream)
    async with httpx.AsyncClient(transport=record) as client:
        assert (await client.get(url)).content == payload

    replay = CassetteTransport(temp_cassette_path, mode="replay")
    with httpx.Client(transport=replay) as sync_client:
        assert sync_client.get(url).content == payload


def test_proxy_replays_binary_cassette(temp_cassette_path: Path) -> None:
    payload = b"\x00\xff\x80"
    upstream = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
    record = CassetteTransport(temp_cassette_path, mode="record", real_transport=upstream)
    with httpx.Client(transport=record) as client:
        client.get("https://example.org/asset")

    server = RerunnerProxyServer(temp_cassette_path, port=0, mode="replay").start_in_thread()
    try:
        response = httpx.get(f"{server.base_url}/asset")
        assert response.content == payload
        assert response.headers["content-length"] == str(len(payload))
    finally:
        server.shutdown()
