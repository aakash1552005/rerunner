"""Exercise the Ollama SDK's HTTPX boundary without a model or server."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
import pytest

from rerunner.cassette import Cassette, CassetteError
from rerunner.integrations import wrap_ollama

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path


CHAT = {"model": "local", "messages": [{"role": "user", "content": "Hello"}]}
GENERATE = {"model": "local", "prompt": "Hi", "stream": True}


class Tokens(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, media_type: str) -> None:
        self.media_type = media_type
        self.started = False

    def __iter__(self) -> Iterator[bytes]:
        self.started = True
        if self.media_type == "text/event-stream":
            yield b'data: {"response":"Hi"}\n\n'
            yield b"data: [DONE]\n\n"
        else:
            # Neither a UTF-8 character nor a JSON field has to fit in a chunk.
            yield b'{"response":"caf\xc3'
            yield b'\xa9","done":false}\n{"api_key":"pri'
            yield b'vate-value","done":true}'

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self:
            yield chunk

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.url.host == "local.test"
        if req.url.path == "/api/chat":
            return httpx.Response(200, json={"message": {"content": "Hello"}, "done": True})
        assert req.url.path == "/api/generate"
        return httpx.Response(200, headers={"content-type": self.media_type}, stream=self)


@pytest.fixture(params=["application/x-ndjson; charset=utf-8", "text/event-stream"])
def tokens(request: pytest.FixtureRequest) -> Tokens:
    return Tokens(request.param)


def offline(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"Unexpected request to {request.url}")


def check_recording(path: Path, live: list[str], replay: list[str]) -> None:
    chat, generate = Cassette.load(path).entries
    assert chat.entry_hash and generate.prev_hash == chat.entry_hash
    assert not chat.response.is_streaming
    assert generate.response.is_streaming
    assert "private-value" not in path.read_text(encoding="utf-8")
    if live[0].startswith("data:"):
        assert replay == live
    else:
        assert json.loads(live[1])["api_key"] == "private-value"
        assert json.loads(replay[0]) == {"response": "café", "done": False}
        assert json.loads(replay[1]) == {"api_key": "[REDACTED]", "done": True}
        assert len(generate.response.chunks) == len(generate.response.chunk_delays_ms) == 3


def test_ollama_sync(tmp_path: Path, tokens: Tokens) -> None:
    path = tmp_path / "ollama.jsonl"
    results = []
    for mode, handler in [("record", tokens.handle), ("replay", offline)]:
        with httpx.Client(
            transport=httpx.MockTransport(handler), base_url="http://local.test"
        ) as http:
            client = SimpleNamespace(_client=http)
            assert wrap_ollama(client, path, mode=mode) is client
            assert http.post("/api/chat", json=CHAT).json()["message"]["content"] == "Hello"
            with http.stream("POST", "/api/generate", json=GENERATE) as response:
                if mode == "record":
                    assert not tokens.started
                results.append(list(response.iter_lines()))
            if mode == "replay":
                with pytest.raises(CassetteError, match="No cassette match"):
                    http.post("/api/chat", json={"model": "unknown"})
    check_recording(path, *results)


async def test_ollama_async(tmp_path: Path, tokens: Tokens) -> None:
    path = tmp_path / "ollama.jsonl"
    results = []
    for mode, handler in [("record", tokens.handle), ("replay", offline)]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://local.test"
        ) as http:
            client = SimpleNamespace(_client=http)
            assert wrap_ollama(client, path, mode=mode) is client
            chat = await http.post("/api/chat", json=CHAT)
            assert chat.json()["message"]["content"] == "Hello"
            async with http.stream("POST", "/api/generate", json=GENERATE) as response:
                if mode == "record":
                    assert not tokens.started
                results.append([line async for line in response.aiter_lines()])
    check_recording(path, *results)


def test_ollama_requires_httpx_client(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="Ollama client"):
        wrap_ollama(object(), tmp_path / "ollama.jsonl")
