"""Tests for rerunner tui integrity verification, PII status, and Rich markup safety (Issue #225)."""

from __future__ import annotations

import json
from pathlib import Path

from rich.console import Console
from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import _render_flight_deck, app
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse


def _write_cassette(
    path: Path,
    req_body: str = '{"prompt": "hello"}',
    resp_body: str = '{"ok": true}',
) -> Cassette:
    cassette = Cassette(path)
    entry = CassetteEntry(
        step=1,
        entry_type="http",
        request=RecordedRequest(
            method="POST",
            url="https://api.example.com/v1/chat",
            request_key="req-key-1",
            headers={"content-type": "application/json"},
            body=req_body,
        ),
        response=RecordedResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=resp_body,
        ),
    )
    cassette.append(entry)
    cassette.save(path)
    return cassette


def _render_to_str(layout) -> str:
    console = Console(record=True, width=160, force_terminal=False)
    console.print(layout)
    return console.export_text()


def test_tui_clean_valid_cassette_shows_verified_and_clean(tmp_path: Path) -> None:
    path = tmp_path / "clean.jsonl"
    cassette = _write_cassette(path)
    output = _render_to_str(_render_flight_deck(cassette, path, 0))
    assert "PII Check: Clean (0 leaks)" in output
    assert "Hash Chain: Verified [SHA-256]" in output


def test_tui_tampered_cassette_shows_invalid_hash_chain(tmp_path: Path) -> None:
    path = tmp_path / "tampered.jsonl"
    _write_cassette(path)

    # Tamper with recorded response body after saving without re-signing hash chain.
    lines = path.read_text(encoding="utf-8").splitlines()
    tampered_lines = []
    for line in lines:
        obj = json.loads(line)
        if obj.get("entry_type") == "http":
            obj["response"]["body"] = '{"ok": false, "tampered": true}'
        tampered_lines.append(json.dumps(obj))
    path.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")

    runner = CliRunner(env={"COLUMNS": "160"})
    result = runner.invoke(app, ["tui", str(path)])
    assert result.exit_code == 0, result.output
    assert "INVALID / TAMPERED" in result.output
    assert "Hash Chain: Verified [SHA-256]" not in result.output


def test_tui_leaky_cassette_reports_detected_leaks(tmp_path: Path) -> None:
    path = tmp_path / "leaky.jsonl"
    _write_cassette(
        path,
        req_body='{"api_key": "sk-proj-1234567890abcdefghijklmnop1234567890", "email": "alice@example.com"}',
    )
    runner = CliRunner(env={"COLUMNS": "160"})
    result = runner.invoke(app, ["tui", str(path)])
    assert result.exit_code == 0, result.output
    assert "leak(s) detected" in result.output
    assert "PII Check: Clean (0 leaks)" not in result.output


def test_render_flight_deck_escapes_rich_markup_in_payloads(tmp_path: Path) -> None:
    path = tmp_path / "brackets.jsonl"
    malicious_req = "[bold red]INJECTED[/] [/unclosed_tag] [not-a-tag"
    malicious_resp = "[underline]resp[/underline] [[brackets]]"
    cassette = _write_cassette(path, req_body=malicious_req, resp_body=malicious_resp)

    output = _render_to_str(_render_flight_deck(cassette, path, 0))
    assert "[bold red]INJECTED[/]" in output
