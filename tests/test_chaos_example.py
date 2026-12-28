"""Regression coverage for the offline chaos cookbook's retry policy."""

from pathlib import Path
import runpy

import httpx
import pytest

from rerunner import CassetteTransport


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "04_chaos_fault_injection.py"


@pytest.mark.parametrize("status", [429, 503])
def test_fault_retry_backoff_and_replay(
    status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    example = runpy.run_path(str(EXAMPLE))
    run_agent = example["run_agent_with_retry"]
    delays: list[float] = []
    monkeypatch.setattr(example["time"], "sleep", delays.append)
    calls: list[str] = []

    def origin(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "api.openai.com":
            if status == 429:
                return httpx.Response(status, json={"error": {"message": "rate limit"}})
            return httpx.Response(status, text="temporarily unavailable")
        return httpx.Response(200, json={"content": [{"text": "fallback"}]})

    cassette_path = tmp_path / "chaos.jsonl"
    with httpx.Client(
        transport=CassetteTransport(
            cassette_path, mode="record", real_transport=httpx.MockTransport(origin)
        ),
        trust_env=False,
    ) as client:
        assert run_agent(client, "prompt", max_retries=3) == "fallback"

    assert calls == ["api.openai.com"] * 3 + ["api.anthropic.com"]
    assert delays == [0.05, 0.1]

    def no_network(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected live request: {request.url}")

    delays.clear()
    with httpx.Client(
        transport=CassetteTransport(
            cassette_path, mode="replay", real_transport=httpx.MockTransport(no_network)
        ),
        trust_env=False,
    ) as client:
        assert run_agent(client, "prompt", max_retries=3) == "fallback"

    assert delays == [0.05, 0.1]
    assert calls == ["api.openai.com"] * 3 + ["api.anthropic.com"]
