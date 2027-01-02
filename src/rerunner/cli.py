"""Command-line interface for Rerunner built with Typer and Rich."""

from __future__ import annotations

import csv
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rerunner.cassette import Cassette
from rerunner.cassette_ops import (
    _diff_loaded_cassettes_report,
    diff_cassettes_report,
    estimate_entry_cost_usd,
    extract_detailed_tokens_from_body,
    extract_entry_info,
    extract_model_from_bodies,
    extract_tokens_from_body,
    filter_cassette,
    merge_cassettes,
    scrub_cassette_file,
    split_cassette,
    verify_cassette_report,
)
from rerunner.config import DEFAULT_CASSETTE_DIR, config_cassette_dir
from rerunner.fuzz import FaultStrategy, fuzz_cassette
from rerunner.integrity import (
    compute_merkle_root,
    generate_ed25519_keypair,
    sign_merkle_root_ed25519,
    verify_merkle_root_ed25519,
)
from rerunner.load_gen import MAX_CONCURRENCY, generate_load
from rerunner.mcp_server import serve_stdio
from rerunner.models import CassetteEntry
from rerunner.proxy_server import RerunnerProxyServer
from rerunner.reports import (
    collect_stats,
    compare_cost_regression,
    doctor_sarif,
    export_cost_html_report,
    export_trace_html_report,
    generate_savings_markdown,
)
from rerunner.setup_wizard import configure_clients

_extract_detailed_tokens_from_body = extract_detailed_tokens_from_body
_extract_tokens_from_body = extract_tokens_from_body
_extract_entry_info = extract_entry_info


app = typer.Typer(
    name="rerunner",
    help="Deterministic flight recorder, replay engine, and CI test runner for AI agents.",
    add_completion=False,
)
console = Console()


def version_callback(value: bool) -> None:
    if value:
        from rerunner._version import get_version

        ver = get_version()
        console.print(f"[bold cyan]rerunner[/] version [bold green]{ver}[/]")
        raise typer.Exit()


@app.callback()
def main(
    version: bool | None = typer.Option(
        None,
        "--version",
        "-v",
        help="Show application version and exit.",
        callback=version_callback,
        is_eager=True,
    ),
) -> None:
    """Deterministic flight recorder, replay engine, and CI test runner for AI agents."""


