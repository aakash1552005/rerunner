"""Tests for `rerunner filter` and `rerunner split` commands."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import app
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse


runner = CliRunner()


def _make_cassette(path: Path) -> None:
    cassette = Cassette(path)
    for step, (model, status) in enumerate(
        [("gpt-4o", 200), ("claude-3-5-sonnet", 500), ("gpt-4o", 200)],
        start=1,
    ):
        cassette.append(
            CassetteEntry(
                step=step,
                entry_type="http",
                request=RecordedRequest(
                    method="POST",
                    url="https://api.example/v1/chat/completions",
                    body=json.dumps({"model": model}),
                ),
                response=RecordedResponse(
                    status_code=status,
                    body=json.dumps({"model": model, "id": f"resp-{step}"}),
                ),
            )
        )
    cassette.append(CassetteEntry(step=4, entry_type="side_effect", side_effect_name="notify"))
    cassette.save()


def test_filter_by_model_and_status_code(tmp_path: Path) -> None:
    src = tmp_path / "full.jsonl"
    out = tmp_path / "filtered.jsonl"
    _make_cassette(src)

    result = runner.invoke(
        app,
        ["filter", str(src), str(out), "--model", "gpt-4o", "--status-code", "200"],
    )
    assert result.exit_code == 0, result.output

    loaded = Cassette.load(out, verify_integrity=True)
    assert len(loaded.entries) == 2
    assert [e.step for e in loaded.entries] == [1, 2]


def test_split_creates_resigned_shards(tmp_path: Path) -> None:
    src = tmp_path / "full.jsonl"
    shards_dir = tmp_path / "shards"
    _make_cassette(src)

    result = runner.invoke(
        app,
        ["split", str(src), str(shards_dir), "--chunk-size", "2", "--prefix", "shard"],
    )
    assert result.exit_code == 0, result.output

    shard1 = Cassette.load(shards_dir / "shard_001.jsonl", verify_integrity=True)
    shard2 = Cassette.load(shards_dir / "shard_002.jsonl", verify_integrity=True)
    assert len(shard1.entries) == 2
    assert len(shard2.entries) == 2


def test_filter_by_model_ignores_prompt_and_tool_names(tmp_path: Path) -> None:
    src = tmp_path / "mixed.jsonl"
    out = tmp_path / "filtered.jsonl"
    cassette = Cassette(src)
    records = [
        (
            "https://api.openai.com/v1/chat/completions",
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "Hello"}]},
            {"model": "gpt-4o-2024-11-20", "id": "requested-model"},
        ),
        (
            "https://api.anthropic.com/v1/messages",
            {
                "model": "claude-sonnet-4",
                "messages": [{"role": "user", "content": "Compare GPT-4o to Claude"}],
            },
            {"model": "claude-sonnet-4", "id": "prompt-mention"},
        ),
        (
            "https://api.example.com/v1/chat/completions",
            {"model": "local-alias"},
            {"model": "gpt-4o-2024-11-20", "id": "resolved-model"},
        ),
        (
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
            {"contents": [{"parts": [{"text": "Compare GPT-4o to Gemini"}]}]},
            {"modelVersion": "gemini-2.5-flash", "id": "model-in-url"},
        ),
        (
            "https://api.example.com/v1/chat/completions",
            {"messages": [{"role": "user", "content": "Use GPT-4o"}]},
            {"id": "missing-model"},
        ),
    ]
    for step, (url, request_body, response_body) in enumerate(records, start=1):
        cassette.append(
            CassetteEntry(
                step=step,
                entry_type="http",
                request=RecordedRequest(method="POST", url=url, body=json.dumps(request_body)),
                response=RecordedResponse(status_code=200, body=json.dumps(response_body)),
            )
        )
    cassette.append(CassetteEntry(step=6, entry_type="tool", side_effect_name="gpt-4o_lookup"))
    cassette.save()
    original_bytes = src.read_bytes()

    result = runner.invoke(app, ["filter", str(src), str(out), "--model", "GPT-4O"])
    assert result.exit_code == 0, result.output
    filtered = Cassette.load(out, verify_integrity=True)
    assert [
        json.loads(entry.response.body)["id"] for entry in filtered.entries if entry.response
    ] == ["requested-model", "resolved-model"]
    assert [entry.entry_type for entry in filtered.entries] == ["http", "http"]
    assert [entry.step for entry in filtered.entries] == [1, 2]
    assert src.read_bytes() == original_bytes


def test_filter_by_model_preserves_model_names_in_request_url(tmp_path: Path) -> None:
    src = tmp_path / "url-models.jsonl"
    out = tmp_path / "filtered.jsonl"
    cassette = Cassette(src)
    for step, model_name in enumerate(["gemini-2.5-pro", "gemini-2.5-flash"], start=1):
        cassette.append(
            CassetteEntry(
                step=step,
                entry_type="http",
                request=RecordedRequest(
                    method="POST",
                    url=f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                    body='{"contents": [{"parts": [{"text": "Hello"}]}]}',
                ),
                response=RecordedResponse(status_code=200, body='{"candidates": []}'),
            )
        )
    cassette.save()

    result = runner.invoke(app, ["filter", str(src), str(out), "--model", "GEMINI-2.5-FLASH"])
    assert result.exit_code == 0, result.output
    filtered = Cassette.load(out, verify_integrity=True)
    assert len(filtered.entries) == 1
    assert filtered.entries[0].request is not None
    assert "/models/gemini-2.5-flash:" in filtered.entries[0].request.url
