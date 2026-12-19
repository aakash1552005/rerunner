"""Exercise both phases of the offline demos, including the cassette read."""

from pathlib import Path
import runpy

import httpx
import pytest

from rerunner import Cassette
from rerunner.side_effects import get_active_cassette

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def reloaded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Cassette]:
    monkeypatch.chdir(tmp_path)
    load = Cassette.load
    cassettes = []

    def track_load(path: str | Path, verify_integrity: bool = True) -> Cassette:
        cassette = load(path, verify_integrity=verify_integrity)
        cassettes.append(cassette)
        return cassette

    def no_network(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected live HTTP request to {request.url.host}")

    monkeypatch.setattr(Cassette, "load", staticmethod(track_load))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    return cassettes


def test_agent_flight_executes_db_action_only_when_recording(
    reloaded: list[Cassette], capsys: pytest.CaptureFixture[str]
) -> None:
    runpy.run_path(str(EXAMPLES / "agent_flight_demo.py"), run_name="__main__")
    recorded, replayed = capsys.readouterr().out.split("PHASE 2:")
    assert recorded.count("[DB ACTION]") == 1
    assert "[DB ACTION]" not in replayed
    assert "Report stored with ID: row_id_48291" in replayed
    assert get_active_cassette() is None
    (cassette,) = reloaded
    assert [e.entry_type for e in cassette.entries] == ["http", "side_effect", "http"]


def test_anthropic_demo_replays_saved_stream_without_calling_origin(
    reloaded: list[Cassette], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("anthropic")
    origin = httpx.MockTransport.handle_request
    calls = []

    def track_request(self: httpx.MockTransport, request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return origin(self, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_request", track_request)
    runpy.run_path(str(EXAMPLES / "02_anthropic_sse_streaming.py"), run_name="__main__")
    assert calls == ["/v1/messages"]
    (cassette,) = reloaded
    (entry,) = cassette.entries
    assert entry.response is not None and entry.response.is_streaming
    assert len(entry.response.chunks) > 1
    assert capsys.readouterr().out.count("Deterministic replay guarantees") == 2