@app.command()
def inspect(
    cassette_path: Path = typer.Argument(
        ..., help="Path to a cassette file (.zst, .gz, .jsonl, .json)"
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        "-n",
        min=1,
        help="Maximum number of steps to display.",
    ),
    offset: int = typer.Option(
        0,
        "--offset",
        min=0,
        help="Zero-based offset into the filtered step list.",
    ),
    entry_type: str | None = typer.Option(
        None,
        "--entry-type",
        "-t",
        help="Filter steps by type (http, tool, side_effect).",
    ),
    export_html: Path | None = typer.Option(
        None,
        "--export-html",
        help="Export a standalone interactive HTML flight trace viewer.",
    ),
) -> None:
    """Inspect and summarize the contents of a recorded cassette."""
    try:
        cassette = Cassette.load(cassette_path, verify_integrity=False)
    except Exception as exc:
        console.print(f"[bold red]Failed to load cassette:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if export_html is not None:
        out_path = export_trace_html_report(cassette_path, export_html)
        console.print(f"[bold green]✔ Interactive flight trace exported to:[/] {out_path}")

    entries = cassette.entries
    if entry_type:
        norm = entry_type.strip().lower()
        if norm in ("tool", "side_effect"):
            entries = [e for e in entries if e.entry_type in ("tool", "side_effect")]
        elif norm == "http":
            entries = [e for e in entries if e.entry_type == "http"]
        else:
            console.print(
                f"[bold red]Invalid --entry-type '{entry_type}'. Use http, tool, or side_effect.[/]"
            )
            raise typer.Exit(code=1)

    total_filtered = len(entries)
    sliced = entries[offset : offset + limit] if limit is not None else entries[offset:]

    console.print(
        Panel(
            f"[bold cyan]File:[/] {cassette_path}\n"
            f"[bold cyan]Format Version:[/] {cassette.metadata.format_version}\n"
            f"[bold cyan]Hash Algorithm:[/] {cassette.metadata.hash_algorithm}\n"
            f"[bold cyan]Total Steps:[/] {len(cassette.entries)}",
            title="[bold green]Rerunner Cassette Summary[/]",
            border_style="green",
        )
    )

    if not sliced:
        console.print("[yellow]Cassette contains no matching recorded steps.[/]")
        return

    table = Table(
        title="Recorded Execution Steps",
        show_header=True,
        header_style="bold magenta",
        expand=True,
    )
    table.add_column("Step", style="dim", width=4, no_wrap=True)
    table.add_column("Type", width=5, no_wrap=True)
    table.add_column(
        "Method / URL / Function",
        justify="left",
        overflow="fold",
        no_wrap=False,
        min_width=20,
    )
    table.add_column("Status", width=6, no_wrap=True)
    table.add_column("Stream", width=6, no_wrap=True)
    table.add_column("Tokens", justify="right", width=6, no_wrap=True)
    table.add_column("Latency", justify="right", width=7, no_wrap=True)

    for entry in sliced:
        info = _extract_entry_info(entry)
        tokens_str = f"{info['tokens']:,}" if info["tokens"] is not None else "-"
        table.add_row(
            str(info["step"]),
            info["type"],
            info["target"],
            info["status"],
            info["streaming"],
            tokens_str,
            info["latency"],
        )

    console.print(table)
    if limit is not None and offset + len(sliced) < total_filtered:
        console.print(
            f"[dim]Showing {len(sliced)} of {total_filtered} matching steps "
            f"(offset={offset}). Use --offset {offset + limit} to see more.[/]"
        )


@app.command()
def verify(
    cassette_path: Path = typer.Argument(
        ..., help="Path to a cassette file, or a directory of cassettes"
    ),
    strict_security: bool = typer.Option(
        True,
        "--strict/--no-strict",
        help="Fail with exit code 1 if unredacted API keys or PII are found.",
    ),
) -> None:
    """Verify cryptographic integrity, scan for leaked API keys/PII, and display savings summary.

    When given a directory, every cassette inside it (recursively) is verified; the
    command exits with code 1 on the first failing cassette.
    """
    if cassette_path.is_dir():
        cassette_files: list[Path] = []
        for ext in ("*.zst", "*.gz", "*.jsonl", "*.json"):
            cassette_files.extend(cassette_path.glob(f"**/{ext}"))
        cassette_files = sorted(dict.fromkeys(cassette_files))
        if not cassette_files:
            console.print(f"[bold red]Error:[/] No cassette files found in {cassette_path}")
            sys.exit(1)
        for cassette_file in cassette_files:
            console.print(f"[bold]Verifying {cassette_file}[/]")
            _verify_single_cassette(cassette_file, strict_security)
        return
    _verify_single_cassette(cassette_path, strict_security)


def _verify_single_cassette(cassette_path: Path, strict_security: bool) -> None:
    """Verify one cassette file and print its integrity, security, and savings report."""
    try:
        report = verify_cassette_report(cassette_path, strict_security=strict_security)
    except Exception as exc:
        console.print(f"[bold red]Error loading cassette:[/] {exc}")
        sys.exit(1)

    if not report["integrity_valid"]:
        console.print(f"[bold red]❌ INTEGRITY FAILURE:[/] {report['integrity_error']}")
        sys.exit(1)
    console.print(
        f"[bold green]✔ Cryptographic integrity verified successfully ({report['total_steps']} chained steps).[/]"
    )

    all_leaks: list[str] = report["leaks"]
    if all_leaks:
        console.print("[bold red]❌ SECURITY WARNING - Leaks Detected:[!]")
        for leak in all_leaks:
            console.print(f"  [red]• {leak}[/]")
        if strict_security:
            console.print(
                "[bold red]Failing verification due to detected unredacted sensitive data.[/]"
            )
            sys.exit(1)
    else:
        console.print(
            "[bold green]✔ Security scan passed: Zero leaked API keys or PII detected.[/]"
        )

    summary_table = Table(
        title="Cassette Verification & Savings Summary", show_header=True, header_style="bold green"
    )
    summary_table.add_column("Property", style="cyan")
    summary_table.add_column("Value", style="bold yellow")
    summary_table.add_row("Cassette File", cassette_path.name)
    summary_table.add_row("Total Steps", str(report["total_steps"]))
    summary_table.add_row("HTTP Requests", str(report["http_steps"]))
    summary_table.add_row("Side Effects", str(report["side_effect_steps"]))
    summary_table.add_row("SHA-256 Hash Chaining", "Verified ✔")
    summary_table.add_row("PII / Secret Redaction", "Passed ✔" if not all_leaks else "Failed ❌")
    summary_table.add_row("Estimated Tokens Saved", f"{report['estimated_tokens_saved']:,}")
    summary_table.add_row("Estimated API Cost Saved", f"${report['estimated_cost_saved_usd']:.4f}")
    summary_table.add_row(
        "Estimated CI Time Saved", f"{report['estimated_time_saved_seconds']:.1f}s"
    )

    console.print(summary_table)
    console.print("[bold green]✔ Cassette verified successfully! Ready for Git commit.[/]")


_DIFF_PREVIEW_LIMIT = 4000


def _diff_entry_details(entry: CassetteEntry | None) -> tuple[str, str, str, int | None]:
    """Return the display target, input, output, and recorded token count."""
    if entry is None:
        return "<Missing>", "<Missing>", "<Missing>", None

    info = extract_entry_info(entry)
    target = f"{info['target']} [{info['status']}]"
    input_text = output_text = "<Not recorded>"
    if entry.entry_type == "http":
        if entry.request is not None:
            input_text = entry.request.body
        if entry.response is not None:
            response = entry.response
            output_text = response.body
            if response.chunks:
                chunks = "".join(response.chunks)
                if not output_text:
                    output_text = chunks
                elif chunks != output_text:
                    output_text += "\nRecorded chunks:\n" + chunks
    elif entry.entry_type in ("side_effect", "tool"):
        input_text = json.dumps(
            {"args": entry.side_effect_args, "kwargs": entry.side_effect_kwargs},
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )
        output_text = json.dumps(
            {"result": entry.side_effect_result, "exception": entry.side_effect_exception},
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )
    tokens = info["tokens"]
    return target, input_text, output_text, tokens if isinstance(tokens, int) else None


def _diff_display_text(value: str) -> str:
    """Make non-printable characters visible without changing the compared value."""
    return "".join(
        char
        if char.isprintable() or char in "\n\t"
        else char.encode("unicode_escape").decode("ascii")
        for char in value
    )


def _diff_preview(value: str) -> str:
    if len(value) > _DIFF_PREVIEW_LIMIT:
        return _diff_display_text(value[:_DIFF_PREVIEW_LIMIT]) + "\n... (preview truncated)"
    return _diff_display_text(value) if value else "<Empty>"


def _diff_interactive() -> bool:
    return console.is_terminal and sys.stdin.isatty()


def _render_diff_step(c1: Cassette, c2: Cassette, report: dict[str, Any], index: int) -> None:
    total = len(report["steps"])
    entry_a = c1.entries[index] if index < len(c1.entries) else None
    entry_b = c2.entries[index] if index < len(c2.entries) else None
    target_a, input_a, output_a, tokens_a = _diff_entry_details(entry_a)
    target_b, input_b, output_b, tokens_b = _diff_entry_details(entry_b)
    metadata = report["steps"][index]

    console.print(Text(f"Cassette Diff Viewer — Step {index + 1} / {total}", style="bold cyan"))
    if metadata["drift"]:
        console.print(
            Text(
                "Structural drift: " + _diff_display_text(", ".join(metadata["reasons"])),
                style="yellow",
            )
        )
    else:
        console.print(Text("No structural drift at this step", style="green"))

    fields = [
        ("Target", target_a, target_b),
        ("Input", input_a, input_b),
        ("Output", output_a, output_b),
        (
            "Recorded tokens",
            str(tokens_a) if tokens_a is not None else "<Not recorded>",
            str(tokens_b) if tokens_b is not None else "<Not recorded>",
        ),
    ]
    name_a = _diff_display_text(c1.path.name)
    name_b = _diff_display_text(c2.path.name)
    headings = (Text(f"A: {name_a}"), Text(f"B: {name_b}"))
    if console.width >= 60:
        table = Table(expand=True)
        table.add_column("Field", width=16)
        table.add_column(headings[0], ratio=1)
        table.add_column(headings[1], ratio=1)
        for field, a, b in fields:
            changed = a != b
            table.add_row(
                Text(
                    f"{field} changed" if changed else field, style="bold yellow" if changed else ""
                ),
                Text(_diff_preview(a), style="red" if changed else ""),
                Text(_diff_preview(b), style="green" if changed else ""),
            )
        console.print(table)
    else:
        for field, a, b in fields:
            changed = a != b
            console.print(
                Text(
                    f"{field} changed" if changed else field, style="bold yellow" if changed else ""
                )
            )
            console.print(Text(f"A ({name_a}): {_diff_preview(a)}", style="red" if changed else ""))
            console.print(
                Text(f"B ({name_b}): {_diff_preview(b)}", style="green" if changed else "")
            )

    console.print(
        Text(
            f"Step token delta: {(tokens_b or 0) - (tokens_a or 0):+,} | "
            f"Total token delta: {report['token_delta']:+,} (recorded usage only)"
        )
    )


def _run_diff_view(c1: Cassette, c2: Cassette, report: dict[str, Any], step: int | None) -> None:
    total = len(report["steps"])
    if not total:
        if step is not None:
            raise typer.BadParameter("Both cassettes have no recorded steps.", param_hint="--step")
        console.print(Text("Cassette Diff Viewer — Both cassettes have no recorded steps"))
        console.print(Text(f"Total token delta: {report['token_delta']:+,} (recorded usage only)"))
        return
    if step is not None and step > total:
        raise typer.BadParameter(
            f"Expected a recorded step from 1 to {total}.", param_hint="--step"
        )

    index = (step or 1) - 1
    _render_diff_step(c1, c2, report, index)
    if not _diff_interactive():
        if total > 1:
            console.print("Use --step N to view another recorded step.")
        return

    while True:
        try:
            choice = console.input("Next (n), Previous (p), Quit (q): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return
        if choice == "q":
            return
        if choice == "n":
            if index == total - 1:
                console.print("Already at last step.")
                continue
            index += 1
        elif choice == "p":
            if index == 0:
                console.print("Already at first step.")
                continue
            index -= 1
        else:
            console.print("Enter n, p, or q.")
            continue
        _render_diff_step(c1, c2, report, index)


@app.command()
def diff(
    cassette_a: Path = typer.Argument(..., help="First cassette file"),
    cassette_b: Path = typer.Argument(..., help="Second cassette file"),
    fail_on_drift: bool = typer.Option(
        False,
        "--fail-on-drift",
        help="Exit with code 1 if structural drift is detected between the cassettes.",
    ),
    tui: bool = typer.Option(False, "--tui", help="Browse a side-by-side cassette comparison."),
    step: int | None = typer.Option(
        None, "--step", min=1, help="Initial one-based step for --tui."
    ),
) -> None:
    """Compare cassettes and highlight added steps in green and removed steps in red."""
    if step is not None and not tui:
        raise typer.BadParameter("--step requires --tui.", param_hint="--step")
    try:
        if tui:
            c1 = Cassette.load(cassette_a, verify_integrity=False)
            c2 = Cassette.load(cassette_b, verify_integrity=False)
            report = _diff_loaded_cassettes_report(c1, c2)
        else:
            report = diff_cassettes_report(cassette_a, cassette_b)
    except Exception as exc:
        if tui:
            console.print(
                Text(
                    f"Error loading cassettes for comparison: {_diff_display_text(str(exc))}",
                    style="bold red",
                )
            )
        else:
            console.print(f"[bold red]Error loading cassettes for comparison:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if tui:
        _run_diff_view(c1, c2, report, step)
        _finish_diff(report["has_drift"], fail_on_drift)
        return

    table = Table(title="Cassette Comparison Diff", show_header=True, header_style="bold cyan")
    table.add_column("Step", width=6)
    table.add_column("Type", width=8)
    table.add_column(f"{cassette_a.name}", style="yellow")
    table.add_column(f"{cassette_b.name}", style="green")
    table.add_column("Drift Status", width=18)

    for step in report["steps"]:
        target1 = (
            f"{step['a_target']} [{step['a_status']}]" if step["a_target"] else "[red]<Missing>[/]"
        )
        target2 = (
            f"{step['b_target']} [{step['b_status']}]" if step["b_target"] else "[red]<Missing>[/]"
        )
        if step["b_target"] is None:
            target1 = f"[red]{target1}[/]"
        drift_color = "green" if step["a_target"] is None else "red"
        drift_badge = (
            f"[{drift_color}]{', '.join(step['reasons'])}[/]"
            if step["drift"]
            else "[green]MATCH[/]"
        )
        table.add_row(str(step["index"]), step["type"], target1, target2, drift_badge)

    console.print(table)

    token_delta = report["token_delta"]
    sign = "+" if token_delta > 0 else ""
    has_drift = report["has_drift"]

    summary_panel = Panel(
        f"[bold cyan]Cassette A:[/] {cassette_a} ({report['steps_a']} steps, {report['tokens_a']:,} tokens)\n"
        f"[bold cyan]Cassette B:[/] {cassette_b} ({report['steps_b']} steps, {report['tokens_b']:,} tokens)\n"
        f"[bold cyan]Token Delta:[/] {sign}{token_delta:,} tokens\n"
        f"[bold cyan]Added Steps:[/] {report['added_steps']} | [bold cyan]Removed Steps:[/] {report['removed_steps']}\n"
        f"[bold cyan]Prompt Modifications:[/] {report['prompt_diffs']} | [bold cyan]Status Diffs:[/] {report['status_diffs']}",
        title="[bold green]Drift & Delta Summary[/]",
        border_style="cyan" if not has_drift else "red",
    )
    console.print(summary_panel)
    _finish_diff(has_drift, fail_on_drift)


def _finish_diff(has_drift: bool, fail_on_drift: bool) -> None:
    if has_drift:
        if fail_on_drift:
            console.print("[bold red]❌ Structural drift detected between cassettes![/]")
            raise typer.Exit(code=1)
        console.print("[bold yellow]✔ Diff complete (drift detected).[/]")
    else:
        console.print("[bold green]✔ Cassettes are structurally identical.[/]")


@app.command()
def stats(
    cassette_path: Path = typer.Argument(
        ..., help="Local cassette file or directory to scan recursively"
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        "-j",
        help="Output cassette statistics as JSON to stdout.",
    ),
    output_format: str = typer.Option(
        "table",
        "--format",
        "-f",
        help="Output format: table, json or csv.",
        case_sensitive=False,
    ),
) -> None:
    """Summarize cassette health, token usage, estimated cost, storage and latency."""
    fmt = "json" if json_output else output_format.lower()
    if fmt not in ("table", "json", "csv"):
        raise typer.BadParameter("must be one of: table, json, csv", param_hint="--format")
    try:
        data = collect_stats(cassette_path)
    except (OSError, ValueError) as exc:
        typer.echo(f"Error loading cassette: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if fmt == "json":
        typer.echo(json.dumps(data, indent=2, default=str))
        return

    if fmt == "csv":
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(
            [
                "model",
                "calls",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "estimated_cost_usd",
                "p50_ms",
                "p95_ms",
            ]
        )
        for row in data["models"]:
            writer.writerow(
                [
                    row["model"],
                    row["calls"],
                    row["prompt_tokens"],
                    row["completion_tokens"],
                    row["total_tokens"],
                    row["estimated_cost_usd"],
                    "" if row["p50_ms"] is None else row["p50_ms"],
                    "" if row["p95_ms"] is None else row["p95_ms"],
                ]
            )
        latency = data["latency_ms"]
        writer.writerow(
            [
                "TOTAL",
                data["calls"],
                data["prompt_tokens"],
                data["completion_tokens"],
                data["total_tokens"],
                data["estimated_cost_usd"],
                "" if latency["p50"] is None else latency["p50"],
                "" if latency["p95"] is None else latency["p95"],
            ]
        )
        return

    stats_table = Table(
        title="CI Replay Efficiency & Savings", show_header=True, header_style="bold green"
    )
    stats_table.add_column("Metric", style="cyan")
    stats_table.add_column("Value", style="bold yellow")

    stats_table.add_row("Cassettes", str(data["cassettes"]))
    stats_table.add_row("Tool steps / MCP subset", f"{data['tool_steps']} / {data['mcp_steps']}")
    stats_table.add_row(
        "HTTP statuses",
        ", ".join(f"{code}: {count}" for code, count in data["status_codes"].items()) or "-",
    )
    groups = data["status_groups"]
    stats_table.add_row("2xx / 429 / 5xx", f"{groups['2xx']} / {groups['429']} / {groups['5xx']}")
    stats_table.add_row("Timeouts / stream aborts", f"{data['timeouts']} / {data['stream_aborts']}")
    storage = data["storage"]
    stats_table.add_row(
        "Bytes on disk / uncompressed",
        f"{storage['on_disk_bytes']:,} / {storage['uncompressed_bytes']:,}",
    )
    stats_table.add_row("Compression ratio", f"{storage['compression_ratio']:.2f}x")
    stats_table.add_row("Total Recorded Steps", str(data["total_steps"]))
    stats_table.add_row("HTTP LLM Calls", str(data["calls"]))
    stats_table.add_row("Side-Effects Safely Stubbed", str(data["side_effect_steps"]))
    stats_table.add_row(
        "Prompt / Completion Tokens",
        f"{data['prompt_tokens']:,} / {data['completion_tokens']:,}",
    )
    stats_table.add_row("Estimated API Cost", f"${data['estimated_cost_usd']:.4f}")
    latency = data["latency_ms"]
    p50_text = "-" if latency["p50"] is None else f"{latency['p50']:.1f}"
    p95_text = "-" if latency["p95"] is None else f"{latency['p95']:.1f}"
    stats_table.add_row("Latency p50 / p95", f"{p50_text} / {p95_text} ms")
    stats_table.add_row("Estimated Tokens Saved", f"{data['estimated_tokens_saved']:,}")
    stats_table.add_row(
        "Estimated API Cost Saved (per test run)", f"${data['estimated_cost_saved_usd']:.4f}"
    )
    stats_table.add_row(
        "CI Pipeline Time Saved (per test run)", f"{data['estimated_time_saved_seconds']:.1f}s"
    )
    console.print(stats_table)

    if data["provider_models"]:
        model_table = Table(
            title="Usage by provider and model", show_header=True, header_style="bold cyan"
        )
        for column in (
            "Provider",
            "Model",
            "Calls",
            "Prompt",
            "Completion",
            "Cost (USD)",
            "p50 ms",
            "p95 ms",
        ):
            model_table.add_column(column)
        for row in data["provider_models"]:
            model_table.add_row(
                row["provider"],
                row["model"],
                str(row["calls"]),
                f"{row['prompt_tokens']:,}",
                f"{row['completion_tokens']:,}",
                f"{row['estimated_cost_usd']:.6f}",
                "-" if row["p50_ms"] is None else f"{row['p50_ms']:.1f}",
                "-" if row["p95_ms"] is None else f"{row['p95_ms']:.1f}",
            )
        console.print(model_table)


@app.command()
def play(
    cassette_path: Path = typer.Argument(..., help="Path to the .jsonl cassette file"),
) -> None:
    """Visually step through recorded agent steps in the terminal."""
    try:
        cassette = Cassette.load(cassette_path, verify_integrity=False)
    except Exception as exc:
        console.print(f"[bold red]Error loading cassette:[/] {exc}")
        sys.exit(1)

    console.print(
        Panel(
            f"[bold green]Replaying {len(cassette.entries)} recorded agent steps...[/]",
            title="📼 Flight Playback",
        )
    )

    for entry in cassette.entries:
        if entry.entry_type == "http" and entry.request and entry.response:
            console.print(
                Panel(
                    f"[bold yellow]Method:[/] {entry.request.method} {entry.request.url}\n"
                    f"[bold yellow]Response Code:[/] [green]{entry.response.status_code}[/]\n"
                    f"[dim]Body Preview:[/] {entry.response.body[:180]}...",
                    title=f"Step {entry.step}: LLM Network Interaction",
                    border_style="blue",
                )
            )
        elif entry.entry_type == "side_effect":
            console.print(
                Panel(
                    f"[bold cyan]Function:[/] {entry.side_effect_name}\n"
                    f"[bold cyan]Result:[/] {entry.side_effect_result}",
                    title=f"Step {entry.step}: Guarded Side-Effect",
                    border_style="magenta",
                )
            )


@app.command(name="load-gen")
def load_gen(
    cassette_path: Path = typer.Argument(..., help="Local cassette file to replay."),
    concurrency: int = typer.Option(
        1, "--concurrency", min=1, max=MAX_CONCURRENCY, help="Concurrent sessions."
    ),
    timeout: float = typer.Option(10.0, "--timeout", help="Socket I/O timeout in seconds."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable metrics."),
) -> None:
    """Stress-test local mock HTTP servers with concurrent recorded sessions."""
    try:
        report = generate_load(cassette_path, concurrency=concurrency, timeout=timeout)
    except Exception as exc:
        typer.echo(f"Load generation failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    metrics = asdict(report)
    if json_output:
        typer.echo(json.dumps(metrics))
    else:
        table = Table(title="Local replay load test")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        for key, value in metrics.items():
            table.add_row(key, f"{value:.3f}" if isinstance(value, float) else str(value))
        console.print(table)
    if report.failed:
        raise typer.Exit(code=1)


@app.command()
def fuzz(
    cassette_path: Path = typer.Argument(..., help="Local sanitized cassette."),
    output_path: Path = typer.Option(..., "--output", "-o", help="New cassette path."),
    strategy: FaultStrategy = typer.Option(..., "--strategy"),
    rate: float = typer.Option(1.0, "--rate", help="Probability per eligible response (0-1)."),
    seed: int = typer.Option(42, "--seed", help="Deterministic selection seed."),
) -> None:
    """Create an offline fault-injected variant without modifying the input."""
    try:
        report = fuzz_cassette(cassette_path, output_path, strategy=strategy, rate=rate, seed=seed)
    except Exception as exc:
        typer.echo(f"Fault injection failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(asdict(report)))


@app.command()
def chaos(
    cassette_path: Path = typer.Argument(..., help="Local sanitized cassette."),
    output_path: Path | None = typer.Option(None, "--output", "-o", help="New cassette path."),
    config: Path | None = typer.Option(None, "--config", help="YAML chaos policy."),
    rate_limit_rate: float | None = typer.Option(None, "--rate-limit-rate", min=0, max=1),
    retry_after: float | None = typer.Option(None, "--retry-after", min=0, max=60),
    latency_jitter_ms: int | None = typer.Option(None, "--latency-jitter-ms", min=0, max=60_000),
    seed: int | None = typer.Option(None, "--seed", help="Override the deterministic policy seed."),
) -> None:
    """Compile a deterministic offline resilience scenario into a new cassette."""
    from rerunner.chaos import Action, ChaosPolicy, Latency, Rule, compile_chaos_cassette

    try:
        if config is not None:
            if any(
                value is not None for value in (rate_limit_rate, retry_after, latency_jitter_ms)
            ):
                raise ValueError("--config cannot be combined with inline fault flags")
            policy = ChaosPolicy.from_yaml(config)
            if seed is not None:
                policy = policy.model_copy(update={"seed": seed})
        else:
            if retry_after is not None and rate_limit_rate is None:
                raise ValueError("--retry-after requires --rate-limit-rate")
            rules: list[Rule] = []
            if rate_limit_rate is not None:
                from math import isfinite
                from math import ceil

                if retry_after is not None and not isfinite(retry_after):
                    raise ValueError("--retry-after must be finite")
                rules.append(
                    Rule(
                        probability=rate_limit_rate,
                        action=Action(
                            inject_status=429,
                            headers={
                                "Retry-After": str(
                                    ceil(retry_after if retry_after is not None else 1)
                                )
                            },
                        ),
                    )
                )
            if latency_jitter_ms is not None:
                rules.append(Rule(latency=Latency(min_ms=0, max_ms=latency_jitter_ms)))
            policy = ChaosPolicy(seed=seed if seed is not None else 42, rules=rules)
        destination = output_path or cassette_path.with_name(
            cassette_path.stem + ".chaos" + cassette_path.suffix
        )
        report = compile_chaos_cassette(cassette_path, destination, policy=policy)
    except Exception as exc:
        typer.echo(f"Chaos scenario failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps({"output": str(destination), **asdict(report)}))


@app.command(name="export-otel")
def export_otel(
    cassette_path: Path = typer.Argument(..., help="Path to the .jsonl cassette file"),
    output_path: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Destination path for the OpenTelemetry JSON file. Defaults to stdout or <cassette>.otel.json",
    ),
    service_name: str = typer.Option(
        "rerunner-agent",
        "--service-name",
        "-s",
        help="Service name to attribute in OpenTelemetry resource attributes",
    ),
) -> None:
    """Export a recorded cassette into an OpenTelemetry (OTel) OTLP-compliant trace file."""
    from rerunner.otel import export_cassette_to_otel_file

    try:
        target = output_path or cassette_path.with_suffix(".otel.json")
        export_cassette_to_otel_file(cassette_path, target, service_name=service_name)

        console.print(
            Panel(
                f"[bold green]✔ Successfully exported cassette to OpenTelemetry trace format![/]\n"
                f"[bold cyan]Source:[/] {cassette_path}\n"
                f"[bold cyan]Destination:[/] {target}\n"
                f"[bold cyan]Service Name:[/] {service_name}\n"
                f"[dim]Compatible with Datadog, Jaeger, Grafana Tempo, and Dynatrace.[/]",
                title="🔭 OpenTelemetry Export",
                border_style="green",
            )
        )
    except Exception as exc:
        console.print(f"[bold red]Error exporting to OpenTelemetry:[/] {exc}")
        sys.exit(1)


@app.command(name="export-eval")
def export_eval(
    cassette_path: Path = typer.Argument(..., help="Path to the .jsonl cassette file"),
    output_path: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Destination path for exported file. Defaults to <cassette>.eval.jsonl (or .promptfoo.yaml / .deepeval.json)",
    ),
    format_type: str = typer.Option(
        "openai",
        "--format",
        "-f",
        help="Evaluation dataset format: 'openai', 'sharegpt', 'huggingface', 'promptfoo', or 'deepeval'",
    ),
) -> None:
    """Export recorded conversations from cassettes into LLM fine-tuning and evaluation datasets."""
    from rerunner.eval_exporter import export_cassette_to_eval_format

    supported_formats = ("openai", "sharegpt", "huggingface", "promptfoo", "deepeval")
    default_suffixes = {
        "promptfoo": ".promptfoo.yaml",
        "deepeval": ".deepeval.json",
    }

    try:
        if format_type not in supported_formats:
            console.print(
                f"[bold red]Unsupported format '[/]{format_type}[bold red]'. Must be 'openai', 'sharegpt', 'huggingface', 'promptfoo', or 'deepeval'.[/]"
            )
            raise typer.Exit(code=1)

        target = output_path or cassette_path.with_suffix(
            default_suffixes.get(format_type, ".eval.jsonl")
        )
        result = export_cassette_to_eval_format(cassette_path, target, format_type=format_type)  # type: ignore[arg-type]

        console.print(
            Panel(
                f"[bold green]✔ Successfully exported cassette to {format_type.upper()} eval format![/]\n"
                f"[bold cyan]Source:[/] {cassette_path}\n"
                f"[bold cyan]Destination:[/] {target}\n"
                f"[bold cyan]Total Records:[/] {result['exported_records']}\n"
                f"[dim]Ready for fine-tuning, OpenAI evals, Promptfoo, DeepEval, or Hugging Face dataset loading.[/]",
                title="🎯 LLM Eval & Fine-Tuning Export",
                border_style="green",
            )
        )
    except typer.Exit:
        raise
    except Exception as exc:
        console.print(f"[bold red]Error exporting eval dataset:[/] {exc}")
        sys.exit(1)


def _snapshot_cassette_mtimes(paths: list[Path]) -> dict[Path, float]:
    """Return a mapping of existing cassette paths to their modification times."""
    snapshot: dict[Path, float] = {}
    for p in paths:
        try:
            snapshot[p] = p.stat().st_mtime
        except OSError:
            snapshot[p] = -1.0
    return snapshot


def _run_doctor_audit(cassette_paths: list[Path], summary_only: bool) -> int:
    """Run doctor cassette audit and return exit code (0 on pass, 1 on failure)."""
    if summary_only:
        failures = 0
        compromised = 0
        for cassette_path in cassette_paths:
            try:
                report = verify_cassette_report(cassette_path, strict_security=True)
            except Exception:
                failures += 1
                continue

            if not report["valid"]:
                failures += 1
            if not report["integrity_valid"] or not report["security_passed"]:
                compromised += 1

        summary = Table(title="Cassette Audit Summary")
        summary.add_column("Metric")
        summary.add_column("Count", justify="right")
        summary.add_row("Total Cassettes", str(len(cassette_paths)))
        summary.add_row("Passed", str(len(cassette_paths) - failures))
        summary.add_row("Failed", str(failures))
        summary.add_row("Compromised", str(compromised))
        console.print(summary)
        return 1 if failures else 0

    failures = 0
    for cassette_path in cassette_paths:
        console.print(f"[bold cyan]Auditing cassette:[/] {cassette_path}")
        try:
            verify(cassette_path=cassette_path, strict_security=True)
        except SystemExit as exc:
            if exc.code != 0:
                failures += 1
    if failures:
        console.print(f"[bold red]Cassette audit failed for {failures} file(s).[/]")
        return 1
    console.print(f"[bold green]Cassette audit passed for {len(cassette_paths)} file(s).[/]")
    return 0


def _watch_doctor(
    cassette_paths: list[Path],
    summary_only: bool,
    interval: float = 1.0,
    max_polls: int | None = None,
) -> None:
    """Watch cassette files for changes and re-run `doctor` audits."""
    import time

    console.print(
        f"[bold cyan]Watching {len(cassette_paths)} cassette(s) every {interval:.1f}s "
        "(Ctrl+C to stop)...[/]"
    )
    last_mtimes = _snapshot_cassette_mtimes(cassette_paths)
    _run_doctor_audit(cassette_paths, summary_only)

    polls = 0
    try:
        while max_polls is None or polls < max_polls:
            time.sleep(interval)
            polls += 1
            current_mtimes = _snapshot_cassette_mtimes(cassette_paths)
            if current_mtimes != last_mtimes:
                last_mtimes = current_mtimes
                console.print("[bold yellow]Change detected — re-running cassette audit...[/]")
                _run_doctor_audit(cassette_paths, summary_only)
    except KeyboardInterrupt:
        console.print("[dim]Stopped watching.[/]")


@app.command()
def watch(
    paths: list[Path] | None = typer.Option(
        None, "--path", help="Local file or directory to watch (repeatable)."
    ),
    targets: list[str] | None = typer.Option(
        None, "--test-target", help="Local pytest path or node ID to run (repeatable)."
    ),
    interval: float = typer.Option(0.25, "--interval", help="Polling interval in seconds."),
    debounce: float = typer.Option(0.5, "--debounce", help="Quiet period in seconds."),
) -> None:
    """Re-run marked replay tests after saved source or cassette changes."""
    from rerunner._watch import (
        local_path,
        run_replay_tests,
        snapshot_paths,
        test_targets,
        validate_test_targets,
        watch_replay,
    )
    from rerunner.storage import is_remote_uri

    root = Path.cwd()
    try:
        if paths is None:
            paths = [Path("src"), Path("tests"), Path("cassettes")]
            cassette_dir = os.getenv("RERUNNER_CASSETTE_DIR") or config_cassette_dir()
            if cassette_dir and not is_remote_uri(cassette_dir):
                paths.append(Path(cassette_dir))
        watched = list(dict.fromkeys(local_path(root, p) for p in paths))
        explicit = validate_test_targets(root, targets or [])

        def run(changed: set[Path]) -> None:
            selected = test_targets(root, changed, explicit)
            try:
                selected = validate_test_targets(root, selected)
            except ValueError as exc:
                # A watched explicit target can be deleted or replaced by a
                # symlink while the command is running. Wait for the next edit.
                console.print(f"FAIL (test target): {exc}", markup=False)
                return
            description = ", ".join(selected) if selected else "all marked replay tests"
            console.print(f"Running: {description}", markup=False)
            result = run_replay_tests(root, selected)
            if result.exit_code == 5:
                status = "NO TESTS SELECTED"
            elif result.exit_code != 0:
                status = f"FAIL (exit {result.exit_code})"
            elif result.non_skipped is None:
                status = "FAIL (no valid test report)"
            elif result.non_skipped == 0:
                status = "NO NON-SKIPPED RESULTS"
            else:
                status = "PASS"
            console.print(f"{status} in {result.elapsed:.2f}s", markup=False)

        console.print("Watching local files (Ctrl+C to stop).")
        watch_replay(
            lambda: snapshot_paths(root, watched),
            run,
            interval=interval,
            debounce=debounce,
        )
    except KeyboardInterrupt:
        console.print("Stopped watching.")
    except (OSError, ValueError) as exc:
        console.print(f"Watch failed: {exc}", markup=False)
        raise typer.Exit(code=1) from exc


@app.command()
def doctor(
    cassette_paths: list[Path] | None = typer.Argument(
        None, help="Optional cassette files to audit for integrity and unredacted secrets."
    ),
    summary_only: bool = typer.Option(
        False,
        "--summary-only",
        "-s",
        help="Print only aggregate cassette verification results.",
    ),
    watch: bool = typer.Option(
        False,
        "--watch",
        "-w",
        help="Watch supplied cassette files and re-run audits on modification.",
    ),
    interval: float = typer.Option(
        1.0,
        "--interval",
        help="Polling interval in seconds when --watch is enabled.",
    ),
    output_format: str = typer.Option(
        "table", "--format", "-f", help="Audit output format: table or sarif."
    ),
) -> None:
    """Diagnose the environment, or audit supplied cassettes for integrity and secrets."""
    fmt = output_format.lower()
    if fmt not in ("table", "sarif"):
        raise typer.BadParameter("must be one of: table, sarif", param_hint="--format")
    if fmt == "sarif":
        if not cassette_paths or watch or summary_only:
            raise typer.BadParameter(
                "sarif requires cassette paths and cannot be used with --watch or --summary-only",
                param_hint="--format",
            )
        log = doctor_sarif(cassette_paths)
        typer.echo(json.dumps(log))
        if log["runs"][0]["results"]:
            raise typer.Exit(code=1)
        return
    if watch:
        if not cassette_paths:
            console.print("[bold red]--watch requires at least one cassette path.[/]")
            raise typer.Exit(code=1)
        _watch_doctor(cassette_paths, summary_only=summary_only, interval=interval)
        return

    if cassette_paths:
        exit_code = _run_doctor_audit(cassette_paths, summary_only=summary_only)
        if exit_code:
            raise typer.Exit(code=exit_code)
        return

    table = Table(title="🩺 Rerunner System Diagnostic", show_header=True, header_style="bold cyan")
    table.add_column("Category", style="bold", width=14)
    table.add_column("Component", style="cyan", width=22)
    table.add_column("Status", width=14)
    table.add_column("Details", style="dim")

    # 1. Python runtime
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_status = (
        "[bold green]✔ Compatible[/]"
        if sys.version_info >= (3, 10)
        else "[bold red]❌ Unsupported[/]"
    )
    table.add_row("Runtime", "Python", py_status, f"Python {py_ver} ({sys.platform})")

    # 2. Core dependencies
    for pkg_name in ["typer", "rich", "pydantic", "httpx"]:
        try:
            import importlib.metadata

            v = importlib.metadata.version(pkg_name)
            table.add_row("Core", pkg_name, "[bold green]✔ Installed[/]", f"v{v}")
        except Exception:
            table.add_row("Core", pkg_name, "[bold red]❌ Missing[/]", "Required core dependency")

    # 3. Storage backends & compression
    for pkg_name, label in [
        ("zstandard", "Zstandard (.zst)"),
        ("boto3", "AWS S3 (s3://)"),
        ("google.cloud.storage", "Google Cloud Storage (gs://)"),
    ]:
        try:
            __import__(pkg_name)
            table.add_row("Storage", label, "[bold green]✔ Available[/]", "Enabled")
        except ImportError:
            table.add_row("Storage", label, "[dim yellow]○ Not installed[/]", "Optional backend")

    # 4. Agent & LLM SDKs
    for mod_name, label in [
        ("openai", "OpenAI SDK"),
        ("anthropic", "Anthropic SDK"),
        ("google.genai", "Google GenAI SDK"),
        ("langchain", "LangChain"),
        ("llama_index", "LlamaIndex"),
    ]:
        try:
            __import__(mod_name)
            table.add_row("Integrations", label, "[bold green]✔ Detected[/]", "Auto-patch ready")
        except ImportError:
            table.add_row(
                "Integrations", label, "[dim yellow]○ Not installed[/]", "Optional framework"
            )

    # 5. Environment configuration
    rec_mode = os.getenv("RERUNNER_RECORD_MODE", "once")
    table.add_row("Config", "RERUNNER_RECORD_MODE", "[bold green]✔ Set[/]", f"Mode: '{rec_mode}'")

    cass_dir = os.getenv("RERUNNER_CASSETTE_DIR") or config_cassette_dir() or DEFAULT_CASSETTE_DIR
    table.add_row("Config", "RERUNNER_CASSETTE_DIR", "[bold green]✔ Set[/]", f"Path: '{cass_dir}'")

    hmac_key = os.getenv("RERUNNER_HMAC_KEY")
    if hmac_key:
        table.add_row(
            "Security",
            "RERUNNER_HMAC_KEY",
            "[bold green]✔ Active[/]",
            "HMAC-SHA256 signing enabled",
        )
    else:
        table.add_row(
            "Security",
            "RERUNNER_HMAC_KEY",
            "[dim yellow]○ Not set[/]",
            "Using SHA-256 integrity (non-keyed)",
        )

    console.print(table)
    console.print("[bold green]✔ Rerunner diagnostic complete![/]")


@app.command()
def scrub(
    cassette_path: Path = typer.Argument(..., help="Path to the cassette file (.jsonl, .zst, .gz)"),
    output_path: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Destination path for scrubbed cassette. If omitted, overwrites in-place.",
    ),
    pseudonymize: bool = typer.Option(
        False, "--pseudonymize", help="Preserve supported PII formats using synthetic values."
    ),
    seed: str | None = typer.Option(
        None,
        "--seed",
        help="Deterministic test seed; prefer RERUNNER_PSEUDONYM_SEED for private seeds.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Simulate scrubbing and report leaks without modifying the cassette file.",
    ),
) -> None:
    """Scan and scrub existing cassettes of leaked API keys and PII, re-signing the SHA-256 chain."""
    try:
        report = scrub_cassette_file(
            cassette_path,
            output_path=output_path,
            dry_run=dry_run,
            pseudonymize=pseudonymize,
            seed=seed,
        )
    except Exception as exc:
        console.print(f"[bold red]Error loading cassette:[/] {exc}")
        raise typer.Exit(code=1) from exc

    initial_leaks: list[str] = report["initial_leaks"]
    target = report["target"]

    if dry_run:
        console.print(
            Panel(
                f"[bold yellow]DRY RUN:[/] Scanned [bold cyan]{report['total_steps']}[/] steps.\n"
                f"Detected [bold red]{len(initial_leaks)}[/] leak categories.\n"
                f"[dim]No changes were saved to {target}[/]",
                title="🧹 Scrub Simulation",
                border_style="yellow",
            )
        )
        return

    leak_label = "Original Leak Categories" if pseudonymize else "Sensitive Leaks Neutralized"
    note = (
        "\n[bold yellow]Synthetic PII may still match strict leak scans; review before sharing.[/]"
        if pseudonymize
        else ""
    )
    console.print(
        Panel(
            f"[bold green]✔ Successfully scrubbed and re-signed cassette![/]\n"
            f"[bold cyan]File:[/] {target}\n"
            f"[bold cyan]Steps Scrubbed & Re-hashed:[/] {report['scrubbed_steps']}\n"
            f"[bold cyan]{leak_label}:[/] {len(initial_leaks)}\n"
            f"[dim]Cryptographic SHA-256 chain updated from GENESIS.[/]{note}",
            title="🧹 Cassette Scrubbed",
            border_style="green",
        )
    )


@app.command()
def cost(
    target_path: Path = typer.Argument(
        Path("tests/cassettes"),
        help="Path to a cassette file or directory containing cassettes.",
    ),
    markdown: bool = typer.Option(
        False,
        "--markdown",
        "-m",
        help="Output GitHub Flavored Markdown summary suitable for $GITHUB_STEP_SUMMARY.",
    ),
    ci_summary: bool = typer.Option(
        False,
        "--ci-summary",
        help="Automatically append markdown report to $GITHUB_STEP_SUMMARY if available.",
    ),
    github_summary: bool = typer.Option(
        False,
        "--github-summary",
        help="Format and append ROI savings report to $GITHUB_STEP_SUMMARY.",
    ),
    export_html: Path | None = typer.Option(
        None,
        "--export-html",
        help="Destination path to export standalone HTML token & cost savings report.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        "-j",
        help="Output machine-readable JSON savings report to stdout.",
    ),
) -> None:
    """Calculate token savings, latency saved, and estimated API dollar cost avoided via replay."""
    cassette_files: list[Path] = []
    if target_path.is_file():
        cassette_files.append(target_path)
    elif target_path.is_dir():
        for ext in ("*.zst", "*.gz", "*.jsonl", "*.json"):
            cassette_files.extend(target_path.glob(ext))
            cassette_files.extend(target_path.glob(f"**/{ext}"))
        cassette_files = sorted(dict.fromkeys(cassette_files))
    else:
        console.print(f"[bold red]Error:[/] Target path does not exist: {target_path}")
        raise typer.Exit(code=1)

    total_steps = 0
    total_http = 0
    total_tools = 0
    total_tokens = 0
    prompt_tokens = 0
    completion_tokens = 0
    cache_creation_tokens = 0
    cache_read_tokens = 0
    total_latency_ms = 0.0
    estimated_cost_usd = 0.0
    by_model: dict[str, dict[str, Any]] = {}

    for path in cassette_files:
        try:
            cassette = Cassette.load(path, verify_integrity=False)
            total_steps += len(cassette.entries)
            for entry in cassette.entries:
                if entry.entry_type == "http" and entry.response:
                    total_http += 1
                    t_info = _extract_detailed_tokens_from_body(entry.response.body)
                    req_body = entry.request.body if entry.request else ""
                    model_name = extract_model_from_bodies(req_body, entry.response.body)
                    cache_creation = t_info.get("cache_creation_input_tokens", 0)
                    cache_read = t_info.get("cache_read_input_tokens", 0)
                    if t_info["total"] or cache_creation or cache_read:
                        total_tokens += t_info["total"]
                        prompt_tokens += t_info["prompt"]
                        completion_tokens += t_info["completion"]
                        cache_creation_tokens += cache_creation
                        cache_read_tokens += cache_read
                        step_cost = estimate_entry_cost_usd(
                            t_info["prompt"],
                            t_info["completion"],
                            t_info["total"],
                            model=model_name,
                            cache_creation_input_tokens=cache_creation,
                            cache_read_input_tokens=cache_read,
                        )
                        estimated_cost_usd += step_cost
                        model_key = model_name or "unknown"
                        bucket = by_model.setdefault(
                            model_key, {"calls": 0, "tokens": 0, "estimated_cost_usd": 0.0}
                        )
                        bucket["calls"] += 1
                        bucket["tokens"] += t_info["total"]
                        bucket["estimated_cost_usd"] = round(
                            float(bucket["estimated_cost_usd"]) + step_cost, 6
                        )
                    total_latency_ms += (
                        sum(entry.response.chunk_delays_ms)
                        if entry.response.chunk_delays_ms
                        else 1200.0
                    )
                elif entry.entry_type in ("side_effect", "tool"):
                    total_tools += 1
                    total_latency_ms += 350.0
        except Exception:  # nosec B112
            continue

    latency_sec = total_latency_ms / 1000.0

    if json_output:
        payload = {
            "target": str(target_path),
            "cassette_files": len(cassette_files),
            "total_steps": total_steps,
            "total_http": total_http,
            "total_tools": total_tools,
            "total_tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cache_creation_input_tokens": cache_creation_tokens,
            "cache_read_input_tokens": cache_read_tokens,
            "estimated_cost_usd": round(estimated_cost_usd, 4),
            "estimated_latency_saved_seconds": round(latency_sec, 2),
            "by_model": by_model,
        }
        typer.echo(json.dumps(payload, indent=2))
        return

    if export_html:
        export_cost_html_report(
            output_path=export_html,
            cassette_count=len(cassette_files),
            total_steps=total_steps,
            total_http=total_http,
            total_tools=total_tools,
            total_tokens=total_tokens,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            estimated_cost_usd=estimated_cost_usd,
            latency_sec=latency_sec,
            target_label=str(target_path),
        )
        console.print(f"[bold green]✔ Standalone HTML savings report exported to:[/] {export_html}")

    write_ci_summary = ci_summary or github_summary
    if markdown or write_ci_summary:
        md_text = generate_savings_markdown(
            cassette_count=len(cassette_files),
            total_steps=total_steps,
            total_http=total_http,
            total_tools=total_tools,
            total_tokens=total_tokens,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_creation_tokens=cache_creation_tokens,
            cache_read_tokens=cache_read_tokens,
            estimated_cost_usd=estimated_cost_usd,
            latency_sec=latency_sec,
            by_model=by_model,
        )
        if markdown or (github_summary and not os.environ.get("GITHUB_STEP_SUMMARY")):
            print(md_text)

        step_summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if write_ci_summary and step_summary_path:
            try:
                with open(step_summary_path, "a", encoding="utf-8") as f:
                    f.write("\n" + md_text + "\n")
                console.print("[bold green]✔ Appended cost report to $GITHUB_STEP_SUMMARY[/]")
            except Exception as e:
                console.print(f"[yellow]Warning: Could not write to GITHUB_STEP_SUMMARY:[/] {e}")
        return

    # Rich table output
    table = Table(title="⚡ Rerunner Replay Cost & Latency Savings", border_style="cyan")
    table.add_column("Metric", style="bold cyan")
    table.add_column("Value", style="bold green", justify="right")
    table.add_column("Impact", style="bold yellow")

    table.add_row("Cassette Files", f"{len(cassette_files)}", "Scanned in repository")
    table.add_row("Execution Steps", f"{total_steps:,}", "100% Deterministic Replay")
    table.add_row("HTTP API Interceptions", f"{total_http:,}", "0 Live Outbound Calls")
    table.add_row("Tool Calls Stubbed", f"{total_tools:,}", "Zero Live Side Effects")
    table.add_row("Total Replayed Tokens", f"{total_tokens:,}", "Zero API Quota Depletion")
    table.add_row(
        "Estimated API Savings", f"${estimated_cost_usd:.4f} USD", "Replayed at $0.00 cost"
    )
    table.add_row("Latency Saved", f"~{latency_sec:.1f}s", "Accelerates CI test suites")

    console.print(table)


@app.command()
def cost_regression(
    baseline: Path = typer.Argument(..., help="Directory of trusted baseline cassettes."),
    candidate: Path = typer.Argument(..., help="Directory of candidate cassettes."),
    tolerance_pct: float = typer.Option(15.0, help="Maximum allowed increase, in percent."),
) -> None:
    """Compare recorded token usage and estimated costs across matched scenarios."""
    try:
        report, regression = compare_cost_regression(baseline, candidate, tolerance_pct)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as file:
                file.write("\n" + report + "\n")
    except (ValueError, OSError, OverflowError) as exc:
        typer.echo(f"Cost regression comparison unavailable: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(report)
    if regression:
        raise typer.Exit(1)


@app.command()
def savings(
    target_path: Path = typer.Argument(
        Path("tests/cassettes"),
        help="Path to a cassette file or directory containing cassettes.",
    ),
    markdown: bool = typer.Option(
        False,
        "--markdown",
        "-m",
        help="Output GitHub Flavored Markdown summary suitable for $GITHUB_STEP_SUMMARY.",
    ),
    github_summary: bool = typer.Option(
        False,
        "--github-summary",
        help="Format and append ROI savings report to $GITHUB_STEP_SUMMARY.",
    ),
    ci_summary: bool = typer.Option(
        False,
        "--ci-summary",
        help="Automatically append markdown report to $GITHUB_STEP_SUMMARY if available.",
    ),
    export_html: Path | None = typer.Option(
        None,
        "--export-html",
        help="Destination path to export standalone HTML token & cost savings report.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        "-j",
        help="Output machine-readable JSON savings report to stdout.",
    ),
) -> None:
    """Calculate token savings, latency avoided, and ROI dollar cost avoided via replay."""
    cost(
        target_path=target_path,
        markdown=markdown,
        ci_summary=ci_summary,
        github_summary=github_summary,
        export_html=export_html,
        json_output=json_output,
    )


def _render_flight_deck(
    cassette: Cassette,
    cassette_path: Path,
    selected_idx: int = 0,
    *,
    integrity_valid: bool | None = None,
    leaks: list[str] | None = None,
) -> Any:
    from rich.layout import Layout
    from rich.tree import Tree
    from rich.text import Text

    layout = Layout()
    layout.split_column(
        Layout(name="header", size=4),
        Layout(name="main", ratio=1),
        Layout(name="footer", size=3),
    )
    layout["main"].split_row(
        Layout(name="steps", ratio=1),
        Layout(name="details", ratio=2),
    )

    total_steps = len(cassette.entries)
    total_tokens = sum(
        _extract_tokens_from_body(e.response.body or "") or 0
        for e in cassette.entries
        if e.response
    )
    total_latency_ms = sum(
        sum(e.response.chunk_delays_ms or []) for e in cassette.entries if e.response
    )

    header_text = Text()
    header_text.append("📼 RERUNNER AGENT FLIGHT DECK\n", style="bold cyan")
    header_text.append(
        f"File: {cassette_path.name}  |  Steps: {total_steps}  |  Tokens Replayed: {total_tokens:,}  |  Simulated Latency: {total_latency_ms:.1f}ms",
        style="dim",
    )
    layout["header"].update(Panel(header_text, style="cyan", border_style="cyan"))

    tree = Tree("[bold white]Execution Trajectory[/]")
    for i, entry in enumerate(cassette.entries):
        info = _extract_entry_info(entry)
        is_selected = i == selected_idx
        marker = "▶ " if is_selected else "  "
        step_style = "bold yellow reverse" if is_selected else "bold white"
        icon = "⚡" if info["type"] == "HTTP" else "🛠️"
        status_color = "green" if info["status"] in ("200", "OK") else "red"
        tree.add(
            f"{marker}{icon} [cyan]Step {info['step']}[/] [{step_style}]{info['type']}[/] [{status_color}]{info['status']}[/]"
        )
    layout["steps"].update(Panel(tree, title="[bold]Steps[/]", border_style="blue"))

    if 0 <= selected_idx < len(cassette.entries):
        cur_entry = cassette.entries[selected_idx]
        cur_info = _extract_entry_info(cur_entry)

        detail_table = Table(show_header=False, box=None, padding=(0, 1))
        detail_table.add_column("Key", style="bold cyan", width=14)
        detail_table.add_column("Val", style="white")

        detail_table.add_row("Step", str(cur_info["step"]))
        detail_table.add_row("Type", str(cur_info["type"]))
        detail_table.add_row("Target", str(cur_info["target"]))
        detail_table.add_row("Status", str(cur_info["status"]))
        detail_table.add_row("Streaming", str(cur_info["streaming"]))
        detail_table.add_row("Tokens", str(cur_info["tokens"] or "-"))

        subtitle_text: Text | None = None
        parts: list[tuple[str, str, str]] = []
        if cur_entry.entry_type == "http" and cur_entry.request and cur_entry.request.body:
            parts.append(("Request: ", "bold cyan", str(cur_entry.request.body)))
        if cur_entry.entry_type == "http" and cur_entry.response and cur_entry.response.body:
            parts.append(("Response: ", "bold green", str(cur_entry.response.body)))
        if parts:
            subtitle_text = Text()
            remaining = 120
            for idx_part, (label, style, body) in enumerate(parts):
                if remaining <= 0:
                    break
                if idx_part > 0:
                    sep = " | "
                    subtitle_text.append(sep)
                    remaining -= len(sep)
                if remaining <= 0:
                    break
                subtitle_text.append(label, style=style)
                remaining -= len(label)
                if remaining > 0:
                    snippet = body.replace("\n", " ")[:remaining]
                    subtitle_text.append(snippet)
                    remaining -= len(snippet)

        detail_panel = Panel(
            detail_table,
            title=f"[bold]Step {cur_info['step']} Inspection[/]",
            subtitle=subtitle_text,
            border_style="green",
        )
        layout["details"].update(detail_panel)
    else:
        layout["details"].update(Panel("No step selected.", border_style="dim"))

    if integrity_valid is None or leaks is None:
        if cassette_path.exists():
            try:
                report = verify_cassette_report(cassette_path)
                if integrity_valid is None:
                    integrity_valid = bool(report["integrity_valid"])
                if leaks is None:
                    leaks = list(report["leaks"])
            except Exception:
                if integrity_valid is None:
                    integrity_valid = False
                if leaks is None:
                    leaks = []
        else:
            if integrity_valid is None:
                integrity_valid = False
            if leaks is None:
                leaks = []

    footer_text = Text()
    if leaks:
        footer_text.append(
            f"🛡️ PII Check: {len(leaks)} leak(s) detected   ",
            style="bold red",
        )
    else:
        footer_text.append("🛡️ PII Check: Clean (0 leaks)   ", style="bold green")

    if integrity_valid:
        footer_text.append("⛓️ Hash Chain: Verified [SHA-256]   ", style="bold blue")
    else:
        footer_text.append("⛓️ Hash Chain: INVALID / TAMPERED   ", style="bold red")

    footer_text.append("💰 API Spend: $0.00 (Offline Replay)", style="bold yellow")
    layout["footer"].update(Panel(footer_text, border_style="dim"))

    return layout


@app.command()
def tui(
    cassette_path: Path = typer.Argument(..., help="Path to the .jsonl cassette file"),
    step: int | None = typer.Option(None, "--step", "-s", help="Step index to display (0-based)"),
) -> None:
    """Launch interactive terminal flight deck to inspect agent trajectory steps."""
    try:
        report = verify_cassette_report(cassette_path)
        integrity_valid = bool(report["integrity_valid"])
        leaks = list(report["leaks"])
        cassette = Cassette.load(cassette_path, verify_integrity=integrity_valid)
    except Exception as exc:
        console.print(f"[bold red]Error loading cassette:[/] {exc}")
        sys.exit(1)

    if not cassette.entries:
        console.print("[yellow]Cassette has no recorded steps.[/]")
        return

    selected_idx = min(max(step if step is not None else 0, 0), len(cassette.entries) - 1)
    layout = _render_flight_deck(
        cassette,
        cassette_path,
        selected_idx,
        integrity_valid=integrity_valid,
        leaks=leaks,
    )
    console.print(layout)


@app.command()
def merge(
    inputs: list[Path] = typer.Argument(..., help="Input cassette files to merge in order."),
    output_path: Path = typer.Option(
        ...,
        "--output",
        "-o",
        help="Destination cassette path (.jsonl, .zst, .gz).",
    ),
    deduplicate: bool = typer.Option(
        False,
        "--deduplicate",
        help="Remove duplicate HTTP/tool steps while preserving first occurrence order.",
    ),
    verify_all: bool = typer.Option(
        False,
        "--verify-all/--no-verify-all",
        help="Abort with exit code 1 if any input shard fails SHA-256/HMAC integrity verification.",
    ),
) -> None:
    """Merge multiple cassettes into one re-numbered, SHA-256 re-signed cassette."""
    try:
        result = merge_cassettes(
            inputs, output_path, deduplicate=deduplicate, verify_all=verify_all
        )
    except Exception as exc:
        console.print(f"[bold red]Merge failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        Panel(
            f"[bold green]✔ Merged {result['input_cassettes']} cassettes successfully![/]\n"
            f"[bold cyan]Output:[/] {result['output_path']}\n"
            f"[bold cyan]Total Steps:[/] {result['merged_steps']}\n"
            f"[bold cyan]Duplicates Removed:[/] {result['deduplicated_removed']}\n"
            f"[dim]SHA-256 chain re-signed from GENESIS.[/]",
            title="🧬 Cassette Merge",
            border_style="green",
        )
    )


def _run_proxy_command(
    cassette_path: Path,
    *,
    host: str,
    port: int,
    mode: str,
    upstream: str | None,
    strategy: str,
    simulate_latency: bool,
    cors_origin: str | None,
    har: Path | None,
    allow_host: list[str] | None = None,
    deny_host: list[str] | None = None,
) -> None:
    if strategy not in ("strict", "content", "fuzzy", "semantic"):
        console.print(f"[bold red]Invalid matching strategy:[/] {strategy}")
        raise typer.Exit(code=1)

    try:
        server = RerunnerProxyServer(
            cassette_path,
            host=host,
            port=port,
            mode=mode,
            upstream_url=upstream,
            matching_strategy=strategy,  # type: ignore[arg-type]
            simulate_latency=simulate_latency,
            cors_origin=cors_origin,
            har_path=har,
            allow_hosts=allow_host,
            deny_hosts=deny_host,
        )
    except Exception as exc:
        console.print(f"[bold red]Failed to start proxy server:[/] {exc}")
        raise typer.Exit(code=1) from exc

    har_line = f"\n[bold cyan]HAR Export:[/] {har}" if har is not None else ""
    console.print(
        Panel(
            f"[bold cyan]Proxy URL:[/] {server.base_url}\n"
            f"[bold cyan]Mode:[/] {server.config.effective_mode} ({len(server.config.cassette.entries)} steps)\n"
            f"[bold cyan]Strategy:[/] {strategy}{har_line}\n"
            f"[dim]Point Node/Go/Rust/Python SDKs via OPENAI_BASE_URL={server.base_url}/v1 "
            f"or ANTHROPIC_BASE_URL={server.base_url}[/]",
            title="⚡ Rerunner Universal Replay Proxy",
            border_style="cyan",
        )
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("\n[yellow]Shutting down Rerunner proxy...[/]")
        server.shutdown()


@app.command()
def serve(
    cassette_path: Path = typer.Argument(..., help="Path to the cassette file (.jsonl, .zst, .gz)"),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address for the proxy server."),
    port: int = typer.Option(8080, "--port", "-p", min=0, max=65535, help="Port to listen on."),
    mode: str = typer.Option(
        "replay",
        "--mode",
        "-m",
        help="Proxy operating mode: replay, record, or auto.",
    ),
    upstream: str | None = typer.Option(
        None,
        "--upstream",
        "-u",
        help="Upstream API base URL (e.g. https://api.openai.com) used when recording.",
    ),
    strategy: str = typer.Option(
        "strict",
        "--strategy",
        "-s",
        help="Request matching strategy: strict, content, fuzzy, or semantic.",
    ),
    simulate_latency: bool = typer.Option(
        False,
        "--simulate-latency",
        help="Replay recorded SSE chunk delays in real time.",
    ),
    cors_origin: str | None = typer.Option(
        None,
        "--cors-origin",
        help="Access-Control-Allow-Origin value for browser agents (e.g. '*' or 'http://localhost:3000'). Disabled by default.",
    ),
    har: Path | None = typer.Option(
        None,
        "--har",
        help="Export captured HTTP proxy traffic as a sanitized HAR 1.2 JSON file.",
    ),
    allow_host: list[str] | None = typer.Option(
        None,
        "--allow-host",
        help="Repeatable host or glob pattern (e.g. '*.openai.com') to record/replay; other hosts pass through.",
    ),
    deny_host: list[str] | None = typer.Option(
        None,
        "--deny-host",
        help="Repeatable host or glob pattern to pass through without recording (takes precedence over --allow-host).",
    ),
) -> None:
    """Start a cross-language HTTP/SSE replay proxy for TypeScript, Go, Rust, or browser agents."""
    _run_proxy_command(
        cassette_path,
        host=host,
        port=port,
        mode=mode,
        upstream=upstream,
        strategy=strategy,
        simulate_latency=simulate_latency,
        cors_origin=cors_origin,
        har=har,
        allow_host=allow_host,
        deny_host=deny_host,
    )


@app.command()
def proxy(
    cassette_path: Path = typer.Argument(..., help="Path to the cassette file (.jsonl, .zst, .gz)"),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address for the proxy server."),
    port: int = typer.Option(8080, "--port", "-p", min=0, max=65535, help="Port to listen on."),
    mode: str = typer.Option(
        "replay",
        "--mode",
        "-m",
        help="Proxy operating mode: replay, record, or auto.",
    ),
    upstream: str | None = typer.Option(
        None,
        "--upstream",
        "-u",
        help="Upstream API base URL (e.g. https://api.openai.com) used when recording.",
    ),
    strategy: str = typer.Option(
        "strict",
        "--strategy",
        "-s",
        help="Request matching strategy: strict, content, fuzzy, or semantic.",
    ),
    simulate_latency: bool = typer.Option(
        False,
        "--simulate-latency",
        help="Replay recorded SSE chunk delays in real time.",
    ),
    cors_origin: str | None = typer.Option(
        None,
        "--cors-origin",
        help="Access-Control-Allow-Origin value for browser agents (e.g. '*' or 'http://localhost:3000'). Disabled by default.",
    ),
    har: Path | None = typer.Option(
        None,
        "--har",
        help="Export captured HTTP proxy traffic as a sanitized HAR 1.2 JSON file.",
    ),
    allow_host: list[str] | None = typer.Option(
        None,
        "--allow-host",
        help="Repeatable host or glob pattern (e.g. '*.openai.com') to record/replay; other hosts pass through.",
    ),
    deny_host: list[str] | None = typer.Option(
        None,
        "--deny-host",
        help="Repeatable host or glob pattern to pass through without recording (takes precedence over --allow-host).",
    ),
) -> None:
    """Alias for ``rerunner serve`` starting the HTTP/SSE replay & record proxy."""
    _run_proxy_command(
        cassette_path,
        host=host,
        port=port,
        mode=mode,
        upstream=upstream,
        strategy=strategy,
        simulate_latency=simulate_latency,
        cors_origin=cors_origin,
        har=har,
        allow_host=allow_host,
        deny_host=deny_host,
    )


@app.command()
def mcp() -> None:
    """Start Rerunner's zero-dependency stdio MCP (Model Context Protocol) server."""
    serve_stdio()


@app.command()
def setup(
    clients: str = typer.Option(
        "claude-project",
        "--clients",
        "-c",
        help="Comma-separated agent clients (claude-project,claude,cursor,codex,windsurf,cline,all).",
    ),
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        "-p",
        help="Target workspace directory (defaults to current working directory).",
    ),
    command: str = typer.Option(
        "rerunner",
        "--command",
        help="Executable command written into the MCP config entry.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview planned config changes without writing files.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Apply changes without interactive confirmation prompt.",
    ),
    no_backup: bool = typer.Option(
        False,
        "--no-backup",
        help="Do not create .bak files before modifying existing configs.",
    ),
) -> None:
    """Configure coding-agent MCP integration (Claude Code, Cursor, Codex, Windsurf, Cline)."""
    try:
        planned = configure_clients(
            clients,
            project_dir=project_dir,
            command=command,
            dry_run=True,
            backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[bold red]Setup error:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if dry_run:
        for item in planned:
            console.print(f"[yellow]{item.status.upper()}[/] [{item.client}] -> {item.path}")
        return

    if not yes:
        console.print("[bold cyan]Planned Rerunner MCP configuration targets:[/]")
        for item in planned:
            console.print(f"  • {item.client}: {item.path} ({item.status})")
        if not typer.confirm("Write Rerunner MCP configuration to these files?", default=True):
            console.print("[yellow]Setup cancelled.[/]")
            raise typer.Exit(code=0)

    try:
        actions = configure_clients(
            clients,
            project_dir=project_dir,
            command=command,
            dry_run=False,
            backup=not no_backup,
        )
    except Exception as exc:
        console.print(f"[bold red]Failed to apply setup:[/] {exc}")
        raise typer.Exit(code=1) from exc

    table = Table(title="Rerunner Agent Setup", show_header=True, header_style="bold cyan")
    table.add_column("Client", style="cyan")
    table.add_column("Status", style="green")
    table.add_column("Config Path")
    table.add_column("Backup", style="dim")

    for act in actions:
        table.add_row(
            act.client,
            act.status,
            str(act.path),
            str(act.backup_path) if act.backup_path else "-",
        )

    console.print(table)
    console.print("[bold green]✔ Rerunner MCP configuration complete![/]")


@app.command()
def keygen(
    output_dir: Path = typer.Option(
        Path("."),
        "--output-dir",
        "-o",
        help="Directory where rerunner_ed25519.key and rerunner_ed25519.pub will be written.",
    ),
) -> None:
    """Generate an Ed25519 keypair for asymmetric Merkle-root cassette signing."""
    try:
        private_pem, public_pem = generate_ed25519_keypair()
    except ImportError as exc:
        console.print(f"[bold red]Error:[/] {exc}")
        raise typer.Exit(code=1) from exc

    output_dir.mkdir(parents=True, exist_ok=True)
    priv_path = output_dir / "rerunner_ed25519.key"
    pub_path = output_dir / "rerunner_ed25519.pub"
    priv_path.write_bytes(private_pem)
    pub_path.write_bytes(public_pem)
    console.print(f"[bold green]✔ Generated Ed25519 keypair:[/] {priv_path}, {pub_path}")


@app.command()
def sign(
    cassette_path: Path = typer.Argument(..., help="Path to the cassette file."),
    private_key: Path | None = typer.Option(
        None,
        "--private-key",
        "-k",
        help="Path to Ed25519 private PEM key to sign the Merkle root.",
    ),
    public_key: Path | None = typer.Option(
        None,
        "--public-key",
        "-p",
        help="Path to Ed25519 public PEM key to verify an existing signature.",
    ),
    signature_file: Path | None = typer.Option(
        None,
        "--signature-file",
        "-s",
        help="Path to .sig file (defaults to <cassette_path>.sig).",
    ),
) -> None:
    """Compute a cassette's SHA-256 Merkle root and sign or verify it with Ed25519."""
    from rerunner.cassette import Cassette

    cassette = Cassette.load(cassette_path, verify_integrity=True)
    merkle_root = compute_merkle_root(cassette.entries)
    sig_path = signature_file or Path(f"{cassette_path}.sig")

    if private_key is not None:
        signature_b64 = sign_merkle_root_ed25519(merkle_root, private_key.read_bytes())
        sig_path.write_text(signature_b64, encoding="utf-8")
        console.print(f"[bold green]✔ Signed Merkle root[/] `{merkle_root[:16]}...` -> {sig_path}")
        return

    if public_key is not None:
        if not sig_path.exists():
            console.print(f"[bold red]❌ Signature file not found:[/] {sig_path}")
            raise typer.Exit(code=1)
        sig_b64 = sig_path.read_text(encoding="utf-8").strip()
        if not verify_merkle_root_ed25519(merkle_root, sig_b64, public_key.read_bytes()):
            console.print("[bold red]❌ Invalid Ed25519 signature for Merkle root![/]")
            raise typer.Exit(code=1)
        console.print(f"[bold green]✔ Ed25519 signature verified[/] (root: {merkle_root[:16]}...)")
        return

    console.print(f"Merkle root: [cyan]{merkle_root}[/]")


@app.command(name="filter")
def filter_cmd(
    input_path: Path = typer.Argument(..., help="Input cassette path."),
    output_path: Path = typer.Argument(..., help="Output filtered cassette path."),
    model: str | None = typer.Option(
        None,
        "--model",
        "-m",
        help="Filter HTTP entries by model identifier or endpoint URL substring.",
    ),
    status_code: int | None = typer.Option(
        None, "--status-code", "-s", help="Filter HTTP entries by status code."
    ),
    entry_type: str | None = typer.Option(
        None, "--entry-type", "-t", help="Filter by entry type (http, side_effect, tool)."
    ),
) -> None:
    """Filter entries from a cassette and write a re-signed output cassette."""
    summary = filter_cassette(
        input_path,
        output_path,
        model=model,
        status_code=status_code,
        entry_type=entry_type,
    )
    console.print(
        f"[bold green]✔ Filtered {summary['matched_steps']}/{summary['input_steps']} entries[/] -> {summary['output_path']}"
    )


@app.command()
def split(
    input_path: Path = typer.Argument(..., help="Input cassette path."),
    output_dir: Path = typer.Argument(..., help="Directory for output cassette shards."),
    chunk_size: int = typer.Option(50, "--chunk-size", "-n", min=1, help="Max entries per shard."),
    prefix: str = typer.Option("part", "--prefix", "-p", help="Filename prefix for output shards."),
) -> None:
    """Split a large cassette into fixed-size, SHA-256 re-signed shard cassettes."""
    summary = split_cassette(input_path, output_dir, chunk_size=chunk_size, prefix=prefix)
    console.print(
        f"[bold green]✔ Split {summary['total_steps']} entries into {summary['chunks']} shard(s)[/] in {output_dir}"
    )


@app.command()
def completion(
    shell: str = typer.Argument(
        ...,
        help="Shell to generate completion script for (bash, zsh, fish, powershell).",
    ),
) -> None:
    """Print shell auto-completion script for Bash, Zsh, Fish, or PowerShell."""
    import click.shell_completion
    import typer.main

    normalized = shell.strip().lower()
    comp_cls = click.shell_completion.get_completion_class(normalized)
    if comp_cls is None:
        console.print(
            f"[bold red]Unsupported shell:[/] {shell}. "
            "Supported shells: bash, zsh, fish, powershell."
        )
        raise typer.Exit(code=1)

    click_cmd: Any = typer.main.get_command(app)
    script = comp_cls(click_cmd, {}, "rerunner", "_RERUNNER_COMPLETE").source()
    sys.stdout.write(script)
    if not script.endswith("\n"):
        sys.stdout.write("\n")


if __name__ == "__main__":
    app()
