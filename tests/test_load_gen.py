"""Offline concurrency, replay correctness, and CLI contract tests."""

from __future__ import annotations

import json
import socket
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Barrier, Lock

import pytest
from typer.testing import CliRunner

from rerunner.cassette import Cassette, CassetteError
from rerunner.cli import app
from rerunner.load_gen import generate_load
from rerunner.matcher import compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.proxy_server import ProxyReplayConfig


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    original = socket.socket.connect

    def connect(sock: socket.socket, address: tuple[str, int]) -> None:
        assert address[0] == "127.0.0.1", "Unexpected outbound connection"
        original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


def _entry(
    step: int,
    *,
    url: str = "https://provider.invalid/v1/test?variant=one",
    body: str = '{"input":"synthetic"}',
    response: RecordedResponse | None = None,
    key: str | None = None,
    method: str = "POST",
) -> CassetteEntry:
    return CassetteEntry(
        step=step,
        request=RecordedRequest(
            method=method,
            url=url,
            body=body,
            headers={"Authorization": "synthetic-never-forwarded"},
            request_key=key if key is not None else compute_request_key(method, url, body),
        ),
        response=response
        if response is not None
        else RecordedResponse(status_code=200, body=str(step)),
    )


def _save(path: Path, *entries: CassetteEntry) -> Path:
    cassette = Cassette(path)
    for entry in entries:
        cassette.append_entry(entry)
    cassette.save()
    return path


def test_concurrent_sessions_preserve_duplicate_keys_and_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workers = 4
    path = _save(
        tmp_path / "session.jsonl",
        _entry(1),
        _entry(2),  # Same key, distinct response: shared cursors would fail.
        _entry(
            3,
            url="https://another.invalid/v1/test?variant=two",
            response=RecordedResponse(
                status_code=200,
                is_streaming=True,
                chunks=["data: first\n\n", "data: [DONE]\n\n"],
                chunk_delays_ms=[1000, 1000],
            ),
        ),
        CassetteEntry(step=4, entry_type="side_effect", side_effect_name="never_execute"),
        CassetteEntry(step=5, entry_type="tool", side_effect_name="never_execute"),
    )
    before = path.read_bytes()
    barrier = Barrier(workers, timeout=10)
    lock = Lock()
    seen: set[int] = set()
    original = ProxyReplayConfig.find_replay_match

    def find(
        config: ProxyReplayConfig, method: str, request_path: str, body: bytes
    ) -> CassetteEntry | None:
        with lock:
            first = id(config) not in seen
            seen.add(id(config))
        if first:
            # All workers must reach the server concurrently; no timing threshold.
            barrier.wait()
        return original(config, method, request_path, body)

    monkeypatch.setattr(ProxyReplayConfig, "find_replay_match", find)
    report = generate_load(path, concurrency=workers)
    assert len(seen) == workers
    assert report.sessions == workers
    assert report.requests == report.succeeded == 3 * workers
    assert (
        report.failed
        == report.http_errors
        == report.replay_mismatches
        == report.transport_errors
        == 0
    )
    assert report.skipped_steps_per_session == 2
    assert 0 < report.latency_p50_ms <= report.latency_p95_ms
    assert report.requests_per_second == pytest.approx(report.requests / report.elapsed_seconds)
    assert path.read_bytes() == before


def test_errors_are_classified_and_cli_exits_nonzero(tmp_path: Path) -> None:
    path = _save(
        tmp_path / "errors.jsonl",
        _entry(1, response=RecordedResponse(status_code=429, body="recorded error")),
        _entry(2, body="unmatched", key="not-the-computed-key"),
        _entry(3, body="valid"),
        _entry(
            4,
            body="redirect",
            response=RecordedResponse(
                status_code=302, headers={"Location": "https://external.invalid/"}, body=""
            ),
        ),
    )
    result = CliRunner().invoke(app, ["load-gen", str(path), "--concurrency", "2", "--json"])
    assert result.exit_code == 1, result.output
    metrics = json.loads(result.stdout)
    assert metrics["requests"] == 8
    assert metrics["succeeded"] == 2
    assert metrics["failed"] == 6
    assert metrics["http_errors"] == 4
    assert metrics["replay_mismatches"] == 2
    assert metrics["transport_errors"] == 0


def test_socket_failures_are_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _save(tmp_path / "timeout.jsonl", _entry(1))

    def fail(_sock: socket.socket, _address: tuple[str, int]) -> None:
        raise TimeoutError("synthetic socket timeout")

    monkeypatch.setattr(socket.socket, "connect", fail)
    report = generate_load(path, concurrency=2)
    assert report.requests == report.failed == report.transport_errors == 2
    assert report.succeeded == 0


