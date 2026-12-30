"""Exercise Rerunner through the real SDK's multi-agent runner without network."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest

from rerunner.cassette import Cassette, CassetteError
from rerunner.integrations import openai_agents_session
from rerunner.session import CassetteMissingError
from rerunner.side_effects import SideEffectError, get_active_cassette, record_tool

agents = pytest.importorskip("agents")


def _completion(
    call_number: int, *, tool_name: str | None = None, arguments: str = "{}"
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": "Booking confirmed."}
    if tool_name is not None:
        message["content"] = None
        message["tool_calls"] = [
            {
                "id": f"call_{call_number}",
                "type": "function",
                "function": {"name": tool_name, "arguments": arguments},
            }
        ]
    return {
        "id": f"chatcmpl_{call_number}",
        "object": "chat.completion",
        "created": 1,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_name else "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _response(call_number: int, chat_completion: dict[str, Any]) -> dict[str, Any]:
    message = chat_completion["choices"][0]["message"]
    output: list[dict[str, Any]]
    if message.get("tool_calls"):
        tool = message["tool_calls"][0]
        output = [
            {
                "type": "function_call",
                "id": f"fc_{call_number}",
                "call_id": tool["id"],
                "name": tool["function"]["name"],
                "arguments": tool["function"]["arguments"],
                "status": "completed",
            }
        ]
    else:
        output = [
            {
                "type": "message",
                "role": "assistant",
                "id": f"msg_{call_number}",
                "status": "completed",
                "content": [{"type": "output_text", "text": message["content"], "annotations": []}],
            }
        ]
    return {
        "id": f"resp_{call_number}",
        "object": "response",
        "created_at": 1,
        "model": "test-model",
        "status": "completed",
        "output": output,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }


@pytest.mark.parametrize("use_responses", [False, True], ids=["chat", "responses"])
@pytest.mark.asyncio
async def test_handoff_and_tool_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_responses: bool
) -> None:
    cassette_path = tmp_path / "agent-run.jsonl"
    network_requests: list[dict[str, Any]] = []
    tool_calls: list[str] = []

    async def fake_upstream(
        transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        assert request.url.path == ("/v1/responses" if use_responses else "/v1/chat/completions")
        body = json.loads(await request.aread())
        network_requests.append(body)
        n = len(network_requests)
        if n == 1:
            response = _completion(n, tool_name="transfer_to_specialist")
        elif n == 2:
            response = _completion(n, tool_name="check_booking", arguments='{"reference":"B123"}')
        elif n == 3:
            history = body["input"] if use_responses else body["messages"]
            assert "confirmed" in json.dumps(history)
            response = _completion(n)
        else:
            assert n == 4
            history = body["input"] if use_responses else body["messages"]
            assert "Thank you" in json.dumps(history)
            response = _completion(n)
            response["choices"][0]["message"]["content"] = "You are welcome."
        return httpx.Response(200, json=_response(n, response) if use_responses else response)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_upstream)
    # The SDK initializes its disabled tracing exporter; isolate ambient SOCKS
    # settings without disabling the explicit HTTP proxy being tested.
    for name in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid-proxy.example:1")

    @agents.function_tool(failure_error_function=None)
    @record_tool
    async def check_booking(reference: str) -> str:
        """Read the booking status from the external booking service."""
        tool_calls.append(reference)
        return "confirmed"

    specialist = agents.Agent(
        name="Specialist",
        instructions="Verify the booking.",
        model="test-model",
        tools=[check_booking],
    )
    triage = agents.Agent(
        name="Triage",
        instructions="Transfer booking queries.",
        model="test-model",
        handoffs=[specialist],
    )

    async with openai_agents_session(
        cassette_path,
        mode="record",
        api_key="test-key",
        base_url="https://example.test/v1",
        use_responses=use_responses,
    ) as config:
        recorded = await agents.Runner.run(triage, "Check booking B123.", run_config=config)
        followup_input = [*recorded.to_input_list(), {"role": "user", "content": "Thank you"}]
        recorded_followup = await agents.Runner.run(
            recorded.last_agent, followup_input, run_config=config
        )

    assert recorded.final_output == "Booking confirmed."
    assert recorded.last_agent.name == "Specialist"
    assert len(network_requests) == 4
    assert tool_calls == ["B123"]
    cassette = Cassette.load(cassette_path)
    assert len([e for e in cassette.entries if e.entry_type == "http"]) == 4
    tool_entries = [e for e in cassette.entries if e.entry_type == "tool"]
    assert len(tool_entries) == 1
    assert tool_entries[0].side_effect_name == "check_booking"
    assert tool_entries[0].side_effect_result == "confirmed"
    assert get_active_cassette() is None

    async def forbidden_network(*args: Any, **kwargs: Any) -> httpx.Response:
        raise AssertionError("Replay attempted to use the upstream transport")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden_network)

    def forbid_socket_connect(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Replay attempted a socket connection")

    import socket

    monkeypatch.setattr(socket.socket, "connect", forbid_socket_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", forbid_socket_connect)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    async with openai_agents_session(
        cassette_path, base_url="https://example.test/v1", use_responses=use_responses
    ) as config:
        assert config.tracing_disabled
        replayed = await agents.Runner.run(triage, "Check booking B123.", run_config=config)
        followup_input = [*replayed.to_input_list(), {"role": "user", "content": "Thank you"}]
        replayed_followup = await agents.Runner.run(
            replayed.last_agent, followup_input, run_config=config
        )

    assert replayed.final_output == recorded.final_output
    assert replayed_followup.final_output == recorded_followup.final_output == "You are welcome."
    assert replayed.last_agent.name == recorded.last_agent.name
    assert [i.type for i in replayed.new_items] == [i.type for i in recorded.new_items]
    assert tool_calls == ["B123"]  # No duplicate tool side effects.
    assert len(network_requests) == 4
    assert get_active_cassette() is None

    # A different prompt must fail on its first unrecorded model request.
    with pytest.raises(CassetteError, match="No cassette match"):
        async with openai_agents_session(
            cassette_path, base_url="https://example.test/v1", use_responses=use_responses
        ) as config:
            await agents.Runner.run(triage, "Book a new appointment.", run_config=config)
    assert tool_calls == ["B123"]
    assert get_active_cassette() is None

    # With an incomplete cassette, the tool must not run (even if the model
    # request and handoff are present). Disable the SDK's default error formatter
    # so the underlying missing-tool result is a test failure, not model text.
    incomplete_path = tmp_path / "missing-tool.jsonl"
    incomplete = Cassette(incomplete_path)
    for entry in cassette.entries:
        if entry.entry_type == "http":
            incomplete.append(entry.model_copy(deep=True))
    incomplete.save()
    with pytest.raises(agents.UserError, match="No recorded tool execution") as error:
        async with openai_agents_session(
            incomplete_path, base_url="https://example.test/v1", use_responses=use_responses
        ) as config:
            await agents.Runner.run(triage, "Check booking B123.", run_config=config)
    assert isinstance(error.value.__cause__, SideEffectError)
    assert tool_calls == ["B123"]
    assert get_active_cassette() is None


@pytest.mark.asyncio
async def test_missing_cassette_fails_before_sdk_run(tmp_path: Path) -> None:
    with pytest.raises(CassetteMissingError):
        async with openai_agents_session(tmp_path / "missing.jsonl"):
            pytest.fail("Replay started without recorded data")


@pytest.mark.asyncio
async def test_conflicting_env_override_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "must-not-be-created.jsonl"
    monkeypatch.setenv("RERUNNER_MODE", "record")
    with pytest.raises(ValueError, match="conflicts"):
        async with openai_agents_session(path):
            pytest.fail("An explicit replay was overridden")
    assert not path.exists()
    assert get_active_cassette() is None


@pytest.mark.asyncio
async def test_concurrent_agent_sessions_have_isolated_cassettes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same tool and prompt can replay different results in parallel."""
    import asyncio
    from contextvars import ContextVar

    for name in (
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    label: ContextVar[str] = ContextVar("booking_label")
    live_calls: list[str] = []

    @agents.function_tool(failure_error_function=None)
    @record_tool
    async def booking_status() -> str:
        """Return the booking status for this session."""
        await asyncio.sleep(0)
        state = label.get()
        live_calls.append(state)
        return state

    agent = agents.Agent(name="Booking", model="test-model", tools=[booking_status])

    async def fake_upstream(
        transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        messages = json.loads(await request.aread())["messages"]
        await asyncio.sleep(0)
        tool_outputs = [m["content"] for m in messages if m["role"] == "tool"]
        if not tool_outputs:
            body = _completion(1, tool_name="booking_status")
        else:
            body = _completion(2)
            body["choices"][0]["message"]["content"] = tool_outputs[-1]
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_upstream)

    async def run_one(name: str, mode: Literal["record", "replay"]) -> str:
        token = label.set(name if mode == "record" else "unexpected live tool")
        try:
            async with openai_agents_session(
                tmp_path / f"{name}.jsonl",
                mode=mode,
                api_key="test-key",
                base_url="https://example.test/v1",
                use_responses=False,
            ) as config:
                result = await agents.Runner.run(agent, "Check booking status.", run_config=config)
                return str(result.final_output)
        finally:
            label.reset(token)

    names = ["confirmed", "pending"]
    assert await asyncio.gather(*(run_one(name, "record") for name in names)) == names
    assert sorted(live_calls) == sorted(names)

    async def forbidden_network(*args: Any, **kwargs: Any) -> httpx.Response:
        raise AssertionError("Replay attempted a network request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden_network)
    assert await asyncio.gather(*(run_one(name, "replay") for name in names)) == names
    assert sorted(live_calls) == sorted(names)
    for name in names:
        tape = Cassette.load(tmp_path / f"{name}.jsonl")
        tools = [e for e in tape.entries if e.entry_type == "tool"]
        assert [e.side_effect_result for e in tools] == [name]
    assert get_active_cassette() is None
