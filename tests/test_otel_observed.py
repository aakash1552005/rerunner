"""Observed tool timings and measured GenAI usage. No providers or collector required."""

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from rerunner import otel
from rerunner.cassette import Cassette
from rerunner.integrity import compute_entry_hash
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.side_effects import (
    record_tool,
    reset_active_cassette,
    set_active_cassette,
    side_effect,
)


def spans(c: Cassette) -> list[dict]:
    return otel.export_to_otlp(c)["resourceSpans"][0]["scopeSpans"][0]["spans"]


def attrs(span: dict) -> dict:
    return {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}


def inference(body: str, url: str = "https://api.openai.com/v1/responses") -> CassetteEntry:
    return CassetteEntry(
        step=1,
        entry_type="http",
        request=RecordedRequest(
            method="POST", url=url, body='{"model":"requested","input":"PRIVATE"}'
        ),
        response=RecordedResponse(status_code=200, body=body),
    )


def test_observed_genai(tmp_path: Path) -> None:
    c = Cassette(tmp_path / "data.jsonl")
    c.append(inference('{"model":"resolved","usage":{"input_tokens":0,"output_tokens":5}}'))
    a = attrs(spans(c)[1])
    assert a["gen_ai.request.model"] == "requested"
    assert a["gen_ai.response.model"] == "resolved"
    assert a["gen_ai.provider.name"] == "openai"
    assert a["gen_ai.usage.input_tokens"] == "0"
    assert a["gen_ai.usage.output_tokens"] == "5"


def test_old_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RERUNNER_HMAC_KEY", raising=False)
    c = Cassette(tmp_path / "data.jsonl")
    e = CassetteEntry(step=1, entry_type="tool", side_effect_name="lookup", timestamp=100.0)
    assert (
        compute_entry_hash(e, "GENESIS")
        == "eaa29bddc9810b4158d2451d6376130e310f396cc20ea7e876a1fd4bd5748fa9"
    )
    assert (
        compute_entry_hash(e, "GENESIS", "fixture")
        == "b1fa9e63a04d7b52f84178438e8220bc4022412497bf0980a6c49e46e60a6e5e"
    )
    c.append(e)
    span = spans(c)[1]
    assert attrs(span)["gen_ai.tool.name"] == "lookup"
    assert attrs(span)["rerunner.timing"] == "unknown"
    assert not otel.export_tool_metrics(c)["resourceMetrics"]


def test_no_synthetic_duration(tmp_path: Path) -> None:
    c = Cassette(tmp_path / "data.jsonl")
    c.append(inference("{}"))
    span = spans(c)[1]
    assert span["startTimeUnixNano"] == span["endTimeUnixNano"]


def test_capture(tmp_path: Path) -> None:
    c = Cassette(tmp_path / "data.jsonl")

    @record_tool
    def look() -> int:
        return 2

    token = set_active_cassette(c, "record")
    try:
        assert look() == 2
    finally:
        reset_active_cassette(token)
    assert Cassette.load(c.path).entries[0].tool_duration_ns is not None


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"input_tokens": None},
        {"input_tokens": -1},
        {"input_tokens": False},
        {"input_tokens": 1.5},
        {"input_tokens": "2"},
        {"input_tokens": 2**63},
        {"input_tokens": 1, "prompt_tokens": 2},
        {"input_tokens": 1, "output_tokens": 2, "total_tokens": 4},
    ],
)
def test_unmeasured(tmp_path: Path, usage: object) -> None:
    c = Cassette(tmp_path / "data.jsonl")
    c.append(inference(json.dumps({"usage": usage})))
    assert not any(k.startswith("gen_ai.usage.") for k in attrs(spans(c)[1]))


