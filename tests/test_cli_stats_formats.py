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
