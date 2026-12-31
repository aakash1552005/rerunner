"""Scenario compilation and real sync/async replay resilience regression tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from rerunner.async_transport import AsyncCassetteTransport
from rerunner.cassette import Cassette, CassetteError
from rerunner.chaos import Action, ChaosPolicy, Latency, Match, Rule, compile_chaos_cassette
from rerunner.cli import app
from rerunner.matcher import compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.transport import CassetteTransport

URL = "https://example.test/v1/completions"
OTHER = "https://example.test/v1/other"
CHUNKS = ["data: first\n\n", "data: second\n\n", "data: [DONE]\n\n"]


def _entry(step: int, *, url: str = URL, stream: bool = False) -> CassetteEntry:
    return CassetteEntry(
        step=step,
        timestamp=float(step),
        request=RecordedRequest(
            method="POST",
            url=url,
            body="{}",
            request_key=compute_request_key("POST", url, "{}"),
        ),
        response=RecordedResponse(
            status_code=200,
            headers={
                "content-type": "text/event-stream" if stream else "application/json",
                "etag": "previous",
                "content-length": "100",
            },
            body="".join(CHUNKS) if stream else '{"ok":true}',
            is_streaming=stream,
            chunks=CHUNKS if stream else [],
            chunk_delays_ms=[0, 0, 0] if stream else [],
        ),
    )


def _save(path: Path, *entries: CassetteEntry, sanitized: bool = True) -> Path:
    cassette = Cassette(path)
    cassette.metadata.created_at = 1.0
    cassette.metadata.sanitized = sanitized
    for entry in entries:
        cassette.append_entry(entry)
    cassette.save()
    return path


def _policy(*rules: Rule, seed: int = 42) -> ChaosPolicy:
    return ChaosPolicy(rules=list(rules), seed=seed)


def _forbid(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("Replay touched the live network")


def test_retry_and_fallback_on_rate_limit_and_server_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _save(tmp_path / "source.jsonl", _entry(1), _entry(2), _entry(3))
    before = source.read_bytes()
    out = tmp_path / "chaos.jsonl"
    policy = _policy(
        Rule(match=Match(step=1), action=Action(inject_status=429, headers={"Retry-After": "2"})),
        Rule(match=Match(step=2), action=Action(inject_status=503)),
    )
    report = compile_chaos_cassette(source, out, policy=policy)
    assert (report.total, report.eligible, report.mutated, report.http_errors) == (3, 2, 2, 2)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid)
    # A realistic retrying client must survive both injected failures, then
    # consume the next recorded success; no requests go to the actual provider.
    statuses = []
    backoff = []
    with httpx.Client(transport=CassetteTransport(out)) as client:
        for _ in range(3):
            response = client.post(URL, content="{}")
            statuses.append(response.status_code)
            if response.status_code in (429, 503):
                backoff.append(response.headers.get("retry-after"))
                continue
            response.raise_for_status()
            assert response.json() == {"ok": True}
            break
    assert statuses == [429, 503, 200]
    assert backoff == ["2", None]
    assert source.read_bytes() == before
    entries = Cassette.load(out).entries
    assert [entry.request for entry in entries] == [
        entry.request for entry in Cassette.load(source).entries
    ]


def test_rule_selection_latency_composition_and_seed(tmp_path: Path) -> None:
    source = _save(
        tmp_path / "source.jsonl",
        *(_entry(i) for i in range(1, 31)),
        _entry(31, url=OTHER),
        CassetteEntry(
            step=32, entry_type="tool", side_effect_name="lookup", side_effect_result="ok"
        ),
    )
    rules = [
        Rule(
            match=Match(url_contains="completions"),
            probability=0.5,
            action=Action(inject_status=500),
        ),
        Rule(
            match=Match(step=1),
            action=Action(inject_status=504),
            latency=Latency(min_ms=10, max_ms=10),
        ),
        Rule(match=Match(step=1), latency=Latency(min_ms=5, max_ms=5)),
    ]
    a, b, c = (tmp_path / name for name in ("a.jsonl", "b.jsonl", "c.jsonl"))
    report = compile_chaos_cassette(source, a, policy=_policy(*rules))
    assert compile_chaos_cassette(source, b, policy=_policy(*rules)) == report
    compile_chaos_cassette(source, c, policy=_policy(*rules, seed=77))
    assert a.read_bytes() == b.read_bytes()
    assert a.read_bytes() != c.read_bytes()
    entries = Cassette.load(a).entries
    assert entries[0].response is not None and entries[0].response.synthetic_delay_ms == 15
    assert entries[-2].response is not None and entries[-2].response.status_code == 200
    assert entries[-1].side_effect_result == "ok"
    assert report.eligible == 30
    assert 0 < report.http_errors < 30
    assert report.delayed == 1


@pytest.mark.parametrize("async_replay", [False, True])
@pytest.mark.asyncio
async def test_delay_reaches_sync_and_async_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, async_replay: bool
) -> None:
    path = tmp_path / "delayed.jsonl"
    compile_chaos_cassette(
        _save(tmp_path / "source.jsonl", _entry(1)),
        path,
        policy=_policy(Rule(latency=Latency(min_ms=300, max_ms=300))),
    )
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async def async_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid)
    if async_replay:
        monkeypatch.setattr(asyncio, "sleep", async_sleep)
        async with httpx.AsyncClient(transport=AsyncCassetteTransport(path), timeout=1) as client:
            assert (await client.post(URL, content="{}")).status_code == 200
        async with httpx.AsyncClient(transport=AsyncCassetteTransport(path), timeout=0.1) as client:
            with pytest.raises(httpx.ReadTimeout, match="Injected replay"):
                await client.post(URL, content="{}")
    else:
        import time

        monkeypatch.setattr(time, "sleep", fake_sleep)
        with httpx.Client(transport=CassetteTransport(path), timeout=1) as client:
            assert client.post(URL, content="{}").status_code == 200
        with (
            httpx.Client(transport=CassetteTransport(path), timeout=0.1) as client,
            pytest.raises(httpx.ReadTimeout, match="Injected replay"),
        ):
            client.post(URL, content="{}")
    assert sleeps == [0.3, 0.1]


@pytest.mark.parametrize("async_replay", [False, True])
@pytest.mark.asyncio
async def test_stream_drops_after_exact_chunk_and_retry_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, async_replay: bool
) -> None:
    path = tmp_path / "drop.jsonl"
    source = _save(tmp_path / "source.jsonl", _entry(1, stream=True), _entry(2, stream=True))
    result = compile_chaos_cassette(
        source,
        path,
        policy=_policy(Rule(match=Match(step=1), action=Action(drop_stream_chunk_at=1))),
    )
    assert result.stream_drops == 1
    first = Cassette.load(path).entries[0].response
    assert first is not None and first.chunks == CHUNKS[:1]
    assert first.body == CHUNKS[0]
    assert "content-length" not in first.headers and "etag" not in first.headers
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid)
    if async_replay:
        async with httpx.AsyncClient(transport=AsyncCassetteTransport(path)) as client:
            async with client.stream("POST", URL, content="{}") as response:
                chunks = response.aiter_raw()
                assert await anext(chunks) == CHUNKS[0].encode()
                with pytest.raises(httpx.RemoteProtocolError):
                    await anext(chunks)
            assert (await client.post(URL, content="{}")).text == "".join(CHUNKS)
    else:
        with httpx.Client(transport=CassetteTransport(path)) as client:
            with client.stream("POST", URL, content="{}") as response:
                chunks = response.iter_raw()
                assert next(chunks) == CHUNKS[0].encode()
                with pytest.raises(httpx.RemoteProtocolError):
                    next(chunks)
            assert client.post(URL, content="{}").text == "".join(CHUNKS)


@pytest.mark.parametrize(
    "bad",
    [
        {"rules": []},
        {"version": "2.0", "rules": [{"latency": {"min_ms": 0, "max_ms": 1}}]},
        {"rules": [{"probability": -1, "action": {"inject_status": 429}}]},
        {"rules": [{"probability": float("nan"), "action": {"inject_status": 429}}]},
        {"rules": [{"action": {"inject_status": 200}}]},
        {"rules": [{"action": {"inject_status": 429, "drop_stream_chunk_at": 1}}]},
        {"rules": [{"action": {"drop_stream_chunk_at": 0}}]},
        {"rules": [{"action": {"inject_status": 500, "headers": {"Content-Length": "15"}}}]},
        {"rules": [{"action": {"inject_status": 500, "headers": {"Bad:Header": "x"}}}]},
        {"rules": [{"action": {"inject_status": 500, "headers": {"X-Note": "a\r\nb"}}}]},
        {"rules": [{"latency": {"min_ms": 5, "max_ms": 1}}]},
        {"rules": [{"latency": {"min_ms": 0, "max_ms": 60_001}}]},
        {"rules": [{"match": {"entry_type": "tool"}, "action": {"inject_status": 500}}]},
        {"rules": [{"typo": True}]},
    ],
)
def test_invalid_scenarios_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ChaosPolicy.model_validate(bad)


def test_integrity_backwards_compatibility_and_tampering(tmp_path: Path) -> None:
    source = _save(tmp_path / "source.jsonl", _entry(1))
    assert b"synthetic_delay_ms" not in source.read_bytes()
    path = tmp_path / "dest.jsonl"
    compile_chaos_cassette(source, path, policy=_policy(Rule(latency=Latency(min_ms=5, max_ms=5))))
    assert Cassette.load(path).entries[0].response is not None
    path.write_bytes(
        path.read_bytes().replace(b'"synthetic_delay_ms":5', b'"synthetic_delay_ms":6')
    )
    with pytest.raises(CassetteError, match="Integrity check"):
        Cassette.load(path)
    with pytest.raises(CassetteError, match="Integrity check"):
        compile_chaos_cassette(
            path, tmp_path / "other.jsonl", policy=_policy(Rule(action=Action(inject_status=429)))
        )


def test_no_overwrite_unsanitized_and_ineligible(tmp_path: Path) -> None:
    source = _save(tmp_path / "source.jsonl", _entry(1))
    out = tmp_path / "out.jsonl"
    with pytest.raises(ValueError, match="No eligible"):
        compile_chaos_cassette(
            source, out, policy=_policy(Rule(action=Action(drop_stream_chunk_at=1)))
        )
    assert not out.exists()
    with pytest.raises(FileExistsError):
        compile_chaos_cassette(
            source, source, policy=_policy(Rule(action=Action(inject_status=429)))
        )
    unsafe = _save(tmp_path / "unsafe.jsonl", _entry(1), sanitized=False)
    with pytest.raises(ValueError, match="sanitized"):
        compile_chaos_cassette(unsafe, out, policy=_policy(Rule(action=Action(inject_status=429))))
    assert not out.exists()


def test_cli_yaml_flags_and_policy_sanitization(tmp_path: Path) -> None:
    source = _save(tmp_path / "source.jsonl", _entry(1), _entry(2, stream=True))
    config = tmp_path / "scenario.yaml"
    config.write_text(
        """
