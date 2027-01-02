"""SQLite metrics export round-trip and non-destructive behavior."""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import app
from rerunner.metrics_exporter import export_cassette_metrics
from rerunner.models import CassetteEntry, CassetteMetadata, RecordedRequest, RecordedResponse
from rerunner.reports import collect_stats

MARKER = "PRIVATE_STRING_NOT_FOR_EXPORT"


def _http(step: int, body: str, delays: list[float], code: int = 200) -> CassetteEntry:
    return CassetteEntry(
        step=step,
        request=RecordedRequest(
            method="POST",
            url=f"https://example.invalid/{MARKER}",
            headers={"Authorization": MARKER},
            body=MARKER,
        ),
        response=RecordedResponse(status_code=code, body=body, chunk_delays_ms=delays),
    )


def _fixture(path: Path) -> Path:
    cassette = Cassette(path, metadata=CassetteMetadata(agent_id=MARKER, created_at=1234))
    cassette.append(
        _http(
            1,
            json.dumps(
                {
                    "model": MARKER,
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cache_creation_input_tokens": 3,
                        "cache_read_input_tokens": 2,
                        "output_tokens_details": {"reasoning_tokens": 1},
                    },
                }
            ),
            [10, 30],
        )
    )
    terminal = {
        "type": "response.completed",
        "response": {"usage": {"input_tokens": 6, "output_tokens": 4, "total_tokens": 10}},
    }
    cassette.append(_http(1, f"data: {json.dumps(terminal)}\n\n", [100]))
    cassette.append(_http(2, MARKER, [], code=504))
    cassette.append(
        CassetteEntry(step=3, entry_type="http", response=RecordedResponse(status_code=429))
    )
    cassette.append(
        CassetteEntry(
            step=4,
            entry_type="tool",
            side_effect_name=MARKER,
            tool_duration_ns=0,
            side_effect_result=MARKER,
        )
    )
    cassette.append(
        CassetteEntry(
            step=5,
            entry_type="side_effect",
            side_effect_name=MARKER,
            tool_duration_ns=1000,
            side_effect_exception=MARKER,
        )
    )
    cassette.append(CassetteEntry(step=6, entry_type="tool", side_effect_name=MARKER))
    cassette.save()
    return path


@pytest.mark.parametrize("extension", [".jsonl", ".json", ".jsonl.gz", ".zst"])
def test_reopen_and_query_parity(tmp_path: Path, extension: str) -> None:
    source = _fixture(tmp_path / f"recording{extension}")
    before = source.read_bytes()
    mtime = source.stat().st_mtime_ns
    expected = collect_stats(source)
    database = tmp_path / "metrics.sqlite3"
    result = CliRunner().invoke(app, ["export-metrics", str(source), "-o", str(database)])
    assert result.exit_code == 0, result.output
    assert source.read_bytes() == before
    assert source.stat().st_mtime_ns == mtime
    assert MARKER.encode() not in database.read_bytes()
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT * FROM session").fetchall() == [(1, 1, 1234, 1)]
        count, calls, prompt, completion, total = db.execute(
            "SELECT COUNT(*), SUM(http_call), SUM(prompt_tokens), SUM(completion_tokens), "
            "SUM(total_tokens) FROM steps"
        ).fetchone()
        assert (count, calls, prompt, completion, total) == (
            expected["total_steps"],
            expected["calls"],
            expected["prompt_tokens"],
            expected["completion_tokens"],
            expected["total_tokens"],
        )
        assert db.execute("SELECT step FROM steps ORDER BY ordinal").fetchall() == [
            (1,),
            (1,),
            (2,),
            (3,),
            (4,),
            (5,),
            (6,),
        ]
        assert dict(
            db.execute(
                "SELECT http_status_code, COUNT(*) FROM steps WHERE http_status_code IS NOT NULL "
                "GROUP BY http_status_code"
            )
        ) == {int(k): v for k, v in expected["status_codes"].items()}
        assert db.execute(
            "SELECT SUM(cache_creation_input_tokens), SUM(cache_read_input_tokens), "
            "SUM(reasoning_tokens) FROM steps"
        ).fetchone() == (3, 2, 1)
        latencies = [
            row[0]
            for row in db.execute(
                "SELECT http_latency_ms FROM steps WHERE http_latency_ms IS NOT NULL ORDER BY http_latency_ms"
            )
        ]
        assert len(latencies) == expected["latency_ms"]["samples"]
        for pct in (50, 95):
            assert (
                round(latencies[math.ceil(pct / 100 * len(latencies)) - 1], 3)
                == expected["latency_ms"][f"p{pct}"]
            )
        assert db.execute(
            "SELECT ordinal, tool_duration_ns FROM steps WHERE entry_type != 'http' ORDER BY ordinal"
        ).fetchall() == [(5, 0), (6, 1000), (7, None)]
        assert (
            db.execute(
                "SELECT prompt_tokens, completion_tokens, total_tokens, http_latency_ms FROM steps "
                "WHERE ordinal >= 3"
            ).fetchall()
            == [(None, None, None, None)] * 5
        )


