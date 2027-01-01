"""Real PydanticAI tool and structured output orchestration over mocked HTTP."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from pydantic import BaseModel

from rerunner.cassette import Cassette, CassetteError
from rerunner.integrations import pydantic_ai_session
from rerunner.session import CassetteMissingError
from rerunner.side_effects import SideEffectError, get_active_cassette, record_tool

pydantic_ai = pytest.importorskip("pydantic_ai")
httpx2 = pytest.importorskip("httpx2")


@pytest.fixture(autouse=True)
def _disable_version_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYDANTIC_AI_NO_VERSION_CHECK", "1")


class Booking(BaseModel):
    reference: str
    status: str


@pytest.mark.asyncio
async def test_structured_output_and_tool_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cassette = tmp_path / "booking.jsonl"
    requests: list[dict[str, Any]] = []
    effects: list[str] = []
    unintended_network: list[str] = []

    async def upstream(
        transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        assert request.url.host == "example.test"
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(await request.aread())
        requests.append(body)
        n = len(requests)
        if n == 1:
            name, args = "lookup_booking", '{"reference":"B123"}'
        elif n == 2:
            assert "confirmed" in json.dumps(body["messages"])
            output_function = next(
                t["function"]["name"]
                for t in body["tools"]
                if t["function"]["name"] != "lookup_booking"
            )
            name, args = output_function, '{"reference":"B123","status":"confirmed"}'
        elif n == 3:
            assert "Thank you" in json.dumps(body["messages"])
            output_function = next(
                t["function"]["name"]
                for t in body["tools"]
                if t["function"]["name"] != "lookup_booking"
            )
            name, args = output_function, '{"reference":"B123","status":"acknowledged"}'
        else:
            pytest.fail("Unexpected additional model request")
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl_{n}",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4.1-mini",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": f"call_{n}",
                                    "type": "function",
                                    "function": {"name": name, "arguments": args},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    def no_socket(*args: Any, **kwargs: Any) -> None:
        unintended_network.append("socket")
        raise AssertionError("An actual socket operation was attempted")

    def no_httpx2(*args: Any, **kwargs: Any) -> None:
        unintended_network.append("httpx2")
        raise AssertionError("SDK attempted an HTTPX2 request outside the adapter")

    async def no_async_httpx2(*args: Any, **kwargs: Any) -> None:
        no_httpx2(*args, **kwargs)

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", no_httpx2)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", no_async_httpx2)
    monkeypatch.setattr(socket, "getaddrinfo", no_socket)
    monkeypatch.setattr(socket.socket, "connect", no_socket)
    monkeypatch.setattr(socket.socket, "connect_ex", no_socket)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.example:1")

    @record_tool
    async def lookup_booking(reference: str) -> str:
        """Read a booking status."""
        effects.append(reference)
        return "confirmed"

    async def run(mode: Literal["record", "replay"]) -> tuple[Booking, Booking]:
        async with pydantic_ai_session(
            cassette,
            mode=mode,
            model_name="gpt-4.1-mini",
            api_key="test-key" if mode == "record" else None,
            base_url="https://example.test/v1",
        ) as model:
            agent = pydantic_ai.Agent(model, output_type=Booking, tools=[lookup_booking])
            result = await agent.run("Check B123.", infer_name=False)
            followup = await agent.run(
                "Thank you", message_history=result.all_messages(), infer_name=False
            )
        return result.output, followup.output

    recorded = await run("record")
    assert recorded == (
        Booking(reference="B123", status="confirmed"),
        Booking(reference="B123", status="acknowledged"),
    )
    assert effects == ["B123"] and len(requests) == 3
    entries = Cassette.load(cassette).entries
    assert len([x for x in entries if x.entry_type == "http"]) == 3
    assert len([x for x in entries if x.entry_type == "tool"]) == 1
    assert get_active_cassette() is None
    assert unintended_network == []

    async def no_transport(*args: Any, **kwargs: Any) -> httpx.Response:
        unintended_network.append("httpx")
        raise AssertionError("Replay reached the upstream transport")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_transport)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert await run("replay") == recorded
    assert effects == ["B123"] and len(requests) == 3
    assert get_active_cassette() is None
    assert unintended_network == []

    with pytest.raises(CassetteError, match="No cassette match"):
        async with pydantic_ai_session(
            cassette, model_name="gpt-4.1-mini", base_url="https://example.test/v1"
        ) as model:
            await pydantic_ai.Agent(model, output_type=Booking).run(
                "Not recorded", infer_name=False
            )
    assert len(requests) == 3 and effects == ["B123"]
    assert get_active_cassette() is None
    assert unintended_network == []

    incomplete_path = tmp_path / "missing-tool.jsonl"
    incomplete = Cassette(incomplete_path)
    for entry in entries:
        if entry.entry_type == "http":
            incomplete.append(entry.model_copy(deep=True))
    incomplete.save()
    with pytest.raises(SideEffectError, match="No recorded tool execution"):
        async with pydantic_ai_session(
            incomplete_path, model_name="gpt-4.1-mini", base_url="https://example.test/v1"
        ) as model:
            agent = pydantic_ai.Agent(model, output_type=Booking, tools=[lookup_booking])
            await agent.run("Check B123.", infer_name=False)
    assert effects == ["B123"] and len(requests) == 3
    assert get_active_cassette() is None
    assert unintended_network == []


@pytest.mark.asyncio
async def test_missing_cassette(tmp_path: Path) -> None:
    with pytest.raises(CassetteMissingError):
        async with pydantic_ai_session(tmp_path / "no-data", model_name="gpt-4.1-mini"):
            pytest.fail("Unexpected model")


@pytest.mark.asyncio
async def test_conflict_rejected_before_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "no-file.jsonl"
    monkeypatch.setenv("RERUNNER_MODE", "record")
    with pytest.raises(ValueError, match="conflicts"):
        async with pydantic_ai_session(path, model_name="gpt-4.1-mini"):
            pytest.fail("Unintended recording")
    assert not path.exists()


@pytest.mark.asyncio
async def test_exception_restores_context_and_closes_client(tmp_path: Path) -> None:
    path = tmp_path / "exception.jsonl"
    with pytest.raises(RuntimeError, match="failure"):
        async with pydantic_ai_session(
            path, model_name="gpt-4.1-mini", mode="record", api_key="test-key"
        ) as model:
            client = model.client
            assert not client.is_closed()
            assert get_active_cassette() is not None
            raise RuntimeError("failure")
    assert client.is_closed()
    assert get_active_cassette() is None


@pytest.mark.asyncio
async def test_replay_rejects_uncontrolled_version_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYDANTIC_AI_NO_VERSION_CHECK", raising=False)
    monkeypatch.setenv("DO_NOT_TRACK", "false")
    path = tmp_path / "uncontrolled.jsonl"
    with pytest.raises(ValueError, match="PYDANTIC_AI_NO_VERSION_CHECK"):
        async with pydantic_ai_session(path, model_name="gpt-4.1-mini"):
            pytest.fail("Unexpected model")
    assert not path.exists()
    assert get_active_cassette() is None


@pytest.mark.asyncio
async def test_replay_accepts_do_not_track(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYDANTIC_AI_NO_VERSION_CHECK", raising=False)
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    with pytest.raises(CassetteMissingError):
        async with pydantic_ai_session(tmp_path / "no-data", model_name="gpt-4.1-mini"):
            pytest.fail("Unexpected model")


@pytest.mark.parametrize(
    "uri",
    [
        "s3://bucket/cassette",
        "gs://bucket/cassette",
        "az://container/cassette",
        "azure://container/cassette",
    ],
)
@pytest.mark.asyncio
async def test_remote_replay_rejected_before_backend(
    uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_session(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Session must not be constructed for remote replay")

    monkeypatch.setattr("rerunner.integrations.pydantic_ai.Session", unexpected_session)
    with pytest.raises(ValueError, match="local cassette"):
        async with pydantic_ai_session(uri, model_name="gpt-4.1-mini"):
            pytest.fail("Unexpected model")
    assert get_active_cassette() is None


@pytest.mark.parametrize("package", ["pydantic-ai-slim", "openai"])
@pytest.mark.asyncio
async def test_unsupported_sdk_rejected_before_session(
    package: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from importlib.metadata import version

    def installed_version(name: str) -> str:
        return "99.0.0" if name == package else version(name)

    def unexpected_session(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Session must not be constructed with an incompatible SDK")

    monkeypatch.setattr("rerunner.integrations.pydantic_ai.version", installed_version)
    monkeypatch.setattr("rerunner.integrations.pydantic_ai.Session", unexpected_session)
    path = tmp_path / "unsupported.jsonl"
    with pytest.raises(ImportError, match="tested legacy HTTPX SDK versions"):
        async with pydantic_ai_session(path, model_name="gpt-4.1-mini", mode="record"):
            pytest.fail("Unexpected model")
    assert not path.exists()
