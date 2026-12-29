"""Tests for Phase 2: `rerunner serve` proxy, `cost --json`, `inspect` filters, and HTML trace export."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
from typer.testing import CliRunner
from rerunner.cassette import Cassette
from rerunner.cli import app
from rerunner.matcher import compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.proxy_server import RerunnerProxyServer

runner = CliRunner()


def _create_proxy_cassette(path: Path) -> Path:
    cassette = Cassette(path)

    body_1 = json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    url_1 = "https://api.openai.com/v1/chat/completions"
    cassette.append_entry(
        CassetteEntry(
            step=1,
            entry_type="http",
            request=RecordedRequest(
                method="POST",
                url=url_1,
                headers={"content-type": "application/json"},
                body=body_1,
                request_key=compute_request_key("POST", url_1, body_1),
            ),
            response=RecordedResponse(
                status_code=200,
                headers={"content-type": "application/json"},
                body=json.dumps(
                    {
                        "id": "chatcmpl-proxy",
                        "choices": [
                            {"message": {"role": "assistant", "content": "hello from proxy"}}
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                ),
            ),
        )
    )

    body_2 = json.dumps({"model": "gpt-4o", "stream": True})
    cassette.append_entry(
        CassetteEntry(
            step=2,
            entry_type="http",
            request=RecordedRequest(
                method="POST",
                url=url_1,
                headers={"content-type": "application/json"},
                body=body_2,
                request_key=compute_request_key("POST", url_1, body_2),
            ),
            response=RecordedResponse(
                status_code=200,
                headers={"content-type": "text/event-stream"},
                is_streaming=True,
                chunks=[
                    'data: {"delta":"hello"}\n\n',
                    "data: [DONE]\n\n",
                ],
                chunk_delays_ms=[1.0, 1.0],
            ),
        )
    )

    cassette.append_entry(
        CassetteEntry(
            step=3,
            entry_type="side_effect",
            side_effect_name="db_lookup",
            side_effect_args=["<script>alert(1)</script>"],
            side_effect_result={"ok": True},
        )
    )
    cassette.save()
    return path


def test_proxy_server_replay_json_sse_health_and_miss(tmp_path: Path) -> None:
    cassette_path = _create_proxy_cassette(tmp_path / "proxy.jsonl")
    server = RerunnerProxyServer(cassette_path, port=0, mode="replay").start_in_thread()
    try:
        health = httpx.get(f"{server.base_url}/__rerunner/health", timeout=5.0)
        assert health.status_code == 200
        assert health.json()["mode"] == "replay"
        assert health.json()["steps"] == 3

        # Relative OPENAI_BASE_URL style request matches recorded https://api.openai.com/v1/chat/completions
        resp1 = httpx.post(
            f"{server.base_url}/v1/chat/completions",
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert resp1.status_code == 200
        assert resp1.json()["choices"][0]["message"]["content"] == "hello from proxy"

        # SSE streaming replay
        with httpx.stream(
            "POST",
            f"{server.base_url}/v1/chat/completions",
            json={"model": "gpt-4o", "stream": True},
            timeout=5.0,
        ) as stream_resp:
            assert stream_resp.status_code == 200
            stream_body = "".join(stream_resp.iter_text())
        assert 'data: {"delta":"hello"}' in stream_body
        assert "data: [DONE]" in stream_body

        # Replay miss fails closed with 502
        miss = httpx.post(
            f"{server.base_url}/v1/chat/completions",
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "unrecorded"}]},
            timeout=5.0,
        )
        assert miss.status_code == 502
        assert "replay miss" in miss.json()["error"].lower()
    finally:
        server.shutdown()


def test_proxy_server_record_mode_scrubs_and_persists(tmp_path: Path) -> None:
    class _MockUpstream(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            payload = json.dumps({"ok": True, "echo_path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstream)
    upstream_port = int(upstream.server_address[1])
    t = threading.Thread(target=upstream.serve_forever, daemon=True)
    t.start()

    rec_path = tmp_path / "recorded_proxy.jsonl"
    proxy = RerunnerProxyServer(
        rec_path,
        port=0,
        mode="record",
        upstream_url=f"http://127.0.0.1:{upstream_port}",
    ).start_in_thread()
    try:
        r = httpx.post(
            f"{proxy.base_url}/v1/messages",
            headers={"Authorization": "Bearer sk-proj-topsecret1234567890abcdef"},
            json={"prompt": "ping"},
            timeout=5.0,
        )
        assert r.status_code == 200
        assert r.json() == {"ok": True, "echo_path": "/v1/messages"}
    finally:
        proxy.shutdown()
        upstream.shutdown()
        upstream.server_close()

    loaded = Cassette.load(rec_path, verify_integrity=True)
    assert len(loaded.entries) == 1
    req = loaded.entries[0].request
    assert req is not None
    assert req.headers["authorization"] == "[REDACTED]"


def test_proxy_server_cors_headers_when_enabled(tmp_path: Path) -> None:
    cassette_path = _create_proxy_cassette(tmp_path / "cors.jsonl")
    server = RerunnerProxyServer(
        cassette_path, port=0, mode="replay", cors_origin="*"
    ).start_in_thread()
    try:
        preflight = httpx.options(
            f"{server.base_url}/v1/chat/completions",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,authorization",
            },
            timeout=5.0,
        )
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == "*"
        assert "POST" in preflight.headers["access-control-allow-methods"]
        assert preflight.headers["access-control-allow-headers"] == "*"

        resp = httpx.post(
            f"{server.base_url}/v1/chat/completions",
            headers={"Origin": "http://localhost:3000"},
            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert resp.status_code == 200
        assert resp.headers["access-control-allow-origin"] == "*"

        health = httpx.get(f"{server.base_url}/__rerunner/health", timeout=5.0)
        assert health.headers["access-control-allow-origin"] == "*"
    finally:
        server.shutdown()


def test_proxy_server_cors_disabled_by_default(tmp_path: Path) -> None:
    cassette_path = _create_proxy_cassette(tmp_path / "no_cors.jsonl")
    server = RerunnerProxyServer(cassette_path, port=0, mode="replay").start_in_thread()
    try:
        preflight = httpx.options(
            f"{server.base_url}/v1/chat/completions",
            headers={"Origin": "http://localhost:3000"},
            timeout=5.0,
        )
        assert "access-control-allow-origin" not in preflight.headers

        resp = httpx.get(f"{server.base_url}/__rerunner/health", timeout=5.0)
        assert resp.status_code == 200
        assert "access-control-allow-origin" not in resp.headers
    finally:
        server.shutdown()


def test_cli_cost_json_and_inspect_filters_and_html_trace(tmp_path: Path) -> None:
    cassette_path = _create_proxy_cassette(tmp_path / "trace.jsonl")

    cost_res = runner.invoke(app, ["cost", str(cassette_path), "--json"])
    assert cost_res.exit_code == 0
    cost_data = json.loads(cost_res.output)
    assert cost_data["cassette_files"] == 1
    assert cost_data["total_steps"] == 3
    assert cost_data["total_http"] == 2
    assert cost_data["total_tools"] == 1
    assert cost_data["total_tokens"] == 15

    trace_html = tmp_path / "trace.html"
    inspect_res = runner.invoke(
        app,
        [
            "inspect",
            str(cassette_path),
            "--limit",
            "1",
            "--entry-type",
            "http",
            "--export-html",
            str(trace_html),
        ],
    )
    assert inspect_res.exit_code == 0
    assert "offset=0" in inspect_res.output
    assert trace_html.exists()
    html_text = trace_html.read_text(encoding="utf-8")
    assert "Rerunner Flight Trace" in html_text
    assert "SHA-256 Verified" in html_text
    # Ensure HTML escaping neutralizes raw <script> tag from side-effect payload
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text


def test_export_trace_includes_nested_previews_and_relative_token_meters(tmp_path: Path) -> None:
    path = _create_proxy_cassette(tmp_path / "usage.jsonl")
    cassette = Cassette.load(path)
    cassette.append_entry(
        CassetteEntry(
            step=4,
            entry_type="http",
            request=RecordedRequest(
                method="POST",
                url="https://example.com/chat",
                headers={},
                body=json.dumps({"<name>": [{"value": "café & tea"}]}),
            ),
            response=RecordedResponse(
                status_code=200, headers={}, body='{"usage":{"total_tokens":60}}'
            ),
        )
    )
    cassette.save()
    trace = tmp_path / "usage.html"
    result = runner.invoke(app, ["inspect", str(path), "--export-html", str(trace)])
    assert result.exit_code == 0
    page = trace.read_text(encoding="utf-8")
    assert 'aria-label="Search steps"' in page
    assert "<summary>&lt;name&gt; [1]</summary>" in page
    assert "café &amp; tea" in page
    assert page.count("<meter ") == 2
    assert 'max="60" value="15"' in page
    assert 'max="60" value="60"' in page
    assert "<script src=" not in page


def test_trace_preview_keeps_unparseable_or_truncated_payloads_as_text() -> None:
    from rerunner.reports import _trace_preview

    assert _trace_preview("", 10) == "<pre>(empty)</pre>"
    assert _trace_preview("{<bad>}", 10) == "<pre>{&lt;bad&gt;}</pre>"
    assert _trace_preview("[1,2,3]", 4) == "<pre>[1,2</pre>"
    assert _trace_preview('{"a":1} extra', 7) == "<pre>{&quot;a&quot;:1}</pre>"
    assert "json-tree" not in _trace_preview(r'["\ud800"]', 20)


def test_responses_api_replay_and_accounting(tmp_path: Path) -> None:
    from rerunner.cassette_ops import extract_detailed_tokens_from_body
    from rerunner.reports import compare_cost_regression

    usage = {
        "input_tokens": 100,
        "output_tokens": 40,
        "total_tokens": 140,
        "output_tokens_details": {"reasoning_tokens": 20},
    }
    payload = {"model": "gpt-4o", "usage": usage}
    terminal = json.dumps({"type": "response.completed", "response": payload})
    sse = (
        'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        f"event: response.completed\ndata: {terminal}\n\n"
    )
    url = "https://example.invalid/v1/responses"
    for name, body in (("json", json.dumps(payload)), ("sse", sse)):
        path = tmp_path / name / "case.jsonl"
        path.parent.mkdir()
        cassette = Cassette(path)
        stream = name == "sse"
        req = json.dumps({"model": "gpt-4o", "stream": stream})
        cassette.append_entry(
            CassetteEntry(
                step=1,
                entry_type="http",
                request=RecordedRequest(
                    method="POST",
                    url=url,
                    headers={},
                    body=req,
                    request_key=compute_request_key("POST", url, req),
                ),
                response=RecordedResponse(
                    status_code=200,
                    headers={"content-type": "text/event-stream" if stream else "application/json"},
                    body=body,
                    is_streaming=stream,
                    chunks=[body[:35], body[35:]] if stream else [],
                ),
            )
        )
        cassette.save()
        loaded = Cassette.load(path, verify_integrity=True).entries[0].response
        assert loaded is not None
        assert extract_detailed_tokens_from_body(loaded.body)["reasoning"] == 20
        result = runner.invoke(app, ["cost", str(path), "--json"])
        assert result.exit_code == 0, result.output
        cost = json.loads(result.output)
        assert cost["total_tokens"] == 140
        assert cost["by_model"]["gpt-4o"]["estimated_cost_usd"] == 0.00065
        server = RerunnerProxyServer(path, port=0, mode="replay").start_in_thread()
        try:
            response = httpx.post(server.base_url + "/v1/responses", content=req, timeout=5)
            assert response.status_code == 200
            assert response.text == body
            miss = httpx.post(
                server.base_url + "/v1/responses", json={"input": "missing"}, timeout=5
            )
            assert miss.status_code == 502
        finally:
            server.shutdown()
    report, regression = compare_cost_regression(tmp_path / "json", tmp_path / "sse", 0)
    assert not regression
    assert "| Recorded tokens | 140 | 140 |" in report
    assert "| Estimated USD | 0.00065 | 0.00065 |" in report