@pytest.mark.parametrize(
    "header,expected",
    [({}, (None, None)), ({"created_at": 0, "sanitized": False}, (0, 0))],
)
def test_metadata_defaults_are_not_recorded_facts(
    tmp_path: Path, header: dict[str, int | bool], expected: tuple[int | None, int | None]
) -> None:
    source = tmp_path / "source.jsonl"
    source.write_text(json.dumps(header) + "\n")
    target = tmp_path / "metrics.sqlite3"
    export_cassette_metrics(source, target)
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT created_at, sanitized FROM session").fetchone() == expected


def test_existing_output_and_source_are_unchanged(tmp_path: Path) -> None:
    source = _fixture(tmp_path / "source.jsonl")
    before = source.read_bytes()
    target = tmp_path / "metrics.sqlite3"
    target.write_bytes(b"not a database")
    for existing in (source, target):
        with pytest.raises(FileExistsError):
            export_cassette_metrics(source, existing)
    assert source.read_bytes() == before
    assert target.read_bytes() == b"not a database"


def test_symlinks_and_directory_are_rejected(tmp_path: Path) -> None:
    source = _fixture(tmp_path / "source.jsonl")
    link = tmp_path / "source-link.jsonl"
    link.symlink_to(source)
    dest = tmp_path / "metrics.sqlite3"
    with pytest.raises(ValueError):
        export_cassette_metrics(link, dest)
    with pytest.raises(ValueError):
        export_cassette_metrics(tmp_path, dest)
    dest.symlink_to(tmp_path / "missing")
    with pytest.raises(FileExistsError):
        export_cassette_metrics(source, dest)
    assert dest.is_symlink()
    assert not (tmp_path / "missing").exists()


def test_invalid_input_never_leaves_partial_database_or_echoes_payload(tmp_path: Path) -> None:
    source = _fixture(tmp_path / "source.jsonl")
    with source.open("a") as stream:
        stream.write(f'{{"step": "{MARKER}"}}\n')
    before = source.read_bytes()
    target = tmp_path / "metrics.sqlite3"
    result = CliRunner().invoke(app, ["export-metrics", str(source), "-o", str(target)])
    assert result.exit_code == 1
    assert MARKER not in result.output
    assert not target.exists()
    assert source.read_bytes() == before
    assert not list(tmp_path.glob(".rerunner-metrics-*"))


def test_destination_created_during_export_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rerunner import metrics_exporter

    source = _fixture(tmp_path / "source.jsonl")
    target = tmp_path / "metrics.sqlite3"
    link = metrics_exporter.os.link

    def concurrent_create(src: Path, dst: Path) -> None:
        dst.write_bytes(b"new file")
        link(src, dst)

    monkeypatch.setattr(metrics_exporter.os, "link", concurrent_create)
    with pytest.raises(FileExistsError):
        export_cassette_metrics(source, target)
    assert target.read_bytes() == b"new file"
    assert not list(tmp_path.glob(".rerunner-metrics-*"))
