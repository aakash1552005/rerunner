"""Tests for HAR 1.2 export and sanitization on ``RerunnerProxyServer`` and ``rerunner proxy``."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import app
from rerunner.matcher import compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.proxy_server import RerunnerProxyServer

runner = CliRunner()


def test_proxy_server_record_mode_exports_sanitized_har(tmp_path: Path) -> None:
    openai_secret = "sk-" + "1234567890abcdef1234567890abcdef"
    anthropic_secret = "sk-ant-" + "api03-abcdef1234567890abcdef1234567890"
    proj_secret = "sk-proj-" + "1234567890abcdef1234567890123456"

    class _SecretUpstream(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            payload = json.dumps(
                {
                    "ok": True,
                    "leaked_key": openai_secret,
                    "contact": "bob@enterprise.org",
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "session=supersecretcookie")
            self.send_header("X-Trace-Id", "trace-42")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _SecretUpstream)
    upstream_port = int(upstream.server_address[1])
    t = threading.Thread(target=upstream.serve_forever, daemon=True)
    t.start()

    rec_path = tmp_path / "proxy.jsonl"
    har_path = tmp_path / "capture" / "traffic.har"
    proxy = RerunnerProxyServer(
        rec_path,
        port=0,
        mode="record",
        upstream_url=f"http://127.0.0.1:{upstream_port}",
        har_path=har_path,
    ).start_in_thread()
    try:
        resp = httpx.post(
            f"{proxy.base_url}/v1/messages?api_key=rawquerysecret&mode=chat",
            headers={
                "Authorization": f"Bearer {proj_secret}",
                "X-Api-Key": "header-secret-999",
            },
            json={
                "prompt": f"Use {anthropic_secret}",
                "email": "alice@example.com",
            },
            timeout=5.0,
        )
        assert resp.status_code == 200
    finally:
        proxy.shutdown()
        upstream.shutdown()
        upstream.server_close()

    assert har_path.is_file()
    raw_har = har_path.read_text(encoding="utf-8")
    har = json.loads(raw_har)

    assert har["log"]["version"] == "1.2"
    assert har["log"]["creator"]["name"] == "rerunner"
    assert len(har["log"]["entries"]) == 1

    entry = har["log"]["entries"][0]
    assert entry["startedDateTime"].endswith("Z")
    assert entry["time"] >= 0
    assert entry["timings"]["wait"] >= 0

    req = entry["request"]
    assert req["method"] == "POST"
    assert "rawquerysecret" not in req["url"]
    query_map = {item["name"]: item["value"] for item in req["queryString"]}
    assert query_map["mode"] == "chat"
    assert query_map["api_key"] != "rawquerysecret"
    req_hdrs = {item["name"]: item["value"] for item in req["headers"]}
    assert req_hdrs["authorization"] == "[REDACTED]"
    assert req_hdrs["x-api-key"] == "[REDACTED]"
    assert anthropic_secret not in req["postData"]["text"]
    assert "alice@example.com" not in req["postData"]["text"]

    resp_har = entry["response"]
    assert resp_har["status"] == 200
    assert resp_har["statusText"] == "OK"
    resp_hdrs = {item["name"]: item["value"] for item in resp_har["headers"]}
    assert resp_hdrs["set-cookie"] == "[REDACTED]"
    assert resp_hdrs["x-trace-id"] == "trace-42"
    assert openai_secret not in resp_har["content"]["text"]
    assert "bob@enterprise.org" not in resp_har["content"]["text"]

    for secret in (
        openai_secret,
        anthropic_secret,
        proj_secret,
        "header-secret-999",
        "rawquerysecret",
        "supersecretcookie",
        "alice@example.com",
        "bob@enterprise.org",
    ):
        assert secret not in raw_har


def test_proxy_server_replay_and_empty_har_export(tmp_path: Path) -> None:
    empty_cassette = Cassette(tmp_path / "empty.jsonl")
    empty_cassette.save()
    empty_har = tmp_path / "empty.har"
    empty_proxy = RerunnerProxyServer(
        tmp_path / "empty.jsonl",
        port=0,
        mode="replay",
        har_path=empty_har,
    ).start_in_thread()
    empty_proxy.shutdown()
    assert json.loads(empty_har.read_text(encoding="utf-8"))["log"]["entries"] == []

    sse_cassette_path = tmp_path / "sse.jsonl"
    cassette = Cassette(sse_cassette_path)
    url = "https://api.openai.com/v1/chat/completions"
    body = json.dumps({"model": "gpt-4o", "stream": True})
    cassette.append_entry(
        CassetteEntry(
            step=1,
            entry_type="http",
            request=RecordedRequest(
                method="POST",
                url=url,
                headers={"content-type": "application/json"},
                body=body,
                request_key=compute_request_key("POST", url, body),
            ),
            response=RecordedResponse(
                status_code=200,
                headers={"content-type": "text/event-stream"},
                is_streaming=True,
                chunks=['data: {"delta":"hi"}\n\n', "data: [DONE]\n\n"],
            ),
        )
    )
    cassette.save()

    replay_har = tmp_path / "replay.har"
    server = RerunnerProxyServer(
        sse_cassette_path,
        port=0,
        mode="replay",
        har_path=replay_har,
    ).start_in_thread()
    try:
        with httpx.stream(
            "POST",
            f"{server.base_url}/v1/chat/completions",
            json={"model": "gpt-4o", "stream": True},
            timeout=5.0,
        ) as stream_resp:
            assert stream_resp.status_code == 200
            _ = "".join(stream_resp.iter_text())
    finally:
        server.shutdown()

    entries = json.loads(replay_har.read_text(encoding="utf-8"))["log"]["entries"]
    assert len(entries) == 1
    assert entries[0]["request"]["url"] == url
    assert 'data: {"delta":"hi"}' in entries[0]["response"]["content"]["text"]
    assert "data: [DONE]" in entries[0]["response"]["content"]["text"]


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def test_cli_proxy_and_serve_support_har_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for subcmd in ("proxy", "serve"):
        help_res = runner.invoke(app, [subcmd, "--help"])
        assert help_res.exit_code == 0, help_res.output
        assert "--har" in _ANSI_ESCAPE_RE.sub("", help_res.output)

    cassette = Cassette(tmp_path / "cli.jsonl")
    cassette.save()
    out_har = tmp_path / "cli.har"

    def _run_briefly(self: RerunnerProxyServer) -> None:
        self.start_in_thread()
        raise KeyboardInterrupt

    monkeypatch.setattr(RerunnerProxyServer, "serve_forever", _run_briefly)
    cli_res = runner.invoke(
        app,
        ["proxy", str(tmp_path / "cli.jsonl"), "--port", "0", "--har", str(out_har)],
    )
    assert cli_res.exit_code == 0, cli_res.output
    assert out_har.is_file()
    assert json.loads(out_har.read_text(encoding="utf-8"))["log"]["version"] == "1.2"
