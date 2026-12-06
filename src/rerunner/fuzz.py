"""Non-destructive, deterministic synthetic cassette mutations."""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import assert_never
from urllib.parse import urlsplit

from rerunner.cassette import Cassette
from rerunner.models import CassetteEntry, RecordedResponse


class FaultStrategy(StrEnum):
    """Faults requested by the cassette fuzzing CLI."""

    RATE_LIMIT = "rate-limit"
    CORRUPT_JSON = "corrupt-json"
    CONTEXT_SPILL = "context-spill"
    STREAM_ABORT = "stream-abort"


@dataclass(frozen=True)
class FuzzReport:
    """Counts of eligible and actually mutated HTTP entries."""

    eligible: int
    mutated: int
    total: int


def _provider(entry: CassetteEntry) -> str | None:
    if entry.request is None or entry.request.method.upper() != "POST":
        return None
    url = urlsplit(entry.request.url)
    if url.scheme != "https" or url.username or url.password:
        return None
    if url.hostname == "api.openai.com":
        if url.path == "/v1/chat/completions":
            return "openai-chat"
        if url.path == "/v1/responses":
            return "openai-responses"
    if url.hostname == "api.anthropic.com" and url.path == "/v1/messages":
        return "anthropic"
    return None


def _error(response: RecordedResponse, provider: str, rate_limit: bool) -> RecordedResponse:
    status = 429 if rate_limit else 400
    message = (
        "Rate limit exceeded. Please retry." if rate_limit else "Maximum context length exceeded."
    )
    if provider == "anthropic":
        payload = {
            "type": "error",
            "error": {
                "type": "rate_limit_error" if rate_limit else "invalid_request_error",
                "message": message,
            },
        }
    else:
        payload = {
            "error": {
                "type": "requests" if rate_limit else "invalid_request_error",
                "message": message,
                "param": None,
                "code": "rate_limit_exceeded" if rate_limit else "context_length_exceeded",
            },
        }
    headers = {"content-type": "application/json"}
    if rate_limit:
        headers["retry-after"] = "1"
    return RecordedResponse(
        status_code=status,
        headers=headers,
        body=json.dumps(payload, separators=(",", ":"), ensure_ascii=True),
        http_version=response.http_version,
    )


