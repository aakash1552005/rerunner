"""05_before_after_visual_demo.py - Visual 'Before vs After' Live Demo for Rerunner.

Demonstrates concrete, measurable engineering outcomes in one command (0 API keys):
1. Latency & Offline CI: live simulated RTT (429 retry + LLM calls) vs instant air-gapped replay
2. Cost Savings: live token spend vs $0.00 replay with standalone HTML ROI & Trace reports
3. Side-Effect Safety: live DB refund mutation vs stubbed replay + fail-closed SideEffectError
4. Secret & Tamper Protection: automated Bearer/email scrubbing + SHA-256 tamper detection

Usage:
    uv run python examples/05_before_after_visual_demo.py
    uv run python examples/05_before_after_visual_demo.py --open
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import html
import json
from pathlib import Path
import tempfile
import time
import webbrowser

import httpx
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from rerunner import (
    Cassette,
    CassetteError,
    SideEffectError,
    record,
    replay,
    side_effect,
)
from rerunner.cassette_ops import verify_cassette_report
from rerunner.reports import (
    export_cost_html_report,
    export_trace_html_report,
    usage_stats,
)

console = Console(highlight=False)

# Runtime-assembled synthetic token and doc-reserved email (never real credentials)
_DEMO_AUTH_HEADER = "Bearer " + "demo_token_" + "9876543210abcdef"
_DEMO_CUSTOMER_EMAIL = "alice.buyer" + "@example.org"


@dataclass(frozen=True)
class DemoSummary:
    """Measured outcomes produced by running Before (live) vs After (replay)."""

    before_ms: float
    after_ms: float
    speedup: float
    http_calls_before: int
    http_calls_after: int
    tokens_before: int
    estimated_cost_usd: float
    db_writes_before: int
    db_writes_after: int
    fail_closed_caught: bool
    security_leak_count: int
    raw_bytes: int
    compressed_bytes: int
    tamper_error: str
    redacted_snippet: str
    cassette_path: Path
    dashboard_path: Path
    trace_report_path: Path
    cost_report_path: Path


class _RefundLedger:
    """Tracks live database refund mutations across Before vs After phases."""

    def __init__(self) -> None:
        self.writes = 0


_LEDGER = _RefundLedger()


@side_effect(name="issue_customer_refund")
def issue_customer_refund(ticket_id: str, amount_usd: float) -> str:
    """Mutate billing ledger when executed live; safely skipped during Rerunner replay."""
    _LEDGER.writes += 1
    return f"refund_tx_{ticket_id}_{amount_usd:.2f}"


@side_effect(name="send_ops_escalation")
def send_ops_escalation(channel: str) -> str:
    """Unrecorded side effect used to verify fail-closed protection in replay mode."""
    return f"notified_{channel}"


class _SimulatedUpstreamLLM(httpx.BaseTransport):
    """Simulates realistic upstream latency, HTTP 429 backoff, and OpenAI JSON usage."""

    def __init__(self, step_latency_ms: float) -> None:
        self.step_latency_ms = step_latency_ms
        self.calls = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.step_latency_ms > 0:
            time.sleep(self.step_latency_ms / 1000.0)

        payload = json.loads(request.content.decode("utf-8"))
        phase = payload.get("phase")

        # Simulate flaky HTTP 429 rate-limit on initial call before retry succeeds
        if phase == "triage" and self.calls == 1:
            return httpx.Response(
                429,
                headers={"content-type": "application/json", "retry-after": "1"},
                json={"error": {"message": "Rate limit hit on primary gpt-4o route."}},
                request=request,
            )

        if phase == "triage":
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={
                    "id": "chatcmpl-demo-triage",
                    "model": "gpt-4o",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": (
                                    "Approve $49.00 refund for ticket #T-104 "
                                    "(duplicate billing confirmed)."
                                ),
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 920,
                        "completion_tokens": 240,
                        "total_tokens": 1160,
                    },
                },
                request=request,
            )

        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "id": "chatcmpl-demo-confirm",
                "model": "gpt-4o",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Refund receipt confirmed and customer updated.",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 410,
                    "completion_tokens": 110,
                    "total_tokens": 520,
                },
            },
            request=request,
        )


class _AirGappedTransport(httpx.BaseTransport):
    """Fails immediately if any real network request escapes during replay."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Air-gapped replay attempted outbound network call to {request.url}")


