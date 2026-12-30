"""Cross-language HTTP/SSE replay & record proxy server (`rerunner serve`)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from http import HTTPStatus
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlparse, urlsplit

import httpx
from rerunner._version import get_version
from rerunner.cassette import Cassette
from rerunner.matcher import MatchingStrategy, compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.sanitizer import (
    sanitize_body,
    sanitize_chunks,
    sanitize_headers,
    sanitize_string,
    sanitize_url,
)
from rerunner.storage import cassette_exists

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
}


def _normalize_host_patterns(patterns: Sequence[str] | None) -> tuple[str, ...]:
    if not patterns:
        return ()
    out: list[str] = []
    for raw in patterns:
        pat = raw.strip().lower()
        if pat:
            out.append(pat)
    return tuple(out)


def _extract_host_and_port(host_or_url: str) -> tuple[str | None, int | None]:
    if not host_or_url or host_or_url.startswith("/"):
        return (None, None)
    target = host_or_url if "://" in host_or_url else f"http://{host_or_url}"
    try:
        parsed = urlsplit(target)
    except ValueError:
        return (None, None)
    return (parsed.hostname.lower() if parsed.hostname else None, parsed.port)


def _host_matches_pattern(hostname: str, port: int | None, pattern: str) -> bool:
    if (
        port is not None
        and ":" in pattern
        and not (pattern.startswith("[") and pattern.endswith("]"))
    ):
        formatted = f"[{hostname}]:{port}" if ":" in hostname else f"{hostname}:{port}"
        if fnmatchcase(formatted, pattern):
            return True
    bare_pattern = pattern[1:-1] if pattern.startswith("[") and pattern.endswith("]") else pattern
    return fnmatchcase(hostname, bare_pattern)


class ProxyReplayConfig:
    """Thread-safe shared state for ``RerunnerProxyServer``."""

    def __init__(
        self,
        cassette_path: Path | str,
        *,
        mode: str = "replay",
        upstream_url: str | None = None,
        matching_strategy: MatchingStrategy = "strict",
        simulate_latency: bool = False,
        verify_integrity: bool = False,
        cors_origin: str | None = None,
        har_path: Path | str | None = None,
        allow_hosts: Sequence[str] | None = None,
        deny_hosts: Sequence[str] | None = None,
    ) -> None:
        if mode not in ("replay", "record", "auto"):
            raise ValueError("mode must be one of: replay, record, auto")

        self.cassette_path = cassette_path
        self.mode = mode
        self.upstream_url = upstream_url.rstrip("/") if upstream_url else None
        self.matching_strategy = matching_strategy
        self.simulate_latency = simulate_latency
        self.cors_origin = cors_origin
        self.har_path = Path(har_path) if har_path is not None else None
        self.allow_hosts = _normalize_host_patterns(allow_hosts)
        self.deny_hosts = _normalize_host_patterns(deny_hosts)
        self.har_entries: list[dict[str, Any]] = []
        self.lock = threading.Lock()

        exists = cassette_exists(cassette_path)
        if mode == "replay":
            if not exists:
                raise FileNotFoundError(f"Cassette not found for replay mode: {cassette_path}")
            self.cassette = Cassette.load(cassette_path, verify_integrity=verify_integrity)
            self.effective_mode = "replay"
        elif mode == "record":
            if not self.upstream_url:
                raise ValueError("--upstream is required when running in record mode.")
            self.cassette = Cassette(cassette_path)
            self.effective_mode = "record"
        else:
            if exists:
                self.cassette = Cassette.load(cassette_path, verify_integrity=verify_integrity)
                self.effective_mode = "replay"
            else:
                if not self.upstream_url:
                    raise ValueError(
                        f"Cassette '{cassette_path}' does not exist and --upstream is not set."
                    )
                self.cassette = Cassette(cassette_path)
                self.effective_mode = "record"

    def is_host_allowed(self, host_or_url: str) -> bool:
        """Return whether ``host_or_url`` should be recorded/replayed instead of passed through.

        ``deny_hosts`` always takes precedence over ``allow_hosts``.
        """
        if not self.deny_hosts and not self.allow_hosts:
            return True
        hostname, port = _extract_host_and_port(host_or_url)
        if hostname is None:
            return False
        if any(_host_matches_pattern(hostname, port, pat) for pat in self.deny_hosts):
            return False
        if self.allow_hosts:
            return any(_host_matches_pattern(hostname, port, pat) for pat in self.allow_hosts)
        return True

    def resolve_target_url(self, request_path: str) -> str:
        """Build full upstream URL from incoming proxy request path."""
        if request_path.startswith(("http://", "https://")):
            return request_path
        if self.upstream_url:
            if request_path.startswith("/"):
                return f"{self.upstream_url}{request_path}"
            return f"{self.upstream_url}/{request_path}"
        return request_path

    def find_replay_match(
        self,
        method: str,
        request_path: str,
        body: bytes,
    ) -> CassetteEntry | None:
        """Match an incoming proxy HTTP request against recorded cassette entries."""
        target_url = self.resolve_target_url(request_path)
        req_key = compute_request_key(method, target_url, body, strategy=self.matching_strategy)
        entry = self.cassette.find_http_match(
            req_key,
            strategy=self.matching_strategy,
            incoming_method=method,
            incoming_url=target_url,
            incoming_body=body,
        )
        if entry is not None:
            return entry

        # Allow OPENAI_BASE_URL=http://127.0.0.1:PORT/v1 style relative paths without --upstream
        if not request_path.startswith(("http://", "https://")):
            incoming_path = urlparse(request_path).path
            candidate_urls: list[str] = []
            seen: set[str] = set()
            for recorded in self.cassette.entries:
                if (
                    recorded.entry_type == "http"
                    and recorded.request
                    and recorded.request.method.upper() == method.upper()
                    and urlparse(recorded.request.url).path == incoming_path
                    and recorded.request.url not in seen
                ):
                    seen.add(recorded.request.url)
                    candidate_urls.append(recorded.request.url)

            for rec_url in candidate_urls:
                alt_key = compute_request_key(
                    method, rec_url, body, strategy=self.matching_strategy
                )
                entry = self.cassette.find_http_match(
                    alt_key,
                    strategy=self.matching_strategy,
                    incoming_method=method,
                    incoming_url=rec_url,
                    incoming_body=body,
                )
                if entry is not None:
                    return entry
        return None

    def build_har_document(self) -> dict[str, Any]:
        """Build a HAR 1.2 document from recorded sanitized HTTP entries."""
        return {
            "log": {
                "version": "1.2",
                "creator": {"name": "rerunner", "version": get_version()},
                "entries": list(self.har_entries),
            }
        }

    def write_har(self) -> None:
        """Persist captured HTTP interactions as a HAR 1.2 JSON file when configured."""
        if self.har_path is None:
            return
        with self.lock:
            payload = self.build_har_document()
            self.har_path.parent.mkdir(parents=True, exist_ok=True)
            self.har_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def record_har_entry(
        self,
        *,
        started_at: float,
        elapsed_ms: float,
        method: str,
        target_url: str,
        req_headers: dict[str, str],
        req_body: bytes,
        status_code: int,
        resp_headers: dict[str, str],
        resp_body_text: str,
        resp_chunks: list[str] | None = None,
        is_streaming: bool = False,
        is_base64: bool = False,
        raw_resp_size: int | None = None,
    ) -> None:
        """Sanitize and record a single HTTP interaction into the HAR log."""
        if self.har_path is None:
            return

        clean_url = sanitize_url(target_url)
        clean_req_headers = sanitize_headers(req_headers)
        clean_resp_headers = sanitize_headers(resp_headers)
        req_text = req_body.decode("utf-8", errors="replace") if req_body else ""
        clean_req_body = sanitize_body(req_text) if req_text else ""

        if is_streaming and resp_chunks:
            sanitized_chunks = sanitize_chunks(resp_chunks)
            clean_resp_body = "".join(sanitized_chunks)
            resp_size = (
                raw_resp_size
                if raw_resp_size is not None
                else len("".join(resp_chunks).encode("utf-8"))
            )
        elif is_base64:
            clean_resp_body = resp_body_text
            resp_size = (
                raw_resp_size if raw_resp_size is not None else len(resp_body_text.encode("utf-8"))
            )
        else:
            clean_resp_body = sanitize_body(resp_body_text) if resp_body_text else ""
            resp_size = (
                raw_resp_size if raw_resp_size is not None else len(resp_body_text.encode("utf-8"))
            )

        req_mime = (
            clean_req_headers.get("content-type", "application/octet-stream")
            .split(";", 1)[0]
            .strip()
            or "application/octet-stream"
        )
        resp_mime = (
            clean_resp_headers.get("content-type", "application/json").split(";", 1)[0].strip()
            or "application/json"
        )
        query_items = [
            {"name": k, "value": sanitize_string(v)}
            for k, v in parse_qsl(urlsplit(clean_url).query, keep_blank_values=True)
        ]

        try:
            status_text = HTTPStatus(status_code).phrase
        except ValueError:
            status_text = ""

        rounded_ms = round(max(0.0, elapsed_ms), 3)
        started_iso = datetime.fromtimestamp(started_at, tz=UTC).isoformat().replace("+00:00", "Z")

        req_obj: dict[str, Any] = {
            "method": method.upper(),
            "url": clean_url,
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": [{"name": k, "value": v} for k, v in clean_req_headers.items()],
            "queryString": query_items,
            "headersSize": -1,
            "bodySize": len(clean_req_body.encode("utf-8")),
        }
        if clean_req_body:
            req_obj["postData"] = {"mimeType": req_mime, "text": clean_req_body}

        content_obj: dict[str, Any] = {
            "size": resp_size,
            "mimeType": resp_mime,
            "text": clean_resp_body,
        }
        if is_base64:
            content_obj["encoding"] = "base64"

        entry: dict[str, Any] = {
            "startedDateTime": started_iso,
            "time": rounded_ms,
            "request": req_obj,
            "response": {
                "status": status_code,
                "statusText": status_text,
                "httpVersion": "HTTP/1.1",
                "cookies": [],
                "headers": [{"name": k, "value": v} for k, v in clean_resp_headers.items()],
                "cookies_placeholder_removed": False,
                "content": content_obj,
                "redirectURL": "",
                "headersSize": -1,
                "bodySize": resp_size,
            },
            "cache": {},
            "timings": {"send": 0, "wait": rounded_ms, "receive": 0},
        }
        entry["response"].pop("cookies_placeholder_removed", None)

        with self.lock:
            self.har_entries.append(entry)
            if self.har_path is not None:
                payload = self.build_har_document()
                self.har_path.parent.mkdir(parents=True, exist_ok=True)
                self.har_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _make_handler(config: ProxyReplayConfig) -> type[BaseHTTPRequestHandler]:
    class _RerunnerProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _read_request_body(self) -> bytes:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return b""
            try:
                length = max(0, int(raw_len))
            except ValueError:
                return b""
            return self.rfile.read(length) if length > 0 else b""

        def _send_cors_headers(self) -> None:
            if not config.cors_origin:
                return
            self.send_header("Access-Control-Allow-Origin", config.cors_origin)
            self.send_header(
                "Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS"
            )
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Max-Age", "86400")

        def _write_json_error(self, status_code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_recorded_response(self, recorded: RecordedResponse) -> None:
            if recorded.synthetic_delay_ms:
                time.sleep(recorded.synthetic_delay_ms / 1000.0)
            self.send_response(recorded.status_code)
            self._send_cors_headers()
            has_ct = False
            for k, v in recorded.headers.items():
                if k.lower() in HOP_BY_HOP_HEADERS:
                    continue
                if k.lower() == "content-type":
                    has_ct = True
                self.send_header(k, v)

            if recorded.is_streaming and recorded.chunks:
                if not has_ct:
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                abort = recorded.terminal_stream_fault == "connection_drop"
                if abort:
                    # An EOF-delimited response would look successful. Frame the
                    # prefix as HTTP/1.1 chunks, then omit the terminating zero chunk.
                    self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.close_connection = True
                for idx, chunk in enumerate(recorded.chunks):
                    if config.simulate_latency and idx < len(recorded.chunk_delays_ms):
                        delay = recorded.chunk_delays_ms[idx]
                        if delay > 0:
                            time.sleep(delay / 1000.0)
                    payload = chunk.encode("utf-8")
                    if abort:
                        if payload:
                            self.wfile.write(
                                f"{len(payload):X}\r\n".encode("ascii") + payload + b"\r\n"
                            )
                    else:
                        self.wfile.write(payload)
                    self.wfile.flush()
                return

            payload = recorded.body_bytes()
            if not has_ct:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _forward_upstream(
            self, method: str, target_url: str, req_body: bytes
        ) -> tuple[httpx.Response, dict[str, str], float, float]:
            raw_req_headers = dict(self.headers.items())
            fwd_headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in ("host", "content-length", "connection")
            }
            started_wall = time.time()
            started_perf = time.perf_counter()
            with httpx.Client(timeout=60.0) as client:
                upstream_resp = client.request(
                    method=method,
                    url=target_url,
                    headers=fwd_headers,
                    content=req_body,
                )
            elapsed_ms = (time.perf_counter() - started_perf) * 1000.0
            return upstream_resp, raw_req_headers, started_wall, elapsed_ms

        def _send_upstream_passthrough(self, upstream_resp: httpx.Response) -> None:
            raw_resp_headers = {k.lower(): v for k, v in upstream_resp.headers.items()}
            if "text/event-stream" in raw_resp_headers.get("content-type", "").lower():
                resp_text = upstream_resp.text
                chunks = [line + "\n" for line in resp_text.splitlines()] if resp_text else []
                self._send_recorded_response(
                    RecordedResponse(
                        status_code=upstream_resp.status_code,
                        headers=raw_resp_headers,
                        body=resp_text,
                        chunks=chunks,
                        is_streaming=True,
                    )
                )
                return

            self.send_response(upstream_resp.status_code)
            self._send_cors_headers()
            for k, v in upstream_resp.headers.items():
                if k.lower() in HOP_BY_HOP_HEADERS:
                    continue
                self.send_header(k, v)
            payload = upstream_resp.content
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _handle_passthrough(self, method: str, target_url: str, req_body: bytes) -> None:
            upstream_resp, _, _, _ = self._forward_upstream(method, target_url, req_body)
            self._send_upstream_passthrough(upstream_resp)

        def _handle_live_record(self, method: str, req_body: bytes) -> None:
            target_url = config.resolve_target_url(self.path)
            upstream_resp, raw_req_headers, started_wall, elapsed_ms = self._forward_upstream(
                method, target_url, req_body
            )

            raw_resp_headers = {k.lower(): v for k, v in upstream_resp.headers.items()}
            is_sse = "text/event-stream" in raw_resp_headers.get("content-type", "").lower()
            resp_text = upstream_resp.text
            chunks = (
                [line + "\n" for line in resp_text.splitlines()] if is_sse and resp_text else []
            )

            req_key = compute_request_key(
                method, target_url, req_body, strategy=config.matching_strategy
            )
            recorded_req = RecordedRequest(
                method=method,
                url=sanitize_url(target_url),
                headers=sanitize_headers(raw_req_headers),
                body=sanitize_body(req_body.decode("utf-8", errors="replace")),
                request_key=req_key,
            )
            recorded_resp = RecordedResponse(
                status_code=upstream_resp.status_code,
                headers=sanitize_headers(raw_resp_headers),
                body=sanitize_body(resp_text),
                chunks=sanitize_chunks(chunks) if chunks else [],
                is_streaming=is_sse,
            )
            with config.lock:
                step_num = config.cassette.next_step()
                config.cassette.append_entry(
                    CassetteEntry(
                        step=step_num,
                        entry_type="http",
                        request=recorded_req,
                        response=recorded_resp,
                    )
                )
                config.cassette.save()

            config.record_har_entry(
                started_at=started_wall,
                elapsed_ms=elapsed_ms,
                method=method,
                target_url=target_url,
                req_headers=raw_req_headers,
                req_body=req_body,
                status_code=upstream_resp.status_code,
                resp_headers=raw_resp_headers,
                resp_body_text=resp_text,
                resp_chunks=chunks,
                is_streaming=is_sse,
                raw_resp_size=len(upstream_resp.content),
            )

            self._send_recorded_response(
                RecordedResponse(
                    status_code=upstream_resp.status_code,
                    headers=raw_resp_headers,
                    body=resp_text,
                    chunks=chunks,
                    is_streaming=is_sse,
                )
            )

        def _dispatch(self, method: str) -> None:
            if self.path == "/__rerunner/health":
                self._write_json_error(
                    200,
                    {
                        "status": "ok",
                        "mode": config.effective_mode,
                        "steps": len(config.cassette.entries),
                    },
                )
                return

            req_body = self._read_request_body()
            target_url = config.resolve_target_url(self.path)
            if target_url.startswith(("http://", "https://")) and not config.is_host_allowed(
                target_url
            ):
                try:
                    self._handle_passthrough(method, target_url, req_body)
                except Exception as exc:
                    self._write_json_error(502, {"error": f"Upstream proxy error: {exc}"})
                return

            if config.effective_mode == "record":
                try:
                    self._handle_live_record(method, req_body)
                except Exception as exc:
                    self._write_json_error(502, {"error": f"Upstream proxy error: {exc}"})
                return

            started_wall = time.time()
            started_perf = time.perf_counter()
            entry = config.find_replay_match(method, self.path, req_body)
            if entry is None or entry.response is None:
                self._write_json_error(
                    502,
                    {
                        "error": "Rerunner replay miss: no matching recorded HTTP interaction found.",
                        "method": method,
                        "path": self.path,
                    },
                )
                return

            elapsed_ms = (time.perf_counter() - started_perf) * 1000.0
            target_url = config.resolve_target_url(self.path)
            if not target_url.startswith(("http://", "https://")) and entry.request:
                target_url = entry.request.url
            resp = entry.response
            config.record_har_entry(
                started_at=started_wall,
                elapsed_ms=elapsed_ms,
                method=method,
                target_url=target_url,
                req_headers=dict(self.headers.items()),
                req_body=req_body,
                status_code=resp.status_code,
                resp_headers=resp.headers,
                resp_body_text=resp.body,
                resp_chunks=resp.chunks,
                is_streaming=resp.is_streaming,
                is_base64=resp.is_base64,
                raw_resp_size=len(resp.body_bytes()) if not resp.is_streaming else None,
            )

            self._send_recorded_response(entry.response)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

    return _RerunnerProxyHandler


class RerunnerProxyServer:
    """Lifecycle wrapper around ``ThreadingHTTPServer`` for CLI and test usage."""

    def __init__(
        self,
        cassette_path: Path | str,
        *,
        host: str = "127.0.0.1",
        port: int = 8080,
        mode: str = "replay",
        upstream_url: str | None = None,
        matching_strategy: MatchingStrategy = "strict",
        simulate_latency: bool = False,
        cors_origin: str | None = None,
        har_path: Path | str | None = None,
        allow_hosts: Sequence[str] | None = None,
        deny_hosts: Sequence[str] | None = None,
    ) -> None:
        self.config = ProxyReplayConfig(
            cassette_path,
            mode=mode,
            upstream_url=upstream_url,
            matching_strategy=matching_strategy,
            simulate_latency=simulate_latency,
            cors_origin=cors_origin,
            har_path=har_path,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
        )
        self._httpd = ThreadingHTTPServer((host, port), _make_handler(self.config))
        self.host = host
        self.port = int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        """Return the base HTTP URL where the proxy is listening."""
        return f"http://{self.host}:{self.port}"

    def serve_forever(self) -> None:
        """Run the proxy server loop in the current thread until shutdown."""
        self._httpd.serve_forever()

    def start_in_thread(self) -> RerunnerProxyServer:
        """Start serving in a background daemon thread and return ``self``."""
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def shutdown(self) -> None:
        """Stop the server, flush any pending HAR export, and close the socket cleanly."""
        self.config.write_har()
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
