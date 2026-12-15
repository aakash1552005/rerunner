from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_visual_demo_module() -> object:
    script_path = REPO_ROOT / "examples" / "05_before_after_visual_demo.py"
    spec = importlib.util.spec_from_file_location("before_after_visual_demo", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["before_after_visual_demo"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_visual_before_after_demo_outputs_and_guarantees(tmp_path: Path) -> None:
    mod = _load_visual_demo_module()
    summary = mod.run_visual_demo(out_dir=tmp_path, step_latency_ms=10.0)  # type: ignore[attr-defined]

    assert summary.http_calls_before == 3
    assert summary.http_calls_after == 0
    assert summary.tokens_before == 1680
    assert summary.db_writes_before == 1
    assert summary.db_writes_after == 0
    assert summary.fail_closed_caught is True
    assert summary.security_leak_count == 0
    assert summary.compressed_bytes < summary.raw_bytes
    assert "[REDACTED" in summary.redacted_snippet
    assert summary.tamper_error

    for html_path in (
        summary.dashboard_path,
        summary.trace_report_path,
        summary.cost_report_path,
    ):
        assert html_path.is_file()
        html_text = html_path.read_text(encoding="utf-8")
        assert "<!DOCTYPE html>" in html_text
        assert "http://cdn" not in html_text and "https://cdn" not in html_text

    dash_html = summary.dashboard_path.read_text(encoding="utf-8")
    assert "Before vs After" in dash_html
    assert summary.trace_report_path.name in dash_html
    assert summary.cost_report_path.name in dash_html
