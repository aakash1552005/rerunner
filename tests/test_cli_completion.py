"""Tests for `rerunner completion` CLI command."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from rerunner.cli import app


runner = CliRunner()


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish", "powershell"])
def test_completion_generates_script_for_supported_shells(shell: str) -> None:
    """`rerunner completion <shell>` outputs a valid completion script."""
    result = runner.invoke(app, ["completion", shell])
    assert result.exit_code == 0
    assert "_RERUNNER_COMPLETE" in result.stdout


def test_completion_rejects_unsupported_shell() -> None:
    """`rerunner completion` exits with code 1 for unknown shells."""
    result = runner.invoke(app, ["completion", "tcsh"])
    assert result.exit_code == 1
    assert "Unsupported shell" in result.stdout