def _run_billing_agent(client: httpx.Client) -> str:
    """Execute a 4-step support workflow (HTTP 429 retry + @side_effect + confirmation)."""
    headers = {"Authorization": _DEMO_AUTH_HEADER}
    triage_payload = {
        "model": "gpt-4o",
        "phase": "triage",
        "messages": [
            {
                "role": "user",
                "content": f"Check duplicate charge for {_DEMO_CUSTOMER_EMAIL} (ticket #T-104).",
            }
        ],
    }

    resp = client.post(
        "https://api.openai.com/v1/chat/completions",
        headers=headers,
        json=triage_payload,
    )
    if resp.status_code == 429:
        resp = client.post(
            "https://api.openai.com/v1/chat/completions",
            headers=headers,
            json=triage_payload,
        )

    assert resp.status_code == 200
    triage_text = str(resp.json()["choices"][0]["message"]["content"])
    tx_id = issue_customer_refund("T-104", 49.0)

    confirm = client.post(
        "https://api.openai.com/v1/chat/completions",
        headers=headers,
        json={
            "model": "gpt-4o",
            "phase": "confirm",
            "messages": [
                {
                    "role": "user",
                    "content": f"Confirm transaction {tx_id} after decision: {triage_text}",
                }
            ],
        },
    )
    assert confirm.status_code == 200
    return str(confirm.json()["choices"][0]["message"]["content"])


def _measure_raw_and_verify_tamper(cassette: Cassette, work_dir: Path) -> tuple[int, str]:
    """Save uncompressed JSONL copy, measure raw bytes, and verify tamper rejection."""
    tampered_path = work_dir / "tampered_copy.jsonl"
    tampered_copy = Cassette(tampered_path, metadata=cassette.metadata)
    tampered_copy.entries = list(cassette.entries)
    tampered_copy.save()
    raw_bytes = tampered_path.stat().st_size

    lines = tampered_path.read_text(encoding="utf-8").splitlines()
    for index, raw_line in enumerate(lines):
        if "Refund receipt confirmed" in raw_line:
            lines[index] = raw_line.replace("Refund receipt confirmed", "Tampered receipt payload")
            break
    tampered_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    try:
        Cassette.load(tampered_path, verify_integrity=True)
    except CassetteError as exc:
        tampered_path.unlink(missing_ok=True)
        return raw_bytes, str(exc)
    raise AssertionError("Tampered cassette passed integrity verification unexpectedly")


def _extract_redacted_snippet(cassette: Cassette) -> str:
    """Return a scrubbed HTTP header/request excerpt proving PII and Bearer redaction."""
    for entry in cassette.entries:
        if entry.entry_type == "http" and entry.request and entry.request.headers:
            return json.dumps(
                {
                    "headers": entry.request.headers,
                    "body": entry.request.body[:160],
                },
                indent=2,
            )
    return "{}"


