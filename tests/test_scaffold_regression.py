"""Unit tests for scaffold_pytest_regression_code()."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from rerunner.cassette import Cassette
from rerunner.cassette_ops import scaffold_pytest_regression_code


def _make_empty_cassette(path: Path) -> Path:
    cassette = Cassette(path=path)
    cassette.save()
    return path


def test_scaffold_replay_emits_valid_context_manager_and_runs_under_pytest(tmp_path: Path) -> None:
    cassette_path = _make_empty_cassette(tmp_path / "sample.jsonl")
    result = scaffold_pytest_regression_code(cassette_path, test_name="my_agent_flow")

    code = result["pytest_code"]
    assert "@rerunner.replay(" not in code
    assert f'with rerunner.replay("{str(cassette_path).replace(chr(92), "/")}"):' in code
    assert result["test_name"] == "test_my_agent_flow"

    # Unmodified snippet should collect cleanly and fail with NotImplementedError (not TypeError).
    unmodified = tmp_path / "test_unmodified.py"
    unmodified.write_text(code, encoding="utf-8")
    proc_unmodified = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", str(unmodified)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_unmodified.returncode == 1
    assert "NotImplementedError" in proc_unmodified.stdout
    assert "TypeError" not in proc_unmodified.stdout

    # Replacing the placeholder body should pass under pytest.
    executable_code = code.replace(
        'raise NotImplementedError("Invoke your agent workflow here")',
        "pass",
    )
    generated = tmp_path / "test_generated_replay.py"
    generated.write_text(executable_code, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", str(generated)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_scaffold_non_replay_mode_uses_session_context_manager(tmp_path: Path) -> None:
    cassette_path = _make_empty_cassette(tmp_path / "auto.jsonl")
    result = scaffold_pytest_regression_code(cassette_path, test_name="auto_flow", mode="auto")

    code = result["pytest_code"]
    assert (
        f'with rerunner.Session("{str(cassette_path).replace(chr(92), "/")}", mode="auto"):' in code
    )

    executable_code = code.replace(
        'raise NotImplementedError("Invoke your agent workflow here")',
        "pass",
    )
    generated = tmp_path / "test_generated_auto.py"
    generated.write_text(executable_code, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", str(generated)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
