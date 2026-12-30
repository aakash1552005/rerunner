"""Standalone HTML report generator for Rerunner cost and token savings."""

from __future__ import annotations

import html
import json
import math
import os
import re
import tomllib
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree  # nosec B405

from rerunner.cassette import Cassette, open_cassette
from rerunner.cassette_ops import (
    CASSETTE_EXTENSIONS,
    decode_usage_response,
    diff_cassettes_report,
    estimate_entry_cost_usd,
    extract_detailed_tokens_from_body,
    extract_model_from_bodies,
    verify_cassette_report,
)
from rerunner.config import find_pyproject
from rerunner.models import CassetteEntry


_AUDIT_MESSAGES = {
    "rerunner/unreadable": "The cassette could not be read or audited.",
    "rerunner/integrity": "Cassette integrity verification failed.",
    "rerunner/sensitive-data": "The cassette contains potential unredacted secrets or PII.",
}


def _audit_failures(path: Path) -> list[str]:
    """Return the rule IDs that a cassette fails, without its contents or exception text."""
    try:
        report = verify_cassette_report(path, strict_security=True)
    except Exception:
        return ["rerunner/unreadable"]
    failures = []
    if not report["integrity_valid"]:
        failures.append("rerunner/integrity")
    if not report["security_passed"]:
        failures.append("rerunner/sensitive-data")
    return failures


def doctor_sarif(cassette_paths: list[Path]) -> dict[str, Any]:
    """Build file-level SARIF without copying cassette contents or exception text."""
    results = []

    for path in cassette_paths:
        uri = path.as_uri() if path.is_absolute() else quote(path.as_posix())
        for rule_id in _audit_failures(path):
            results.append(
                {
                    "ruleId": rule_id,
                    "level": "error",
                    "message": {"text": _AUDIT_MESSAGES[rule_id]},
                    "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}}}],
                }
            )

    rules = [
        {"id": key, "shortDescription": {"text": text}} for key, text in _AUDIT_MESSAGES.items()
    ]
    driver = {"name": "rerunner", "rules": rules}
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{"tool": {"driver": driver}, "results": results}],
    }


@dataclass(frozen=True)
class JUnitReport:
    """JUnit XML and the number of failed test cases in it."""

    xml: str
    failures: int


@dataclass(frozen=True)
class _JUnitCase:
    name: str
    failure: str = ""  # empty when the case passed
    failure_type: str = ""
    details: str = ""


def _xml_text(text: str) -> str:
    """Replace characters that XML 1.0 cannot represent, even as an escape."""
    return re.sub(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "\ufffd", text)


def _junit_report(command: str, suite_name: str, cases: list[_JUnitCase]) -> JUnitReport:
    failures = sum(bool(case.failure) for case in cases)
    counts = {"tests": str(len(cases)), "failures": str(failures), "errors": "0"}
    root = ElementTree.Element("testsuites", counts)
    suite = ElementTree.SubElement(root, "testsuite", {"name": _xml_text(suite_name), **counts})
    for case in cases:
        testcase = ElementTree.SubElement(
            suite, "testcase", {"classname": f"rerunner.{command}", "name": _xml_text(case.name)}
        )
        if case.failure:
            failure = ElementTree.SubElement(
                testcase,
                "failure",
                {"message": _xml_text(case.failure), "type": case.failure_type},
            )
            failure.text = _xml_text(case.details or case.failure)
    ElementTree.indent(root)
    # ASCII with character references survives any console or redirect encoding.
    return JUnitReport(ElementTree.tostring(root, encoding="us-ascii").decode("ascii"), failures)


def doctor_junit(cassette_paths: list[Path]) -> JUnitReport:
    """Build one JUnit test case per audited cassette, without cassette contents."""
    cases = []
    for path in cassette_paths:
        rule_ids = _audit_failures(path)
        cases.append(
            _JUnitCase(
                name=path.as_posix(),
                failure=" ".join(_AUDIT_MESSAGES[rule_id] for rule_id in rule_ids),
                failure_type=", ".join(rule_ids),
            )
        )
    return _junit_report("doctor", "rerunner doctor", cases)


def diff_junit(cassette_a: Path, cassette_b: Path) -> JUnitReport:
    """Build one JUnit test case per compared step. A step that drifted is a failure."""
    suite_name = f"rerunner diff {cassette_a.as_posix()} {cassette_b.as_posix()}"
    try:
        report = diff_cassettes_report(cassette_a, cassette_b)
    except Exception:
        unreadable = _JUnitCase(
            name="load cassettes",
            failure="The cassettes could not be read or compared.",
            failure_type="rerunner/unreadable",
        )
        return _junit_report("diff", suite_name, [unreadable])

    def describe(step: dict[str, Any], side: str) -> str:
        target = step[f"{side}_target"]
        return f"{target} [{step[f'{side}_status']}]" if target else "<missing>"

    cases = [
        _JUnitCase(
            name=f"step {step['index']}: {step['a_target'] or step['b_target']}",
            failure=", ".join(step["reasons"]),
            failure_type="rerunner/drift",
            details=f"A: {describe(step, 'a')}\nB: {describe(step, 'b')}",
        )
        for step in report["steps"]
    ]
    return _junit_report("diff", suite_name, cases)


def _percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile: the smallest sample at or above `pct` percent."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, math.ceil(pct / 100.0 * len(ordered)) - 1)
    return round(ordered[min(rank, len(ordered) - 1)], 3)


