from __future__ import annotations

from pathlib import Path
import runpy

import pytest


def test_openai_quickstart_ignores_proxy_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The mock-only cookbook should run even if a user's proxy cannot be initialized.
    for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(variable.lower(), raising=False)
    for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(variable, "unsupported://localhost:1")
    monkeypatch.delenv("NO_PROXY", raising=False)

    example = Path(__file__).resolve().parent.parent / "examples/01_openai_quickstart.py"
    runpy.run_path(str(example), run_name="__main__")

    assert "Replayed ID:" in capsys.readouterr().out
