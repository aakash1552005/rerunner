"""Offline regression tests for deterministic synthetic cassette variants."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import cast

import httpx
import pytest
from typer.testing import CliRunner

from rerunner.async_transport import AsyncCassetteTransport
from rerunner.cassette import Cassette, CassetteError
from rerunner.cli import app
from rerunner.fuzz import FaultStrategy, _variant, fuzz_cassette
from rerunner.matcher import compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.transport import CassetteTransport

CHAT = "https://api.openai.com/v1/chat/completions"
RESPONSES = "https://api.openai.com/v1/responses"
ANTHROPIC = "https://api.anthropic.com/v1/messages"
REQUEST = '{"model":"synthetic"}'
CHAT_PAYLOAD = {
    "choices": [
        {
            "message": {
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"key":"synthetic"}'},
                    }
                ]
            }
        }
    ]
}
RESPONSES_PAYLOAD = {
    "output": [{"type": "function_call", "name": "lookup", "arguments": '{"key":"synthetic"}'}]
}


def entry(
    step: int,
    url: str = CHAT,
    payload: dict[str, object] | None = None,
    *,
    streaming: bool = False,
    status: int = 200,
) -> CassetteEntry:
    return CassetteEntry(
        step=step,
        timestamp=float(step),
        request=RecordedRequest(
            method="POST",
            url=url,
            body=REQUEST,
            request_key=compute_request_key("POST", url, REQUEST),
        ),
        response=RecordedResponse(
            status_code=status,
            headers={
                "content-type": "text/event-stream" if streaming else "application/json",
                "content-length": "123",
                "etag": "old",
            },
            body="data: synthetic" if streaming else json.dumps(payload or CHAT_PAYLOAD),
            is_streaming=streaming,
            chunks=["data: synthetic"] if streaming else [],
            chunk_delays_ms=[0] if streaming else [],
        ),
    )


def save(path: Path, *entries: CassetteEntry) -> Path:
    c = Cassette(path)
    c.metadata.created_at = 1.0
    for item in entries:
        c.append_entry(item)
    c.save()
    return path


@pytest.mark.parametrize("provider", [CHAT, RESPONSES, ANTHROPIC])
@pytest.mark.parametrize(
    "strategy,status",
    [
        (FaultStrategy.RATE_LIMIT, 429),
        (FaultStrategy.CONTEXT_SPILL, 400),
    ],
)
def test_provider_errors_replayed_sync(
    tmp_path: Path, provider: str, strategy: FaultStrategy, status: int
) -> None:
    source = save(tmp_path / "source.jsonl", entry(1, provider, streaming=True))
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    dest = tmp_path / "dest.jsonl"
    report = fuzz_cassette(source, dest, strategy=strategy)
    assert report.mutated == report.eligible == 1
    original = Cassette.load(source).entries[0]
    mutated = Cassette.load(dest).entries[0]
    assert original.request == mutated.request
    assert mutated.response is not None
    assert not mutated.response.is_streaming
    assert not mutated.response.chunks
    assert not mutated.response.chunk_delays_ms
    assert "content-length" not in mutated.response.headers
    with httpx.Client(transport=CassetteTransport(dest, mode="replay")) as client:
        response = client.post(provider, content=REQUEST)
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    error = response.json()["error"]
    if provider == ANTHROPIC:
        assert response.json()["type"] == "error"
        assert error["type"] == ("rate_limit_error" if status == 429 else "invalid_request_error")
    else:
        assert error["code"] == (
            "rate_limit_exceeded" if status == 429 else "context_length_exceeded"
        )
        assert error["param"] is None
    assert response.headers.get("retry-after") == ("1" if status == 429 else None)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("url,payload", [(CHAT, CHAT_PAYLOAD), (RESPONSES, RESPONSES_PAYLOAD)])
@pytest.mark.asyncio
async def test_corrupt_json_replayed_async(
    tmp_path: Path, url: str, payload: dict[str, object]
) -> None:
    source = save(tmp_path / "source.jsonl", entry(1, url, payload))
    before = source.read_bytes()
    dest = tmp_path / "dest.jsonl"
    fuzz_cassette(source, dest, strategy=FaultStrategy.CORRUPT_JSON)
    async with httpx.AsyncClient(transport=AsyncCassetteTransport(dest, mode="replay")) as client:
        response = await client.post(url, content=REQUEST)
    assert response.status_code == 200
    output = response.json()
    arguments = (
        output["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
        if url == CHAT
        else output["output"][0]["arguments"]
    )
    assert arguments == '{"key":"synthetic"'
    with pytest.raises(json.JSONDecodeError):
        json.loads(arguments)
    assert "etag" not in response.headers
    assert Cassette.load(dest).entries[0].request == Cassette.load(source).entries[0].request
    assert source.read_bytes() == before


def test_reproducibility_and_preservation(tmp_path: Path) -> None:
    source = save(
        tmp_path / "source.jsonl",
        *[entry(i) for i in range(1, 21)],
        entry(21, "https://example.invalid/v1/chat/completions"),
        entry(22, status=503),
        CassetteEntry(step=23, entry_type="tool", side_effect_name="synthetic", timestamp=23),
    )
    original = Cassette.load(source)
    before = source.read_bytes()
    paths = [tmp_path / f"{i}.jsonl" for i in range(3)]
    reports = [
        fuzz_cassette(source, p, strategy=FaultStrategy.RATE_LIMIT, rate=0.5, seed=seed)
        for p, seed in zip(paths, [42, 42, 99], strict=True)
    ]
    assert reports[0] == reports[1]
    assert reports[0].eligible == 20
    assert 0 < reports[0].mutated < 20
    assert paths[0].read_bytes() == paths[1].read_bytes()
    assert paths[0].read_bytes() != paths[2].read_bytes()
    result = Cassette.load(paths[0])
    assert len(result.entries) == len(original.entries)
    assert result.metadata == original.metadata
    for a, b in zip(original.entries, result.entries, strict=True):
        assert a.request == b.request
        assert a.step == b.step and a.timestamp == b.timestamp
    for a, b in zip(original.entries[20:], result.entries[20:], strict=True):
        assert a.model_dump(exclude={"prev_hash", "entry_hash"}) == b.model_dump(
            exclude={"prev_hash", "entry_hash"}
        )
    assert source.read_bytes() == before


def test_cli_and_refuse_overwrite(tmp_path: Path) -> None:
    source = save(tmp_path / "source.jsonl", entry(1))
    dest = tmp_path / "dest.jsonl"
    args = ["fuzz", str(source), "-o", str(dest), "--strategy", "rate-limit", "--seed", "42"]
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"eligible": 1, "mutated": 1, "total": 1}
    before = dest.read_bytes()
    assert runner.invoke(app, args).exit_code != 0
    assert dest.read_bytes() == before
    assert (
        runner.invoke(
            app, ["fuzz", str(source), "-o", str(source), "--strategy", "rate-limit"]
        ).exit_code
        != 0
    )


@pytest.mark.parametrize("rate", [-1, 1.1, float("nan"), float("inf")])
def test_invalid_rate(tmp_path: Path, rate: float) -> None:
    source = save(tmp_path / "source.jsonl", entry(1))
    dest = tmp_path / "dest.jsonl"
    with pytest.raises(ValueError, match="rate"):
        fuzz_cassette(source, dest, strategy=FaultStrategy.RATE_LIMIT, rate=rate)
    assert not dest.exists()


def test_refuse_tamper_no_eligible(tmp_path: Path) -> None:
    source = save(tmp_path / "source.jsonl", entry(1, streaming=True))
    dest = tmp_path / "dest.jsonl"
    before = source.read_bytes()
    with pytest.raises(ValueError, match="No eligible"):
        fuzz_cassette(source, dest, strategy=FaultStrategy.CORRUPT_JSON)
    assert not dest.exists()
    assert source.read_bytes() == before
    source.write_bytes(before.replace(b"data: synthetic", b"data: altered"))
    with pytest.raises(CassetteError, match="Integrity"):
        fuzz_cassette(source, dest, strategy=FaultStrategy.RATE_LIMIT)
    assert not dest.exists()


def test_rate_zero_preserves_entries(tmp_path: Path) -> None:
    source = save(tmp_path / "source.jsonl", entry(1))
    dest = tmp_path / "dest.jsonl"
    report = fuzz_cassette(source, dest, strategy=FaultStrategy.RATE_LIMIT, rate=0)
    assert report.mutated == 0
    assert Cassette.load(source).entries == Cassette.load(dest).entries


def test_variant_rejects_unhandled_strategy() -> None:
    # Simulate a future strategy that reaches the internal dispatch.
    unknown = cast(FaultStrategy, "future-strategy")
    with pytest.raises(AssertionError, match="future-strategy"):
        _variant(entry(1), unknown)