def _provider(url: str) -> str:
    """Use the recorded endpoint, since multiple providers can serve the same model."""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return "unknown"
    for domain, provider in (
        ("openai.azure.com", "azure-openai"),
        ("openai.com", "openai"),
        ("anthropic.com", "anthropic"),
        ("googleapis.com", "google"),
        ("groq.com", "groq"),
        ("mistral.ai", "mistral"),
        ("deepseek.com", "deepseek"),
        ("together.xyz", "together"),
        ("openrouter.ai", "openrouter"),
        ("cohere.ai", "cohere"),
        ("cohere.com", "cohere"),
        ("x.ai", "xai"),
    ):
        if host == domain or host.endswith("." + domain):
            return provider
    if host.endswith(".amazonaws.com") and "bedrock" in host:
        return "bedrock"
    return "unknown"


def collect_stats(path: Path) -> dict[str, Any]:
    """Report local files in one pass. Fail before printing totals if a recording is unreadable."""
    directory = path.is_dir()
    if directory:

        def fail(exc: OSError) -> None:
            raise exc

        files = sorted(
            file
            for root, _, names in os.walk(path, onerror=fail)
            for name in names
            if name.lower().endswith(CASSETTE_EXTENSIONS)
            and not (file := Path(root) / name).is_symlink()
            and file.is_file()
        )
        if not files:
            raise ValueError(f"No cassettes found in {path}")
    elif path.is_file():
        files = [path]
    else:
        raise FileNotFoundError(f"Cassette file not found: {path}")

    disk = uncompressed = 0
    metadata = None

    def entries() -> Iterator[CassetteEntry]:
        nonlocal disk, uncompressed, metadata
        for file in files:
            try:
                disk += file.stat().st_size
                with open_cassette(file, measure=True) as source:
                    if directory and not source.metadata.model_fields_set:
                        raise ValueError("Missing cassette header")
                    if not directory:
                        metadata = source.metadata.model_dump()
                    yield from source
                    uncompressed += source.uncompressed_bytes
            except Exception as exc:
                # Validation errors can contain recorded request and response data.
                raise ValueError(f"Cannot read cassette {file}") from exc

    data = _summarize(entries(), path)
    data["metadata"] = metadata
    data["cassettes"] = len(files)
    data["storage"] = {
        "on_disk_bytes": disk,
        "uncompressed_bytes": uncompressed,
        "compression_ratio": round(uncompressed / disk, 6) if disk else None,
    }
    return data


def usage_stats(cassette: Cassette, cassette_path: Path | str) -> dict[str, Any]:
    """Summarize an already loaded cassette, including unsaved entries."""
    data = _summarize(cassette.entries, cassette_path)
    data["metadata"] = cassette.metadata.model_dump() if cassette.metadata else None
    return data


