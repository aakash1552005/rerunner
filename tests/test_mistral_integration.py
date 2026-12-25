"""Exercise the real optional SDK with in-memory HTTP responses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rerunner import wrap
from rerunner.cassette import Cassette
from rerunner.integrations import wrap_mistral_client


def test_mistral_rejects_unsupported_clients(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="Mistral"):
        wrap_mistral_client(object(), tmp_path / "missing.jsonl")


async def test_mistral_chat_round_trip(tmp_path: Path) -> None:
    sdk = pytest.importorskip("mistralai.client")
    # The SDK moved from httpx to httpx2. Use the same transport types as the installed SDK.
    from mistralai.client.sdk import httpx

    path = tmp_path / "chat.jsonl"
    calls = []
    model = "mistral-small-latest"
    key = "fake-mistral-recording-key"
    args = {"model": model, "messages": [{"role": "user", "content": "weather?"}]}
    tool = {"type": "function", "function": {"name": "weather", "parameters": {"type": "object"}}}
    completion = {"id": "msg", "model": model, "created": 1730000000}
    chunks = []
    for word in ("clear", " sky"):
        choice = {
            "index": 0,
            "finish_reason": None,
            "delta": {"content": word, "role": "assistant"},
        }
        event = {**completion, "object": "chat.completion.chunk", "choices": [choice]}
        chunks.append(f"data: {json.dumps(event)}\n\n".encode())
    chunks.append(b"data: [DONE]\n\n")

    class Events(httpx.SyncByteStream, httpx.AsyncByteStream):
        def __iter__(self):
            yield from chunks

        async def __aiter__(self):
            for chunk in chunks:
                yield chunk

    def respond(request):
        assert mode == "record", "Replay reached the live transport"
        body = json.loads(request.content)
        calls.append(body)
        if body.get("stream"):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Events()
            )
        function = {"name": "weather", "arguments": "{}"}
        call = {"id": "123456789", "type": "function", "function": function}
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
        choice = {"index": 0, "message": message, "finish_reason": "tool_calls"}
        return httpx.Response(
            200,
            json={
                **completion,
                "object": "chat.completion",
                "choices": [choice],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    for mode in ("record", "replay"):
        transport = httpx.MockTransport(respond)
        # A mounted route must not bypass replay when a proxy is configured.
        mounts = {"https://offline.invalid": transport}
        with httpx.Client(transport=transport, mounts=mounts) as sync:
            async with httpx.AsyncClient(transport=transport) as asynchronous:
                client = sdk.Mistral(
                    api_key=key,
                    client=sync,
                    async_client=asynchronous,
                    server_url="https://offline.invalid",
                )
                adapter = wrap_mistral_client if mode == "record" else wrap
                assert adapter(client, path, mode=mode) is client
                for result in (
                    client.chat.complete(**args, tools=[tool]),
                    await client.chat.complete_async(**args, tools=[tool]),
                ):
                    assert result.choices[0].message.tool_calls[0].function.name == "weather"
                with client.chat.stream(**args) as events:
                    assert [e.data.choices[0].delta.content for e in events] == ["clear", " sky"]
                async with await client.chat.stream_async(**args) as events:
                    assert [e.data.choices[0].delta.content async for e in events] == [
                        "clear",
                        " sky",
                    ]
        assert len(calls) == 4
        assert key not in path.read_text()
        assert len(Cassette.load(path).entries) == 4
        if mode == "record":
            recorded = path.read_bytes()
        else:
            assert path.read_bytes() == recorded
