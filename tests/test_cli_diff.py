"""Tests verifying rerunner CLI inspect and diff commands."""

from __future__ import annotations

import re
from pathlib import Path
from xml.etree import ElementTree

import pytest
from rich.console import Console
from typer.testing import CliRunner

from rerunner import Cassette
from rerunner import cli
from rerunner.cli import app
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse

runner = CliRunner(env={"COLUMNS": "200"})


def test_cli_inspect_command(tmp_path: Path) -> None:
    cassette_file = tmp_path / "inspect_test.zst"
    cassette = Cassette(cassette_file)

    # Add HTTP entry with tokens
    req = RecordedRequest(method="POST", url="https://api.openai.com/v1/chat", request_key="key1")
    resp = RecordedResponse(
        status_code=200,
        body='{"choices": [], "usage": {"total_tokens": 150}}',
        is_streaming=True,
        chunks=["data: chunk1", "data: chunk2"],
        chunk_delays_ms=[12.5, 15.0],
    )
    cassette.append(CassetteEntry(step=1, entry_type="http", request=req, response=resp))

    # Add Tool entry
    cassette.append(
        CassetteEntry(
            step=2,
            entry_type="tool",
            side_effect_name="query_database",
            side_effect_args=["SELECT 1"],
            side_effect_result={"ok": True},
        )
    )
    cassette.save()

    result = runner.invoke(app, ["inspect", str(cassette_file)])
    assert result.exit_code == 0
    assert "POST" in result.output
    assert "/v1/chat" in result.output
    assert "query_database(...)" in result.output
    assert "150" in result.output
    assert "27.5ms" in result.output


def test_cli_inspect_does_not_truncate_url_at_80_columns(tmp_path: Path) -> None:
    narrow_runner = CliRunner(env={"COLUMNS": "80"})
    cassette_file = tmp_path / "inspect_narrow.jsonl"
    cassette = Cassette(cassette_file)
    cassette.append(
        CassetteEntry(
            step=1,
            entry_type="http",
            request=RecordedRequest(
                method="POST",
                url="https://api.openai.com/v1/chat/completions",
                request_key="key1",
            ),
            response=RecordedResponse(
                status_code=200,
                body='{"choices": [], "usage": {"total_tokens": 42}}',
            ),
        )
    )
    cassette.save()

    result = narrow_runner.invoke(app, ["inspect", str(cassette_file)])
    assert result.exit_code == 0
    # Reconstruct text from column 3 ("Method / URL / Function") across folded table rows
    target_fragments = [
        line.split("│")[3].strip()
        for line in result.output.splitlines()
        if line.count("│") >= 7 and "Method / URL / Function" not in line
    ]
    joined_target = "".join(target_fragments)
    assert "api.openai.com/v1/chat/completions" in joined_target
    assert "…" not in result.output


def test_cli_diff_identical_cassettes(tmp_path: Path) -> None:
    cassette_a = tmp_path / "a.jsonl"
    cassette_b = tmp_path / "b.jsonl"

    c1 = Cassette(cassette_a)
    req = RecordedRequest(method="GET", url="https://api.example.com", request_key="k1")
    resp = RecordedResponse(status_code=200, body='{"usage": {"total_tokens": 50}}')
    c1.append(CassetteEntry(step=1, entry_type="http", request=req, response=resp))
    c1.save()

    c2 = Cassette(cassette_b)
    c2.append(CassetteEntry(step=1, entry_type="http", request=req, response=resp))
    c2.save()

    result = runner.invoke(app, ["diff", str(cassette_a), str(cassette_b)])
    assert result.exit_code == 0
    assert "structurally identical" in result.output

    # With fail-on-drift
    result_fail = runner.invoke(app, ["diff", str(cassette_a), str(cassette_b), "--fail-on-drift"])
    assert result_fail.exit_code == 0


def test_cli_diff_with_drift_and_fail_on_drift(tmp_path: Path) -> None:
    cassette_a = tmp_path / "drift_a.jsonl"
    cassette_b = tmp_path / "drift_b.jsonl"

    c1 = Cassette(cassette_a)
    req_a = RecordedRequest(method="GET", url="https://api.example.com/v1", request_key="k1")
    resp_a = RecordedResponse(status_code=200, body='{"usage": {"total_tokens": 100}}')
    c1.append(CassetteEntry(step=1, entry_type="http", request=req_a, response=resp_a))
    c1.save()

    c2 = Cassette(cassette_b)
    req_b = RecordedRequest(method="GET", url="https://api.example.com/v2", request_key="k2")
    resp_b = RecordedResponse(status_code=200, body='{"usage": {"total_tokens": 150}}')
    c2.append(CassetteEntry(step=1, entry_type="http", request=req_b, response=resp_b))
    # Extra step in b
    c2.append(
        CassetteEntry(
            step=2,
            entry_type="tool",
            side_effect_name="search",
            side_effect_args=["query"],
            side_effect_result="found",
        )
    )
    c2.save()

    # Without --fail-on-drift: prints drift info, exits 0
    result = runner.invoke(app, ["diff", str(cassette_a), str(cassette_b)])
    assert result.exit_code == 0
    assert "Token Delta" in result.output
    assert "+50 tokens" in result.output

    # With --fail-on-drift: exits 1
    result_fail = runner.invoke(app, ["diff", str(cassette_a), str(cassette_b), "--fail-on-drift"])
    assert result_fail.exit_code == 1
    assert "Structural drift detected" in result_fail.output