def _summarize(entries: Iterable[CassetteEntry], cassette_path: Path | str) -> dict[str, Any]:
    """Compute percentiles from all call samples, never from per-file percentiles."""
    provider_models: dict[tuple[str, str], dict[str, Any]] = {}
    codes: Counter[int] = Counter()
    steps = tool_steps = mcp_steps = timeouts = stream_aborts = 0
    models: dict[str, dict[str, Any]] = {}
    latencies: dict[tuple[str | None, str], list[float]] = {}
    all_latencies: list[float] = []
    total_chars = http_steps = side_effect_steps = 0
    prompt_tokens = completion_tokens = total_tokens = 0
    cost = 0.0
    for entry in entries:
        steps += 1
        error = (entry.side_effect_exception or "").lower()
        timed_out = "timeout" in error or "timed out" in error
        if entry.entry_type == "tool":
            tool_steps += 1
            mcp_steps += int((entry.side_effect_name or "").startswith("mcp:"))
        if entry.entry_type == "http" and entry.response:
            code = entry.response.status_code
            codes[code] += 1
            timed_out = timed_out or code in (408, 504)
            stream_aborts += int(entry.response.terminal_stream_fault is not None)
        timeouts += int(timed_out)
        if entry.entry_type == "http" and entry.request and entry.response:
            http_steps += 1
            total_chars += len(entry.request.body) + len(entry.response.body)
            usage = extract_detailed_tokens_from_body(entry.response.body)
            model = extract_model_from_bodies(entry.request.body, entry.response.body) or "unknown"
            provider = _provider(entry.request.url)
            entry_cost = estimate_entry_cost_usd(
                usage["prompt"],
                usage["completion"],
                usage["total"],
                model=model,
                cache_creation_input_tokens=usage["cache_creation_input_tokens"],
                cache_read_input_tokens=usage["cache_read_input_tokens"],
            )
            # Retain the original model-only rows for JSON and CSV consumers.
            empty = {
                "model": model,
                "calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
            }
            for group in (
                models.setdefault(model, empty),
                provider_models.setdefault((provider, model), {**empty, "provider": provider}),
            ):
                group["calls"] += 1
                group["prompt_tokens"] += usage["prompt"]
                group["completion_tokens"] += usage["completion"]
                group["total_tokens"] += usage["total"]
                group["estimated_cost_usd"] += entry_cost
            # Keep legacy per-call rounding for existing model-only rows.
            models[model]["estimated_cost_usd"] = round(models[model]["estimated_cost_usd"], 6)
            prompt_tokens += usage["prompt"]
            completion_tokens += usage["completion"]
            total_tokens += usage["total"]
            cost += entry_cost
            if entry.response.chunk_delays_ms:
                latency = float(sum(entry.response.chunk_delays_ms))
                if latency > 0:
                    latencies.setdefault((None, model), []).append(latency)
                    latencies.setdefault((provider, model), []).append(latency)
                    all_latencies.append(latency)
        elif entry.entry_type == "side_effect":
            side_effect_steps += 1
    for row in [*models.values(), *provider_models.values()]:
        row["estimated_cost_usd"] = round(row["estimated_cost_usd"], 6)
        samples = latencies.get((row.get("provider"), row["model"]), [])
        row["p50_ms"] = _percentile(samples, 50)
        row["p95_ms"] = _percentile(samples, 95)
    estimated_tokens = max(1, total_chars // 4)
    return {
        "cassette": str(cassette_path),
        "total_steps": steps,
        "tool_steps": tool_steps,
        "mcp_steps": mcp_steps,
        "status_codes": {str(k): count for k, count in sorted(codes.items())},
        "status_groups": {
            "2xx": sum(count for code, count in codes.items() if 200 <= code < 300),
            "429": codes[429],
            "5xx": sum(count for code, count in codes.items() if 500 <= code < 600),
        },
        "timeouts": timeouts,
        "stream_aborts": stream_aborts,
        "provider_models": [provider_models[key] for key in sorted(provider_models)],
        "http_steps": http_steps,
        "side_effect_steps": side_effect_steps,
        "calls": http_steps,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": round(cost, 6),
        "latency_ms": {
            "p50": _percentile(all_latencies, 50),
            "p95": _percentile(all_latencies, 95),
            "samples": len(all_latencies),
        },
        "models": sorted(models.values(), key=lambda row: (-row["calls"], row["model"])),
        "estimated_tokens_saved": estimated_tokens,
        "estimated_cost_saved_usd": round((estimated_tokens / 1_000_000) * 10.0, 4),
        "estimated_time_saved_seconds": round(http_steps * 1.8, 2),
    }


def generate_cost_html_report(
    cassette_count: int,
    total_steps: int,
    total_http: int,
    total_tools: int,
    total_tokens: int,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    estimated_cost_usd: float = 0.0,
    latency_sec: float = 0.0,
    target_label: str = "",
) -> str:
    """Generate self-contained HTML report with responsive styling and zero external CDN dependencies."""
    now_utc = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    target_display = html.escape(target_label) if target_label else "Repository Cassettes"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Rerunner Replay Savings Report</title>
  <style>
    :root {{
      --bg: #0f172a;
      --card-bg: #1e293b;
      --card-border: #334155;
      --text-main: #f8fafc;
      --text-muted: #94a3b8;
      --accent-cyan: #38bdf8;
      --accent-green: #4ade80;
      --accent-yellow: #facc15;
      --accent-purple: #c084fc;
    }}
    * {{
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background-color: var(--bg);
      color: var(--text-main);
      line-height: 1.5;
      padding: 2rem 1rem;
    }}
    .container {{
      max-width: 960px;
      margin: 0 auto;
    }}
    header {{
      margin-bottom: 2rem;
      border-bottom: 1px solid var(--card-border);
      padding-bottom: 1.5rem;
    }}
    .badge {{
      display: inline-block;
      font-size: 0.75rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      padding: 0.25rem 0.6rem;
      border-radius: 9999px;
      background: rgba(56, 189, 248, 0.15);
      color: var(--accent-cyan);
      margin-bottom: 0.75rem;
      border: 1px solid rgba(56, 189, 248, 0.3);
    }}
    h1 {{
      font-size: 1.875rem;
      font-weight: 800;
      letter-spacing: -0.025em;
      margin-bottom: 0.5rem;
      background: linear-gradient(to right, #38bdf8, #818cf8);
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
    }}
    .subtitle {{
      color: var(--text-muted);
      font-size: 0.95rem;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 1rem;
      margin-bottom: 2rem;
    }}
    .card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 0.75rem;
      padding: 1.25rem;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }}
    .card-title {{
      font-size: 0.85rem;
      font-weight: 600;
      color: var(--text-muted);
      text-transform: uppercase;
      letter-spacing: 0.05em;
      margin-bottom: 0.5rem;
    }}
    .card-value {{
      font-size: 1.75rem;
      font-weight: 800;
      margin-bottom: 0.25rem;
    }}
    .card-value.green {{ color: var(--accent-green); }}
    .card-value.cyan {{ color: var(--accent-cyan); }}
    .card-value.yellow {{ color: var(--accent-yellow); }}
    .card-value.purple {{ color: var(--accent-purple); }}
    .card-note {{
      font-size: 0.8rem;
      color: var(--text-muted);
    }}
    .table-container {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 0.75rem;
      overflow: hidden;
      margin-bottom: 2rem;
    }}
    .table-header {{
      padding: 1rem 1.25rem;
      font-weight: 700;
      font-size: 1.1rem;
      border-bottom: 1px solid var(--card-border);
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      text-align: left;
      font-size: 0.9rem;
    }}
    th, td {{
      padding: 0.85rem 1.25rem;
      border-bottom: 1px solid var(--card-border);
    }}
    th {{
      color: var(--text-muted);
      font-weight: 600;
      font-size: 0.8rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      background: rgba(15, 23, 42, 0.4);
    }}
    tr:last-child td {{
      border-bottom: none;
    }}
    .text-right {{
      text-align: right;
    }}
    .highlight {{
      font-weight: 700;
      color: var(--accent-green);
    }}
    footer {{
      text-align: center;
      color: var(--text-muted);
      font-size: 0.85rem;
      padding-top: 1rem;
      border-top: 1px solid var(--card-border);
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <span class="badge">Rerunner Analytics</span>
      <h1>⚡ CI Replay Savings & Efficiency Report</h1>
      <p class="subtitle">Target: <strong>{target_display}</strong> &bull; Generated: {now_utc}</p>
    </header>

    <div class="grid">
      <div class="card">
        <div class="card-title">Estimated Cost Avoided</div>
        <div class="card-value green">${estimated_cost_usd:.4f}</div>
        <div class="card-note">Offline Replay: $0.00 USD</div>
      </div>
      <div class="card">
        <div class="card-title">Tokens Avoided</div>
        <div class="card-value cyan">{total_tokens:,}</div>
        <div class="card-note">Prompt: {prompt_tokens:,} | Compl: {completion_tokens:,}</div>
      </div>
      <div class="card">
        <div class="card-title">CI Latency Saved</div>
        <div class="card-value yellow">~{latency_sec:.1f}s</div>
        <div class="card-note">Replay duration: &lt; 1s</div>
      </div>
      <div class="card">
        <div class="card-title">Execution Steps</div>
        <div class="card-value purple">{total_steps:,}</div>
        <div class="card-note">{cassette_count} cassette file(s) analyzed</div>
      </div>
    </div>

    <div class="table-container">
      <div class="table-header">Detailed Replay vs Live API Comparison</div>
      <table>
        <thead>
          <tr>
            <th>Metric</th>
            <th class="text-right">Offline Replay</th>
            <th class="text-right">Live API Estimate</th>
            <th class="text-right">Savings / Benefit</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>Cassette Files</td>
            <td class="text-right">{cassette_count}</td>
            <td class="text-right">-</td>
            <td class="text-right">Recorded Trajectories</td>
          </tr>
          <tr>
            <td>Execution Steps Replayed</td>
            <td class="text-right">{total_steps:,}</td>
            <td class="text-right">{total_steps:,}</td>
            <td class="text-right highlight">100% Deterministic</td>
          </tr>
          <tr>
            <td>HTTP Model Invocations</td>
            <td class="text-right">{total_http:,}</td>
            <td class="text-right">{total_http:,}</td>
            <td class="text-right highlight">0 Flaky Network Calls</td>
          </tr>
          <tr>
            <td>Tool Interceptions Stubbed</td>
            <td class="text-right">{total_tools:,}</td>
            <td class="text-right">{total_tools:,}</td>
            <td class="text-right highlight">0 Live Side-Effects</td>
          </tr>
          <tr>
            <td>Prompt Tokens Saved</td>
            <td class="text-right">{prompt_tokens:,}</td>
            <td class="text-right">{prompt_tokens:,}</td>
            <td class="text-right highlight">Quota Protected</td>
          </tr>
          <tr>
            <td>Completion Tokens Saved</td>
            <td class="text-right">{completion_tokens:,}</td>
            <td class="text-right">{completion_tokens:,}</td>
            <td class="text-right highlight">Quota Protected</td>
          </tr>
          <tr>
            <td>Total Tokens Replayed</td>
            <td class="text-right">{total_tokens:,}</td>
            <td class="text-right">{total_tokens:,}</td>
            <td class="text-right highlight">100% Token Savings</td>
          </tr>
          <tr>
            <td>Estimated API Cost</td>
            <td class="text-right">$0.00</td>
            <td class="text-right">~${estimated_cost_usd:.4f}</td>
            <td class="text-right highlight">Saved ~${estimated_cost_usd:.4f}</td>
          </tr>
          <tr>
            <td>CI Execution Duration</td>
            <td class="text-right">&lt; 1s</td>
            <td class="text-right">~{latency_sec:.1f}s</td>
            <td class="text-right highlight">~{latency_sec:.1f}s Faster</td>
          </tr>
        </tbody>
      </table>
    </div>

    <footer>
      Report generated by <a href="https://github.com/aakash1552005/rerunner" style="color: var(--accent-cyan); text-decoration: none;">Rerunner</a> &bull; Deterministic flight recorder & replay engine for AI agents
    </footer>
  </div>
</body>
</html>
"""


def export_cost_html_report(
    output_path: Path | str,
    cassette_count: int,
    total_steps: int,
    total_http: int,
    total_tools: int,
    total_tokens: int,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    estimated_cost_usd: float = 0.0,
    latency_sec: float = 0.0,
    target_label: str = "",
) -> Path:
    """Generate and write a standalone HTML savings report to output_path."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = generate_cost_html_report(
        cassette_count=cassette_count,
        total_steps=total_steps,
        total_http=total_http,
        total_tools=total_tools,
        total_tokens=total_tokens,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        estimated_cost_usd=estimated_cost_usd,
        latency_sec=latency_sec,
        target_label=target_label,
    )
    path.write_text(content, encoding="utf-8")
    return path


def generate_savings_markdown(
    cassette_count: int,
    total_steps: int,
    total_http: int,
    total_tools: int,
    total_tokens: int,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    estimated_cost_usd: float = 0.0,
    latency_sec: float = 0.0,
    by_model: dict[str, dict[str, Any]] | None = None,
    cache_hit_ratio: float = 100.0,
) -> str:
    """Format a high-impact GitHub Step Summary Markdown report for replay ROI."""
    latency_str = (
        f"{latency_sec:.1f}s"
        if latency_sec < 60
        else f"{latency_sec / 60:.1f}m ({latency_sec:.0f}s)"
    )
    md = [
        "### ⚡ Rerunner CI Replay Savings Report",
        "",
        "| Metric | Offline Replay | Live API Estimate | Savings / Benefit |",
        "| :--- | :---: | :---: | :---: |",
        f"| **Cassette Files Analyzed** | `{cassette_count}` | - | - |",
        f"| **Total Steps Replayed** | `{total_steps:,}` | `{total_steps:,}` | 100% Deterministic |",
        f"| **HTTP / Model Calls** | `{total_http:,}` | `{total_http:,}` | Zero network flaky fails |",
        f"| **External Tool Calls** | `{total_tools:,}` | `{total_tools:,}` | Zero live side effects |",
        f"| **Tokens Replayed** | `{total_tokens:,}` | `{total_tokens:,}` | **100% Token Savings** |",
        f"| **Total Estimated Cost Saved** | **$0.00** | ~${estimated_cost_usd:.4f} | **Saved ~${estimated_cost_usd:.4f}** |",
        f"| **Wall-Clock Latency Avoided** | **< 1s** | ~{latency_str} | **~{latency_str} Faster in CI** |",
        f"| **Replay Cache Hit Ratio** | **{cache_hit_ratio:.1f}%** | 0.0% | Instant Zero-Flake Replay |",
    ]
    if prompt_tokens or completion_tokens or cache_creation_tokens or cache_read_tokens:
        md.extend(
            [
                "",
                "<details><summary><b>Token Volume Breakdown</b></summary>",
                "",
                "| Token Category | Volume | Description |",
                "| :--- | :---: | :--- |",
                f"| Prompt / Input | `{prompt_tokens:,}` | Context & system instructions |",
                f"| Completion / Output | `{completion_tokens:,}` | Generated model responses |",
                f"| Cache Creation (Write) | `{cache_creation_tokens:,}` | Context caching initialization |",
                f"| Cache Read (Hit) | `{cache_read_tokens:,}` | Cached context prompt hits |",
                "</details>",
            ]
        )

    if by_model:
        md.extend(
            [
                "",
                "#### 📊 Breakdown by Model Family",
                "",
                "| Model Family | Replayed Calls | Tokens Saved | Estimated Cost Saved |",
                "| :--- | :---: | :---: | :---: |",
            ]
        )
        for model_name, info in sorted(by_model.items(), key=lambda x: str(x[0])):
            calls = info.get("calls", 0)
            tokens = info.get("tokens", 0)
            cost = info.get("estimated_cost_usd", 0.0)
            md.append(f"| `{model_name}` | `{calls:,}` | `{tokens:,}` | ~${cost:.4f} |")

    md.extend(
        [
            "",
            "> *Automated financial ROI & latency savings calculated by [Rerunner](https://github.com/aakash1552005/rerunner)*",
        ]
    )
    return "\n".join(md)


def _trace_preview(text: str, limit: int) -> str:
    """Offer a foldable view only for complete JSON objects and arrays."""
    raw = f"<pre>{html.escape(text[:limit]) or '(empty)'}</pre>"
    if len(text) > limit or not text.lstrip().startswith(("{", "[")):
        return raw

    def node(label: str, value: Any, depth: int) -> str:
        if not isinstance(value, (list, dict)) or depth >= 12:
            content = json.dumps(value, ensure_ascii=False)
            return f"<div>{html.escape(label)}: {html.escape(content)}</div>"
        items = value.items() if isinstance(value, dict) else enumerate(value)
        children = "".join(node(str(k), v, depth + 1) for k, v in items)
        size = f"[{len(value)}]" if isinstance(value, list) else f"{{{len(value)}}}"
        attributes = ' class="json-tree"' if depth == 0 else ""
        return (
            f"<details{attributes}><summary>{html.escape(label)} {size}</summary>"
            f"<div>{children}</div></details>"
        )

    try:
        tree = node("Explore JSON", json.loads(text), 0)
        # Escaped unpaired surrogates can decode to text that cannot be written as UTF-8.
        tree.encode("utf-8")
    except (ValueError, RecursionError):
        return raw
    return tree + raw


def generate_trace_html_report(cassette_path: Path | str) -> str:
    """Render a zero-CDN interactive HTML flight trace timeline for a cassette."""
    from rerunner.cassette import Cassette
    from rerunner.cassette_ops import extract_entry_info, verify_cassette_report

    cassette = Cassette.load(cassette_path, verify_integrity=False)
    report = verify_cassette_report(cassette_path, strict_security=False)
    now_utc = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")

    integrity_badge = (
        '<span class="pill ok">SHA-256 Verified</span>'
        if report["integrity_valid"]
        else '<span class="pill err">Integrity Failed</span>'
    )
    leak_count = len(report["leaks"])
    security_badge = (
        '<span class="pill ok">0 Secret/PII Leaks</span>'
        if leak_count == 0
        else f'<span class="pill err">{leak_count} Potential Leaks</span>'
    )

    step_cards: list[str] = []
    steps = [(entry, extract_entry_info(entry)) for entry in cassette.entries]
    peak = max((info["tokens"] or 0 for _, info in steps), default=0)
    for entry, info in steps:
        kind = "http" if entry.entry_type == "http" else "tool"
        is_error = info["status"] == "Error" or (
            info["status"].isdigit() and int(info["status"]) >= 400
        )
        status_cls = "err" if is_error else "ok"
        tokens_label = f"{info['tokens']:,} tok" if info["tokens"] else "-"

        meter = (
            f'<meter aria-label="Tokens used" min="0" max="{peak}" value="{info["tokens"]}" '
            f'title="Peak step: {peak:,} tokens"></meter>'
            if info["tokens"]
            else ""
        )
        if entry.entry_type == "http" and entry.request and entry.response:
            req_preview = _trace_preview(entry.request.body, 2000)
            resp_preview = _trace_preview(entry.response.body, 2000)
            chunk_info = (
                f"SSE Chunks: {len(entry.response.chunks)}"
                if entry.response.is_streaming
                else "Buffered"
            )
            detail_html = (
                f'<div class="detail-grid">'
                f"<div><h4>Request ({html.escape(chunk_info)})</h4>{req_preview}</div>"
                f"<div><h4>Response ({html.escape(info['status'])})</h4>{resp_preview}</div>"
                f"</div>"
            )
        else:
            args_json = _trace_preview(
                json.dumps(
                    {
                        "args": entry.side_effect_args,
                        "kwargs": entry.side_effect_kwargs,
                        "result": entry.side_effect_result,
                        "exception": entry.side_effect_exception,
                    },
                    indent=2,
                    default=str,
                ),
                3000,
            )
            detail_html = (
                f'<div class="detail-grid"><div><h4>Tool Execution</h4>{args_json}</div></div>'
            )

        step_cards.append(
            f'<details class="step-card" data-kind="{kind}" data-err="{"1" if is_error else "0"}">'
            f"<summary>"
            f'<span class="step-num">#{info["step"]}</span>'
            f'<span class="kind {kind}">{html.escape(info["type"])}</span>'
            f'<span class="target">{html.escape(info["target"])}</span>'
            f'<span class="pill {status_cls}">{html.escape(info["status"])}</span>'
            f'<span class="meta">{html.escape(tokens_label)} · {html.escape(info["latency"])}{meter}</span>'
            f"</summary>"
            f"{detail_html}"
            f"</details>"
        )

    cards_markup = "\n".join(step_cards) if step_cards else "<p>No recorded steps.</p>"
    title_path = html.escape(str(cassette_path))

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Rerunner Flight Trace — {title_path}</title>
  <style>
    :root {{ --bg:#0b1120; --surface:#111827; --border:#1f2937; --text:#f8fafc; --muted:#94a3b8; --cyan:#38bdf8; --green:#22c55e; --red:#ef4444; --amber:#f59e0b; }}
    * {{ box-sizing:border-box; margin:0; padding:0; }}
    body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); padding:2rem 1rem; line-height:1.5; }}
    .wrap {{ max-width:1040px; margin:0 auto; }}
    header {{ border-bottom:1px solid var(--border); padding-bottom:1rem; margin-bottom:1.25rem; }}
    h1 {{ font-size:1.5rem; color:var(--cyan); margin-bottom:0.35rem; }}
    .badges {{ display:flex; flex-wrap:wrap; gap:0.5rem; margin-top:0.6rem; align-items:center; }}
    .pill {{ font-size:0.75rem; font-weight:700; padding:0.2rem 0.55rem; border-radius:999px; border:1px solid var(--border); background:var(--surface); }}
    .pill.ok {{ color:var(--green); border-color:rgba(34,197,94,0.35); }}
    .pill.err {{ color:var(--red); border-color:rgba(239,68,68,0.4); }}
    .toolbar {{ display:flex; flex-wrap:wrap; gap:0.5rem; margin-bottom:1rem; }}
    .toolbar input {{ flex:1; min-width:220px; background:var(--surface); color:var(--text); border:1px solid var(--border); border-radius:0.5rem; padding:0.45rem 0.75rem; }}
    .btn {{ background:var(--surface); color:var(--text); border:1px solid var(--border); border-radius:0.5rem; padding:0.45rem 0.8rem; cursor:pointer; font-size:0.85rem; }}
    .btn.active {{ border-color:var(--cyan); color:var(--cyan); }}
    .step-card {{ background:var(--surface); border:1px solid var(--border); border-radius:0.65rem; margin-bottom:0.6rem; padding:0.7rem 0.9rem; }}
    .step-card > summary {{ display:flex; flex-wrap:wrap; gap:0.6rem; align-items:center; cursor:pointer; list-style:none; }}
    .step-num {{ font-weight:700; color:var(--muted); min-width:2.5rem; }}
    .kind {{ font-size:0.75rem; font-weight:700; padding:0.12rem 0.45rem; border-radius:0.35rem; background:#1e293b; color:var(--cyan); }}
    .kind.tool {{ color:var(--amber); }}
    .target {{ flex:1; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:0.85rem; overflow-wrap:anywhere; }}
    .meta {{ color:var(--muted); font-size:0.8rem; white-space:nowrap; }}
    meter {{ display:block; width:7rem; height:0.75rem; }}
    .json-tree {{ max-height:280px; overflow:auto; font:0.8rem/1.6 ui-monospace,monospace; overflow-wrap:anywhere; }}
    .json-tree summary {{ cursor:pointer; color:var(--cyan); }}
    .json-tree > div, .json-tree details > div {{ padding-left:1em; border-left:1px solid var(--border); }}
    .json-tree[open] + pre {{ display:none; }}
    @media (max-width: 620px) {{
      .toolbar input, .target {{ flex-basis:100%; }}
      .target {{ order:1; }}
      .step-num {{ min-width:0; }}
      .meta {{ margin-left:auto; }}
    }}
    .detail-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr)); gap:0.8rem; margin-top:0.75rem; padding-top:0.75rem; border-top:1px solid var(--border); }}
    h4 {{ font-size:0.78rem; color:var(--muted); text-transform:uppercase; margin-bottom:0.35rem; }}
    pre {{ background:#020617; border:1px solid var(--border); border-radius:0.5rem; padding:0.65rem; font-size:0.78rem; overflow-x:auto; white-space:pre-wrap; word-break:break-word; max-height:280px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <h1>Rerunner Flight Trace</h1>
      <div style="color:var(--muted);font-size:0.9rem;">{title_path} · Generated {now_utc}</div>
      <div class="badges">
        <span class="pill">{report["total_steps"]} Steps ({report["http_steps"]} HTTP / {report["side_effect_steps"]} Tool)</span>
        <span class="pill">~{report["estimated_tokens_saved"]:,} Tokens Saved (${report["estimated_cost_saved_usd"]:.4f})</span>
        {integrity_badge}
        {security_badge}
      </div>
    </header>
    <div class="toolbar">
      <input id="q" type="search" aria-label="Search steps" placeholder="Search steps and payload previews..." oninput="filterSteps()">
      <button class="btn active" onclick="setKind('all', this)">All</button>
      <button class="btn" onclick="setKind('http', this)">HTTP</button>
      <button class="btn" onclick="setKind('tool', this)">Tool</button>
      <button class="btn" onclick="setKind('err', this)">Errors</button>
    </div>
    <main id="steps">{cards_markup}</main>
  </div>
  <script>
    const steps = Array.from(document.querySelectorAll('.step-card'),
      el => [el, el.textContent.toLowerCase()]);
    let activeKind = 'all';
    function setKind(kind, btn) {{
      activeKind = kind;
      document.querySelectorAll('.btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      filterSteps();
    }}
    function filterSteps() {{
      const q = (document.getElementById('q').value || '').toLowerCase();
      steps.forEach(([el, text]) => {{
        const matchesText = !q || text.includes(q);
        const matchesKind = activeKind === 'all'
          || (activeKind === 'err' && el.dataset.err === '1')
          || el.dataset.kind === activeKind;
        el.style.display = (matchesText && matchesKind) ? '' : 'none';
      }});
    }}
  </script>
</body>
</html>
"""


def export_trace_html_report(cassette_path: Path | str, output_path: Path | str) -> Path:
    """Write a standalone interactive HTML flight trace viewer to ``output_path``."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(generate_trace_html_report(cassette_path), encoding="utf-8")
    return out


def _cost_cases(directory: Path) -> dict[str, Path]:
    """Identify cases by relative cassette path, not by the number of HTTP calls."""
    if not directory.is_dir():
        raise ValueError(f"Expected a cassette directory: {str(directory)!r}")
    cases = {}

    def on_error(error: OSError) -> None:
        raise error

    for root, dirs, files in os.walk(directory, onerror=on_error):
        for name in dirs + files:
            if (Path(root) / name).is_symlink():
                raise ValueError("Symlinks are not supported in cost regression directories")
        for name in files:
            if name.lower().endswith(CASSETTE_EXTENSIONS):
                path = Path(root) / name
                if not path.is_file():
                    raise ValueError("Expected a regular cassette file")
                cases[path.relative_to(directory).as_posix()] = path
    if not cases:
        raise ValueError("No cassettes found for cost regression")
    return cases


def _measured_usage(body: str) -> dict[str, int]:
    """Reject missing or malformed usage instead of treating it as zero."""
    data = decode_usage_response(body)
    usage = data.get("usage")
    if not isinstance(usage, dict):
        raise ValueError("Missing recorded usage")

    # Nested cache hits are included in the input total, unlike the separately
    # reported cache counts understood by the inherited estimator. Do not silently
    # charge those hits at the full input rate or invent a provider discount.
    for field in ("prompt_tokens_details", "input_tokens_details"):
        if field not in usage:
            continue
        details = usage[field]
        if not isinstance(details, dict):
            raise ValueError("Invalid recorded input token details")
        if "cached_tokens" in details:
            cached = details["cached_tokens"]
            if type(cached) is not int or cached != 0:
                raise ValueError("Unsupported or invalid nested cached token usage")

    groups = (
        ("prompt_tokens", "input_tokens"),
        ("completion_tokens", "output_tokens"),
        ("cache_creation_input_tokens", "cache_creation_tokens"),
        ("cache_read_input_tokens", "cache_read_tokens"),
        ("total_tokens",),
    )
    present = []
    counts = []
    for group in groups:
        values = [usage[key] for key in group if key in usage]
        if any(type(value) is not int or value < 0 for value in values):
            raise ValueError("Invalid recorded token count")
        if len(set(values)) > 1:
            raise ValueError("Conflicting recorded token counts")
        present.append(bool(values))
        counts.append(values[0] if values else 0)
    prompt, completion, _, _, total = present
    if not (prompt and completion):
        raise ValueError("Cost comparison requires recorded input and output token counts")

    tokens = extract_detailed_tokens_from_body(body)
    expected_total = counts[4] if total else sum(counts[:4])
    if tokens["total"] != expected_total:
        raise ValueError("Recorded token total could not be extracted")
    if tokens["total"] != sum(counts[:4]):
        raise ValueError("Inconsistent recorded token total")
    return tokens


def _case_cost(path: Path, pricing: dict[str, tuple[float, float]]) -> tuple[int, float]:
    tokens = 0
    costs: list[float] = []
    try:
        cassette = Cassette.load(path, verify_integrity=True)
        for entry in cassette.entries:
            if entry.entry_type != "http":
                continue
            if (
                entry.response is None
                or entry.response.is_base64
                or not 200 <= entry.response.status_code < 300
            ):
                raise ValueError("Missing or unsuccessful HTTP response")
            usage = _measured_usage(entry.response.body)
            model = extract_model_from_bodies(
                entry.request.body if entry.request else "", entry.response.body
            )
            cost = estimate_entry_cost_usd(
                usage["prompt"],
                usage["completion"],
                usage["total"],
                model=model,
                cache_creation_input_tokens=usage["cache_creation_input_tokens"],
                cache_read_input_tokens=usage["cache_read_input_tokens"],
                custom_pricing=pricing,
            )
            if not math.isfinite(cost) or cost < 0:
                raise ValueError("Invalid estimated cost")
            tokens += usage["total"]
            costs.append(cost)
        if not costs:
            raise ValueError("No measured HTTP calls")
        return tokens, math.fsum(costs)
    except Exception as exc:
        # Do not expose recorded payloads in CI diagnostics.
        raise ValueError(
            f"Cannot compare cassette {path.name!r}: incomplete or invalid data"
        ) from exc


def _regression_row(
    name: str, baseline: int | float, candidate: int | float, count: int, tolerance_pct: float
) -> tuple[str, bool]:
    if baseline == 0:
        regression = candidate > 0
        change = "n/a (zero baseline)" if regression else "0%"
    else:
        delta = (candidate - baseline) / baseline
        if isinstance(baseline, int) and isinstance(candidate, int):
            regression = (
                Fraction(candidate - baseline, baseline) > Fraction(str(tolerance_pct)) / 100
            )
        else:
            # Cost estimates are floating-point; allow numerical noise at the boundary.
            limit = baseline * (1 + tolerance_pct / 100)
            regression = candidate > limit and not math.isclose(
                candidate, limit, rel_tol=1e-12, abs_tol=0.0
            )
        change = f"{delta:+.6%}"
    status = "REGRESSION" if regression else "OK"
    return (
        f"| {name} | {baseline / count:.8g} | {candidate / count:.8g} | {change} | {status} |",
        regression,
    )


def _strict_pricing_rate(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Invalid pricing configuration: rates must be numeric")
    try:
        rate = float(value)
    except OverflowError as exc:
        raise ValueError("Invalid pricing configuration: rate out of range") from exc
    if not math.isfinite(rate) or rate < 0:
        raise ValueError("Invalid pricing configuration: rates must be finite and non-negative")
    return rate


def _strict_pricing_field(table: dict[str, Any], aliases: tuple[str, ...]) -> float:
    rates = [_strict_pricing_rate(table[key]) for key in aliases if key in table]
    if not rates or any(rate != rates[0] for rate in rates):
        raise ValueError("Invalid pricing configuration: missing or conflicting rate")
    return rates[0]


def _regression_pricing() -> dict[str, tuple[float, float]]:
    """Read explicit rates without the legacy parser's coercion or silent fallbacks."""
    path = find_pyproject()
    if path is None:
        return {}
    try:
        with path.open("rb") as stream:
            table = tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise ValueError("Invalid pricing configuration: cannot read pyproject.toml") from exc

    for key in ("tool", "rerunner", "pricing"):
        if key not in table:
            return {}
        table = table[key]
        if not isinstance(table, dict):
            raise ValueError("Invalid pricing configuration: expected a table")

    rates: dict[str, tuple[float, float]] = {}
    for model, value in table.items():
        name = model.strip().lower()
        if not name or name in rates:
            raise ValueError("Invalid pricing configuration: empty or duplicate model")
        if isinstance(value, list) and len(value) == 2:
            rates[name] = (_strict_pricing_rate(value[0]), _strict_pricing_rate(value[1]))
        elif isinstance(value, dict):
            rates[name] = (
                _strict_pricing_field(value, ("input", "input_usd_per_1m", "input_tokens")),
                _strict_pricing_field(value, ("output", "output_usd_per_1m", "output_tokens")),
            )
        else:
            raise ValueError("Invalid pricing configuration: expected two rates or a rate table")
    return rates


def compare_cost_regression(
    baseline: Path, candidate: Path, tolerance_pct: float
) -> tuple[str, bool]:
    """Compare mean usage per matched cassette with one shared pricing configuration.

    Missing, invalid or incomparable measurements raise ValueError or OSError. Costs are
    estimates using the same rates for both sets, not invoices or replay costs.
    """
    if not math.isfinite(tolerance_pct) or tolerance_pct < 0:
        raise ValueError("Cost tolerance must be finite and non-negative")
    baseline, candidate = baseline.resolve(), candidate.resolve()
    if baseline == candidate or baseline in candidate.parents or candidate in baseline.parents:
        raise ValueError("Baseline and candidate must be separate, non-overlapping directories")
    before, after = _cost_cases(baseline), _cost_cases(candidate)
    if before.keys() != after.keys():
        raise ValueError("Baseline and candidate must contain identical relative cassette paths")

    pricing = _regression_pricing()
    count = len(before)
    left = [_case_cost(before[name], pricing) for name in sorted(before)]
    right = [_case_cost(after[name], pricing) for name in sorted(after)]
    token_row, token_regression = _regression_row(
        "Recorded tokens", sum(t for t, _ in left), sum(t for t, _ in right), count, tolerance_pct
    )
    cost_row, cost_regression = _regression_row(
        "Estimated USD",
        math.fsum(c for _, c in left),
        math.fsum(c for _, c in right),
        count,
        tolerance_pct,
    )
    report = "\n".join(
        [
            "### Rerunner cost regression",
            "",
            f"Matched cassettes: {count}; maximum allowed increase: {tolerance_pct:g}%.",
            "Mean per cassette, with shared pricing; USD values are estimates.",
            "",
            "| Metric | Baseline | Candidate | Change | Result |",
            "| --- | ---: | ---: | ---: | --- |",
            token_row,
            cost_row,
        ]
    )
    return report, token_regression or cost_regression
