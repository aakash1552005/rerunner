"""Integration tests for CLI help screens and version flag (Issue #24)."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
import tomllib

import pytest
from typer.testing import CliRunner

import rerunner
from rerunner import _version
from rerunner.cli import app
from rerunner.mcp_server import get_rerunner_version

runner = CliRunner()


def test_cli_help() -> None:
    """Invoking `rerunner --help` exits with code 0 and lists subcommands."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Deterministic flight recorder" in result.output
    assert "inspect" in result.output
    assert "verify" in result.output
    assert "export-otel" in result.output


def test_cli_version() -> None:
    """Invoking `rerunner --version` or `-v` displays the version number."""
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "rerunner version" in result.output

    result_short = runner.invoke(app, ["-v"])
    assert result_short.exit_code == 0
    assert "rerunner version" in result_short.output


def test_cli_subcommands_help() -> None:
    """Invoking `--help` on individual subcommands renders option flags and usage."""
    for subcommand in ["inspect", "verify", "export-otel"]:
        result = runner.invoke(app, [subcommand, "--help"])
        assert result.exit_code == 0
        assert subcommand in result.output
        assert "help" in result.output.lower()


def test_package_version_matches_pyproject() -> None:
    """``rerunner.__version__`` and CLI/MCP helpers match ``pyproject.toml``."""
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    pyproject_version = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))["project"][
        "version"
    ]
    assert rerunner.__version__ == pyproject_version
    assert _version.get_version() == pyproject_version
    assert get_rerunner_version() == pyproject_version


def test_get_version_uses_metadata_and_fallback_without_pyproject(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Version helpers use distribution metadata when pyproject.toml is absent, then fallback."""
    fake_pkg_file = tmp_path / "site-packages" / "rerunner" / "_version.py"
    monkeypatch.setattr(_version, "__file__", str(fake_pkg_file))
    monkeypatch.setattr(_version, "_dist_version", lambda _name: "9.9.9")
    assert _version.get_version() == "9.9.9"
    assert get_rerunner_version() == "9.9.9"

    def _raise_missing(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(_name)

    monkeypatch.setattr(_version, "_dist_version", _raise_missing)
    assert _version.get_version() == _version._FALLBACK_VERSION
    assert get_rerunner_version() == _version._FALLBACK_VERSION
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert _version._FALLBACK_VERSION in result.output
