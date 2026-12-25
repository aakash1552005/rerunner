"""Unit tests for synchronous and asynchronous CassetteTransport."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import httpx
import pytest
from rerunner.async_transport import AsyncCassetteTransport
from rerunner.transport import CassetteTransport

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("transport_cls", [CassetteTransport, AsyncCassetteTransport])
def test_keeps_falsy_transport(temp_cassette_path: Path, transport_cls: type) -> None:
    class EmptyTransport(httpx.MockTransport):
        def __len__(self) -> int:
            return 0

    supplied = EmptyTransport(lambda request: httpx.Response(200))
    transport = transport_cls(temp_cassette_path, mode="record", real_transport=supplied)
    assert transport.real_transport is supplied


@pytest.mark.asyncio
@pytest.mark.parametrize("use_async", [False, True])
async def test_replay_miss_redacts_url(
    temp_cassette_path: Path, mock_transport: Any, use_async: bool
) -> None:
    from rerunner.cassette import CassetteError

    record = CassetteTransport(temp_cassette_path, mode="record", real_transport=mock_transport)
    with httpx.Client(transport=record) as client:
        client.get("https://example.test/recorded")

    url = "https://demo:sample@example.test/missing?api_key=fixture&page=2#token=private"
    with pytest.raises(CassetteError, match="No cassette match") as exc:
        if use_async:
            async_transport = AsyncCassetteTransport(temp_cassette_path, mode="replay")
            async with httpx.AsyncClient(transport=async_transport) as async_client:
                await async_client.get(url)
        else:
            sync_transport = CassetteTransport(temp_cassette_path, mode="replay")
            with httpx.Client(transport=sync_transport) as sync_client:
                sync_client.get(url)

    message = str(exc.value)
    assert "GET https://example.test/missing" in message
    assert "page=2" in message
    for value in ("demo", "sample", "fixture", "private"):
        assert value not in message


def test_sync_record_and_replay(temp_cassette_path: Path, mock_transport: Any) -> None:
    # 1. Record Mode
    record_transport = CassetteTransport(
        cassette_path=temp_cassette_path,
        mode="record",
        real_transport=mock_transport,
    )
    with httpx.Client(transport=record_transport) as client:
        resp = client.post("https://api.openai.com/v1/chat/completions", json={"prompt": "test"})
        assert resp.status_code == 200
        assert "Hello AI World" in resp.text
        assert mock_transport.call_count == 1

    assert temp_cassette_path.exists()

    # 2. Replay Mode (Zero network calls, mock_transport is NOT called again)
    replay_transport = CassetteTransport(
        cassette_path=temp_cassette_path,
        mode="replay",
        real_transport=mock_transport,
    )
    with httpx.Client(transport=replay_transport) as client:
        replayed_resp = client.post(
            "https://api.openai.com/v1/chat/completions", json={"prompt": "test"}
        )
        assert replayed_resp.status_code == 200
        assert "Hello AI World" in replayed_resp.text
        # Call count remains 1, proving network was NOT hit
        assert mock_transport.call_count == 1


@pytest.mark.asyncio
async def test_async_record_and_replay(temp_cassette_path: Path, mock_async_transport: Any) -> None:
    # 1. Async Record Mode
    async_record_transport = AsyncCassetteTransport(
        cassette_path=temp_cassette_path,
        mode="record",
        real_transport=mock_async_transport,
    )
    async with httpx.AsyncClient(transport=async_record_transport) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages", json={"prompt": "async test"}
        )
        assert resp.status_code == 200
        assert "Async Hello" in resp.text
        assert mock_async_transport.call_count == 1

    # 2. Async Replay Mode
    async_replay_transport = AsyncCassetteTransport(
        cassette_path=temp_cassette_path,
        mode="replay",
        real_transport=mock_async_transport,
    )
    async with httpx.AsyncClient(transport=async_replay_transport) as client:
        replayed_resp = await client.post(
            "https://api.anthropic.com/v1/messages", json={"prompt": "async test"}
        )
        assert replayed_resp.status_code == 200
        assert "Async Hello" in replayed_resp.text
        assert mock_async_transport.call_count == 1


class _MarkerRedactor:
    """Minimal pii_redactor stub so transport wiring is testable without optional packages."""

    def redact(self, text: str) -> str:
        return text.replace("ticket-7781", "[REDACTED_TICKET]")


def test_sync_pii_redactor_applies_before_persisting(
    temp_cassette_path: Path, mock_transport: Any
) -> None:
    record_transport = CassetteTransport(
        cassette_path=temp_cassette_path,
        mode="record",
        real_transport=mock_transport,
        pii_redactor=_MarkerRedactor(),
    )
    with httpx.Client(transport=record_transport) as client:
        resp = client.post(
            "https://api.openai.com/v1/chat/completions", json={"prompt": "ticket-7781"}
        )
        assert resp.status_code == 200

    raw = temp_cassette_path.read_bytes()
    assert b"ticket-7781" not in raw
    assert b"[REDACTED_TICKET]" in raw

    # Replay matches on the raw request, so redaction never affects cassette lookup
    replay_transport = CassetteTransport(
        cassette_path=temp_cassette_path,
        mode="replay",
        real_transport=mock_transport,
    )
    with httpx.Client(transport=replay_transport) as client:
        replayed_resp = client.post(
            "https://api.openai.com/v1/chat/completions", json={"prompt": "ticket-7781"}
        )
        assert replayed_resp.status_code == 200
        assert mock_transport.call_count == 1


def test_sync_recording_is_unchanged_without_pii_redactor(
    temp_cassette_path: Path, mock_transport: Any
) -> None:
    record_transport = CassetteTransport(
        cassette_path=temp_cassette_path,
        mode="record",
        real_transport=mock_transport,
    )
    with httpx.Client(transport=record_transport) as client:
        client.post("https://api.openai.com/v1/chat/completions", json={"prompt": "ticket-7781"})

    assert b"ticket-7781" in temp_cassette_path.read_bytes()


@pytest.mark.asyncio
async def test_async_pii_redactor_applies_before_persisting(
    temp_cassette_path: Path, mock_async_transport: Any
) -> None:
    record_transport = AsyncCassetteTransport(
        cassette_path=temp_cassette_path,
        mode="record",
        real_transport=mock_async_transport,
        pii_redactor=_MarkerRedactor(),
    )
    async with httpx.AsyncClient(transport=record_transport) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages", json={"prompt": "ticket-7781"}
        )
        assert resp.status_code == 200

    raw = temp_cassette_path.read_bytes()
    assert b"ticket-7781" not in raw
    assert b"[REDACTED_TICKET]" in raw


def test_sync_record_keeps_records_whose_keys_sanitize_alike(temp_cassette_path: Path) -> None:
    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"users": {"ops@acme.org": {"id": 1}, "sales@acme.org": {"id": 2}}}
        )

    record_transport = CassetteTransport(
        cassette_path=temp_cassette_path,
        mode="record",
        real_transport=httpx.MockTransport(handle_request),
    )
    with httpx.Client(transport=record_transport) as client:
        resp = client.get("https://api.example.test/users")
        assert len(resp.json()["users"]) == 2

    raw = temp_cassette_path.read_bytes()
    assert b"acme.org" not in raw
    assert b"[REDACTED_EMAIL]#2" in raw

    replay_transport = CassetteTransport(cassette_path=temp_cassette_path, mode="replay")
    with httpx.Client(transport=replay_transport) as client:
        users = client.get("https://api.example.test/users").json()["users"]
    assert users == {"[REDACTED_EMAIL]": {"id": 1}, "[REDACTED_EMAIL]#2": {"id": 2}}


def test_sync_transport_strict_order_enforces_fifo_and_fork_boundary(
    temp_cassette_path: Path,
) -> None:
    """CassetteTransport(strict_order=True) enforces FIFO during replay and fork replay prefix."""
    from rerunner.cassette import CassetteError

    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        return httpx.Response(200, json={"call": call_idx, "path": request.url.path})

    mock = httpx.MockTransport(handler)
    rec = CassetteTransport(cassette_path=temp_cassette_path, mode="record", real_transport=mock)
    with httpx.Client(transport=rec) as client:
        client.get("https://api.example.test/first")
        client.get("https://api.example.test/second")
    assert call_idx == 2

    # Out-of-order fails
    strict_play = CassetteTransport(
        cassette_path=temp_cassette_path, mode="replay", strict_order=True
    )
    with (
        httpx.Client(transport=strict_play) as client,
        pytest.raises(CassetteError, match="expected recorded HTTP call #1"),
    ):
        client.get("https://api.example.test/second")

    # Fork at step 1 replays step 1 in strict FIFO order, then runs step 2 live
    strict_fork = CassetteTransport(
        cassette_path=temp_cassette_path,
        mode="fork",
        fork_step=1,
        real_transport=mock,
        strict_order=True,
    )
    with httpx.Client(transport=strict_fork) as client:
        r1 = client.get("https://api.example.test/first")
        assert r1.json()["call"] == 1
        assert call_idx == 2
        r2 = client.get("https://api.example.test/new_live")
        assert r2.json()["call"] == 3
        assert call_idx == 3


@pytest.mark.asyncio
async def test_async_transport_strict_order_enforces_fifo(temp_cassette_path: Path) -> None:
    """AsyncCassetteTransport(strict_order=True) enforces FIFO order and fails on mismatch."""
    from rerunner.cassette import CassetteError

    call_idx = 0

    async def async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        return httpx.Response(200, json={"call": call_idx, "path": request.url.path})

    rec = AsyncCassetteTransport(
        cassette_path=temp_cassette_path,
        mode="record",
        real_transport=httpx.MockTransport(async_handler),
    )
    async with httpx.AsyncClient(transport=rec) as client:
        await client.get("https://api.example.test/first")
        await client.get("https://api.example.test/second")
    assert call_idx == 2

    # In-order succeeds
    play_ok = AsyncCassetteTransport(
        cassette_path=temp_cassette_path, mode="replay", strict_order=True
    )
    async with httpx.AsyncClient(transport=play_ok) as client:
        r1 = await client.get("https://api.example.test/first")
        r2 = await client.get("https://api.example.test/second")
        assert r1.json()["call"] == 1
        assert r2.json()["call"] == 2

    # Out-of-order fails
    play_bad = AsyncCassetteTransport(
        cassette_path=temp_cassette_path, mode="replay", strict_order=True
    )
    async with httpx.AsyncClient(transport=play_bad) as client:
        with pytest.raises(CassetteError, match="Strict-order replay mismatch at HTTP call #1"):
            await client.get("https://api.example.test/second")
