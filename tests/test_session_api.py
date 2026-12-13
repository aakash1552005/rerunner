"""Tests for rerunner.Session API, modes, and environment variable overrides."""

from __future__ import annotations

from pathlib import Path
import pytest
import httpx

from rerunner import CassetteMissingError, Session, SessionContext, fork, record, replay


def _mock_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/test":
        return httpx.Response(200, json={"message": "hello", "path": request.url.path})
    return httpx.Response(404, json={"error": "not found"})


def test_session_auto_mode_new_and_existing(tmp_path: Path) -> None:
    cassette_file = tmp_path / "test_auto.zst"
    mock_transport = httpx.MockTransport(_mock_handler)

    # 1. Non-existent file -> 'record' mode
    with Session(cassette_file, mode="auto") as session:
        assert session.mode == "record"
        session.transport.real_transport = mock_transport
        client = session.get_client()
        resp = client.get("https://api.example.com/test")
        assert resp.status_code == 200
        assert resp.json()["message"] == "hello"

    assert cassette_file.exists()
    assert cassette_file.stat().st_size > 0

    # 2. Existing file -> 'replay' mode
    with Session(cassette_file, mode="auto") as session:
        assert session.mode == "replay"
        client = session.get_client()
        resp = client.get("https://api.example.com/test")
        assert resp.status_code == 200
        assert resp.json()["message"] == "hello"


def test_record_missing_mode_replays_and_appends_sync(tmp_path: Path) -> None:
    cassette_file = tmp_path / "record_missing.jsonl"
    with Session(cassette_file, mode="record") as session:
        session.transport.real_transport = httpx.MockTransport(_mock_handler)
        session.get_client().get("https://api.example.com/test")

    live_paths: list[str] = []

    def live_handler(request: httpx.Request) -> httpx.Response:
        live_paths.append(request.url.path)
        return httpx.Response(201, json={"path": request.url.path})

    with Session(cassette_file, mode="record-missing") as session:
        assert session.mode == "record-missing"
        session.transport.real_transport = httpx.MockTransport(live_handler)
        client = session.get_client()
        cached = client.get("https://api.example.com/test")
        fresh = client.get("https://api.example.com/new")
        assert cached.status_code == 200
        assert cached.json()["message"] == "hello"
        assert fresh.status_code == 201
        assert fresh.json()["path"] == "/new"

    assert live_paths == ["/new"]
    with Session(cassette_file, mode="replay") as session:
        client = session.get_client()
        assert client.get("https://api.example.com/test").status_code == 200
        assert client.get("https://api.example.com/new").status_code == 201


def test_record_missing_mode_accepts_empty_cassette(tmp_path: Path) -> None:
    cassette_file = tmp_path / "empty_record_missing.jsonl"
    cassette_file.touch()
    with Session(cassette_file, mode="record-missing") as session:
        session.transport.real_transport = httpx.MockTransport(_mock_handler)
        response = session.get_client().get("https://api.example.com/test")
        assert response.status_code == 200

    with Session(cassette_file, mode="replay") as session:
        assert session.get_client().get("https://api.example.com/test").status_code == 200


def test_session_replay_mode_missing_raises_error(tmp_path: Path) -> None:
    missing_file = tmp_path / "missing.jsonl"
    with (
        pytest.raises(CassetteMissingError, match="does not exist or is empty"),
        Session(missing_file, mode="replay"),
    ):
        pass


def test_session_env_mode_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing_file = tmp_path / "env_override.jsonl"

    # Set RERUNNER_MODE=replay
    monkeypatch.setenv("RERUNNER_MODE", "replay")
    with pytest.raises(CassetteMissingError), Session(missing_file, mode="auto"):
        pass

    # Record first with RERUNNER_MODE=record
    monkeypatch.setenv("RERUNNER_MODE", "record")
    mock_transport = httpx.MockTransport(_mock_handler)
    with Session(missing_file, mode="auto") as session:
        assert session.mode == "record"
        session.transport.real_transport = mock_transport
        client = session.get_client()
        resp = client.get("https://api.example.com/test")
        assert resp.status_code == 200

    # Now verify with RERUNNER_MODE=replay
    monkeypatch.setenv("RERUNNER_MODE", "replay")
    with Session(missing_file, mode="auto") as session:
        assert session.mode == "replay"
        client = session.get_client()
        resp = client.get("https://api.example.com/test")
        assert resp.status_code == 200


def test_convenience_functions(tmp_path: Path) -> None:
    cassette_file = tmp_path / "convenience.cassette.zst"
    mock_transport = httpx.MockTransport(_mock_handler)

    with record(cassette_file) as session:
        assert session.mode == "record"
        session.transport.real_transport = mock_transport
        client = session.get_client()
        resp = client.get("https://api.example.com/test")
        assert resp.status_code == 200

    with replay(cassette_file) as session:
        assert session.mode == "replay"
        client = session.get_client()
        resp = client.get("https://api.example.com/test")
        assert resp.status_code == 200

    with fork(cassette_file, step=1) as session:
        assert session.mode == "fork"
        client = session.get_client()
        resp = client.get("https://api.example.com/test")
        assert resp.status_code == 200


