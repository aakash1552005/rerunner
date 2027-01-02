"""Asynchronous HTTPX transport for buffered, SSE and NDJSON cassette recording and replay."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
import threading
import time
from typing import Literal


import httpx

from rerunner._streaming import sanitize_stream, stream_kind
from rerunner._replay_delay import replay_delay
from rerunner.cassette import Cassette, CassetteError
from rerunner.matcher import (
    MatchingStrategy,
    compute_request_key,
    normalize_body,
    normalize_headers,
)
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse, TerminalStreamFault
from rerunner.sanitizer import (
    PiiRedactor,
    sanitize_body,
    sanitize_buffered_response,
    sanitize_headers,
    sanitize_url,
)
from rerunner.storage import cassette_exists, resolve_cassette_ref


class _AsyncReplayByteStream(httpx.AsyncByteStream):
    """Replay recorded response chunks through HTTPX's asynchronous stream API."""

    def __init__(
        self,
        chunks: list[bytes],
        chunk_delay_ms: int = 0,
        chunk_delays_ms: list[float] | None = None,
        terminal_stream_fault: TerminalStreamFault | None = None,
    ) -> None:
        self.chunks = chunks
        self.chunk_delay_seconds = chunk_delay_ms / 1000 if chunk_delay_ms > 0 else 0.0
        self.chunk_delays_ms = chunk_delays_ms or []
        self.terminal_stream_fault = terminal_stream_fault

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, chunk in enumerate(self.chunks):
            if self.chunk_delay_seconds > 0:
                if index > 0:
                    await asyncio.sleep(self.chunk_delay_seconds)
            elif index < len(self.chunk_delays_ms) and self.chunk_delays_ms[index] > 0:
                await asyncio.sleep(self.chunk_delays_ms[index] / 1000.0)
            yield chunk
        if self.terminal_stream_fault == "connection_drop":
            raise httpx.RemoteProtocolError("Injected terminal stream connection drop")


class _RecordingAsyncByteStream(httpx.AsyncByteStream):
    """Pass-through asynchronous recording byte stream that yields chunks lazily as consumed,

    records per-chunk arrival delays, and persists to the active Cassette upon clean aclose().
    """

    def __init__(
        self,
        real_response: httpx.Response,
        request: httpx.Request,
        step: int,
        cassette: Cassette,
        request_key: str,
        body_bytes: bytes,
        record_partial_streams: bool = False,
        pii_redactor: PiiRedactor | None = None,
    ) -> None:
        self.real_response = real_response
        self.ndjson = stream_kind(real_response.headers) == "ndjson"
        self.request = request
        self.step = step
        self.cassette = cassette
        self.request_key = request_key
        self.body_bytes = body_bytes
        self.record_partial_streams = record_partial_streams
        self.pii_redactor = pii_redactor
        self.chunks: list[bytes] = []
        self.chunk_delays_ms: list[float] = []
        self._last_chunk_time: float | None = None
        self._had_exception = False
        self._stream_completed = False
        self._finalized = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self._last_chunk_time = time.perf_counter()
        try:
            source = (
                self.real_response.aiter_bytes() if self.ndjson else self.real_response.aiter_raw()
            )
            async for chunk in source:
                now = time.perf_counter()
                delay_ms = (
                    (now - self._last_chunk_time) * 1000.0
                    if self._last_chunk_time is not None
                    else 0.0
                )
                self._last_chunk_time = now
                self.chunks.append(chunk)
                self.chunk_delays_ms.append(round(delay_ms, 2))
                if not self.ndjson and b"data: [DONE]" in chunk:
                    self._stream_completed = True
                yield chunk
            self._stream_completed = True
        except GeneratorExit:
            pass
        except Exception:
            self._had_exception = True
            raise
        finally:
            if (self._stream_completed and not self._had_exception) or self.record_partial_streams:
                self._finalize()

    async def aclose(self) -> None:
        try:
            await self.real_response.aclose()
        finally:
            if (self._stream_completed and not self._had_exception) or self.record_partial_streams:
                self._finalize()

    def __del__(self) -> None:
        if (self._stream_completed and not self._had_exception) or self.record_partial_streams:
            self._finalize()

    def _finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True

        if (
            not (self._stream_completed and not self._had_exception)
            and not self.record_partial_streams
        ):
            return

        cleaned_headers = sanitize_headers(
            normalize_headers(dict(self.request.headers)), pii_redactor=self.pii_redactor
        )
        cleaned_url = sanitize_url(str(self.request.url), pii_redactor=self.pii_redactor)
        cleaned_req_body = sanitize_body(
            normalize_body(self.body_bytes), pii_redactor=self.pii_redactor
        )
        cleaned_resp_body, cleaned_chunks = sanitize_stream(
            self.chunks, ndjson=self.ndjson, pii_redactor=self.pii_redactor
        )

        cleaned_resp_headers = sanitize_headers(
            dict(self.real_response.headers), pii_redactor=self.pii_redactor
        )
        cleaned_resp_headers.pop("content-encoding", None)
        cleaned_resp_headers.pop("content-length", None)

        recorded_req = RecordedRequest(
            method=self.request.method,
            url=cleaned_url,
            headers=cleaned_headers,
            body=cleaned_req_body,
            request_key=self.request_key,
        )

        recorded_resp = RecordedResponse(
            status_code=self.real_response.status_code,
            headers=cleaned_resp_headers,
            body=cleaned_resp_body,
            chunks=cleaned_chunks,
            chunk_delays_ms=self.chunk_delays_ms,
            is_streaming=True,
            terminal_stream_fault="connection_drop"
            if self._had_exception and any(cleaned_chunks)
            else None,
            http_version=self.real_response.extensions.get("http_version", b"HTTP/1.1").decode(
                "ascii", errors="ignore"
            ),
        )

        entry = CassetteEntry(
            step=self.step,
            entry_type="http",
            request=recorded_req,
            response=recorded_resp,
        )
        self.cassette.append(entry)
        self.cassette.save()


