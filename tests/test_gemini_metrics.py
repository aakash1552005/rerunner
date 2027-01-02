"""Regression coverage for recorded Gemini usage and model endpoint parity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cassette_ops import decode_usage_response, extract_detailed_tokens_from_body
from rerunner.cli import app
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.otel import export_to_otlp

URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
USAGE = {
    "promptTokenCount": 10,
    "cachedContentTokenCount": 4,
    "toolUsePromptTokenCount": 1,
    "candidatesTokenCount": 3,
    "thoughtsTokenCount": 2,
    "totalTokenCount": 16,
}
MODEL = "gemini-2.5-flash"
EXPECTED = {
    "prompt": 11,
    "completion": 5,
    "total": 16,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 4,
    "reasoning": 2,
}


def _sse(*events: dict) -> str:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events)


def _complete() -> str:
    return _sse(
        {
            "modelVersion": MODEL,
            "candidates": [{"index": 0}],
            "usageMetadata": {"totalTokenCount": 10},
        },
        {"candidates": [{"index": 0, "finishReason": "STOP"}]},
        {"usageMetadata": USAGE},
    )


@pytest.mark.parametrize(
    "body", [json.dumps({"modelVersion": MODEL, "usageMetadata": USAGE}), _complete()]
)
def test_gemini_usage_counts(body: str) -> None:
    assert extract_detailed_tokens_from_body(body) == EXPECTED


def test_gemini_complete_sse_without_done() -> None:
    data = decode_usage_response(_complete())
    assert data["modelVersion"] == MODEL
    assert data["usageMetadata"] == USAGE


def _entry(step: int, url: str, body: str, status: int = 200, **kwargs) -> CassetteEntry:
    return CassetteEntry(
        step=step,
        request=RecordedRequest(method="POST", url=url),
        response=RecordedResponse(status_code=status, body=body, **kwargs),
    )


def test_stats_cost_model_call_parity_and_otel(tmp_path: Path) -> None:
    path = tmp_path / "usage.jsonl"
    cassette = Cassette(path)
    cassette.append(_entry(1, URL, _complete(), chunk_delays_ms=[20, 30]))
    cassette.append(_entry(2, URL, '{"error": {"code": 429}}', status=429))
    cassette.save()
    runner = CliRunner()
    result = runner.invoke(app, ["stats", str(path), "--json"])
    assert result.exit_code == 0, result.output
    stats = json.loads(result.output)
    result = runner.invoke(app, ["cost", str(path), "--json"])
    assert result.exit_code == 0, result.output
    cost = json.loads(result.output)
    assert stats["total_tokens"] == cost["total_tokens"] == 16
    assert stats["prompt_tokens"] == cost["prompt_tokens"] == 11
    assert stats["completion_tokens"] == cost["completion_tokens"] == 5
    assert cost["by_model"][MODEL]["calls"] == stats["models"][0]["calls"] == 2
    assert stats["estimated_time_saved_seconds"] == cost["estimated_latency_saved_seconds"] == 1.85
    assert stats["latency_ms"] == {"p50": 50.0, "p95": 50.0, "samples": 1}
    assert cost["by_model"][MODEL]["estimated_cost_usd"] == stats["models"][0]["estimated_cost_usd"]
    spans = export_to_otlp(cassette)["resourceSpans"][0]["scopeSpans"][0]["spans"]
    attrs = [{a["key"]: a["value"] for a in span["attributes"]} for span in spans]
    measured = next(a for a in attrs if "gen_ai.usage.input_tokens" in a)
    assert measured["gen_ai.usage.input_tokens"] == {"intValue": "11"}
    assert measured["gen_ai.usage.output_tokens"] == {"intValue": "5"}
    assert measured["gen_ai.request.model"] == {"stringValue": MODEL}
    assert len([a for a in attrs if "gen_ai.usage.input_tokens" in a]) == 1


@pytest.mark.parametrize(
    "body",
    [
        _sse({"modelVersion": MODEL, "candidates": [{"index": 0}], "usageMetadata": USAGE}),
        _sse({"usageMetadata": USAGE}),
        _sse(
            {"candidates": [{"index": 0, "finishReason": "STOP"}, {"index": 1}]},
            {"usageMetadata": USAGE},
        ),
        _sse({"candidates": [{"finishReason": "UNKNOWN_REASON"}], "usageMetadata": USAGE}),
        _sse(
            {"candidates": [{"finishReason": "STOP"}], "usageMetadata": USAGE},
            {"error": {"code": 500}},
        ),
        _sse(
            {"candidates": [{"finishReason": "STOP"}], "usageMetadata": USAGE},
            {"candidates": [{"index": 0}]},
        ),
        _complete().rstrip("\n"),
        _sse(
            {
                "candidates": [{"finishReason": "STOP"}],
                "usageMetadata": {**USAGE, "cachedContentTokenCount": 11},
            }
        ),
        _sse(
            {
                "candidates": [{"finishReason": "STOP"}],
                "usageMetadata": {**USAGE, "thoughtsTokenCount": True},
            }
        ),
    ],
)
def test_incomplete_or_invalid_gemini_sse_has_no_usage(body: str) -> None:
    with pytest.raises(ValueError):
        decode_usage_response(body)
    assert not any(extract_detailed_tokens_from_body(body).values())


def test_multiple_candidates_and_terminal_usage_same_event() -> None:
    body = _sse(
        {"candidates": [{"index": 0}, {"index": 1}], "usageMetadata": {"totalTokenCount": 8}},
        {"candidates": [{"index": 0, "finishReason": "STOP"}]},
        {"candidates": [{"index": 1, "finishReason": "MAX_TOKENS"}], "usageMetadata": USAGE},
    )
    assert extract_detailed_tokens_from_body(body) == EXPECTED


@pytest.mark.parametrize(
    "url,expected",
    [
        (URL, MODEL),
        (
            "https://bedrock-runtime.us-east-1.amazonaws.com/model/anthropic.claude-v3:0/invoke",
            "anthropic.claude-v3:0",
        ),
        ("https://example.invalid/v1beta/models/gemini-2.5-flash:generateContent", None),
        (
            "https://generativelanguage.googleapis.com.example.invalid/v1/models/gemini-2.5-flash:generateContent",
            None,
        ),
        ("https://generativelanguage.googleapis.com/v1/models/private/path:generateContent", None),
        (
            "https://generativelanguage.googleapis.com/v1/models/private%2Fpath:generateContent",
            None,
        ),
        ("https://generativelanguage.googleapis.com/v1/models/gemini-2.5-flash:unknown", None),
    ],
)
def test_model_fallback_only_allowed_route(url: str, expected: str | None) -> None:
    from rerunner.cassette_ops import extract_model_from_bodies

    assert extract_model_from_bodies("", '{"error":{}}', url, "POST") == expected


@pytest.mark.parametrize(
    "url,body,status,fault,expect_usage",
    [
        (URL, _complete(), 200, None, True),
        (URL, _complete(), 429, None, False),
        (URL, _complete(), 200, "connection_drop", False),
        (URL, _sse({"candidates": [{"index": 0}], "usageMetadata": USAGE}), 200, None, False),
        (
            "https://generativelanguage.googleapis.com/v1/models/gemini:unknown",
            _complete(),
            200,
            None,
            False,
        ),
        (
            "https://api.groq.com/openai/v1/chat/completions",
            '{"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}',
            200,
            None,
            True,
        ),
        (
            "https://openrouter.ai/api/v1/chat/completions",
            '{"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}',
            200,
            None,
            True,
        ),
        (
            "https://openrouter.ai.example.invalid/api/v1/chat/completions",
            '{"usage":{"prompt_tokens":2,"completion_tokens":1}}',
            200,
            None,
            False,
        ),
    ],
)
def test_otel_known_routes_and_missing_usage(url, body, status, fault, expect_usage, tmp_path):
    cassette = Cassette(tmp_path / "usage.jsonl")
    kwargs = (
        {"terminal_stream_fault": fault, "is_streaming": True, "chunks": [body]} if fault else {}
    )
    cassette.append(_entry(1, url, body, status, **kwargs))
    spans = export_to_otlp(cassette)["resourceSpans"][0]["scopeSpans"][0]["spans"]
    attrs = {a["key"] for span in spans for a in span["attributes"]}
    assert ("gen_ai.usage.input_tokens" in attrs) is expect_usage
    assert ("gen_ai.usage.output_tokens" in attrs) is expect_usage


@pytest.mark.parametrize(
    "body",
    [
        _sse(
            {
                "candidates": [{"index": 0}],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 10,
                    "totalTokenCount": 20,
                },
            },
            {
                "candidates": [{"index": 0, "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 1,
                    "totalTokenCount": 11,
                },
            },
        ),
        _sse(
            {"candidates": [{"finishReason": "STOP"}], "usageMetadata": USAGE},
            {"usageMetadata": {}},
        ),
        _sse(
            {
                "candidates": [{"index": 0}],
                "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 10},
            },
            {
                "candidates": [{"index": 0, "finishReason": "STOP"}],
                "usageMetadata": {"candidatesTokenCount": 5, "totalTokenCount": 16},
            },
        ),
        _sse({"candidates": [{"finishReason": "STOP"}], "usageMetadata": {}}),
        _sse({"candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 10}}),
    ],
)
def test_gemini_cumulative_usage_cannot_decrease_or_erase_evidence(body: str) -> None:
    with pytest.raises(ValueError):
        decode_usage_response(body)
    assert not any(extract_detailed_tokens_from_body(body).values())


def test_get_error_never_infers_model_from_endpoint(tmp_path: Path) -> None:
    path = tmp_path / "usage.jsonl"
    cassette = Cassette(path)
    cassette.append(
        CassetteEntry(
            step=1,
            request=RecordedRequest(method="GET", url=URL),
            response=RecordedResponse(status_code=404, body='{"error":{"code":404}}'),
        )
    )
    cassette.save()
    runner = CliRunner()
    for command in ("stats", "cost"):
        result = runner.invoke(app, [command, str(path), "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        if command == "stats":
            assert [row["model"] for row in data["models"]] == ["unknown"]
        else:
            assert set(data["by_model"]) == {"unknown"}
