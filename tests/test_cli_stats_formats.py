"""The `stats --format` contract: one table, one JSON document, or a CSV row per model."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import app
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse

runner = CliRunner(env={"COLUMNS": "200"})


def _http(
    step: int, model: str, prompt: int, completion: int, delays: list[float]
) -> CassetteEntry:
    body = json.dumps(
        {
            "model": model,
            "usage": {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": prompt + completion,
            },
        }
    )
    return CassetteEntry(
        step=step,
        entry_type="http",
        request=RecordedRequest(
            method="POST",
            url="https://api.example/v1/chat/completions",
            body=json.dumps({"model": model}),
        ),
        response=RecordedResponse(status_code=200, body=body, chunk_delays_ms=delays),
    )


def _cassette(tmp_path: Path) -> Path:
    path = tmp_path / "usage.jsonl"
    cassette = Cassette(path)
    cassette.append(_http(1, "gpt-4o", 100, 50, [100.0, 300.0]))
    cassette.append(_http(2, "gpt-4o", 200, 100, [600.0]))
    cassette.append(_http(3, "claude-sonnet-5", 1000, 500, [1000.0, 1000.0]))
    cassette.append(CassetteEntry(step=4, entry_type="side_effect", side_effect_name="send_email"))
    cassette.save()
    return path


def test_stats_json_is_one_document_with_usage(tmp_path: Path) -> None:
    result = runner.invoke(app, ["stats", str(_cassette(tmp_path)), "--format", "json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["calls"] == 3
    assert data["prompt_tokens"] == 1300
    assert data["completion_tokens"] == 650
    assert data["total_tokens"] == 1950
    assert data["estimated_cost_usd"] > 0
    assert data["latency_ms"]["p50"] == 600.0
    assert data["latency_ms"]["p95"] == 2000.0
    assert data["latency_ms"]["samples"] == 3
    assert {m["model"] for m in data["models"]} == {"gpt-4o", "claude-sonnet-5"}
    gpt = next(m for m in data["models"] if m["model"] == "gpt-4o")
    assert gpt["calls"] == 2
    assert gpt["prompt_tokens"] == 300
    assert gpt["p50_ms"] == 400.0  # nearest rank over 400 ms and 600 ms
    # The old --json keys stay: this is an extension, not a rename.
    assert data["total_steps"] == 4
    assert data["estimated_tokens_saved"] >= 1


def test_stats_csv_has_a_row_per_model_and_a_total(tmp_path: Path) -> None:
    result = runner.invoke(app, ["stats", str(_cassette(tmp_path)), "--format", "csv"])
    assert result.exit_code == 0, result.output
    rows = list(csv.DictReader(io.StringIO(result.output)))
    assert [r["model"] for r in rows] == ["gpt-4o", "claude-sonnet-5", "TOTAL"]
    total = rows[-1]
    assert total["calls"] == "3"
    assert total["prompt_tokens"] == "1300"
    assert total["completion_tokens"] == "650"
    assert total["p50_ms"] == "600.0"
    assert total["p95_ms"] == "2000.0"
    assert float(total["estimated_cost_usd"]) > 0


def test_stats_table_is_the_default_and_names_the_models(tmp_path: Path) -> None:
    result = runner.invoke(app, ["stats", str(_cassette(tmp_path))])
    assert result.exit_code == 0, result.output
    assert "gpt-4o" in result.output
    assert "claude-sonnet-5" in result.output
    assert "p50" in result.output.lower()
    assert "p95" in result.output.lower()


def test_stats_json_flag_still_works(tmp_path: Path) -> None:
    result = runner.invoke(app, ["stats", str(_cassette(tmp_path)), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["estimated_tokens_saved"] >= 1


def test_stats_rejects_an_unknown_format(tmp_path: Path) -> None:
    result = runner.invoke(app, ["stats", str(_cassette(tmp_path)), "--format", "yaml"])
    assert result.exit_code == 2


def test_stats_recurses_over_compressed_and_plain_recordings(tmp_path: Path) -> None:
    import gzip

    import pytest

    zstd = pytest.importorskip("zstandard")
    first = _cassette(tmp_path)
    sub = tmp_path / "nested"
    sub.mkdir()
    raw = first.read_bytes().replace(b"api.example", b"api.openai.com")
    (sub / "copy.jsonl.gz").write_bytes(gzip.compress(raw))
    (sub / "other.zst").write_bytes(zstd.ZstdCompressor(write_content_size=False).compress(raw))
    (sub / "notes.txt").write_text("unrelated file")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = runner.invoke(app, ["stats", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["cassettes"] == 3
    assert data["total_steps"] == 12 and data["side_effect_steps"] == 3
    assert data["http_steps"] == 9 and data["status_codes"] == {"200": 9}
    assert data["total_tokens"] == 5850
    assert data["latency_ms"] == {"p50": 600, "p95": 2000, "samples": 9}
    storage = data["storage"]
    disk = sum(len(b) for p, b in before.items() if p.suffix != ".txt")
    size = len(before[first]) + 2 * len(raw)
    assert storage["on_disk_bytes"] == disk
    assert storage["uncompressed_bytes"] == size
    assert storage["compression_ratio"] == pytest.approx(size / disk, abs=1e-4)
    by_provider = {(r["provider"], r["model"]): r for r in data["provider_models"]}
    assert by_provider["openai", "gpt-4o"]["calls"] == 4
    assert by_provider["openai", "gpt-4o"]["total_tokens"] == 900
    assert by_provider["openai", "gpt-4o"]["estimated_cost_usd"] > 0
    assert by_provider["unknown", "gpt-4o"]["calls"] == 2
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_stats_reports_recorded_failures_and_mcp(tmp_path: Path) -> None:
    path = tmp_path / "mixed.jsonl"
    cassette = Cassette(path)
    for step, status in enumerate([200, 429, 503, 408, 504], start=1):
        entry = _http(step, "gpt-4o", 0, 0, [])
        entry.response = RecordedResponse(status_code=status)
        if status == 408:
            entry.side_effect_exception = "TimeoutError"
        cassette.append(entry)
    stream = _http(6, "gpt-4o", 0, 0, [])
    stream.response = RecordedResponse(
        status_code=200,
        is_streaming=True,
        chunks=["partial"],
        terminal_stream_fault="connection_drop",
    )
    cassette.append(stream)
    cassette.append(CassetteEntry(step=7, entry_type="tool", side_effect_name="mcp:lookup"))
    cassette.append(
        CassetteEntry(
            step=8,
            entry_type="tool",
            side_effect_name="local",
            side_effect_exception="TimeoutError: timed out",
        )
    )
    cassette.save()
    result = runner.invoke(app, ["stats", str(path), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["cassettes"] == 1 and data["tool_steps"] == 2 and data["mcp_steps"] == 1
    assert data["status_codes"] == {"200": 2, "429": 1, "503": 1, "408": 1, "504": 1}
    assert data["status_groups"] == {"2xx": 2, "429": 1, "5xx": 2}
    assert data["timeouts"] == 3 and data["stream_aborts"] == 1
    assert data["storage"]["compression_ratio"] == 1
    table = runner.invoke(app, ["stats", str(path)])
    assert table.exit_code == 0 and "429" in table.output and "MCP" in table.output


def test_stats_rejects_empty_and_corrupt_directories_without_partial_json(tmp_path: Path) -> None:
    assert runner.invoke(app, ["stats", str(tmp_path), "--json"]).exit_code == 1
    _cassette(tmp_path)
    (tmp_path / "broken.jsonl").write_text(
        '{"format_version":"1.1.0"}\n{"step":"private payload"}\n'
    )
    result = runner.invoke(app, ["stats", str(tmp_path), "--json"])
    assert result.exit_code == 1
    assert "broken.jsonl" in result.output and "private payload" not in result.output
    assert not result.stdout


def test_stats_accumulates_small_provider_costs_before_rounding(tmp_path: Path) -> None:
    path = tmp_path / "small.jsonl"
    cassette = Cassette(path)
    for step in range(1, 11):
        cassette.append(_http(step, "gpt-4o-mini", 2, 0, []))
    cassette.save()
    result = runner.invoke(app, ["stats", str(path), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["provider_models"][0]["estimated_cost_usd"] == data["estimated_cost_usd"] > 0


def test_stats_counts_only_complete_unambiguous_chat_stream_usage(tmp_path: Path) -> None:
    path = tmp_path / "chat.jsonl"
    cassette = Cassette(path)
    chunk = {"object": "chat.completion.chunk", "model": "mistral-large-latest"}
    start = f"data: {json.dumps({**chunk, 'usage': None})}\r\n\r\n"
    usage = {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}
    final = f"data: {json.dumps({**chunk, 'usage': usage})}\n\n"
    done = "data: [DONE]\n\n"
    error = 'data: {"error": {"message": "failed"}}\n\n'
    for step, tail in enumerate(
        (final + done, final, final * 2 + done, final + done + final, error + final + done),
        start=1,
    ):
        entry = _http(step, "mistral-large-latest", 0, 0, [])
        assert entry.request is not None
        entry.request.url = "https://api.mistral.ai/v1/chat/completions"
        entry.response = RecordedResponse(status_code=200, is_streaming=True, body=start + tail)
        cassette.append(entry)
    cassette.save()

    for target in (path, tmp_path):
        result = runner.invoke(app, ["stats", str(target), "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["prompt_tokens"] == 120
        assert data["completion_tokens"] == 30
        assert data["total_tokens"] == 150
        assert data["provider_models"][0]["provider"] == "mistral"
        assert data["provider_models"][0]["total_tokens"] == 150


def test_stats_prices_prompt_cache_writes_and_hits(tmp_path: Path) -> None:
    path = tmp_path / "cached.jsonl"
    cassette = Cassette(path)
    model = "claude-3-5-sonnet"
    for step, usage in enumerate(
        (
            {"input_tokens": 100, "output_tokens": 20, "cache_creation_input_tokens": 1000},
            {"cache_read_input_tokens": 2000},
        ),
        start=1,
    ):
        entry = _http(step, model, 0, 0, [])
        assert entry.request is not None and entry.response is not None
        entry.request.url = "https://api.anthropic.com/v1/messages"
        entry.response.body = json.dumps({"model": model, "usage": usage})
        cassette.append(entry)
    cassette.save()

    result = runner.invoke(app, ["stats", str(path), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    # Per million tokens: $3 input, $15 output, $3.75 cache write, $0.30 cache read.
    expected = (100 * 3 + 20 * 15 + 1000 * 3.75 + 2000 * 0.30) / 1_000_000
    assert data["total_tokens"] == 3120
    assert data["estimated_cost_usd"] == expected
    assert data["provider_models"][0]["estimated_cost_usd"] == expected
    assert data["models"][0]["estimated_cost_usd"] == expected