class AsyncCassetteTransport(httpx.AsyncBaseTransport):
    """Record or replay asynchronous HTTP traffic, including chunked SSE responses."""

    def __init__(
        self,
        cassette_path: Path | str,
        mode: Literal["record", "replay", "fork"] = "replay",
        fork_step: int | None = None,
        real_transport: httpx.AsyncBaseTransport | None = None,
        chunk_delay_ms: int = 0,
        record_partial_streams: bool = False,
        matching_strategy: MatchingStrategy = "strict",
        cassette: Cassette | None = None,
        pii_redactor: PiiRedactor | None = None,
        semantic_threshold: float = 0.80,
        embedding_fn: Callable[[str], list[float]] | None = None,
        strict_order: bool = False,
    ) -> None:
        if chunk_delay_ms < 0:
            raise ValueError("chunk_delay_ms must be non-negative")

        self.cassette_path, self.cassette_uri = resolve_cassette_ref(cassette_path)
        self.mode = mode
        self.fork_step = fork_step
        self.real_transport = real_transport or httpx.AsyncHTTPTransport()
        self.chunk_delay_ms = chunk_delay_ms
        self.record_partial_streams = record_partial_streams
        self.matching_strategy: MatchingStrategy = matching_strategy
        self.pii_redactor = pii_redactor
        self.semantic_threshold = semantic_threshold
        self.embedding_fn = embedding_fn
        self.strict_order = strict_order
        self._step_lock = threading.Lock()
        self._step_counter = 0
        self._active_recording_streams: list[_RecordingAsyncByteStream] = []

        if cassette is not None:
            self.cassette = cassette
        elif self.mode in ("replay", "fork") and cassette_exists(self.cassette_uri):
            self.cassette = Cassette.load(self.cassette_uri)
            if self.mode == "fork" and self.fork_step is not None:
                self.cassette.truncate_after_step(self.fork_step)
        else:
            self.cassette = Cassette(self.cassette_uri)

    @property
    def current_step(self) -> int:
        """Current step index tracked on this transport instance."""
        with self._step_lock:
            return self._step_counter

    def next_step(self) -> int:
        """Atomically increment and return the next step index."""
        with self._step_lock:
            if self.mode == "replay":
                self._step_counter += 1
            else:
                self._step_counter = self.cassette.next_interaction_step(
                    fork=self.mode == "fork", http_step=self._step_counter + 1
                )
            return self._step_counter

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        current_step = self.next_step()
        body_bytes = await request.aread()
        request_key = compute_request_key(
            request.method, str(request.url), body_bytes, strategy=self.matching_strategy
        )

        # Check whether to replay
        should_replay = self.mode == "replay" or (
            self.mode == "fork" and self.fork_step is not None and current_step <= self.fork_step
        )

        if should_replay:
            if not self.cassette.entries and not cassette_exists(self.cassette_uri):
                raise FileNotFoundError(
                    f"Cassette file not found in replay mode: {self.cassette_uri}"
                )

            match = self.cassette.find_http_match(
                request_key,
                strategy=self.matching_strategy,
                incoming_method=request.method,
                incoming_url=str(request.url),
                incoming_body=body_bytes,
                semantic_threshold=self.semantic_threshold,
                embedding_fn=self.embedding_fn,
                strict_order=self.strict_order,
                pii_redactor=self.pii_redactor,
            )
            if match is None or match.response is None:
                cleaned_url = sanitize_url(str(request.url), pii_redactor=self.pii_redactor)
                raise CassetteError(
                    f"[Async Step {current_step}] No cassette match found in replay mode for "
                    f"{request.method} {cleaned_url} (key: {request_key[:12]}...)"
                )

            if match.response.synthetic_delay_ms:
                delay, will_timeout = replay_delay(request, match.response.synthetic_delay_ms)
                await asyncio.sleep(delay)
                if will_timeout:
                    raise httpx.ReadTimeout(
                        "Injected replay response delay exceeded read timeout", request=request
                    )

            if match.response.is_streaming:
                return httpx.Response(
                    status_code=match.response.status_code,
                    headers=match.response.headers,
                    stream=_AsyncReplayByteStream(
                        [chunk.encode("utf-8") for chunk in match.response.chunks],
                        chunk_delay_ms=self.chunk_delay_ms,
                        chunk_delays_ms=match.response.chunk_delays_ms,
                        terminal_stream_fault=match.response.terminal_stream_fault,
                    ),
                    request=request,
                )

            return httpx.Response(
                status_code=match.response.status_code,
                headers=match.response.headers,
                content=match.response.body_bytes(),
                request=request,
            )

        # LIVE EXECUTION
        real_response = await self.real_transport.handle_async_request(request)

        is_streaming = stream_kind(real_response.headers) is not None

        live_return_headers = dict(real_response.headers)
        live_return_headers.pop("content-encoding", None)
        live_return_headers.pop("content-length", None)

        if is_streaming:
            stream = _RecordingAsyncByteStream(
                real_response=real_response,
                request=request,
                step=current_step,
                cassette=self.cassette,
                request_key=request_key,
                body_bytes=body_bytes,
                record_partial_streams=self.record_partial_streams,
                pii_redactor=self.pii_redactor,
            )
            self._active_recording_streams.append(stream)
            return httpx.Response(
                status_code=real_response.status_code,
                headers=live_return_headers,
                stream=stream,
                request=request,
            )

        response_bytes = await real_response.aread()

        # Sanitize headers, url, and body before writing to disk
        cleaned_headers = sanitize_headers(
            normalize_headers(dict(request.headers)), pii_redactor=self.pii_redactor
        )
        cleaned_url = sanitize_url(str(request.url), pii_redactor=self.pii_redactor)
        cleaned_req_body = sanitize_body(normalize_body(body_bytes), pii_redactor=self.pii_redactor)
        cleaned_resp_body, is_base64 = sanitize_buffered_response(
            response_bytes, pii_redactor=self.pii_redactor
        )

        cleaned_resp_headers = sanitize_headers(
            dict(real_response.headers), pii_redactor=self.pii_redactor
        )
        cleaned_resp_headers.pop("content-encoding", None)
        cleaned_resp_headers.pop("content-length", None)

        recorded_req = RecordedRequest(
            method=request.method,
            url=cleaned_url,
            headers=cleaned_headers,
            body=cleaned_req_body,
            request_key=request_key,
        )

        recorded_resp = RecordedResponse(
            status_code=real_response.status_code,
            headers=cleaned_resp_headers,
            body=cleaned_resp_body,
            chunks=[],
            is_streaming=False,
            is_base64=is_base64,
            http_version=real_response.extensions.get("http_version", b"HTTP/1.1").decode(
                "ascii", errors="ignore"
            ),
        )

        entry = CassetteEntry(
            step=current_step,
            entry_type="http",
            request=recorded_req,
            response=recorded_resp,
        )
        self.cassette.append(entry)
        self.cassette.save()

        return httpx.Response(
            status_code=real_response.status_code,
            headers=live_return_headers,
            content=response_bytes,
            request=request,
        )

    async def aclose(self) -> None:
        for stream in self._active_recording_streams:
            await stream.aclose()
        if hasattr(self.real_transport, "aclose"):
            await self.real_transport.aclose()
