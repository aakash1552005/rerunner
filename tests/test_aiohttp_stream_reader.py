"""Offline regressions for aiohttp-compatible stream consumption and timeouts."""

import asyncio
import time
from pathlib import Path
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from rerunner._replay_delay import replay_delay
from rerunner.cassette import Cassette
from rerunner.matcher import compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.session import Session
from rerunner.patchers.aiohttp_patcher import _ReplayedAiohttpResponse, _ReplayedStreamReader


class _Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks
        self.pulls = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.pulls += 1
            yield chunk


@pytest.mark.asyncio
async def test_mixed_lazy_reads_preserve_bytes_and_newlines() -> None:
    stream = _Stream(b"a\r", b"\nb\r", b"c\n", b"last")
    reader = _ReplayedStreamReader(httpx.Response(200, stream=stream))
    assert await reader.read(0) == b""
    assert stream.pulls == 0
    assert not reader.at_eof()
    assert await reader.read(1) == b"a"
    assert stream.pulls == 1
    assert await reader.readline() == b"\r\n"
    assert stream.pulls == 2
    assert [line async for line in reader] == [b"b\rc\n", b"last"]
    assert reader.at_eof()
    assert await reader.read() == b""
    assert await reader.readline() == b""


@pytest.mark.asyncio
async def test_mixed_chunk_reads_and_response_cache() -> None:
    stream = _Stream(b"abcdef", b"gh", b"ij")
    response = _ReplayedAiohttpResponse(
        httpx.Response(200, stream=stream), "https://example.invalid"
    )
    reader = response.content
    assert await reader.read(1) == b"a"
    chunks = reader.iter_chunked(2)
    assert await anext(chunks) == b"bc"
    await chunks.aclose()
    assert stream.pulls == 1
    assert [chunk async for chunk in reader.iter_any()] == [b"def", b"gh", b"ij"]
    assert reader.at_eof()
    assert await response.read() == b""
    assert await response.read() == b""
    cached = _ReplayedAiohttpResponse(
        httpx.Response(200, content=b'{"ok": true}'), "https://example.invalid"
    )
    assert await cached.json() == {"ok": True}
    assert await cached.text() == '{"ok": true}'
    assert await cached.content.read() == b""
    buffered = _ReplayedStreamReader(httpx.Response(200, content=b"abc"))
    assert await buffered.read(2) == b"ab"
    assert not buffered.at_eof()
    assert await buffered.read(1) == b"c"
    assert buffered.at_eof()


@pytest.mark.asyncio
async def test_iter_chunks_does_not_invent_wire_boundaries() -> None:
    reader = _ReplayedStreamReader(httpx.Response(200, stream=_Stream(b"x", b"y")))
    assert [chunk async for chunk in reader.iter_chunks()] == [(b"x", False), (b"y", False)]
    assert reader.at_eof()


@pytest.mark.parametrize(
    ("timeout", "expected"),
    [
        (None, (0.3, False)),
        (0.1, (0.1, True)),
        (0, (0.0, True)),
        ((0.01, 0.2), (0.2, True)),
        ((0.01, None), (0.3, False)),
        (httpx.Timeout(1, read=0.15), (0.15, True)),
        (httpx.Timeout(None), (0.3, False)),
        ({"read": 0}, (0.0, True)),
        ({"read": 0.3}, (0.3, False)),
        ({"read": None}, (0.3, False)),
        ({"connect": 0.01}, (0.3, False)),
        (object(), (0.3, False)),
    ],
)
def test_replay_delay_timeout_shapes(timeout: Any, expected: tuple[float, bool]) -> None:
    request = httpx.Request("GET", "https://example.invalid", extensions={"timeout": timeout})
    assert replay_delay(request, 300) == expected


def test_aiohttp_timeout_reads_minimum_active_bound() -> None:
    aiohttp = pytest.importorskip("aiohttp")
    cases = [
        (aiohttp.ClientTimeout(total=0.2, sock_read=0.1), (0.1, True)),
        (aiohttp.ClientTimeout(total=0.1, sock_read=0.2), (0.1, True)),
        (aiohttp.ClientTimeout(total=0, sock_read=None), (0.3, False)),
        (aiohttp.ClientTimeout(total=None, sock_read=0), (0.3, False)),
        (aiohttp.ClientTimeout(total=None, sock_read=0.05), (0.05, True)),
        (aiohttp.ClientTimeout(total=0.13, sock_read=0), (0.13, True)),
    ]
    for timeout, expected in cases:
        request = httpx.Request("GET", "https://example.invalid", extensions={"timeout": timeout})
        assert replay_delay(request, 300) == expected


def _delayed_cassette(path: Path) -> Path:
    url = "https://example.invalid/delay"
    cassette = Cassette(path)
    cassette.append_entry(
        CassetteEntry(
            step=1,
            request=RecordedRequest(
                method="GET", url=url, request_key=compute_request_key("GET", url, "")
            ),
            response=RecordedResponse(status_code=200, body="ok", synthetic_delay_ms=300),
        )
    )
    cassette.save()
    return path


def _forbid_network(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("Fixture attempted an upstream request")


@pytest.mark.parametrize("timeout", [0.1, (0.02, 0.1)])
def test_patched_requests_synthetic_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout: object
) -> None:
    requests = pytest.importorskip("requests")
    path = _delayed_cassette(tmp_path / "delay.jsonl")
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid_network)
    with Session(path, mode="replay"), pytest.raises(httpx.ReadTimeout, match="Injected replay"):
        requests.get("https://example.invalid/delay", timeout=timeout)
    assert sleeps == [0.1]


@pytest.mark.asyncio
async def test_patched_aiohttp_synthetic_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    path = _delayed_cassette(tmp_path / "delay.jsonl")
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_network)
    async with Session(path, mode="replay"), aiohttp.ClientSession() as client:
        with pytest.raises(httpx.ReadTimeout, match="Injected replay"):
            await client.get(
                "https://example.invalid/delay",
                timeout=aiohttp.ClientTimeout(total=0.2, sock_read=0.1),
            )
    assert sleeps == [0.1]


@pytest.mark.asyncio
async def test_recorded_stream_failure_stays_observable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    url = "https://example.invalid/fault"
    path = tmp_path / "fault.jsonl"
    cassette = Cassette(path)
    cassette.append_entry(
        CassetteEntry(
            step=1,
            request=RecordedRequest(
                method="GET", url=url, request_key=compute_request_key("GET", url, "")
            ),
            response=RecordedResponse(
                status_code=200,
                is_streaming=True,
                headers={"content-type": "text/event-stream"},
                chunks=["a\n"],
                terminal_stream_fault="connection_drop",
            ),
        )
    )
    cassette.save()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_network)
    async with (
        Session(path, mode="replay"),
        aiohttp.ClientSession() as client,
        client.get(url) as response,
    ):
        assert await response.content.readline() == b"a\n"
        with pytest.raises(httpx.RemoteProtocolError):
            await response.content.readline()
        with pytest.raises(httpx.RemoteProtocolError):
            await response.content.read()
        with pytest.raises(httpx.RemoteProtocolError):
            await response.content.read(0)
        assert not response.content.at_eof()


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, 0.0])
async def test_patched_aiohttp_zero_disables_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout: float
) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    path = _delayed_cassette(tmp_path / "delay.jsonl")
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_network)
    async with (
        Session(path, mode="replay"),
        aiohttp.ClientSession() as client,
        client.get("https://example.invalid/delay", timeout=timeout) as response,
    ):
        assert await response.read() == b"ok"
    assert sleeps == [0.3]