@pytest.mark.parametrize("kind", ["response.completed", "response.incomplete"])
def test_sse(tmp_path: Path, kind: str) -> None:
    body = (
        "data: "
        + json.dumps({"type": kind, "response": {"usage": {"input_tokens": 2, "output_tokens": 0}}})
        + "\n\n"
    )
    for text, valid in [(body, True), (body + body, False), (body.strip(), False)]:
        c = Cassette(tmp_path / "data.jsonl")
        entry = inference(text)
        assert entry.response
        entry.response.is_streaming = True
        c.append(entry)
        a = attrs(spans(c)[1])
        assert a.get("gen_ai.usage.output_tokens") == ("0" if valid else None)


def test_separate_cache_and_inclusive_cache(tmp_path: Path) -> None:
    c = Cassette(tmp_path / "data.jsonl")
    c.append(
        inference(
            '{"usage":{"input_tokens":2,"cache_read_input_tokens":3,"cache_creation_input_tokens":1}}',
            "https://api.anthropic.com/v1/messages",
        )
    )
    a = attrs(spans(c)[1])
    assert a["gen_ai.usage.input_tokens"] == "6"
    assert "gen_ai.usage.output_tokens" not in a
    c = Cassette(tmp_path / "other.jsonl")
    c.append(inference('{"usage":{"prompt_tokens":2,"prompt_tokens_details":{"cached_tokens":1}}}'))
    assert attrs(spans(c)[1])["gen_ai.usage.input_tokens"] == "2"


def test_tool_boundaries_and_errors(tmp_path: Path) -> None:
    c = Cassette(tmp_path / "test.jsonl")

    @record_tool
    def search(fail: bool) -> int:
        if fail:
            raise ValueError("PRIVATE")
        return 42

    @side_effect("write")
    def write() -> None:
        pass

    token = set_active_cassette(c, "record")
    try:
        with patch(
            "rerunner.side_effects.perf_counter_ns",
            side_effect=[0, 10_000_000, 0, 10_000_001, 0, 0, 0, 1, 0, 61_000_000_000],
        ):
            search(False)
            search(False)
            search(False)
            with pytest.raises(ValueError, match="PRIVATE"):
                search(True)
            write()
    finally:
        reset_active_cassette(token)
    c = Cassette.load(c.path)
    trace = spans(c)
    assert int(trace[1]["endTimeUnixNano"]) - int(trace[1]["startTimeUnixNano"]) == 10_000_000
    assert trace[4]["status"]["code"] == 2
    assert attrs(trace[4])["error.type"] == "_OTHER"
    assert "PRIVATE" not in str(trace)
    metrics = otel.export_tool_metrics(c)
    hist = metrics["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
    assert hist["name"] == "gen_ai.execute_tool.duration" and hist["unit"] == "s"
    normal, error, other = hist["histogram"]["dataPoints"]
    assert normal["count"] == "3" and normal["bucketCounts"][:2] == ["2", "1"]
    assert normal["sum"] == pytest.approx(0.020000001)
    assert attrs(error)["error.type"] == "_OTHER"
    assert attrs(other)["gen_ai.tool.name"] == "write"
    assert other["bucketCounts"][-1] == "1"
    for point in (normal, error, other):
        assert len(point["bucketCounts"]) == len(point["explicitBounds"]) + 1
        assert sum(map(int, point["bucketCounts"])) == int(point["count"])


@pytest.mark.asyncio
async def test_concurrent_tools(tmp_path: Path) -> None:
    @record_tool
    async def lookup(n: int) -> int:
        await asyncio.sleep(0)
        return n

    async def worker(n: int) -> CassetteEntry:
        c = Cassette(tmp_path / f"{n}.jsonl")
        token = set_active_cassette(c, "record")
        try:
            assert await lookup(n) == n
        finally:
            reset_active_cassette(token)
        return Cassette.load(c.path).entries[0]

    with patch("rerunner.side_effects.perf_counter_ns", side_effect=[100, 200, 300, 600]):
        a, b = await asyncio.gather(worker(1), worker(2))
    assert (a.tool_duration_ns, b.tool_duration_ns) == (200, 400)
    assert (a.side_effect_result, b.side_effect_result) == (1, 2)


def test_http_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RERUNNER_MODE", raising=False)
    c = Cassette(tmp_path / "test.jsonl")
    c.append(
        inference(
            '{"usage":{"input_tokens":1}}', "https://api.openai.com/v1/responses?secret=PRIVATE"
        )
    )
    c.append(
        CassetteEntry(
            step=2,
            entry_type="tool",
            side_effect_name="lookup",
            side_effect_args=["PRIVATE"],
            tool_duration_ns=1,
        )
    )
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.headers["content-type"] == "application/json"
        assert b"PRIVATE" not in request.content
        payload = json.loads(request.content)
        if request.url.path == "/v1/traces":
            span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][1]
            assert span["name"] == "chat requested"
            assert attrs(span)["openai.api.type"] == "responses"
        seen.append((request.url.path, list(payload)))
        return httpx.Response(200, json={})

    with httpx.Client(
        base_url="https://collector.invalid", transport=httpx.MockTransport(handler)
    ) as client:
        token = set_active_cassette(c, "replay")
        try:
            with pytest.raises(RuntimeError):
                otel.send_otlp(c, client=client)
            assert not seen
        finally:
            reset_active_cassette(token)
        otel.send_otlp(c, client=client)
        assert seen == [("/v1/traces", ["resourceSpans"]), ("/v1/metrics", ["resourceMetrics"])]


