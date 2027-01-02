"""Pruning only touches eligible local cassettes with explicit confirmation."""

import json
import os
from pathlib import Path
from time import time

import pytest
from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import app

runner = CliRunner()


def _record(path: Path, days: int = 40) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Cassette(path).save()
    timestamp = time() - days * 86400
    os.utime(path, (timestamp, timestamp))
    return path


def test_prune_defaults_to_preview_and_uses_mtime(tmp_path: Path) -> None:
    old = _record(tmp_path / "nested" / "old.jsonl.gz")
    fresh = _record(tmp_path / "recent.jsonl", days=3)
    preview = runner.invoke(app, ["prune", str(tmp_path), "--format", "json"])
    assert preview.exit_code == 0, preview.output
    assert json.loads(preview.stdout) == {
        "dry_run": True,
        "candidates": ["nested/old.jsonl.gz"],
        "deleted": [],
    }
    assert old.exists() and fresh.exists()
    explicit = runner.invoke(app, ["prune", str(tmp_path), "--older-than", "48h", "--dry-run"])
    assert explicit.exit_code == 0, explicit.output
    assert "recent.jsonl" in explicit.stdout
    assert old.exists() and fresh.exists()


def test_prune_preserves_references_and_non_cassettes(tmp_path: Path) -> None:
    root = tmp_path / "cassettes"
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_app.py").write_text(
        '@pytest.mark.rerunner("cassettes/used.jsonl")\ndef test_app(): pass\n', encoding="utf-8"
    )
    kept = [
        _record(root / "used.jsonl"),
        _record(root / "tests_test_app" / "test_app.jsonl"),
        _record(root / "new.jsonl", days=1),
    ]
    for name, body in [("unrelated.json", "{}"), ("bad.jsonl", "broken")]:
        path = root / name
        path.write_text(body, encoding="utf-8")
        os.utime(path, (1, 1))
        kept.append(path)
    stale = _record(root / "stale.jsonl")
    result = runner.invoke(
        app,
        [
            "prune",
            str(root),
            "--older-than",
            "7d",
            "--tests-dir",
            str(tests),
            "--yes",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["deleted"] == ["stale.jsonl"]
    assert not stale.exists()
    assert all(path.exists() for path in kept)


@pytest.mark.parametrize(
    "args",
    [
        ["--dry-run", "--yes"],
        ["--older-than", "-1d"],
        ["--older-than", "1"],
        ["--format", "invalid"],
    ],
)
def test_prune_rejects_invalid_options(tmp_path: Path, args: list[str]) -> None:
    path = _record(tmp_path / "keep.jsonl")
    assert runner.invoke(app, ["prune", str(tmp_path), *args]).exit_code == 2
    assert path.exists()


def test_prune_refuses_empty_reference_scan(tmp_path: Path) -> None:
    path = _record(tmp_path / "keep.jsonl")
    result = runner.invoke(app, ["prune", str(tmp_path), "--tests-dir", str(tmp_path), "--yes"])
    assert result.exit_code != 0
    assert path.exists()


def test_prune_does_not_follow_links(tmp_path: Path) -> None:
    outside = _record(tmp_path / "elsewhere" / "recording.jsonl")
    root = tmp_path / "cassettes"
    root.mkdir()
    link = root / "linked.jsonl"
    try:
        link.symlink_to(outside)
        (root / "external").symlink_to(outside.parent, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    result = runner.invoke(app, ["prune", str(root), "--yes"])
    assert result.exit_code == 0
    assert outside.exists() and link.is_symlink()


def test_prune_rechecks_a_recording_before_deleting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rerunner import cassette_ops

    path = _record(tmp_path / "changed.jsonl")
    original = cassette_ops._is_recording

    def change_after_read(candidate: Path) -> bool:
        valid = original(candidate)
        _record(candidate, days=0)
        return valid

    monkeypatch.setattr(cassette_ops, "_is_recording", change_after_read)
    result = runner.invoke(app, ["prune", str(tmp_path), "--yes"])
    assert result.exit_code != 0
    assert "changed during the scan" in result.output
    assert path.exists()
