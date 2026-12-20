"""MCP recording and fork boundaries, with no live servers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from rerunner.cassette import Cassette
from rerunner.integrations.mcp import RerunnerMCPClient, record_mcp_tool
from rerunner.session import Session


@pytest.mark.asyncio
async def test_mcp_fork_replays_through_cutoff_and_replaces_tail(tmp_path: Path) -> None:
    path = tmp_path / "tools.jsonl"
    live = Mock()
    live.call_tool.side_effect = ["first", "second", "old", "new"]
    live.a_call_tool = AsyncMock(side_effect=AssertionError("unexpected live call"))
    with RerunnerMCPClient(path, mode="record", real_client=live) as client:
        for n in range(3):
            client.call_tool("lookup", {"n": n})

    async with RerunnerMCPClient(path, mode="fork", fork_step=2, real_client=live) as client:
        assert client.call_tool("lookup", {"n": 0}) == "first"
        assert await client.a_call_tool("lookup", {"n": 1}) == "second"
        assert client.call_tool("lookup", {"n": 3}) == "new"
    live.a_call_tool.assert_not_awaited()
    assert live.call_tool.call_count == 4
    entries = Cassette.load(path).entries
    assert [(e.step, e.side_effect_result) for e in entries] == [
        (1, "first"),
        (2, "second"),
        (3, "new"),
    ]


def test_mcp_fork_miss_does_not_run_live_or_replace_recording(tmp_path: Path) -> None:
    path = tmp_path / "tools.jsonl"
    with RerunnerMCPClient(path, mode="record") as client:
        client.call_tool("first")
        client.call_tool("second")
    original = path.read_bytes()
    live = Mock()
    with (
        pytest.raises(RuntimeError, match="Unrecorded MCP tool call") as exc,
        RerunnerMCPClient(path, mode="fork", fork_step=1, real_client=live) as client,
    ):
        client.call_tool("missing", {"query": "private@example.test"})
    live.call_tool.assert_not_called()
    assert "private@example.test" not in str(exc.value)
    assert path.read_bytes() == original


@pytest.mark.asyncio
async def test_mcp_sanitizes_recordings_but_returns_live_result(tmp_path: Path) -> None:
    class Redactor:
        def redact(self, text: str) -> str:
            return text.replace("internal-name", "[private]")

    path = tmp_path / "tools.jsonl"
    arguments = {"contacts": ["user@example.com", "internal-name"]}
    result = {"text": "internal-name reply@example.com"}
    live = Mock()
    live.call_tool.return_value = result
    live.a_call_tool = AsyncMock(return_value=result)
    async with RerunnerMCPClient(
        path, mode="record", real_client=live, pii_redactor=Redactor()
    ) as client:
        assert client.call_tool("lookup", arguments) is result
        assert await client.a_call_tool("fetch", arguments) is result
    assert arguments["contacts"][0] == "user@example.com"
    assert result["text"] == "internal-name reply@example.com"
    raw = path.read_text(encoding="utf-8")
    assert "internal-name" not in raw and "@example.com" not in raw
    for entry in Cassette.load(path).entries:
        assert entry.side_effect_kwargs == {"contacts": ["[REDACTED_EMAIL]", "[private]"]}
        assert entry.side_effect_result == {"text": "[private] [REDACTED_EMAIL]"}


def test_fork_shares_steps_with_http_and_decorated_tools(tmp_path: Path) -> None:
    path = tmp_path / "mixed.jsonl"
    live = Mock(side_effect=["recorded", "old", "new"])

    @record_mcp_tool()
    def lookup() -> str:
        return live()

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="ok")

    with Session(path, mode="record", auto_patch=False) as session:
        session.transport.real_transport = httpx.MockTransport(respond)
        with session.get_client() as client:
            client.get("https://example.test/one")
            assert lookup() == "recorded"
            assert lookup() == "old"

    with Session(path, mode="fork", fork_step=2, auto_patch=False) as session:
        session.transport.real_transport = httpx.MockTransport(respond)
        with session.get_client() as client:
            assert client.get("https://example.test/one").text == "ok"
            assert lookup() == "recorded"
            assert lookup() == "new"
            client.get("https://example.test/two")
    assert [e.step for e in Cassette.load(path).entries] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_async_http_and_mcp_share_the_fork_boundary(tmp_path: Path) -> None:
    path = tmp_path / "async.jsonl"
    tool = Mock()
    tool.a_call_tool = AsyncMock(side_effect=["first", "old", "new"])
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, text="ok")

    for mode in ("record", "fork"):
        async with Session(path, mode=mode, fork_step=2, auto_patch=False) as session:
            session.async_transport.real_transport = httpx.MockTransport(respond)
            client = RerunnerMCPClient(path, mode=mode, fork_step=2, real_client=tool)
            async with session.get_async_client() as http:
                assert await client.a_call_tool("first") == "first"
                assert (await http.get("https://example.test/two")).text == "ok"
                expected = "old" if mode == "record" else "new"
                assert await client.a_call_tool("last") == expected

    assert requests == ["/two"]
    assert [e.step for e in Cassette.load(path).entries] == [1, 2, 3]


def test_zero_cutoff_records_from_first_call_without_a_context_manager(tmp_path: Path) -> None:
    path = tmp_path / "zero.jsonl"
    live = Mock()
    live.call_tool.return_value = "new"
    client = RerunnerMCPClient(path, mode="fork", fork_step=0, real_client=live)
    try:
        assert client.call_tool("lookup", {"email": "demo@example.com"}) == "new"
    finally:
        client.close()
    (entry,) = Cassette.load(path).entries
    assert entry.step == 1
    assert entry.side_effect_kwargs == {"email": "[REDACTED_EMAIL]"}
