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
