"""Regression tests for the opt-in offline CI scaffold."""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import app
from rerunner.config import config_sanitizer_patterns
from rerunner.matcher import compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse

runner = CliRunner()
WORKFLOW = Path(".github/workflows/rerunner.yml")
CONFIG = Path("rerunner.toml")
IGNORE = Path(".gitignore")


def test_ci_scaffold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["init", "--ci"])
    assert result.exit_code == 0, result.output
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"pull_request", "push"}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["replay"]
    assert job["env"]["RERUNNER_MODE"] == "replay"
    assert job["steps"][0]["with"]["persist-credentials"] == "false"
    assert any(step.get("run") == "rerunner doctor" for step in job["steps"])
    assert any(
        step.get("run") == "python -m pytest --rerunner-mode=replay" for step in job["steps"]
    )
    assert tomllib.loads(CONFIG.read_text(encoding="utf-8")) == {}
    assert ".env" in IGNORE.read_text(encoding="utf-8").splitlines()
    assert "*.cassette.local.jsonl" in IGNORE.read_text(encoding="utf-8").splitlines()
    assert "*.jsonl" not in IGNORE.read_text(encoding="utf-8").splitlines()


def test_scaffold_keeps_existing_files_and_gitignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    WORKFLOW.parent.mkdir(parents=True)
    WORKFLOW.write_bytes(b"name: Existing\n")
    CONFIG.write_bytes(b'[sanitizer]\ncustom_patterns = ["EXISTING-[0-9]+"]\n')
    IGNORE.write_bytes(b"# my rules\n.env\nkeep-me")
    result = runner.invoke(app, ["init", "--ci"])
    assert result.exit_code == 0, result.output
    assert WORKFLOW.read_bytes() == b"name: Existing\n"
    assert CONFIG.read_bytes().startswith(b"[sanitizer]")
    assert config_sanitizer_patterns()[0][0].pattern == "EXISTING-[0-9]+"
    ignore = IGNORE.read_bytes()
    assert ignore.startswith(b"# my rules\n.env\nkeep-me\n")
    assert ignore.splitlines().count(b".env") == 1
    assert runner.invoke(app, ["init", "--ci"]).exit_code == 0
    assert IGNORE.read_bytes() == ignore
    forced = runner.invoke(app, ["init", "--ci", "--force"])
    assert forced.exit_code == 0, forced.output
    assert WORKFLOW.read_bytes() != b"name: Existing\n"
    assert CONFIG.read_bytes().startswith(b"#")
    assert IGNORE.read_bytes() == ignore


def test_starter_config_does_not_override_existing_sanitizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("pyproject.toml").write_text(
        '[tool.rerunner.sanitizer]\ncustom_patterns = ["CUSTOM-[0-9]+"]\n',
        encoding="utf-8",
    )
    assert runner.invoke(app, ["init", "--ci"]).exit_code == 0
    assert config_sanitizer_patterns()[0][0].pattern == "CUSTOM-[0-9]+"


@pytest.mark.parametrize("target", [WORKFLOW, WORKFLOW.parent, CONFIG, IGNORE])
def test_refuses_symlink_without_touching_external_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: Path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    target.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    if target == WORKFLOW.parent:
        outside.mkdir()
    else:
        outside.write_text("unchanged", encoding="utf-8")
    try:
        target.symlink_to(outside, target_is_directory=outside.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    result = runner.invoke(app, ["init", "--ci", "--force"])
    assert result.exit_code != 0
    assert not (WORKFLOW.exists() and target != WORKFLOW)
    if outside.is_dir():
        assert not list(outside.iterdir())
    else:
        assert outside.read_text(encoding="utf-8") == "unchanged"
    assert not CONFIG.exists() or target == CONFIG
    assert not IGNORE.exists() or target == IGNORE


def test_explicit_ci_flag_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["init"]).exit_code != 0
    assert not list(tmp_path.iterdir())


def test_generated_commands_replay_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["init", "--ci"]).exit_code == 0
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["replay"]
    env = {**os.environ, **job["env"]}
    env.pop("PYTEST_ADDOPTS", None)
    cassette_path = tmp_path / "synthetic.jsonl"
    cassette = Cassette(cassette_path)
    url = "https://example.invalid/replay"
    cassette.append(
        CassetteEntry(
            step=1,
            entry_type="http",
            request=RecordedRequest(
                method="GET",
                url=url,
                headers={},
                body="",
                request_key=compute_request_key("GET", url, ""),
            ),
            response=RecordedResponse(status_code=200, headers={}, body="offline"),
        )
    )
    cassette.save()
    test = tmp_path / "test_offline.py"
    test.write_text(
        "import httpx\nimport pytest\n"
        "@pytest.mark.rerunner(cassette='synthetic.jsonl', mode='auto')\n"
        "def test_replay():\n"
        "    assert httpx.get('https://example.invalid/replay').text == 'offline'\n",
        encoding="utf-8",
    )
    doctor = subprocess.run(
        [sys.executable, "-c", "from rerunner.cli import app; app()", "doctor"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert doctor.returncode == 0, doctor.stdout + doctor.stderr
    argv = [sys.executable, "-m", "pytest", "--rerunner-mode=replay", "-q"]
    replay = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    cassette_path.unlink()
    missing = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
    assert missing.returncode != 0
    assert "CassetteMissingError" in missing.stdout
    assert not cassette_path.exists()
