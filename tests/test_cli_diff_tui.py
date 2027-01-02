"""Offline CLI tests for the interactive cassette comparison viewer."""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from rerunner import Cassette, cli
from rerunner.cli import app
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse

runner = CliRunner(env={"COLUMNS": "180"})


def _http(prompt: str, output: str, tokens: int) -> CassetteEntry:
    return CassetteEntry(
        step=1,
        request=RecordedRequest(method="POST", url="https://example.invalid/chat", body=prompt),
        response=RecordedResponse(
            status_code=200,
            body=f'{{"output": "{output}", "usage": {{"total_tokens": {tokens}}}}}',
        ),
    )


def _save(path: Path, *entries: CassetteEntry) -> Path:
    cassette = Cassette(path)
    for entry in entries:
        cassette.append(entry)
    cassette.save()
    return path


def _invoke(a: Path, b: Path, *options: str, **kwargs):
    return runner.invoke(app, ["diff", str(a), str(b), "--tui", *options], **kwargs)


def test_diff_tui_side_by_side_and_token_delta(tmp_path: Path) -> None:
    a = _save(tmp_path / "a.jsonl", _http("old prompt", "old answer", 7))
    b = _save(tmp_path / "b.jsonl", _http("new prompt", "new answer", 11))
    result = _invoke(a, b, "--fail-on-drift")
    assert result.exit_code == 1, result.output
    for expected in (
        "Cassette Diff Viewer",
        "Step 1 / 1",
        "old prompt",
        "new prompt",
        "old answer",
        "new answer",
        "Input changed",
        "Output changed",
        "Step token delta: +4",
        "Total token delta: +4",
        "Structural drift detected",
    ):
        assert expected in result.output
    assert "Next (n)" not in result.output

    legacy = runner.invoke(app, ["diff", str(a), str(b), "--fail-on-drift"])
    assert legacy.exit_code == 1
    assert "Cassette Comparison Diff" in legacy.output
    assert "Cassette Diff Viewer" not in legacy.output


def test_diff_tui_output_only_is_not_structural_drift(tmp_path: Path) -> None:
    a = _save(tmp_path / "a.jsonl", _http("same", "old answer", 7))
    b = _save(tmp_path / "b.jsonl", _http("same", "new answer", 7))
    result = _invoke(a, b, "--fail-on-drift")
    assert result.exit_code == 0, result.output
    assert "Output changed" in result.output
    assert "Input changed" not in result.output
    assert "No structural drift" in result.output
    assert "Total token delta: +0" in result.output


def test_diff_tui_selects_tool_result_and_missing_step(tmp_path: Path) -> None:
    a = _save(tmp_path / "a.jsonl", _http("same", "same", 7))
    b = _save(
        tmp_path / "b.jsonl",
        _http("same", "same", 7),
        CassetteEntry(
            step=2,
            entry_type="tool",
            side_effect_name="find_book",
            side_effect_args=["fictional title"],
            side_effect_kwargs={"edition": "first"},
            side_effect_result={"shelf": "west"},
        ),
    )
    for first, second, reason in [(a, b, "Added in B"), (b, a, "Removed from B")]:
        result = _invoke(first, second, "--step", "2")
        assert result.exit_code == 0, result.output
        for expected in ("Step 2 / 2", "<Missing>", "fictional title", "edition", "west", reason):
            assert expected in result.output
        assert "Step 1 / 2" not in result.output


def test_diff_tui_empty_and_invalid_step(tmp_path: Path) -> None:
    a = _save(tmp_path / "a.jsonl")
    b = _save(tmp_path / "b.jsonl")
    result = _invoke(a, b)
    assert result.exit_code == 0, result.output
    assert "Both cassettes have no recorded steps" in result.output
    assert "Total token delta: +0" in result.output
    result = _invoke(a, b, "--step", "2")
    assert result.exit_code == 2
    assert "--step" in result.output
    result = runner.invoke(app, ["diff", str(a), str(b), "--step", "1"])
    assert result.exit_code == 2
    assert "--tui" in result.output