@pytest.mark.parametrize(
    ("reverse", "label", "color"),
    [(False, "Added in B", 32), (True, "Removed from B", 31)],
)
def test_cli_diff_step_colors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool, label: str, color: int
) -> None:
    short_path = tmp_path / "short.jsonl"
    long_path = tmp_path / "long.jsonl"
    common_step = CassetteEntry(step=1, entry_type="tool", side_effect_name="common")
    short = Cassette(short_path)
    short.append(common_step)
    short.save()
    long = Cassette(long_path)
    long.append(common_step)
    long.append(CassetteEntry(step=2, entry_type="tool", side_effect_name="extra"))
    long.save()
    baseline, candidate = (long_path, short_path) if reverse else (short_path, long_path)
    args = ["diff", str(baseline), str(candidate), "--fail-on-drift"]

    monkeypatch.setattr(cli, "console", Console(force_terminal=False, no_color=False, width=200))
    redirected = runner.invoke(app, args, color=True)
    assert redirected.exit_code == 1
    assert label in redirected.stdout
    assert "\x1b[" not in redirected.stdout

    # With TERM=dumb or unknown, Rich forces terminal output to 80 columns even with width=200.
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(
        cli, "console", Console(force_terminal=True, color_system="standard", width=200)
    )
    terminal = runner.invoke(app, args, color=True)
    assert terminal.exit_code == redirected.exit_code
    assert f"\x1b[{color}m{label}\x1b[0m" in terminal.stdout
    assert f"\x1b[{color}mextra(...)" in terminal.stdout
    assert re.sub(r"\x1b\[[0-9;]*m", "", terminal.stdout) == redirected.stdout

    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(
        cli, "console", Console(force_terminal=True, color_system="standard", width=200)
    )
    no_color = runner.invoke(app, args, color=True)
    assert no_color.exit_code == redirected.exit_code
    assert not re.search(r"\x1b\[(?:\d+;)*3[0-7]m", no_color.stdout)
    assert re.sub(r"\x1b\[[0-9;]*m", "", no_color.stdout) == redirected.stdout


def _tool_cassette(path: Path, *names: str) -> Path:
    cassette = Cassette(path)
    for step, name in enumerate(names, start=1):
        cassette.append(CassetteEntry(step=step, entry_type="tool", side_effect_name=name))
    cassette.save()
    return path


def test_diff_junit_without_drift(tmp_path: Path) -> None:
    a = _tool_cassette(tmp_path / "a.jsonl", "search", "answer")
    b = _tool_cassette(tmp_path / "b.jsonl", "search", "answer")

    result = runner.invoke(app, ["diff", str(a), str(b), "--format", "junit"])

    assert result.exit_code == 0, result.output
    root = ElementTree.fromstring(result.stdout)
    assert root.tag == "testsuites"
    suite = root.find("testsuite")
    assert suite is not None
    assert (suite.get("tests"), suite.get("failures")) == ("2", "0")
    assert [case.get("name") for case in suite.findall("testcase")] == [
        "step 1: search(...)",
        "step 2: answer(...)",
    ]
    assert list(root.iter("failure")) == []


def test_diff_junit_fails_each_step_that_drifted(tmp_path: Path) -> None:
    a = _tool_cassette(tmp_path / "a.jsonl", "search", "lookup")
    # A tool name can hold what XML 1.0 has no way to write.
    b = _tool_cassette(tmp_path / "b.jsonl", "search", "<bell\x07>é", "extra")

    result = runner.invoke(app, ["diff", str(a), str(b), "--format", "junit"])

    assert result.exit_code == 1, result.output
    root = ElementTree.fromstring(result.stdout)
    assert (root.get("tests"), root.get("failures")) == ("3", "2")
    same, modified, added = [case.find("failure") for case in root.iter("testcase")]
    assert same is None
    assert modified is not None
    assert modified.get("message") == "Target modified"
    assert modified.get("type") == "rerunner/drift"
    assert modified.text == "A: lookup(...) [OK]\nB: <bell\ufffd>é(...) [OK]"
    assert added is not None
    assert added.get("message") == "Added in B"
    assert added.text == "A: <missing>\nB: extra(...) [OK]"


def test_diff_junit_reports_an_unreadable_cassette(tmp_path: Path) -> None:
    a = _tool_cassette(tmp_path / "a.jsonl", "search")

    result = runner.invoke(app, ["diff", str(a), str(tmp_path / "gone.jsonl"), "-f", "junit"])

    assert result.exit_code == 1, result.output
    [failure] = ElementTree.fromstring(result.stdout).iter("failure")
    assert failure.get("message") == "The cassettes could not be read or compared."


def test_diff_rejects_an_unknown_format() -> None:
    result = runner.invoke(app, ["diff", "a.jsonl", "b.jsonl", "--format", "sarif"])
    assert result.exit_code == 2
    assert "table, junit" in result.output
