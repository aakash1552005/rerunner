"""Exercise Google's SDK with synthetic requests and entirely local fake responses."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

from rerunner.cassette import Cassette
from rerunner.integrations import wrap_gemini_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from google import genai
else:
    genai = pytest.importorskip("google.genai")
MODEL = "gemini-2.5-flash"


def _make_client(transport: httpx.MockTransport) -> genai.Client:
    return genai.Client(
        api_key="synthetic",
        http_options=genai.types.HttpOptions(
            base_url="https://offline.invalid",
            httpx_client=httpx.Client(transport=transport),
            httpx_async_client=httpx.AsyncClient(transport=transport),
        ),
    )


def _reply(text: str) -> dict[str, object]:
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}]}


class _Events(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        for part in ("one", "two"):
            yield f"data: {json.dumps(_reply(part))}\n\n".encode()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self:
            yield chunk


@pytest.mark.asyncio
async def test_gemini_records_and_replays_sync_and_async(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def fake_endpoint(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith(":streamGenerateContent"):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=_Events()
            )
        return httpx.Response(200, json=_reply("fixture"))

    cassette = tmp_path / "gemini.jsonl"
    contents = [
        genai.types.Part.from_text(text="synthetic prompt"),
        genai.types.Part.from_bytes(data=b"fixture-bytes", mime_type="image/png"),
    ]
    config = genai.types.GenerateContentConfig(
        system_instruction="synthetic system instruction",
        tools=[
            genai.types.Tool(
                function_declarations=[
                    genai.types.FunctionDeclaration(name="synthetic_tool", description="test"),
                ],
            ),
        ],
    )

    async def exercise(client: genai.Client) -> None:
        assert (
            client.models.generate_content(model=MODEL, contents=contents, config=config).text
            == "fixture"
        )
        assert (
            await client.aio.models.generate_content(model=MODEL, contents=contents, config=config)
        ).text == "fixture"
        assert [
            event.text
            for event in client.models.generate_content_stream(
                model=MODEL, contents=contents, config=config
            )
        ] == [
            "one",
            "two",
        ]
        stream = await client.aio.models.generate_content_stream(
            model=MODEL, contents=contents, config=config
        )
        assert [event.text async for event in stream] == ["one", "two"]

    def unexpected_call(_: httpx.Request) -> httpx.Response:
        pytest.fail("Offline replay reached the fake SDK endpoint")

    for mode in ("record", "replay"):
        handler = fake_endpoint if mode == "record" else unexpected_call
        client = _make_client(httpx.MockTransport(handler))
        try:
            assert wrap_gemini_client(client, cassette, mode=mode) is client
            await exercise(client)
        finally:
            await client.aio.aclose()
            client.close()

    assert len(requests) == 4
    assert cassette.is_file()
    sent = json.loads(requests[0].content)
    assert sent["systemInstruction"]["parts"][0]["text"] == "synthetic system instruction"
    inline = sent["contents"][0]["parts"][1]["inlineData"]
    assert inline.get("mimeType", inline.get("mime_type")) == "image/png"
    assert inline["data"] == "Zml4dHVyZS1ieXRlcw=="
    assert sent["tools"][0]["functionDeclarations"][0]["name"] == "synthetic_tool"
    recorded = Cassette.load(cassette).entries
    streams = [row.response for row in recorded if row.response and row.response.is_streaming]
    assert len(recorded) == 4
    assert len(streams) == 2
    assert all(len(stream.chunks) == len(stream.chunk_delays_ms) == 2 for stream in streams)
