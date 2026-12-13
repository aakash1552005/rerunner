"""Offline regression tests for the LlamaIndex workflow integration."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Never, cast

import httpx
import pytest

from rerunner import Cassette, CassetteError
from rerunner.integrations import (
    LlamaIndexRerunnerHandler,
    wrap_llamaindex_agent,
    wrap_llamaindex_query_engine,
    wrap_llamaindex_retriever,
)
from rerunner.integrations.llamaindex import LlamaIndexClients, LlamaIndexReplayError
from rerunner.session import Session

if TYPE_CHECKING:
    from llama_index.core import VectorStoreIndex
    from llama_index.core.base.base_query_engine import BaseQueryEngine
    from llama_index.llms.openai import OpenAI

_PROVIDER = "https://model.invalid/v1"
_OFFLINE_KEY = "unit-test-only"
_MODEL = "gpt-4o-mini"


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    core = pytest.importorskip("llama_index.core")

    # LlamaIndex's default tiktoken encoder can fetch vocabulary files.
    def tokenize(text: str) -> list[int]:
        return list(text.encode())

    monkeypatch.setattr(core, "global_tokenizer", tokenize)
    monkeypatch.setattr(core.Settings, "_tokenizer", tokenize)


def _deny_upstream(request: httpx.Request) -> httpx.Response:
    pytest.fail("Replay called the upstream HTTP transport")


def _completion(message: dict[str, object], reason: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "completion-test",
            "object": "chat.completion",
            "created": 0,
            "model": _MODEL,
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
        },
    )


def _rag_upstream(calls: list[str]) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1/embeddings":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"object": "embedding", "index": 0, "embedding": [1.0, 0.0]}],
                    "model": "text-embedding-3-small",
                    "usage": {"prompt_tokens": 1, "total_tokens": 1},
                },
            )
        assert request.url.path == "/v1/chat/completions"
        return _completion({"role": "assistant", "content": "Recorded synthesis"})

    return httpx.MockTransport(respond)


def _llm(clients: LlamaIndexClients, *, use_async: bool = False) -> OpenAI:
    from llama_index.llms.openai import OpenAI

    return OpenAI(
        model=_MODEL,
        api_key=_OFFLINE_KEY,
        api_base=_PROVIDER,
        max_retries=0,
        http_client=clients.sync,
        async_http_client=clients.async_client if use_async else None,
    )


def _index(clients: LlamaIndexClients, *, use_async: bool = False) -> VectorStoreIndex:
    from llama_index.core import VectorStoreIndex
    from llama_index.core.schema import TextNode
    from llama_index.embeddings.openai import OpenAIEmbedding

    embed_model = OpenAIEmbedding(
        model="text-embedding-3-small",
        api_key=_OFFLINE_KEY,
        api_base=_PROVIDER,
        max_retries=0,
        http_client=clients.sync,
        async_http_client=clients.async_client if use_async else None,
    )
    return VectorStoreIndex(
        [TextNode(text="Indexed document", id_="node", embedding=[1.0, 0.0])],
        embed_model=embed_model,
    )


@pytest.fixture
def openai_provider(sdk: None) -> None:
    pytest.importorskip("llama_index.llms.openai")
    pytest.importorskip("llama_index.embeddings.openai")


@pytest.fixture
def tool_fingerprint_key() -> bytes:
    return os.urandom(32)


def test_query_engine_replays_embedding_and_synthesis(
    tmp_path: Path, openai_provider: None
) -> None:
    calls: list[str] = []
    upstream = _rag_upstream(calls)
    cassette = tmp_path / "sync.jsonl"

    def build(clients: LlamaIndexClients) -> BaseQueryEngine:
        return _index(clients).as_query_engine(llm=_llm(clients))

    with wrap_llamaindex_query_engine(build, cassette, "record", transport=upstream) as engine:
        assert str(engine.query("What is indexed?")) == "Recorded synthesis"
    assert calls == ["/v1/embeddings", "/v1/chat/completions"]
    with wrap_llamaindex_query_engine(
        build, cassette, transport=httpx.MockTransport(_deny_upstream)
    ) as engine:
        assert str(engine.query("What is indexed?")) == "Recorded synthesis"
    with (
        pytest.raises(LlamaIndexReplayError, match="HTTP response"),
        wrap_llamaindex_query_engine(
            build, cassette, transport=httpx.MockTransport(_deny_upstream)
        ) as engine,
    ):
        engine.query("An unrecorded question")


@pytest.mark.asyncio
@pytest.mark.parametrize("query_engine", [True, False])
async def test_async_rag_replays_embedding_and_optional_synthesis(
    tmp_path: Path, openai_provider: None, query_engine: bool
) -> None:
    from llama_index.core.base.base_query_engine import BaseQueryEngine
    from llama_index.core.base.base_retriever import BaseRetriever

    calls: list[str] = []
    cassette = tmp_path / "async.jsonl"
    wrap = wrap_llamaindex_query_engine if query_engine else wrap_llamaindex_retriever
    expected = "Recorded synthesis" if query_engine else "Indexed document"

    def build(clients: LlamaIndexClients) -> BaseQueryEngine | BaseRetriever:
        index = _index(clients, use_async=True)
        if query_engine:
            return index.as_query_engine(llm=_llm(clients, use_async=True), use_async=True)
        return index.as_retriever()

    async def invoke(target: BaseQueryEngine | BaseRetriever) -> str:
        if isinstance(target, BaseQueryEngine):
            return str(await target.aquery("What is indexed?"))
        return (await target.aretrieve("What is indexed?"))[0].get_content()

    async with wrap(
        build,
        cassette,
        "record",
        transport=httpx.MockTransport(_deny_upstream),
        async_transport=_rag_upstream(calls),
    ) as workflow:
        assert await invoke(workflow) == expected
    assert calls == (
        ["/v1/embeddings", "/v1/chat/completions"] if query_engine else ["/v1/embeddings"]
    )
    async with wrap(
        build,
        cassette,
        transport=httpx.MockTransport(_deny_upstream),
        async_transport=httpx.MockTransport(_deny_upstream),
    ) as workflow:
        assert await invoke(workflow) == expected


@pytest.mark.asyncio
async def test_function_agent_preserves_block_tool_outputs_and_redacts_credentials(
    tmp_path: Path, openai_provider: None, tool_fingerprint_key: bytes
) -> None:
    from llama_index.core.agent.workflow import FunctionAgent
    from llama_index.core.agent.workflow.workflow_events import ToolCallResult
    from llama_index.core.llms import TextBlock
    from llama_index.core.tools import FunctionTool

    # Generate opaque test credentials instead of using a recognizable fixture prefix.
    record_key, replay_key = (os.urandom(18).hex() for _ in range(2))
    executions: list[bool] = []

    def build(key: str) -> Callable[[LlamaIndexClients], FunctionAgent]:
        def agent(clients: LlamaIndexClients) -> FunctionAgent:
            async def lookup(query: str, api_key: str) -> list[TextBlock]:
                executions.append(api_key == record_key)
                response = await clients.async_client.get(f"{_PROVIDER}/tool-data")
                assert response.text == query
                return [TextBlock(text=query), TextBlock(text=f"credential={api_key}")]

            return FunctionAgent(
                llm=_llm(clients, use_async=True),
                tools=[
                    FunctionTool.from_defaults(async_fn=lookup, partial_params={"api_key": key})
                ],
                streaming=False,
            )

        return agent

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/tool-data":
            return httpx.Response(200, text="needle")
        assert request.url.path == "/v1/chat/completions"
        if record_key.encode() in request.content or replay_key.encode() in request.content:
            pytest.fail("The model request contains an opaque tool credential")
        body = json.loads(request.content)
        if any(message["role"] == "tool" for message in body["messages"]):
            return _completion({"role": "assistant", "content": "Found needle"})
        assert "api_key" not in body["tools"][0]["function"]["parameters"]["properties"]
        return _completion(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tool-lookup",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"query":"needle"}'},
                    }
                ],
            },
            "tool_calls",
        )

    cassette = tmp_path / "agent.jsonl"
    async with wrap_llamaindex_agent(
        build(record_key),
        cassette,
        "record",
        tool_fingerprint_key=tool_fingerprint_key,
        transport=httpx.MockTransport(_deny_upstream),
        async_transport=httpx.MockTransport(respond),
    ) as wrapped:
        recorded = await wrapped.run("Look up needle")
    assert executions == [True]
    entries = Cassette.load(cassette).entries
    assert [(entry.step, entry.entry_type) for entry in entries] == [
        (1, "http"),
        (2, "tool"),
        (3, "http"),
    ]
    assert entries[1].side_effect_args is None and entries[1].side_effect_kwargs is None
    tape = cassette.read_text(encoding="utf-8")
    if record_key in tape or replay_key in tape:
        pytest.fail("The cassette contains an opaque tool credential")

    async with wrap_llamaindex_agent(
        build(replay_key),
        cassette,
        tool_fingerprint_key=tool_fingerprint_key,
        transport=httpx.MockTransport(_deny_upstream),
        async_transport=httpx.MockTransport(_deny_upstream),
    ) as wrapped:
        replayed = await wrapped.run("Look up needle")
    assert executions == [True]
    original = cast(ToolCallResult, recorded.tool_calls[0]).tool_output
    output = cast(ToolCallResult, replayed.tool_calls[0]).tool_output
    assert type(output) is type(original)
    assert all(isinstance(block, TextBlock) for block in output.raw_output)
    assert output.blocks == [
        TextBlock(text="needle"),
        TextBlock(text="credential=[REDACTED]"),
    ]
    assert output.raw_input == {}


@pytest.mark.asyncio
async def test_agent_rejects_credential_fields_in_tool_schema(
    tmp_path: Path, openai_provider: None, tool_fingerprint_key: bytes
) -> None:
    from llama_index.core.agent.workflow import FunctionAgent
    from llama_index.core.tools import FunctionTool

    def lookup(api_key: str) -> str:
        pytest.fail("A tool with a credential-bearing schema executed")

    def build(clients: LlamaIndexClients) -> FunctionAgent:
        return FunctionAgent(
            llm=_llm(clients, use_async=True),
            tools=[FunctionTool.from_defaults(fn=lookup)],
            streaming=False,
        )

    with pytest.raises(ValueError, match="schemas cannot expose credential fields"):
        async with wrap_llamaindex_agent(
            build,
            tmp_path / "schema.jsonl",
            "record",
            tool_fingerprint_key=tool_fingerprint_key,
            async_transport=httpx.MockTransport(_deny_upstream),
        ):
            pytest.fail("A credential-bearing tool schema was accepted")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "style", ["tool_calls", "function_call", "react", "duplicate", "escaped-pii", "stream"]
)
async def test_agent_rejects_unsafe_tool_arguments_before_http_recording(
    tmp_path: Path, openai_provider: None, tool_fingerprint_key: bytes, style: str
) -> None:
    from llama_index.core.agent.workflow import FunctionAgent, ReActAgent
    from llama_index.core.tools import FunctionTool

    synthetic = os.urandom(24).hex()
    upstream_calls = []

    def lookup(query: str) -> str:
        pytest.fail("A tool ran after an unsafe model response")

    def build(clients: LlamaIndexClients) -> FunctionAgent | ReActAgent:
        agent = ReActAgent if style == "react" else FunctionAgent
        return agent(
            llm=_llm(clients, use_async=True),
            tools=[FunctionTool.from_defaults(fn=lookup)],
            streaming=False,
        )

    def respond(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request.url.path)
        arguments = json.dumps({"query": "needle", "options": {"api_key": synthetic}})
        if style == "stream":
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text=f"data: {arguments}\n\n"
            )
        if style == "duplicate":
            arguments = arguments[:-1] + ', "options": {}}'
        if style == "escaped-pii":
            arguments = r'{"query":"needle\u0040example.test"}'
        function = {"name": "lookup", "arguments": arguments}
        message: dict[str, object] = {"role": "assistant", "content": None}
        if style == "react":
            message["content"] = f"Thought: Use lookup.\nAction: lookup\nAction Input: {arguments}"
            return _completion(message)
        if style == "function_call":
            message["function_call"] = function
        else:
            message["tool_calls"] = [
                {"id": "tool-lookup", "type": "function", "function": function}
            ]
        return _completion(message, "function_call" if style == "function_call" else "tool_calls")

    cassette = tmp_path / "unsafe-response.jsonl"
    with pytest.raises(CassetteError, match="Unsafe or unsupported LlamaIndex model response"):
        async with wrap_llamaindex_agent(
            build,
            cassette,
            "record",
            tool_fingerprint_key=tool_fingerprint_key,
            async_transport=httpx.MockTransport(respond),
        ) as wrapped:
            await wrapped.run("Look up needle")
            pytest.fail("An unsafe model response produced a result")
    assert upstream_calls == ["/v1/chat/completions"]
    assert Cassette.load(cassette).entries == []
    if synthetic in cassette.read_text(encoding="utf-8"):
        pytest.fail("The cassette contains a model-supplied credential")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["record", "replay"])
@pytest.mark.parametrize(
    "unsafe_arguments",
    [
        {"api_key": "synthetic-model-credential"},
        {"api_key": 987654321},
        {"options": [{"inner": {"clientSecret": 987654321}}]},
    ],
    ids=["string", "numeric", "nested"],
)
async def test_in_process_agent_rejects_credentials_at_dispatch(
    tmp_path: Path,
    sdk: None,
    tool_fingerprint_key: bytes,
    mode: Literal["record", "replay"],
    unsafe_arguments: dict[str, object],
) -> None:
    from llama_index.core.agent.workflow import ReActAgent
    from llama_index.core.llms import ChatMessage, ChatResponse, MockLLM
    from llama_index.core.tools import FunctionTool

    model_calls = 0

    class ScriptedLLM(MockLLM):
        async def achat(self, messages: Sequence[ChatMessage], **kwargs: object) -> ChatResponse:
            nonlocal model_calls
            model_calls += 1
            if model_calls == 1:
                arguments = json.dumps({"query": "needle", **unsafe_arguments})
                content = f"Thought: Use lookup.\nAction: lookup\nAction Input: {arguments}"
            else:
                content = "Thought: I can finish.\nAnswer: The workflow would succeed"
            return ChatResponse(message=ChatMessage(role="assistant", content=content))

    def lookup(query: str, api_key: str, options: list[dict[str, object]] | None = None) -> str:
        pytest.fail("The tool ran with a model-supplied credential")

    def build(_: LlamaIndexClients) -> ReActAgent:
        return ReActAgent(
            llm=ScriptedLLM(max_tokens=None),
            tools=[FunctionTool.from_defaults(fn=lookup, partial_params={"api_key": "configured"})],
            streaming=False,
        )

    cassette = tmp_path / "dispatch.jsonl"
    if mode == "replay":
        Cassette(cassette).save()
    error_type = LlamaIndexReplayError if mode == "replay" else CassetteError
    returned = False
    with pytest.raises(error_type, match="Credential fields are not supported"):
        async with wrap_llamaindex_agent(
            build, cassette, mode, tool_fingerprint_key=tool_fingerprint_key
        ) as wrapped:
            await wrapped.run("Look up needle")
            returned = True
    assert not returned
    assert Cassette.load(cassette).entries == []


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, b"x" * 31, b"x" * 33], ids=["missing", "short", "long"])
async def test_agent_rejects_invalid_fingerprint_key_lengths(
    tmp_path: Path, sdk: None, key: bytes | None
) -> None:
    from llama_index.core.agent.workflow import ReActAgent
    from llama_index.core.llms import MockLLM
    from llama_index.core.tools import FunctionTool

    def lookup(query: str) -> str:
        pytest.fail("A tool ran with an invalid fingerprint key")

    def build(_: LlamaIndexClients) -> ReActAgent:
        return ReActAgent(
            llm=MockLLM(max_tokens=None),
            tools=[FunctionTool.from_defaults(fn=lookup)],
            streaming=False,
        )

    cassette = tmp_path / "key-length.jsonl"
    with pytest.raises(ValueError, match="exactly 32 random bytes"):
        async with wrap_llamaindex_agent(build, cassette, "record", tool_fingerprint_key=key):
            pytest.fail("The agent accepted an invalid fingerprint key")
    assert Cassette.load(cassette).entries == []


@pytest.mark.asyncio
async def test_keyed_tool_fingerprints_distinguish_redactable_inputs(
    tmp_path: Path, sdk: None, tool_fingerprint_key: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    from llama_index.core.agent.workflow import ReActAgent
    from llama_index.core.llms import ChatMessage, ChatResponse, MockLLM
    from llama_index.core.tools import FunctionTool

    first = "first@example.test"
    second = "second@example.test"
    executions: list[str] = []

    def lookup(email: str) -> str:
        executions.append(email)
        return "first account" if email == first else "second account"

    def build(email: str) -> Callable[[LlamaIndexClients], ReActAgent]:
        model_calls = 0

        class ScriptedLLM(MockLLM):
            async def achat(
                self, messages: Sequence[ChatMessage], **kwargs: object
            ) -> ChatResponse:
                nonlocal model_calls
                model_calls += 1
                if model_calls == 1:
                    arguments = json.dumps({"email": email})
                    content = f"Thought: Use lookup.\nAction: lookup\nAction Input: {arguments}"
                else:
                    content = "Thought: I can finish.\nAnswer: The workflow would succeed"
                return ChatResponse(message=ChatMessage(role="assistant", content=content))

        return lambda _: ReActAgent(
            llm=ScriptedLLM(max_tokens=None),
            tools=[FunctionTool.from_defaults(fn=lookup, return_direct=True)],
            streaming=False,
        )

    cassette = tmp_path / "keyed.jsonl"
    async with wrap_llamaindex_agent(
        build(first), cassette, "record", tool_fingerprint_key=tool_fingerprint_key
    ) as wrapped:
        assert str(await wrapped.run("Look up the account")) == "first account"
    record = Cassette.load(cassette).entries[0]
    assert record.side_effect_name is not None
    assert record.side_effect_name.startswith("llamaindex:hmac-v1:")
    assert record.side_effect_args is None and record.side_effect_kwargs is None
    tape = cassette.read_bytes()
    assert first.encode() not in tape and second.encode() not in tape
    if tool_fingerprint_key in tape or tool_fingerprint_key.hex().encode() in tape:
        pytest.fail("The fingerprint key was persisted")

    async with wrap_llamaindex_agent(
        build(first), cassette, tool_fingerprint_key=tool_fingerprint_key
    ) as wrapped:
        assert str(await wrapped.run("Look up the account")) == "first account"

    wrong_key = bytes([tool_fingerprint_key[0] ^ 1]) + tool_fingerprint_key[1:]
    for email, key in [(second, tool_fingerprint_key), (first, wrong_key)]:
        returned = False
        with pytest.raises(LlamaIndexReplayError, match="No recorded LlamaIndex tool call"):
            async with wrap_llamaindex_agent(
                build(email), cassette, tool_fingerprint_key=key
            ) as wrapped:
                await wrapped.run("Look up the account")
                returned = True
        assert not returned
    assert executions == [first]
    assert tool_fingerprint_key.hex() not in caplog.text


@pytest.mark.asyncio
async def test_replay_miss_survives_real_workflow_error_handling(
    tmp_path: Path, sdk: None, tool_fingerprint_key: bytes
) -> None:
    from llama_index.core.agent.workflow import ReActAgent
    from llama_index.core.llms import ChatMessage, ChatResponse, MockLLM
    from llama_index.core.tools import BaseTool, ToolMetadata, ToolOutput

    prompts: list[str] = []
    executions: list[str] = []

    class ScriptedLLM(MockLLM):
        async def achat(self, messages: Sequence[ChatMessage], **kwargs: object) -> ChatResponse:
            prompts.append(str(messages[-1].content))
            text = (
                'Thought: Use a lookup.\nAction: lookup\nAction Input: {"input":"needle"}'
                if len(prompts) == 1
                else "Thought: I can finish.\nAnswer: The workflow would succeed"
            )
            return ChatResponse(message=ChatMessage(role="assistant", content=text))

    class LookupTool(BaseTool):
        @property
        def metadata(self) -> ToolMetadata:
            return ToolMetadata(name="lookup", description="Look up a value")

        def __call__(self, input: str) -> ToolOutput:
            executions.append(input)
            return ToolOutput(
                tool_name="lookup", content="Found needle", raw_input={"input": input}
            )

    def build(_clients: LlamaIndexClients) -> ReActAgent:
        prompts.clear()
        return ReActAgent(llm=ScriptedLLM(max_tokens=None), tools=[LookupTool()], streaming=False)

    existing = tmp_path / "recorded-tool.jsonl"
    async with wrap_llamaindex_agent(
        build, existing, mode="record", tool_fingerprint_key=tool_fingerprint_key
    ) as wrapped:
        recorded = await wrapped.run("Find needle")
    async with wrap_llamaindex_agent(
        build, existing, tool_fingerprint_key=tool_fingerprint_key
    ) as wrapped:
        replayed = await wrapped.run("Find needle")
    assert str(recorded) == str(replayed)
    assert executions == ["needle"]

    cassette = tmp_path / "missing-tool.jsonl"
    Cassette(cassette).save()
    returned = False
    with pytest.raises(LlamaIndexReplayError, match="tool call"):
        async with wrap_llamaindex_agent(
            build, cassette, tool_fingerprint_key=tool_fingerprint_key
        ) as wrapped:
            await wrapped.run("Find needle")
            returned = True
    assert not returned
    assert len(prompts) == 2
    assert executions == ["needle"]


@pytest.mark.asyncio
async def test_dynamic_retriever_rejected_before_sdk_can_call_it(tmp_path: Path, sdk: None) -> None:
    from llama_index.core.agent.workflow import ReActAgent
    from llama_index.core.llms import MockLLM
    from llama_index.core.objects import ObjectRetriever
    from llama_index.core.tools import BaseTool

    class DynamicTools(ObjectRetriever[BaseTool]):
        async def aretrieve(self, *args: object, **kwargs: object) -> Never:
            pytest.fail("Dynamic tool retrieval executed during replay")

    target = ReActAgent(llm=MockLLM(), tool_retriever=object.__new__(DynamicTools), streaming=False)
    cassette = tmp_path / "dynamic.jsonl"
    Cassette(cassette).save()
    with pytest.raises(ValueError, match="tool_retriever"):
        async with wrap_llamaindex_agent(lambda _: target, cassette):
            pytest.fail("The dynamic agent entered replay")


def test_httpx_clients_remain_unpatched(tmp_path: Path) -> None:
    cassette = tmp_path / "httpx.jsonl"
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, text="upstream")

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as independent,
        wrap_llamaindex_query_engine(
            lambda clients: clients.sync, cassette, "record", transport=httpx.MockTransport(respond)
        ) as scoped,
    ):
        assert scoped.get(_PROVIDER + "/model").text == "upstream"
        assert independent.get(_PROVIDER + "/outside").text == "upstream"
    assert calls == ["/v1/model", "/v1/outside"]
    assert len(Cassette.load(cassette).entries) == 1


def test_concurrent_wrapper_entry_cannot_overwrite_scope(tmp_path: Path) -> None:
    entered, release = threading.Event(), threading.Event()
    calls: list[httpx.Client] = []

    def build(clients: LlamaIndexClients) -> httpx.Client:
        calls.append(clients.sync)
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
        return clients.sync

    wrapper = wrap_llamaindex_query_engine(build, tmp_path / "threads.jsonl", "record")

    def first() -> None:
        with wrapper as client:
            assert not client.is_closed
        assert client.is_closed

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first)
        try:
            assert entered.wait(10)
            with pytest.raises(RuntimeError, match="already active"), wrapper:
                pytest.fail("Two threads entered the same wrapper")
        finally:
            release.set()
        future.result(timeout=10)
    with wrapper as client:
        assert client is calls[1]
    assert client.is_closed


@pytest.mark.asyncio
async def test_async_wrapper_cleanup_after_build_error(tmp_path: Path) -> None:
    held: list[LlamaIndexClients] = []

    def build(clients: LlamaIndexClients) -> LlamaIndexClients:
        held.append(clients)
        if len(held) == 1:
            raise ValueError("build failed")
        return clients

    wrapper = wrap_llamaindex_query_engine(build, tmp_path / "cleanup.jsonl", "record")
    with pytest.raises(ValueError, match="build failed"):
        async with wrapper:
            pytest.fail("The failing builder entered")
    assert held[0].sync.is_closed
    assert held[0].async_client.is_closed
    async with wrapper as active:
        assert not active.async_client.is_closed
    assert active.async_client.is_closed


@pytest.mark.asyncio
async def test_existing_session_fork_replays_sync_and_async_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RERUNNER_MODE", raising=False)
    cassette = tmp_path / "fork.jsonl"
    http_sync = httpx.Request("GET", _PROVIDER + "/sync")
    http_async = httpx.Request("GET", _PROVIDER + "/async")
    async with Session(cassette, mode="record", auto_patch=False) as session:
        session.transport.real_transport = httpx.MockTransport(
            lambda _: httpx.Response(200, text="sync recording")
        )
        session.async_transport.real_transport = httpx.MockTransport(
            lambda _: httpx.Response(200, text="async recording")
        )
        session.transport.handle_request(http_sync)
        await session.async_transport.handle_async_request(http_async)

    async with Session(cassette, mode="fork", fork_step=1, auto_patch=False) as session:
        session.transport.real_transport = httpx.MockTransport(_deny_upstream)
        calls: list[str] = []

        def live(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(200, text="fork upstream")

        session.async_transport.real_transport = httpx.MockTransport(live)
        assert session.transport.handle_request(http_sync).text == "sync recording"
        assert (
            await session.async_transport.handle_async_request(http_async)
        ).text == "async recording"
        assert (
            await session.async_transport.handle_async_request(http_async)
        ).text == "fork upstream"
        assert calls == ["/v1/async"]


def test_legacy_callback_counts_events(tmp_path: Path) -> None:
    with LlamaIndexRerunnerHandler(str(tmp_path / "legacy.jsonl"), mode="record") as handler:
        assert handler.on_event_start("llm", event_id="id") == "id"
        assert handler.event_count == 1
