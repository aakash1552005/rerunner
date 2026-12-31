"""Compile a rule-based scenario into an integrity-checked synthetic cassette."""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from rerunner.cassette import Cassette
from rerunner.chaos.policy import Action, ChaosPolicy, Rule
from rerunner.models import CassetteEntry, RecordedResponse
from rerunner.sanitizer import sanitize_body, sanitize_headers


@dataclass(frozen=True)
class ChaosReport:
    """Report selected entries and faults without exposing request contents."""

    total: int
    eligible: int
    mutated: int
    http_errors: int
    stream_drops: int
    delayed: int


def _matches(entry: CassetteEntry, rule: Rule) -> bool:
    return (
        entry.entry_type == "http"
        and entry.request is not None
        and entry.response is not None
        and (rule.match.step is None or entry.step == rule.match.step)
        and (rule.match.url_contains is None or rule.match.url_contains in entry.request.url)
    )


def _stream_prefix(response: RecordedResponse, count: int) -> RecordedResponse | None:
    # Drop must precede the last recorded chunk, and leave a nonempty prefix.
    if (
        not response.is_streaming
        or response.is_base64
        or response.terminal_stream_fault is not None
        or count >= len(response.chunks)
        or not any(response.chunks[:count])
        or not any(
            key.lower() == "content-type"
            and value.split(";", 1)[0].strip().lower() == "text/event-stream"
            for key, value in response.headers.items()
        )
    ):
        return None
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
    chunks = response.chunks[:count]
    return response.model_copy(
        update={
            "headers": headers,
            "chunks": chunks,
            "body": "".join(chunks),
            "chunk_delays_ms": response.chunk_delays_ms[:count],
            "terminal_stream_fault": "connection_drop",
        }
    )


def _fault(response: RecordedResponse, action: Action) -> RecordedResponse | None:
    if action.inject_status is not None:
        headers = {
            "content-type": "application/json",
            **{key.lower(): value for key, value in action.headers.items()},
        }
        body = (
            action.body
            if action.body is not None
            else json.dumps(
                {
                    "error": {
                        "message": f"Injected HTTP {action.inject_status} fault",
                        "type": "synthetic_error",
                    }
                },
                separators=(",", ":"),
            )
        )
        # Scenario-provided headers/body may themselves contain sensitive data.
        return RecordedResponse(
            status_code=action.inject_status,
            headers=sanitize_headers(headers),
            body=sanitize_body(body),
            http_version=response.http_version,
            synthetic_delay_ms=response.synthetic_delay_ms,
        )
    if action.drop_stream_chunk_at is None:
        raise ValueError("Missing stream drop position")
    return _stream_prefix(response, action.drop_stream_chunk_at)


def compile_chaos_cassette(
    source: Path,
    destination: Path,
    *,
    policy: ChaosPolicy,
) -> ChaosReport:
    """Create a reproducible variant; never modify the source or call a provider.

    Each rule draws from a deterministic RNG in original cassette order.
    Later selected actions cannot replace an earlier selected response fault.
    Latency from selected rules is cumulative, capped at one minute per exchange.
    """
    if source.suffix not in {".jsonl", ".json"} or destination.suffix not in {".jsonl", ".json"}:
        raise ValueError("Only local uncompressed .jsonl/.json cassettes are supported")
    if not source.is_file():
        raise FileNotFoundError("Source cassette must be a local file")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Output must not already exist")
    cassette = Cassette.load(source)
    if not cassette.metadata.sanitized:
        raise ValueError("Input must be a sanitized cassette")
    result = Cassette(destination, metadata=cassette.metadata.model_copy(deep=True))
    rng = random.Random(policy.seed)  # nosec B311 -- reproducible simulation, not cryptography
    eligible = mutated = http_errors = stream_drops = delayed = 0
    for original in cassette.entries:
        entry = original.model_copy(deep=True)
        response = entry.response
        if response is None:
            result.append_entry(entry)
            continue
        matched = changed = fault_applied = False
        latency = 0
        # Preserve the original response for eligibility checks, independent of earlier rules.
        for rule in policy.rules:
            if not _matches(original, rule):
                continue
            variant = (
                _fault(response, rule.action)
                if rule.action is not None and not fault_applied
                else None
            )
            if variant is None and rule.latency is None:
                continue
            matched = True
            if rng.random() >= rule.probability:
                continue
            if variant is not None:
                response = variant
                fault_applied = changed = True
                if rule.action is not None and rule.action.inject_status is not None:
                    http_errors += 1
                else:
                    stream_drops += 1
            if rule.latency is not None:
                latency += rng.randint(rule.latency.min_ms, rule.latency.max_ms)
        if latency:
            delay = min(60_000, (response.synthetic_delay_ms or 0) + latency)
            response = response.model_copy(update={"synthetic_delay_ms": delay})
            delayed += 1
            changed = True
        eligible += int(matched)
        mutated += int(changed)
        entry.response = response
        result.append_entry(entry)
    if not eligible:
        raise ValueError("No eligible HTTP responses for this scenario")
    # Same verified, no-overwrite publication contract as fuzz.
    with TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / "variant.jsonl"
        result.save(staged)
        Cassette.load(staged)
        os.link(staged, destination)
    return ChaosReport(len(result.entries), eligible, mutated, http_errors, stream_drops, delayed)