@pytest.mark.parametrize("status", [200, 503])
def test_failed_export(tmp_path: Path, status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RERUNNER_MODE", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"partialSuccess": {"rejectedSpans": "1"}})

    with (
        httpx.Client(
            base_url="https://collector.invalid", transport=httpx.MockTransport(handler)
        ) as client,
        pytest.raises(RuntimeError if status == 200 else httpx.HTTPStatusError),
    ):
        otel.send_otlp(Cassette(tmp_path / "test.jsonl"), client=client)


@pytest.mark.asyncio
async def test_mcp(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock, Mock

    from rerunner.integrations.mcp import RerunnerMCPClient

    path = tmp_path / "mcp.jsonl"
    real = Mock()
    real.call_tool.return_value = "sync"
    real.a_call_tool = AsyncMock(return_value={"isError": True})
    with (
        RerunnerMCPClient(path, mode="record", real_client=real) as client,
        patch("rerunner.integrations.mcp.perf_counter_ns", side_effect=[0, 5, 20, 50]),
    ):
        client.call_tool("a")
        await client.a_call_tool("b")
    c = Cassette.load(path)
    assert [e.tool_duration_ns for e in c.entries] == [5, 30]
    assert attrs(spans(c)[2])["error.type"] == "_OTHER"
    with (
        RerunnerMCPClient(path, mode="replay") as client,
        patch("rerunner.integrations.mcp.perf_counter_ns", side_effect=AssertionError),
    ):
        assert client.call_tool("a") == "sync"
        assert await client.a_call_tool("b") == {"isError": True}
    mock = tmp_path / "fallback.jsonl"
    with RerunnerMCPClient(mock, mode="record") as client:
        client.call_tool("mock")
    assert Cassette.load(mock).entries[0].tool_duration_ns is None


def test_private_names_and_trace_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RERUNNER_MODE", raising=False)
    c = Cassette(tmp_path / "data.jsonl")
    c.append(inference("{}", "https://api.openai.com/v1/files/PRIVATE"))
    c.append(
        CassetteEntry(step=2, entry_type="tool", side_effect_name="llamaindex:hmac-v1:PRIVATE")
    )
    assert "gen_ai.request.model" not in attrs(spans(c)[1])
    assert "gen_ai.tool.name" not in attrs(spans(c)[2])
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert b"PRIVATE" not in request.content
        seen.append(request.url.path)
        return httpx.Response(200, json={})

    with httpx.Client(
        base_url="https://collector.invalid", transport=httpx.MockTransport(handler)
    ) as client:
        otel.send_otlp(c, client=client)
        monkeypatch.setenv("RERUNNER_MODE", "replay")
        with pytest.raises(RuntimeError):
            otel.send_otlp(c, client=client)
    assert seen == ["/v1/traces"]