def _build_before_after_html(summary: DemoSummary) -> str:
    """Render zero-CDN interactive Before vs After visual comparison dashboard."""
    replay_bar_pct = max(2.0, min(100.0, (summary.after_ms / max(summary.before_ms, 0.1)) * 100.0))
    ratio_pct = (1.0 - (summary.compressed_bytes / max(summary.raw_bytes, 1))) * 100.0

    trace_href = html.escape(summary.trace_report_path.name)
    cost_href = html.escape(summary.cost_report_path.name)
    tamper_text = html.escape(summary.tamper_error)
    redacted_text = html.escape(summary.redacted_snippet)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Rerunner — Before vs After Live Demo</title>
  <style>
    :root {{ --bg:#090d16; --panel:#111827; --border:#1f2937; --text:#f8fafc; --muted:#94a3b8; --red:#f87171; --green:#4ade80; --cyan:#38bdf8; --amber:#fbbf24; }}
    * {{ box-sizing:border-box; margin:0; padding:0; }}
    body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); padding:2rem 1rem; line-height:1.55; }}
    .wrap {{ max-width:1060px; margin:0 auto; }}
    header {{ border-bottom:1px solid var(--border); padding-bottom:1.25rem; margin-bottom:1.5rem; display:flex; flex-wrap:wrap; justify-content:space-between; gap:1rem; align-items:flex-end; }}
    .eyebrow {{ font-size:0.75rem; font-weight:700; letter-spacing:0.08em; text-transform:uppercase; color:var(--cyan); margin-bottom:0.35rem; }}
    h1 {{ font-size:1.85rem; font-weight:800; }}
    .nav {{ display:flex; gap:0.6rem; flex-wrap:wrap; }}
    .nav a {{ text-decoration:none; color:var(--text); background:var(--panel); border:1px solid var(--border); padding:0.5rem 0.9rem; border-radius:0.5rem; font-size:0.85rem; font-weight:600; }}
    .nav a:hover {{ border-color:var(--cyan); color:var(--cyan); }}
    .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:1rem; margin-bottom:1.5rem; }}
    .card {{ background:var(--panel); border:1px solid var(--border); border-radius:0.75rem; padding:1.15rem; }}
    .card-label {{ font-size:0.78rem; color:var(--muted); text-transform:uppercase; letter-spacing:0.05em; }}
    .card-val {{ font-size:1.7rem; font-weight:800; margin:0.25rem 0; }}
    .green {{ color:var(--green); }}
    .red {{ color:var(--red); }}
    .cyan {{ color:var(--cyan); }}
    .amber {{ color:var(--amber); }}
    .split {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:1rem; margin-bottom:1.5rem; }}
    .col-head {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:0.8rem; font-weight:700; font-size:1.05rem; }}
    .pill {{ font-size:0.74rem; padding:0.18rem 0.55rem; border-radius:999px; font-weight:700; border:1px solid var(--border); }}
    .pill.bad {{ color:var(--red); border-color:rgba(248,113,113,0.4); }}
    .pill.good {{ color:var(--green); border-color:rgba(74,222,128,0.4); }}
    ul.metrics {{ list-style:none; display:grid; gap:0.5rem; font-size:0.92rem; }}
    ul.metrics li {{ display:flex; justify-content:space-between; border-bottom:1px dashed var(--border); padding-bottom:0.4rem; }}
    .bars {{ display:grid; gap:0.75rem; margin-top:0.5rem; }}
    .bar-row {{ display:grid; gap:0.25rem; font-size:0.85rem; }}
    .track {{ background:#020617; border:1px solid var(--border); height:20px; border-radius:999px; overflow:hidden; }}
    .fill-before {{ background:linear-gradient(90deg,#ef4444,#f87171); height:100%; width:100%; }}
    .fill-after {{ background:linear-gradient(90deg,#22c55e,#4ade80); height:100%; width:{replay_bar_pct:.1f}%; }}
    pre {{ background:#020617; border:1px solid var(--border); border-radius:0.5rem; padding:0.75rem; font-size:0.78rem; overflow-x:auto; white-space:pre-wrap; word-break:break-word; margin-top:0.5rem; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <div class="eyebrow">Rerunner Live Verification Demo</div>
        <h1>Before vs After: Deterministic AI Agent CI</h1>
      </div>
      <div class="nav">
        <a href="{trace_href}">Inspect Flight Trace &rarr;</a>
        <a href="{cost_href}">Cost &amp; ROI Report &rarr;</a>
      </div>
    </header>

    <section class="kpis">
      <div class="card">
        <div class="card-label">Replay Speedup</div>
        <div class="card-val green">{summary.speedup:,.1f}x Faster</div>
        <div class="card-label">{summary.before_ms:.1f} ms live &rarr; {summary.after_ms:.2f} ms offline</div>
      </div>
      <div class="card">
        <div class="card-label">CI Token Cost</div>
        <div class="card-val cyan">$0.00 / run</div>
        <div class="card-label">Saved {summary.tokens_before:,} tokens (~${summary.estimated_cost_usd:.4f})</div>
      </div>
      <div class="card">
        <div class="card-label">DB Mutations in Replay</div>
        <div class="card-val green">{summary.db_writes_after} writes</div>
        <div class="card-label">Fail-closed @side_effect guard: {"Active" if summary.fail_closed_caught else "Inactive"}</div>
      </div>
      <div class="card">
        <div class="card-label">Integrity &amp; Secret Leaks</div>
        <div class="card-val amber">{summary.security_leak_count} leaks</div>
        <div class="card-label">Zstd: {summary.raw_bytes:,} B &rarr; {summary.compressed_bytes:,} B ({ratio_pct:.1f}% smaller)</div>
      </div>
    </section>

    <section class="split">
      <div class="card">
        <div class="col-head"><span>BEFORE Rerunner (Unprotected Live Run)</span><span class="pill bad">Flaky &amp; Costly</span></div>
        <ul class="metrics">
          <li><span>Outbound Network Calls</span><strong class="red">{summary.http_calls_before} live HTTP calls (incl. 429 retry)</strong></li>
          <li><span>Wall Clock Duration</span><strong class="red">{summary.before_ms:.1f} ms</strong></li>
          <li><span>LLM Tokens Consumed</span><strong class="red">{summary.tokens_before:,} tokens (~${summary.estimated_cost_usd:.4f})</strong></li>
          <li><span>Real Side-Effects Executed</span><strong class="red">{summary.db_writes_before} refund write</strong></li>
          <li><span>Auth Header &amp; PII Exposure</span><strong class="red">Raw credentials in wire logs</strong></li>
          <li><span>Trace Integrity Check</span><strong class="red">Unverified plain logs</strong></li>
        </ul>
      </div>

      <div class="card">
        <div class="col-head"><span>AFTER Rerunner (Air-Gapped Replay)</span><span class="pill good">Deterministic CI</span></div>
        <ul class="metrics">
          <li><span>Outbound Network Calls</span><strong class="green">{summary.http_calls_after} calls (Air-Gapped Verified)</strong></li>
          <li><span>Wall Clock Duration</span><strong class="green">{summary.after_ms:.2f} ms</strong></li>
          <li><span>LLM Tokens Consumed</span><strong class="green">0 tokens ($0.00)</strong></li>
          <li><span>Real Side-Effects Executed</span><strong class="green">{summary.db_writes_after} writes (Stubbed &amp; Fail-Closed)</strong></li>
          <li><span>Auth Header &amp; PII Audit</span><strong class="green">{summary.security_leak_count} leaks detected (Auto-Scrubbed)</strong></li>
          <li><span>SHA-256 Hash Chain</span><strong class="green">Verified + Tamper Rejected</strong></li>
        </ul>
      </div>
    </section>

    <section class="card" style="margin-bottom:1.5rem;">
      <div class="col-head"><span>Execution Latency Comparison</span></div>
      <div class="bars">
        <div class="bar-row">
          <div>BEFORE — Live Network + 429 Retry ({summary.before_ms:.1f} ms)</div>
          <div class="track"><div class="fill-before"></div></div>
        </div>
        <div class="bar-row">
          <div>AFTER — Offline Rerunner Cassette Replay ({summary.after_ms:.2f} ms)</div>
          <div class="track"><div class="fill-after"></div></div>
        </div>
      </div>
    </section>

    <section class="split">
      <div class="card">
        <div class="col-head"><span>Auto-Redacted Cassette Payload</span><span class="pill good">0 Leaks</span></div>
        <pre>{redacted_text}</pre>
      </div>
      <div class="card">
        <div class="col-head"><span>Tamper Detection Proof (1-Line Edit Rejected)</span><span class="pill good">Verified</span></div>
        <pre>{tamper_text}</pre>
      </div>
    </section>
  </div>
</body>
</html>
"""


def run_visual_demo(
    out_dir: Path | None = None,
    step_latency_ms: float = 120.0,
) -> DemoSummary:
    """Run live Before vs Air-Gapped After demo and write terminal/HTML artifacts."""
    target_dir = (
        out_dir if out_dir is not None else Path(tempfile.gettempdir()) / "rerunner_visual_demo"
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    cassette_path = target_dir / "billing_agent_demo.jsonl.zst"
    if cassette_path.exists():
        cassette_path.unlink()

    # Phase 1: BEFORE — Live agent hitting upstream APIs, retries, and DB writes
    _LEDGER.writes = 0
    live_transport = _SimulatedUpstreamLLM(step_latency_ms=step_latency_ms)
    t0 = time.perf_counter()
    with record(cassette_path) as sess:
        sess.transport.real_transport = live_transport
        live_out = _run_billing_agent(sess.get_client())
    before_ms = (time.perf_counter() - t0) * 1000.0
    db_writes_before = _LEDGER.writes
    http_calls_before = live_transport.calls

    # Phase 2: AFTER — Air-gapped offline replay (0 network, 0 DB writes, fail-closed)
    _LEDGER.writes = 0
    t0 = time.perf_counter()
    with replay(cassette_path) as sess:
        sess.transport.real_transport = _AirGappedTransport()
        replay_out = _run_billing_agent(sess.get_client())
        fail_closed_caught = False
        try:
            send_ops_escalation("#oncall-alerts")
        except SideEffectError:
            fail_closed_caught = True
    after_ms = (time.perf_counter() - t0) * 1000.0
    assert replay_out == live_out

    # Phase 3: Integrity, Security Audit, Compression & Visual Reports
    verified_cassette = Cassette.load(cassette_path, verify_integrity=True)
    audit = verify_cassette_report(cassette_path, strict_security=True)
    stats = usage_stats(verified_cassette, cassette_path)
    raw_bytes, tamper_error = _measure_raw_and_verify_tamper(verified_cassette, target_dir)
    compressed_bytes = cassette_path.stat().st_size
    redacted_snippet = _extract_redacted_snippet(verified_cassette)

    trace_report_path = export_trace_html_report(cassette_path, target_dir / "flight_trace.html")
    cost_report_path = export_cost_html_report(
        output_path=target_dir / "cost_report.html",
        cassette_count=1,
        total_steps=int(stats["total_steps"]),
        total_http=int(stats["http_steps"]),
        total_tools=int(stats["side_effect_steps"]),
        total_tokens=int(stats["total_tokens"]),
        prompt_tokens=int(stats["prompt_tokens"]),
        completion_tokens=int(stats["completion_tokens"]),
        estimated_cost_usd=float(stats["estimated_cost_usd"]),
        latency_sec=round(before_ms / 1000.0, 2),
        target_label="Billing Support Agent (Before vs After Demo)",
    )

    summary = DemoSummary(
        before_ms=before_ms,
        after_ms=after_ms,
        speedup=before_ms / max(after_ms, 0.01),
        http_calls_before=http_calls_before,
        http_calls_after=0,
        tokens_before=int(stats["total_tokens"]),
        estimated_cost_usd=float(stats["estimated_cost_usd"]),
        db_writes_before=db_writes_before,
        db_writes_after=_LEDGER.writes,
        fail_closed_caught=fail_closed_caught,
        security_leak_count=len(audit["leaks"]),
        raw_bytes=raw_bytes,
        compressed_bytes=compressed_bytes,
        tamper_error=tamper_error,
        redacted_snippet=redacted_snippet,
        cassette_path=cassette_path,
        dashboard_path=target_dir / "before_after_demo.html",
        trace_report_path=trace_report_path,
        cost_report_path=cost_report_path,
    )
    summary.dashboard_path.write_text(_build_before_after_html(summary), encoding="utf-8")
    return summary


def _render_terminal_summary(summary: DemoSummary) -> None:
    """Display crisp Before vs After comparison table and report paths in terminal."""
    console.print(
        Panel.fit(
            "[bold cyan]Rerunner — Visual Before vs After Live Demo[/bold cyan]\n"
            "[dim]4-step billing support agent with HTTP 429 retry, PII/secrets, and @side_effect refund[/dim]",
            border_style="cyan",
        )
    )

    table = Table(show_header=True, header_style="bold magenta")
    table.add_column("Dimension", style="bold white")
    table.add_column("BEFORE (Unprotected Live)", style="red")
    table.add_column("AFTER (Rerunner Air-Gapped Replay)", style="green")

    table.add_row(
        "Execution Time",
        f"{summary.before_ms:.1f} ms",
        f"{summary.after_ms:.2f} ms ({summary.speedup:,.1f}x faster)",
    )
    table.add_row(
        "Outbound Network",
        f"{summary.http_calls_before} live HTTP calls (incl. 429)",
        f"{summary.http_calls_after} network calls (air-gapped)",
    )
    table.add_row(
        "Tokens & API Cost",
        f"{summary.tokens_before:,} tokens (~${summary.estimated_cost_usd:.4f})",
        "0 tokens ($0.00)",
    )
    table.add_row(
        "DB Refund Side-Effect",
        f"{summary.db_writes_before} live DB write",
        f"{summary.db_writes_after} DB writes (unrecorded blocked: {summary.fail_closed_caught})",
    )
    table.add_row(
        "Secrets & PII",
        "Bearer token & email on wire",
        f"{summary.security_leak_count} leaks in strict security scan",
    )
    table.add_row(
        "Integrity & Size",
        f"Unverified ({summary.raw_bytes:,} B JSONL)",
        f"SHA-256 verified + tamper caught ({summary.compressed_bytes:,} B .zst)",
    )
    console.print(table)
    console.print(
        f"\n[bold green]Dashboard HTML:[/] {summary.dashboard_path.resolve()}",
        soft_wrap=True,
    )
    console.print(
        f"[bold cyan]Flight Trace HTML:[/] {summary.trace_report_path.resolve()}",
        soft_wrap=True,
    )
    console.print(
        f"[bold yellow]Cost & ROI HTML:[/]   {summary.cost_report_path.resolve()}",
        soft_wrap=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Rerunner Visual Before vs After Live Demo")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Directory to write generated HTML dashboards and demo cassette.",
    )
    parser.add_argument(
        "--step-ms",
        type=float,
        default=120.0,
        help="Simulated per-call upstream LLM latency in ms (default: 120.0).",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open before_after_demo.html automatically in your default web browser.",
    )
    args = parser.parse_args()

    summary = run_visual_demo(out_dir=args.out_dir, step_latency_ms=args.step_ms)
    _render_terminal_summary(summary)
    if args.open:
        webbrowser.open(summary.dashboard_path.resolve().as_uri())


if __name__ == "__main__":
    main()