@pytest.mark.asyncio
async def test_async_session_context_manager(tmp_path: Path) -> None:
    cassette_file = tmp_path / "async_session.jsonl"

    async def async_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"async": True})

    async_mock = httpx.MockTransport(async_handler)

    async with Session(cassette_file, mode="record") as session:
        session.async_transport.real_transport = async_mock
        client = session.get_async_client()
        resp = await client.get("https://api.example.com/async")
        assert resp.status_code == 200
        assert resp.json()["async"] is True

    assert cassette_file.exists()

    async with Session(cassette_file, mode="replay") as session:
        client = session.get_async_client()
        resp = await client.get("https://api.example.com/async")
        assert resp.status_code == 200
        assert resp.json()["async"] is True


@pytest.mark.asyncio
async def test_record_missing_mode_replays_and_appends_async(tmp_path: Path) -> None:
    cassette_file = tmp_path / "record_missing_async.jsonl"

    async def initial_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": request.url.path})

    async with Session(cassette_file, mode="record") as session:
        session.async_transport.real_transport = httpx.MockTransport(initial_handler)
        client = session.get_async_client()
        await client.get("https://api.example.com/cached")

    live_paths: list[str] = []

    async def live_handler(request: httpx.Request) -> httpx.Response:
        live_paths.append(request.url.path)
        return httpx.Response(201, json={"path": request.url.path})

    async with Session(cassette_file, mode="record-missing") as session:
        session.async_transport.real_transport = httpx.MockTransport(live_handler)
        client = session.get_async_client()
        cached = await client.get("https://api.example.com/cached")
        fresh = await client.get("https://api.example.com/new")
        assert cached.status_code == 200
        assert fresh.status_code == 201

    assert live_paths == ["/new"]
    async with Session(cassette_file, mode="replay") as session:
        client = session.get_async_client()
        assert (await client.get("https://api.example.com/cached")).status_code == 200
        assert (await client.get("https://api.example.com/new")).status_code == 201


def test_session_forwards_pii_redactor_to_transports(tmp_path: Path) -> None:
    class _MarkerRedactor:
        def redact(self, text: str) -> str:
            return text.replace("ticket-7781", "[REDACTED_TICKET]")

    cassette_file = tmp_path / "redacted.jsonl"
    redactor = _MarkerRedactor()

    with record(cassette_file, pii_redactor=redactor) as session:
        assert session.transport.pii_redactor is redactor
        assert session.async_transport.pii_redactor is redactor
        assert SessionContext(session.transport).async_transport.pii_redactor is redactor
        session.transport.real_transport = httpx.MockTransport(_mock_handler)
        client = session.get_client()
        resp = client.post("https://api.example.com/test", json={"ref": "ticket-7781"})
        assert resp.status_code == 200

    raw = cassette_file.read_bytes()
    assert b"ticket-7781" not in raw
    assert b"[REDACTED_TICKET]" in raw

    with fork(cassette_file, step=1, pii_redactor=redactor) as session:
        assert session.transport.pii_redactor is redactor


@pytest.mark.parametrize(
    "remote_uri",
    [
        "s3://rerunner-test-bucket/cassettes/run.cassette.zst",
        "gs://rerunner-test-bucket/cassettes/run.jsonl",
        "az://rerunner-container/cassettes/run.jsonl",
        "azure://rerunner-container/cassettes/run.zst",
    ],
)
def test_session_preserves_remote_uris_and_roundtrips(
    remote_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Session, Cassette, and Transports preserve cloud URIs instead of calling Path()."""
    from rerunner.storage import BaseStorageBackend

    memory_store: dict[str, bytes] = {}

    class MemoryRemoteBackend(BaseStorageBackend):
        def read_bytes(self, uri: str) -> bytes:
            if uri not in memory_store:
                raise FileNotFoundError(uri)
            return memory_store[uri]

        def write_bytes(self, uri: str, data: bytes) -> None:
            memory_store[uri] = data

        def exists(self, uri: str) -> bool:
            return uri in memory_store

        def delete(self, uri: str) -> None:
            memory_store.pop(uri, None)

    backend = MemoryRemoteBackend()
    monkeypatch.setattr("rerunner.session.get_storage_backend", lambda _uri: backend)
    monkeypatch.setattr("rerunner.storage.get_storage_backend", lambda _uri: backend)
    monkeypatch.setattr("rerunner.cassette.get_storage_backend", lambda _uri: backend)

    mock_transport = httpx.MockTransport(_mock_handler)

    # 1. Auto mode against missing remote URI resolves to 'record' and persists in backend
    with Session(remote_uri, mode="auto") as session:
        assert session.mode == "record"
        assert session.cassette_uri == remote_uri
        assert session.cassette_path == remote_uri
        assert session.transport.cassette_uri == remote_uri
        assert session.async_transport.cassette_uri == remote_uri
        session.transport.real_transport = mock_transport
        resp = session.get_client().get("https://api.example.com/test")
        assert resp.status_code == 200

    assert remote_uri in memory_store

    # 2. Auto mode against existing remote URI resolves to 'replay' without touching local disk
    with Session(remote_uri, mode="auto") as session:
        assert session.mode == "replay"
        resp = session.get_client().get("https://api.example.com/test")
        assert resp.status_code == 200
        assert resp.json()["message"] == "hello"