@pytest.mark.parametrize("concurrency", [0, -1, 101])
def test_invalid_concurrency(tmp_path: Path, concurrency: int) -> None:
    with pytest.raises(ValueError, match="Concurrency"):
        generate_load(tmp_path / "unused.jsonl", concurrency=concurrency)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_timeout(tmp_path: Path, timeout: float) -> None:
    with pytest.raises(ValueError, match="Timeout"):
        generate_load(tmp_path / "unused.jsonl", timeout=timeout)


def test_missing_empty_and_corrupt_input(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        generate_load(tmp_path / "missing.jsonl")
    path = _save(tmp_path / "empty.jsonl", CassetteEntry(step=1, entry_type="tool"))
    with pytest.raises(ValueError, match="no replayable HTTP"):
        generate_load(path)
    path = _save(tmp_path / "corrupt.jsonl", _entry(1))
    path.write_text(path.read_text().replace("synthetic", "tampered"))
    with pytest.raises(CassetteError, match="Integrity"):
        generate_load(path)


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (_entry(1, method="OPTIONS"), "Unsupported HTTP method"),
        (_entry(1, url="/relative"), "Invalid absolute HTTP URL"),
        (_entry(1, url="https://user:pass@provider.invalid/"), "Invalid absolute HTTP URL"),
        (_entry(1, response=RecordedResponse(status_code=101)), "Unsupported HTTP response"),
        (
            _entry(1, response=RecordedResponse(status_code=200, is_base64=True)),
            "Unsupported base64",
        ),
        (CassetteEntry(step=1), "lacks a request or response"),
    ],
)
def test_unsupported_steps_fail_before_run(
    tmp_path: Path, entry: CassetteEntry, message: str
) -> None:
    path = _save(tmp_path / "invalid.jsonl", entry)
    with pytest.raises(ValueError, match=message):
        generate_load(path)


@pytest.mark.parametrize("suffix", [".jsonl", ".jsonl.gz", ".zst"])
def test_cli_success_and_compression(tmp_path: Path, suffix: str) -> None:
    path = _save(tmp_path / f"session{suffix}", _entry(1, method="GET", body=""))
    result = CliRunner().invoke(app, ["load-gen", str(path), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["succeeded"] == 1


def test_cli_invalid_input(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["load-gen", str(tmp_path / "missing.jsonl"), "--json"])
    assert result.exit_code != 0
    assert "local cassette file" in result.output
    result = runner.invoke(app, ["load-gen", "unused.jsonl", "--concurrency", "0"])
    assert result.exit_code != 0


def test_methods_absolute_targets_and_no_forwarded_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    methods = ["GET", "POST", "PUT", "PATCH", "DELETE"]
    urls = [f"https://provider.invalid/v1/test?q={index}" for index in range(len(methods))]
    path = _save(
        tmp_path / "methods.jsonl",
        *(
            _entry(index + 1, method=method, url=url)
            for index, (method, url) in enumerate(zip(methods, urls, strict=True))
        ),
    )
    seen: list[tuple[str, str, str | None, str | None]] = []
    original = BaseHTTPRequestHandler.parse_request

    def parse(handler: BaseHTTPRequestHandler) -> bool:
        valid = original(handler)
        if valid:
            seen.append(
                (
                    handler.command,
                    handler.path,
                    handler.headers.get("Authorization"),
                    handler.headers.get("Host"),
                )
            )
        return valid

    monkeypatch.setattr(BaseHTTPRequestHandler, "parse_request", parse)
    report = generate_load(path)
    assert report.requests == report.succeeded == 5
    assert seen == [
        (method, url, None, "127.0.0.1") for method, url in zip(methods, urls, strict=True)
    ]


def test_replay_miss_cannot_be_masked_by_identical_recorded_error(tmp_path: Path) -> None:
    url = "https://provider.invalid/v1/test"
    miss_body = json.dumps(
        {
            "error": "Rerunner replay miss: no matching recorded HTTP interaction found.",
            "method": "POST",
            "path": url,
        }
    )
    path = _save(
        tmp_path / "ambiguous-error.jsonl",
        _entry(
            1,
            url=url,
            key="incorrect-key",
            response=RecordedResponse(status_code=502, body=miss_body),
        ),
    )
    report = generate_load(path)
    assert report.requests == report.failed == report.replay_mismatches == 1
    assert report.http_errors == report.transport_errors == 0