def _corrupt_arguments(response: RecordedResponse, provider: str) -> RecordedResponse | None:
    """Corrupt one complete string-encoded tool argument, not the outer JSON envelope."""
    if response.is_streaming or response.is_base64 or provider == "anthropic":
        return None
    try:
        payload = json.loads(response.body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    candidates = []
    if provider == "openai-chat":
        choices = payload.get("choices")
        if not isinstance(choices, list):
            return None
        for choice in choices:
            message = choice.get("message") if isinstance(choice, dict) else None
            calls = message.get("tool_calls") if isinstance(message, dict) else None
            if isinstance(calls, list):
                for call in calls:
                    if isinstance(call, dict) and call.get("type") == "function":
                        function = call.get("function")
                        if isinstance(function, dict):
                            candidates.append(function)
    elif provider == "openai-responses":
        output = payload.get("output")
        if not isinstance(output, list):
            return None
        candidates = [
            item
            for item in output
            if isinstance(item, dict) and item.get("type") == "function_call"
        ]
    for candidate in candidates:
        arguments = candidate.get("arguments")
        if not isinstance(arguments, str):
            continue
        try:
            if not isinstance(json.loads(arguments), dict):
                continue
        except (ValueError, RecursionError):
            continue
        # A JSON object ends in a closing brace; removing it guarantees malformed JSON.
        candidate["arguments"] = arguments.rstrip()[:-1]
        headers = {
            key: value
            for key, value in response.headers.items()
            if key.lower()
            not in {
                "content-length",
                "content-encoding",
                "transfer-encoding",
                "etag",
                "content-md5",
                "digest",
                "content-digest",
                "repr-digest",
            }
        }
        return response.model_copy(
            update={
                "body": json.dumps(payload, separators=(",", ":"), ensure_ascii=True),
                "headers": headers,
            }
        )
    return None


def _abort_stream(response: RecordedResponse) -> RecordedResponse | None:
    """Retain a deterministic nonempty prefix and explicitly fail at its end."""
    media_type = next(
        (
            v.partition(";")[0].strip().lower()
            for k, v in response.headers.items()
            if k.lower() == "content-type"
        ),
        "",
    )
    if (
        not response.is_streaming
        or response.is_base64
        or response.terminal_stream_fault is not None
        or media_type != "text/event-stream"
    ):
        return None
    # Cut on a Unicode character boundary, retaining original chunk timing.
    remaining = sum(len(chunk) for chunk in response.chunks) // 2
    if remaining == 0:
        return None
    chunks = []
    for chunk in response.chunks:
        if remaining == 0:
            break
        prefix = chunk[:remaining]
        chunks.append(prefix)
        remaining -= len(prefix)
    headers = {
        key: value
        for key, value in response.headers.items()
        if key.lower()
        not in {
            "content-length",
            "content-encoding",
            "transfer-encoding",
            "etag",
            "content-md5",
            "digest",
            "content-digest",
            "repr-digest",
        }
    }
    return RecordedResponse(
        status_code=response.status_code,
        headers=headers,
        body="".join(chunks),
        chunks=chunks,
        chunk_delays_ms=response.chunk_delays_ms[: len(chunks)],
        is_streaming=True,
        http_version=response.http_version,
        terminal_stream_fault="connection_drop",
    )


def _variant(entry: CassetteEntry, strategy: FaultStrategy) -> RecordedResponse | None:
    response = entry.response
    if entry.entry_type != "http" or response is None or not 200 <= response.status_code < 300:
        return None
    provider = _provider(entry)
    if provider is None:
        return None
    match strategy:
        case FaultStrategy.CORRUPT_JSON:
            return _corrupt_arguments(response, provider)
        case FaultStrategy.STREAM_ABORT:
            return _abort_stream(response)
        case FaultStrategy.RATE_LIMIT:
            return _error(response, provider, True)
        case FaultStrategy.CONTEXT_SPILL:
            return _error(response, provider, False)
        case _:
            assert_never(strategy)


def fuzz_cassette(
    source: Path,
    destination: Path,
    *,
    strategy: FaultStrategy,
    rate: float = 1.0,
    seed: int = 42,
) -> FuzzReport:
    """Write a new local JSONL cassette, preserving requests and re-chaining entries.

    Unsupported responses are skipped; a strategy with no eligible entries fails.
    Stream aborts retain a deterministic prefix and encode a terminal connection
    drop for the HTTPX and HTTP proxy replay transports.
    """
    if strategy not in tuple(FaultStrategy):
        raise ValueError("Unsupported fault strategy")
    if not isfinite(rate) or not 0 <= rate <= 1:
        raise ValueError("rate must be finite and between 0 and 1")
    if source.suffix not in {".jsonl", ".json"} or destination.suffix not in {".jsonl", ".json"}:
        raise ValueError("Only local uncompressed .jsonl/.json cassettes are supported")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Output must not already exist")
    cassette = Cassette.load(source)
    if not cassette.metadata.sanitized:
        raise ValueError("Input must be a sanitized cassette")
    result = Cassette(destination, metadata=cassette.metadata.model_copy(deep=True))
    rng = random.Random(seed)  # nosec B311 -- reproducible test selection, not cryptography
    eligible = mutated = 0
    for original in cassette.entries:
        entry = original.model_copy(deep=True)
        variant = _variant(entry, strategy)
        if variant is not None:
            eligible += 1
            if rng.random() < rate:
                entry.response = variant
                mutated += 1
        result.append_entry(entry)
    if not eligible:
        raise ValueError("No eligible HTTP responses for this strategy")
    # Serialize using the existing cassette writer. Publish the new file without
    # overwriting even if another process creates the destination concurrently.
    with TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / "variant.jsonl"
        result.save(staged)
        Cassette.load(staged)
        os.link(staged, destination)
    return FuzzReport(eligible=eligible, mutated=mutated, total=len(result.entries))