version: "1.0"
seed: 1337
rules:
  - match:
      step: 1
    action:
      inject_status: 429
      headers:
        Retry-After: "3"
        Authorization: "Bearer secret-key"
      body: '{"message":"person@example.com"}'
  - match:
      step: 2
    action:
      drop_stream_chunk_at: 1
    latency:
      min_ms: 10
      max_ms: 10
""",
        encoding="utf-8",
    )
    runner = CliRunner()
    result = runner.invoke(app, ["chaos", str(source), "--config", str(config)])
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["http_errors"] == summary["stream_drops"] == summary["delayed"] == 1
    assert b"secret-key" not in Path(summary["output"]).read_bytes()
    assert b"person@example.com" not in Path(summary["output"]).read_bytes()
    target = tmp_path / "flags.jsonl"
    result = runner.invoke(
        app,
        [
            "chaos",
            str(source),
            "-o",
            str(target),
            "--rate-limit-rate",
            "1",
            "--retry-after",
            "2.5",
            "--latency-jitter-ms",
            "10",
            "--seed",
            "9",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["http_errors"] == 2
    response = Cassette.load(target).entries[0].response
    assert response is not None and response.headers["retry-after"] == "3"
    assert (
        runner.invoke(
            app, ["chaos", str(source), "--config", str(config), "--rate-limit-rate", "1"]
        ).exit_code
        != 0
    )
    assert runner.invoke(app, ["chaos", str(source), "--retry-after", "2"]).exit_code != 0
    assert runner.invoke(app, ["chaos", str(source)]).exit_code != 0
    assert runner.invoke(app, ["chaos", str(source), "--config", str(config)]).exit_code != 0


def test_proxy_replays_synthetic_latency_without_original_timing(tmp_path: Path) -> None:
    from time import monotonic

    from rerunner.proxy_server import RerunnerProxyServer

    path = tmp_path / "proxy.jsonl"
    compile_chaos_cassette(
        _save(tmp_path / "source.jsonl", _entry(1)),
        path,
        policy=_policy(
            Rule(latency=Latency(min_ms=120, max_ms=120), action=Action(inject_status=503))
        ),
    )
    server = RerunnerProxyServer(path, port=0, simulate_latency=False).start_in_thread()
    try:
        with httpx.Client(trust_env=False, timeout=3) as client:
            start = monotonic()
            response = client.post(server.base_url + "/v1/completions", content="{}")
            elapsed = monotonic() - start
        assert response.status_code == 503
        assert elapsed >= 0.10
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_async_latency_yields_to_other_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "async.jsonl"
    compile_chaos_cassette(
        _save(tmp_path / "source.jsonl", _entry(1)),
        path,
        policy=_policy(Rule(latency=Latency(min_ms=60, max_ms=60))),
    )
    started, release = asyncio.Event(), asyncio.Event()

    async def controlled_sleep(seconds: float) -> None:
        assert seconds == 0.06
        started.set()
        await release.wait()

    monkeypatch.setattr(asyncio, "sleep", controlled_sleep)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid)
    async with httpx.AsyncClient(transport=AsyncCassetteTransport(path)) as client:
        pending = asyncio.create_task(client.post(URL, content="{}"))
        await asyncio.wait_for(started.wait(), timeout=1)
        assert not pending.done()
        release.set()
        assert (await asyncio.wait_for(pending, timeout=1)).status_code == 200


def test_zero_probability_no_fault_and_original_delays_preserved(tmp_path: Path) -> None:
    original = _entry(1)
    assert original.response is not None
    original.response.synthetic_delay_ms = 20
    source = _save(tmp_path / "source.jsonl", original)
    target = tmp_path / "none.jsonl"
    report = compile_chaos_cassette(
        source,
        target,
        policy=_policy(
            Rule(
                probability=0,
                action=Action(inject_status=500),
                latency=Latency(min_ms=10, max_ms=10),
            )
        ),
    )
    assert report.eligible == 1 and report.mutated == 0
    assert source.read_bytes() == target.read_bytes()
    capped = tmp_path / "capped.jsonl"
    compile_chaos_cassette(
        source,
        capped,
        policy=_policy(
            Rule(latency=Latency(min_ms=60_000, max_ms=60_000)),
            Rule(latency=Latency(min_ms=50, max_ms=50)),
        ),
    )
    response = Cassette.load(capped).entries[0].response
    assert response is not None and response.synthetic_delay_ms == 60_000
