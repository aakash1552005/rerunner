"""Tests for `rerunner doctor --watch` mode."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from rerunner.cli import _watch_doctor, app


runner = CliRunner()


def test_doctor_watch_requires_cassette_path() -> None:
    """`rerunner doctor --watch` requires at least one cassette path."""
    result = runner.invoke(app, ["doctor", "--watch"])
    assert result.exit_code == 1
    assert "--watch requires at least one cassette path" in result.stdout


def test_watch_doctor_reruns_audit_on_file_change(tmp_path: Path) -> None:
    """`_watch_doctor` re-runs `_run_doctor_audit` when a watched file changes."""
    cassette_file = tmp_path / "sample.jsonl"
    cassette_file.write_text("", encoding="utf-8")

    mtimes = iter([1.0, 1.0, 2.0])

    with (
        patch(
            "rerunner.cli._snapshot_cassette_mtimes",
            side_effect=lambda paths: {paths[0]: next(mtimes)},
        ),
        patch("rerunner.cli._run_doctor_audit", return_value=0) as mock_audit,
        patch("time.sleep"),
    ):
        _watch_doctor([cassette_file], summary_only=True, interval=0.01, max_polls=2)

    assert mock_audit.call_count == 2