def test_diff_tui_navigation_and_eof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a = _save(
        tmp_path / "a.jsonl",
        _http("first", "answer", 7),
        CassetteEntry(step=2, entry_type="tool", side_effect_name="second"),
    )
    b = _save(tmp_path / "b.jsonl", _http("first", "answer", 7))
    monkeypatch.setattr(cli, "_diff_interactive", lambda: True)
    monkeypatch.setattr(cli, "console", Console(force_terminal=False, width=180))
    result = _invoke(a, b, input="invalid\np\nn\nn\np\nq\n")
    assert result.exit_code == 0, result.output
    assert result.output.count("Step 1 / 2") == 2
    assert result.output.count("Step 2 / 2") == 1
    assert "Enter n, p, or q." in result.output
    assert "Already at first step" in result.output
    assert "Already at last step" in result.output
    result = _invoke(a, b, input="")
    assert result.exit_code == 0, result.output
    assert result.output.count("Step 1 / 2") == 1


def test_diff_tui_streamed_output_and_narrow_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _save(
        tmp_path / "a.jsonl",
        CassetteEntry(
            step=1,
            request=RecordedRequest(method="POST", url="https://example.invalid/chat"),
            response=RecordedResponse(status_code=200, is_streaming=True, chunks=["old chunk"]),
        ),
    )
    b = _save(
        tmp_path / "b.jsonl",
        CassetteEntry(
            step=1,
            request=RecordedRequest(method="POST", url="https://example.invalid/chat"),
            response=RecordedResponse(status_code=200, is_streaming=True, chunks=["new chunk"]),
        ),
    )
    monkeypatch.setattr(cli, "console", Console(force_terminal=False, width=50))
    result = _invoke(a, b)
    assert result.exit_code == 0, result.output
    assert "old chunk" in result.output
    assert "new chunk" in result.output
    assert "Output changed" in result.output


def test_diff_tui_missing_file(tmp_path: Path) -> None:
    a = _save(tmp_path / "a.jsonl")
    result = _invoke(a, tmp_path / "missing.jsonl")
    assert result.exit_code == 1
    assert "Error loading cassettes for comparison" in result.output
    assert "Cassette Diff Viewer" not in result.output


def test_diff_tui_report_uses_same_loaded_cassettes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _save(tmp_path / "a.jsonl", _http("same", "same", 7))
    b = _save(
        tmp_path / "b.jsonl",
        _http("same", "same", 7),
        CassetteEntry(step=2, entry_type="tool", side_effect_name="find_book"),
    )
    calls: list[Path | str] = []
    original_load = Cassette.load

    def load(path: Path | str, verify_integrity: bool = True) -> Cassette:
        calls.append(path)
        return original_load(path, verify_integrity)

    monkeypatch.setattr(Cassette, "load", staticmethod(load))
    result = _invoke(a, b, "--step", "1", "--fail-on-drift")
    assert result.exit_code == 1, result.output
    assert calls == [a, b]
    assert "No structural drift at this step" in result.output
    assert "Structural drift detected between cassettes" in result.output


def test_diff_tui_truncated_preview_preserves_change_label(tmp_path: Path) -> None:
    shared = "x" * 4010
    a = _save(tmp_path / "a.jsonl", _http(shared + "old ending", "same", 7))
    b = _save(tmp_path / "b.jsonl", _http(shared + "new ending", "same", 7))
    result = _invoke(a, b)
    assert result.exit_code == 0, result.output
    assert "Input changed" in result.output
    assert result.output.count("preview truncated") == 2
    assert "old ending" not in result.output
    assert "new ending" not in result.output


def test_diff_tui_display_text_preserves_newlines_and_tabs() -> None:
    value = "one\ntwo\tthree" + chr(1) + chr(0x85) + "four"
    assert cli._diff_display_text(value) == "one\ntwo\tthree\\x01\\x85four"


@pytest.mark.parametrize("width", [50, 180])
def test_diff_tui_displays_inert_nonprintable_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    a = _save(tmp_path / ("a" + chr(1) + ".jsonl"), _http("same", "old" + chr(2), 7))
    b = _save(tmp_path / "b.jsonl", _http("same", "new", 7))
    monkeypatch.setattr(cli, "console", Console(force_terminal=False, width=width))
    result = _invoke(a, b, "--fail-on-drift")
    assert result.exit_code == 0, result.output
    assert "a\\x01.jsonl" in result.output
    assert "old\\x02" in result.output
    assert chr(1) not in result.output
    assert chr(2) not in result.output
    assert "Output changed" in result.output
    assert "No structural drift" in result.output
