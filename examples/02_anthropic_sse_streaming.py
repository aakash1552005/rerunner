"""02_anthropic_sse_streaming.py - Streaming Token-by-Token Replay with Anthropic Claude SDK.

Demonstrates how Rerunner deterministically intercepts and replays Server-Sent Events (SSE)
streams with realistic simulated network arrival latency without hitting Anthropic's API.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import tempfile
import time

from anthropic import Anthropic, DefaultHttpxClient
import httpx
from rich.console import Console

from rerunner import CassetteTransport

console = Console(highlight=False)


def _stream(transport: CassetteTransport) -> str:
    # Recent Anthropic SDKs use httpx2, while Rerunner transports speak httpx.
    if issubclass(DefaultHttpxClient, httpx.Client):
        client = httpx.Client(transport=transport, trust_env=False)
    else:
        import httpx2

        def bridge(request: httpx2.Request) -> httpx2.Response:
            response = transport.handle_request(
                httpx.Request(
                    request.method,
                    str(request.url),
                    headers=request.headers.multi_items(),
                    content=request.read(),
                )
            )

            def chunks() -> Iterator[bytes]:
                try:
                    yield from response.iter_raw()
                finally:
                    response.close()

            return httpx2.Response(
                response.status_code,
                headers=response.headers.multi_items(),
                content=chunks(),
                request=request,
            )

        client = httpx2.Client(transport=httpx2.MockTransport(bridge), trust_env=False)

    with (
        Anthropic(api_key="sk-ant-mock-key-for-demo", http_client=client) as sdk,
        sdk.messages.stream(
            model="claude-3-5-sonnet-20241022",
            max_tokens=100,
            messages=[{"role": "user", "content": "Tell me why deterministic testing matters."}],
        ) as stream,
    ):
        pieces = []
        for text in stream.text_stream:
            console.print(text, end="")
            pieces.append(text)
        console.print()
        return "".join(pieces)


def run_demo() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        cassette_path = Path(tmp_dir) / "anthropic_streaming.zst"

        # Complete Anthropic SSE event sequence
        claude_sse_chunks = [
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_123","type":"message","role":"assistant","content":[],"model":"claude-3-5-sonnet-20241022","usage":{"input_tokens":25,"output_tokens":1}}}\n\n',
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Deterministic "}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"replay "}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"guarantees "}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"zero-flakiness "}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"in AI agent tests."}}\n\n',
            b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
            b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":14}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]

        def mock_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                content=iter(claude_sse_chunks),
                request=request,
            )

        console.print(
            "[bold cyan]=== Step 1: Recording a mock Anthropic SSE stream ===[/bold cyan]"
        )
        with CassetteTransport(
            cassette_path, mode="record", real_transport=httpx.MockTransport(mock_stream)
        ) as recording:
            recorded = _stream(recording)

        console.print(
            "[bold cyan]=== Step 2: Replaying from disk (35 ms per chunk) ===[/bold cyan]"
        )
        t0 = time.perf_counter()
        with CassetteTransport(cassette_path, mode="replay", chunk_delay_ms=35) as playback:
            replayed = _stream(playback)
        assert replayed == recorded
        console.print(f"[bold green]Replayed in {time.perf_counter() - t0:.2f}s[/bold green]")


if __name__ == "__main__":
    run_demo()
