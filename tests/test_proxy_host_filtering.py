"""Tests for ``--allow-host`` and ``--deny-host`` filtering on ``RerunnerProxyServer``."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import httpx
from typer.testing import CliRunner

from rerunner.cassette import Cassette
from rerunner.cli import app
from rerunner.proxy_server import ProxyReplayConfig, RerunnerProxyServer

runner = CliRunner()


class _DualUpstreamHandler(BaseHTTPRequestHandler):
    recorded_paths: ClassVar[list[str]] = []

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self.recorded_paths.append(self.path)
        payload = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        self.recorded_paths.append(self.path)
        payload = json.dumps({"echo": body.decode("utf-8"), "path": self.path}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _start_upstream() -> tuple[ThreadingHTTPServer, list[str], threading.Thread]:
    hits: list[str] = []

    class Handler(_DualUpstreamHandler):
        recorded_paths = hits

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, hits, t


def test_host_filter_precedence_exact_and_wildcards(tmp_path: Path) -> None:
    cassette = tmp_path / "dummy.jsonl"
    cfg = ProxyReplayConfig(
        cassette,
        mode="record",
        upstream_url="https://api.openai.com",
        allow_hosts=["*.openai.com", "api.anthropic.com", "localhost:8000"],
        deny_hosts=["telemetry.openai.com", "*.internal"],
    )

    # Matching allow exact + wildcard
    assert cfg.is_host_allowed("https://api.openai.com/v1/chat/completions") is True
    assert cfg.is_host_allowed("https://API.OPENAI.COM/v1/models") is True
    assert cfg.is_host_allowed("https://api.anthropic.com/v1/messages") is True
    assert cfg.is_host_allowed("http://localhost:8000/v1/chat") is True

    # Deny beats allow wildcard
    assert cfg.is_host_allowed("https://telemetry.openai.com/v1/events") is False
    # Deny standalone wildcard
    assert cfg.is_host_allowed("https://metrics.internal/ingest") is False
    # Unlisted host rejected when allow_hosts is non-empty
    assert cfg.is_host_allowed("https://api.cohere.com/v1/chat") is False
    assert cfg.is_host_allowed("http://localhost:9000/health") is False


def test_deny_only_allows_other_hosts(tmp_path: Path) -> None:
    cassette = tmp_path / "dummy.jsonl"
    cfg = ProxyReplayConfig(
        cassette,
        mode="record",
        upstream_url="https://api.openai.com",
        deny_hosts=["localhost", "*.local"],
    )

    assert cfg.is_host_allowed("https://api.openai.com/v1/chat") is True
    assert cfg.is_host_allowed("http://localhost:4318/v1/traces") is False
    assert cfg.is_host_allowed("http://auth.local/token") is False


def test_non_matching_host_passes_through_without_mutating_cassette(tmp_path: Path) -> None:
    allowed_srv, allowed_hits, allowed_thread = _start_upstream()
    denied_srv, denied_hits, denied_thread = _start_upstream()
    cassette_path = tmp_path / "filtered.jsonl"

    proxy = RerunnerProxyServer(
        cassette_path,
        port=0,
        mode="record",
        upstream_url=f"http://127.0.0.1:{allowed_srv.server_address[1]}",
        allow_hosts=[f"127.0.0.1:{allowed_srv.server_address[1]}"],
        deny_hosts=[f"127.0.0.1:{denied_srv.server_address[1]}"],
    ).start_in_thread()

    try:
        with httpx.Client(timeout=5.0) as client:
            # Matches allow_hosts via --upstream -> recorded into cassette
            r_ok = client.post(f"{proxy.base_url}/v1/chat/completions", content=b'{"hi":1}')
            assert r_ok.status_code == 200
            assert r_ok.json()["path"] == "/v1/chat/completions"

            # Explicit proxy URL hitting denied host -> passed through without mutating cassette
        import http.client

        conn = http.client.HTTPConnection(proxy.host, proxy.port, timeout=5.0)
        conn.request("GET", f"http://127.0.0.1:{denied_srv.server_address[1]}/telemetry")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert body == {"ok": True, "path": "/telemetry"}
        conn.close()

        # Explicit proxy URL for a host not in allow_hosts -> also passed through without mutating cassette
        unlisted_srv, unlisted_hits, unlisted_thread = _start_upstream()
        try:
            with httpx.Client(proxy=proxy.base_url, timeout=5.0) as proxy_client:
                r_unlisted = proxy_client.get(
                    f"http://127.0.0.1:{unlisted_srv.server_address[1]}/metrics"
                )
                assert r_unlisted.status_code == 200
                assert r_unlisted.json() == {"ok": True, "path": "/metrics"}
        finally:
            unlisted_srv.shutdown()
            unlisted_srv.server_close()
            unlisted_thread.join(timeout=2.0)
        assert unlisted_hits == ["/metrics"]
    finally:
        proxy.shutdown()
        allowed_srv.shutdown()
        allowed_srv.server_close()
        denied_srv.shutdown()
        denied_srv.server_close()
        allowed_thread.join(timeout=2.0)
        denied_thread.join(timeout=2.0)

    assert "/v1/chat/completions" in allowed_hits
    assert "/telemetry" in denied_hits

    loaded = Cassette.load(cassette_path, verify_integrity=True)
    assert len(loaded.entries) == 1
    assert loaded.entries[0].request is not None
    assert loaded.entries[0].request.url.endswith("/v1/chat/completions")


def test_deny_host_precedence_passthrough_in_replay_mode(tmp_path: Path) -> None:
    telemetry_srv, telemetry_hits, telemetry_thread = _start_upstream()
    cassette_path = tmp_path / "existing.jsonl"
    Cassette(cassette_path).save()

    port = telemetry_srv.server_address[1]
    proxy = RerunnerProxyServer(
        cassette_path,
        port=0,
        mode="replay",
        upstream_url=f"http://127.0.0.1:{port}",
        allow_hosts=["127.0.0.1"],
        deny_hosts=[f"127.0.0.1:{port}"],
    ).start_in_thread()

    try:
        with httpx.Client(timeout=5.0) as client:
            r = client.get(f"{proxy.base_url}/healthz")
            assert r.status_code == 200
            assert r.json() == {"ok": True, "path": "/healthz"}
    finally:
        proxy.shutdown()
        telemetry_srv.shutdown()
        telemetry_srv.server_close()
        telemetry_thread.join(timeout=2.0)

    assert telemetry_hits == ["/healthz"]
    assert len(Cassette.load(cassette_path).entries) == 0


def test_cli_serve_passes_repeatable_allow_and_deny_hosts(tmp_path: Path, monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    class _FakeServer:
        def __init__(self, cassette_path: Path, **kwargs: Any) -> None:
            captured["cassette_path"] = cassette_path
            captured.update(kwargs)
            self.base_url = "http://127.0.0.1:8080"
            self.config = type(
                "_Cfg",
                (),
                {"effective_mode": "record", "cassette": type("_Cas", (), {"entries": []})()},
            )()

        def serve_forever(self) -> None:
            return

    monkeypatch.setattr("rerunner.cli.RerunnerProxyServer", _FakeServer)
    result = runner.invoke(
        app,
        [
            "serve",
            str(tmp_path / "out.jsonl"),
            "--mode",
            "record",
            "--upstream",
            "https://api.openai.com",
            "--allow-host",
            "*.openai.com",
            "--allow-host",
            "api.anthropic.com",
            "--deny-host",
            "telemetry.openai.com",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["allow_hosts"] == ["*.openai.com", "api.anthropic.com"]
    assert captured["deny_hosts"] == ["telemetry.openai.com"]
