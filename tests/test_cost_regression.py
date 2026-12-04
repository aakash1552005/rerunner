"""Offline regression-gate tests for matched recorded workloads."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import app
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.reports import compare_cost_regression


def write_case(
    path: Path,
    bodies: list[dict[str, object]],
    *,
    model: str = "gpt-4o",
    status: int = 200,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cassette = Cassette(path)
    for step, body in enumerate(bodies, 1):
        cassette.append(
            CassetteEntry(
                step=step,
                entry_type="http",
                request=RecordedRequest(
                    method="POST",
                    url="https://example.com/v1/chat/completions",
                    headers={},
                    body=json.dumps({"model": model}),
                ),
                response=RecordedResponse(status_code=status, headers={}, body=json.dumps(body)),
            )
        )
    cassette.save()


def usage(tokens: int) -> dict[str, object]:
    return {"usage": {"prompt_tokens": tokens, "completion_tokens": 0}}


@pytest.mark.parametrize(
    ("before", "after", "tolerance", "regression"),
    [
        (100, 115, 15, False),
        (100, 116, 15, True),
        (100, 99, 0, False),
        (100, 100, 0, False),
        (100, 101, 0, True),
        (0, 0, 15, False),
        (0, 1, 15, True),
        (1000, 1151, 15.1, False),
        (1000, 1152, 15.1, True),
    ],
)
def test_threshold_and_zero(
    tmp_path: Path, before: int, after: int, tolerance: float, regression: bool
) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(before)])
    write_case(current / "case.jsonl", [usage(after)])
    report, actual = compare_cost_regression(base, current, tolerance)
    assert actual is regression
    assert "REGRESSION" in report if regression else "REGRESSION" not in report
    if before == 0 and after > 0:
        assert "n/a (zero baseline)" in report


def test_cost_only_and_small_costs(tmp_path: Path) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(1)], model="gpt-4o-mini")
    write_case(current / "case.jsonl", [usage(1)], model="gpt-4o")
    report, regression = compare_cost_regression(base, current, 15)
    assert regression
    assert "| Recorded tokens | 1 | 1 | +0.000000% | OK |" in report
    assert "| Estimated USD | 1.5e-07 | 2.5e-06 |" in report


def test_same_pricing_and_mean_per_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.rerunner.pricing]\n"gpt-4o" = [0, 0]\n', encoding="utf-8"
    )
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "nested" / "a.jsonl", [usage(100)])
    write_case(current / "nested" / "a.jsonl", [usage(70), usage(70)])
    write_case(base / "b.jsonl.gz", [usage(100)])
    write_case(current / "b.jsonl.gz", [usage(100)])
    report, regression = compare_cost_regression(base, current, 15)
    assert regression
    assert "Matched cassettes: 2" in report
    assert "| Recorded tokens | 100 | 120 | +20.000000% | REGRESSION |" in report
    assert "| Estimated USD | 0 | 0 | 0% | OK |" in report


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"usage": {}},
        {"usage": {"total_tokens": 100}},
        {"usage": {"prompt_tokens": 100, "completion_tokens": 0, "total_tokens": 101}},
        {"usage": {"total_tokens": -1}},
        {"usage": {"total_tokens": True}},
        {"usage": {"total_tokens": 1.5}},
        {"usage": {"total_tokens": "1"}},
        {"usage": {"prompt_tokens": 100}},
        {"usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 1}},
        {"usage": {"prompt_tokens": 100, "input_tokens": 50, "completion_tokens": 0}},
        {"usage": {"total_tokens": 100, "cache_read_input_tokens": 10}},
    ],
)
def test_unmeasured_or_invalid_usage_fails_closed(tmp_path: Path, body: dict[str, object]) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(100)])
    write_case(current / "case.jsonl", [body])
    with pytest.raises(ValueError, match="incomplete or invalid data"):
        compare_cost_regression(base, current, 15)


def test_explicit_totals_and_input_output_aliases(tmp_path: Path) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    complete: dict[str, object] = {
        "usage": {"total_tokens": 100, "prompt_tokens": 70, "completion_tokens": 30}
    }
    write_case(base / "total.jsonl", [complete])
    write_case(current / "total.jsonl", [complete])
    cached: dict[str, object] = {
        "usage": {"input_tokens": 50, "output_tokens": 20, "cache_read_input_tokens": 30}
    }
    write_case(base / "cached.jsonl", [cached])
    write_case(current / "cached.jsonl", [cached])
    report, regression = compare_cost_regression(base, current, 0)
    assert not regression
    assert "| Recorded tokens | 100 | 100 |" in report


@pytest.mark.parametrize("kind", ["missing", "empty", "mismatch", "corrupt", "failed", "no_http"])
def test_incomplete_cassette_sets(tmp_path: Path, kind: str) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(100)])
    if kind == "empty":
        current.mkdir()
    elif kind == "mismatch":
        write_case(current / "different.jsonl", [usage(100)])
    elif kind == "corrupt":
        write_case(current / "case.jsonl", [usage(100)])
        path = current / "case.jsonl"
        path.write_text(path.read_text().replace("example.com", "example.org"))
    elif kind == "failed":
        write_case(current / "case.jsonl", [usage(100)], status=500)
    elif kind == "no_http":
        write_case(current / "case.jsonl", [])
    with pytest.raises(ValueError):
        compare_cost_regression(base, current, 15)


@pytest.mark.parametrize("threshold", [-1, float("nan"), float("inf")])
def test_invalid_threshold(tmp_path: Path, threshold: float) -> None:
    with pytest.raises(ValueError, match="finite and non-negative"):
        compare_cost_regression(tmp_path / "a", tmp_path / "b", threshold)


def test_overlapping_roots_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="non-overlapping"):
        compare_cost_regression(tmp_path, tmp_path / "nested", 15)


def test_cli_ci_summary_and_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base, current = tmp_path / "base with spaces", tmp_path / "candidate"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    write_case(base / "case.jsonl", [usage(100)])
    write_case(current / "case.jsonl", [usage(115)])
    runner = CliRunner()
    args = ["cost-regression", "--tolerance-pct=15", "--", str(base), str(current)]
    assert runner.invoke(app, args).exit_code == 0
    write_case(current / "case.jsonl", [usage(116)])
    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.output
    assert "REGRESSION" in summary.read_text(encoding="utf-8")
    (current / "case.jsonl").unlink()
    result = runner.invoke(app, args)
    assert result.exit_code == 2, result.output
    assert "comparison unavailable" in result.output


def test_invalid_pricing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.rerunner.pricing]\n"gpt-4o" = [-1, 0]\n', encoding="utf-8"
    )
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(100)])
    write_case(current / "case.jsonl", [usage(100)])
    with pytest.raises(ValueError, match="Invalid pricing"):
        compare_cost_regression(base, current, 15)


def test_symlink_rejected(tmp_path: Path) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(100)])
    current.mkdir()
    try:
        (current / "case.jsonl").symlink_to(base / "case.jsonl")
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation unavailable")
    with pytest.raises(ValueError, match="Symlinks"):
        compare_cost_regression(base, current, 15)


def test_cli_default_threshold_without_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(100)])
    write_case(current / "case.jsonl", [usage(115)])
    result = CliRunner().invoke(app, ["cost-regression", str(base), str(current)])
    assert result.exit_code == 0, result.output
    assert "maximum allowed increase: 15%" in result.output


def test_invalid_ci_summary_path_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(100)])
    write_case(current / "case.jsonl", [usage(100)])
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "missing-dir" / "summary.md"))
    result = CliRunner().invoke(app, ["cost-regression", str(base), str(current)])
    assert result.exit_code == 2, result.output


@pytest.mark.parametrize("detail", ["prompt_tokens_details", "input_tokens_details"])
@pytest.mark.parametrize("cached", [800, -1, True, 1.5, "800", None])
def test_nested_cache_unsupported_or_invalid_fails_closed(
    tmp_path: Path, detail: str, cached: object
) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    before: dict[str, object] = {
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}
    }
    after: dict[str, object] = {
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "total_tokens": 1100,
            detail: {"cached_tokens": cached},
        }
    }
    write_case(base / "case.jsonl", [before])
    write_case(current / "case.jsonl", [after])
    result = CliRunner().invoke(app, ["cost-regression", str(base), str(current)])
    assert result.exit_code == 2, result.output


@pytest.mark.parametrize("detail", ["prompt_tokens_details", "input_tokens_details"])
def test_explicit_zero_nested_cache_is_supported(tmp_path: Path, detail: str) -> None:
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    before: dict[str, object] = {
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}
    }
    after: dict[str, object] = {
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "total_tokens": 1100,
            detail: {"cached_tokens": 0},
        }
    }
    write_case(base / "case.jsonl", [before])
    write_case(current / "case.jsonl", [after])
    assert not compare_cost_regression(base, current, 0)[1]


@pytest.mark.parametrize(
    "config",
    [
        '[tool.rerunner.pricing]\n"gpt-4o" = ["bad", 10]\n',
        '[tool.rerunner.pricing."gpt-4o"]\ninput = 2.5\n',
        '[tool.rerunner.pricing."gpt-4o"]\noutput = 10\n',
        '[tool.rerunner.pricing]\n"gpt-4o" = [true, 10]\n',
        '[tool.rerunner.pricing]\n"gpt-4o" = [1, 2, 3]\n',
        '[tool.rerunner.pricing]\n"gpt-4o" = [nan, 10]\n',
        '[tool.rerunner.pricing]\n"gpt-4o" = [inf, 10]\n',
        '[tool.rerunner.pricing]\n"gpt-4o" = [-1, 10]\n',
        '[tool.rerunner.pricing."gpt-4o"]\ninput = 0\ninput_usd_per_1m = 2.5\noutput = 10\n',
        '[tool.rerunner.pricing]\n"gpt-4o" = [1, 2]\n" GPT-4O " = [3, 4]\n',
        '[tool.rerunner]\npricing = "invalid"\n',
        "[tool.rerunner.pricing\n",
    ],
)
def test_invalid_raw_pricing_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text(config, encoding="utf-8")
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(100)])
    write_case(current / "case.jsonl", [usage(100)])
    result = CliRunner().invoke(app, ["cost-regression", str(base), str(current)])
    assert result.exit_code == 2, result.output
    assert "pricing configuration" in result.output


@pytest.mark.parametrize(
    "config",
    [
        '[tool.rerunner.pricing]\n"gpt-4o" = [0, 0]\n',
        '[tool.rerunner.pricing."gpt-4o"]\ninput = 0\noutput = 0\n',
        '[tool.rerunner.pricing."gpt-4o"]\ninput_usd_per_1m = 0\noutput_usd_per_1m = 0\n',
        '[tool.rerunner.pricing."gpt-4o"]\ninput_tokens = 0\noutput_tokens = 0\n',
    ],
)
def test_explicit_zero_pricing_is_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text(config, encoding="utf-8")
    base, current = tmp_path / "baseline", tmp_path / "candidate"
    write_case(base / "case.jsonl", [usage(100)])
    write_case(current / "case.jsonl", [usage(100)])
    report, regression = compare_cost_regression(base, current, 0)
    assert not regression
    assert "| Estimated USD | 0 | 0 | 0% | OK |" in report


@pytest.mark.parametrize(
    "kind", ["missing", "duplicate", "malformed", "cached", "conflict", "failed", "truncated"]
)
def test_responses_sse_gate_rejects_unreliable_usage(kind: str) -> None:
    from rerunner.reports import _measured_usage

    data = {"input_tokens": 100, "output_tokens": 40, "total_tokens": 140}
    if kind == "cached":
        data["input_tokens_details"] = {"cached_tokens": 10}  # type: ignore[assignment]
    if kind == "conflict":
        data["total_tokens"] = 141
    event = json.dumps({"type": "response.completed", "response": {"usage": data}})
    body = f"event: response.completed\ndata: {event}\n\n"
    if kind == "missing":
        body = 'data: {"type":"response.output_text.delta"}\n\n'
    elif kind == "duplicate":
        body += body
    elif kind == "malformed":
        body = "data: {\n\n" + body
    elif kind == "failed":
        body += 'data: {"type":"response.failed"}\n\n'
    elif kind == "truncated":
        body = body.rstrip("\n")
    with pytest.raises(ValueError):
        _measured_usage(body)
