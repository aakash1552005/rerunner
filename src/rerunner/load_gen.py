"""Generate concurrent HTTP workloads against isolated local replay proxies."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from math import ceil, isfinite
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit

from rerunner.cassette import Cassette
from rerunner.matcher import compute_request_key
from rerunner.models import RecordedRequest, RecordedResponse
from rerunner.proxy_server import RerunnerProxyServer

MAX_CONCURRENCY = 100
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True)
class _Interaction:
    request: RecordedRequest
    response: RecordedResponse
    matches_key: bool


@dataclass(frozen=True)
class _Result:
    elapsed_ms: float
    failure: str | None


@dataclass(frozen=True)
class LoadReport:
    """Aggregate results; latency measures complete HTTP response reads."""

    sessions: int
    requests: int
    succeeded: int
    failed: int
    http_errors: int
    replay_mismatches: int
    transport_errors: int
    skipped_steps_per_session: int
    elapsed_seconds: float
    requests_per_second: float
    latency_p50_ms: float
    latency_p95_ms: float


def _percentile(samples: list[float], percentile: float) -> float:
    return sorted(samples)[ceil(len(samples) * percentile) - 1]


def _workload(cassette: Cassette) -> tuple[list[_Interaction], int]:
    interactions: list[_Interaction] = []
    skipped = 0
    for entry in cassette.entries:
        if entry.entry_type != "http":
            skipped += 1
            continue
        request, response = entry.request, entry.response
        if request is None or response is None:
            raise ValueError(f"HTTP step {entry.step} lacks a request or response")
        if request.method.upper() not in _METHODS:
            raise ValueError(f"Unsupported HTTP method at step {entry.step}")
        try:
            url = urlsplit(request.url)
            valid_url = (
                url.scheme in {"http", "https"}
                and bool(url.hostname)
                and url.username is None
                and url.password is None
                and not url.fragment
                and request.url.isascii()
                and all(32 < ord(char) < 127 for char in request.url)
            )
        except ValueError:
            valid_url = False
        if not valid_url:
            raise ValueError(f"Invalid absolute HTTP URL at step {entry.step}")
        if not 200 <= response.status_code <= 599:
            raise ValueError(f"Unsupported HTTP response status at step {entry.step}")
        if response.is_base64:
            raise ValueError(f"Unsupported base64 HTTP response at step {entry.step}")
        matches_key = (
            compute_request_key(request.method, request.url, request.body) == request.request_key
        )
        interactions.append(_Interaction(request, response, matches_key))
    if not interactions:
        raise ValueError("Cassette has no replayable HTTP interactions")
    return interactions, skipped


def _run_session(path: Path, interactions: list[_Interaction], timeout: float) -> list[_Result]:
    # Each session gets its own cassette cursors. The original URL is sent
    # as an absolute-form request target, not used as a connection address.
    server = RerunnerProxyServer(path, host="127.0.0.1", port=0, mode="replay").start_in_thread()
    results: list[_Result] = []
    try:
        for interaction in interactions:
            request, expected = interaction.request, interaction.response
            connection = HTTPConnection("127.0.0.1", server.port, timeout=timeout)
            started = perf_counter()
            failure = None
            try:
                # Do not forward recorded headers (which could contain credentials)
                # or follow redirects. The socket destination is always loopback.
                connection.request(
                    request.method.upper(),
                    request.url,
                    body=request.body.encode("utf-8"),
                    headers={"Host": "127.0.0.1", "Connection": "close"},
                )
                response = connection.getresponse()
                body = response.read()
                expected_body = (
                    "".join(expected.chunks)
                    if expected.is_streaming and expected.chunks
                    else expected.body
                ).encode("utf-8")
                if expected.status_code in {204, 304}:
                    expected_body = b""
                if (
                    not interaction.matches_key
                    or response.status != expected.status_code
                    or body != expected_body
                ):
                    failure = "replay"
                elif not 200 <= response.status < 300:
                    failure = "http"
            except (OSError, HTTPException, ValueError):
                failure = "transport"
            finally:
                connection.close()
            results.append(_Result((perf_counter() - started) * 1000, failure))
    finally:
        server.shutdown()
    return results


def generate_load(
    cassette_path: Path, *, concurrency: int = 1, timeout: float = 10.0
) -> LoadReport:
    """Replay one complete HTTP session per worker, with no live upstream.

    Non-HTTP steps are skipped, not executed. The timeout is a socket I/O
    timeout in seconds. No recorded headers or redirects are forwarded.
    The input cassette is never modified.
    """
    if not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"Concurrency must be between 1 and {MAX_CONCURRENCY}")
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("Timeout must be finite and positive")
    if not cassette_path.is_file():
        raise FileNotFoundError("A local cassette file is required")

    # All workers see the same verified snapshot, even if the input changes
    # during the run. Preserve its suffix for compressed cassette loading.
    with TemporaryDirectory(prefix="rerunner-load-") as directory:
        snapshot = Path(directory) / cassette_path.name
        copyfile(cassette_path, snapshot)
        interactions, skipped = _workload(Cassette.load(snapshot))
        started = perf_counter()
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [
                executor.submit(_run_session, snapshot, interactions, timeout)
                for _ in range(concurrency)
            ]
            results = [result for future in futures for result in future.result()]
        elapsed = perf_counter() - started

    samples = [result.elapsed_ms for result in results]
    http_errors = sum(result.failure == "http" for result in results)
    mismatches = sum(result.failure == "replay" for result in results)
    transport_errors = sum(result.failure == "transport" for result in results)
    failed = http_errors + mismatches + transport_errors
    return LoadReport(
        sessions=concurrency,
        requests=len(results),
        succeeded=len(results) - failed,
        failed=failed,
        http_errors=http_errors,
        replay_mismatches=mismatches,
        transport_errors=transport_errors,
        skipped_steps_per_session=skipped,
        elapsed_seconds=elapsed,
        requests_per_second=len(results) / elapsed,
        latency_p50_ms=_percentile(samples, 0.50),
        latency_p95_ms=_percentile(samples, 0.95),
    )
