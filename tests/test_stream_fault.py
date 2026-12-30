"""Regression tests for the terminal stream-fault contract and legacy integrity."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from rerunner.async_transport import AsyncCassetteTransport
from rerunner.cassette import Cassette, CassetteError
from rerunner.cli import app
from rerunner.fuzz import FaultStrategy, fuzz_cassette
from rerunner.integrity import canonical_entry_payload
from rerunner.models import CassetteEntry, RecordedResponse
from rerunner.proxy_server import RerunnerProxyServer
from rerunner.transport import CassetteTransport
from tests.test_fuzz import ANTHROPIC, CHAT, REQUEST, RESPONSES, entry, save

FIXTURES = Path(__file__).parent / "fixtures"
CHUNKS = [
    "",
    'data: {"text":"hello café 🌍"}\n\n',
    'data: {"text":"more synthetic text"}\n\n',
    "data: [DONE]\n\n",
]
PREFIX = "".join(CHUNKS)[: len("".join(CHUNKS)) // 2]


def streaming_entry(step: int, url: str = CHAT) -> CassetteEntry:
    result = entry(step, url, streaming=True)
    assert result.response is not None
    result.response.headers.update(
        {
            "Content-Encoding": "gzip",
            "Transfer-Encoding": "chunked",
            "Digest": "obsolete",
        }
    )
    result.response.chunks = CHUNKS.copy()
    result.response.body = "".join(CHUNKS)
    result.response.chunk_delays_ms = [0.0, 0.1, 0.2, 0.3]
    return result


@pytest.mark.parametrize(
    "name,key,sha256,hashes",
    [
        (
            "legacy-sha256",
            None,
            "9b9de5883f1c1d4c75f777b2167919a5789968f45e77f6edf71a70889742907f",
            [
                "cb8b8a425b720248c49eff0a1b710ecb414bbac73589ed45f82df511968940b6",
                "f02962429f4706731c7b99b33c30fae0eb4f58f06ee17a877a03da23f4aed98c",
                "c0364f944aa878ecbd785ed7f9e34e4353292fb75417bb06f9f5ebd43f9aa7c4",
            ],
        ),
        (
            "legacy-hmac",
            "synthetic-fixture-key",
            "47c657406a73395eebbbf4f5b5753286366771ab2a7194c79d26b6413d65342c",
            [
                "f4b9e7647a4742392ef57a879e9cb3aa11d6a3fe5ee40ff4e7087eefda4c1726",
                "86f7122537d157cc065ec7d3ae4d9657af45938eb3f4d14b6eb8766ef587a236",
                "080dc32150ad2af3953fee5ce8553da41eb5ad1e60d69907a1b57b9e75214498",
            ],
        ),
    ],
)
def test_frozen_legacy_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    key: str | None,
    sha256: str,
    hashes: list[str],
) -> None:
    # Generated with the unmodified model at upstream 92165fad, not the candidate.
    monkeypatch.delenv("RERUNNER_HMAC_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("RERUNNER_HMAC_KEY", key)
    source = FIXTURES / (name + ".jsonl")
    before = source.read_bytes()
    assert hashlib.sha256(before).hexdigest() == sha256
    cassette = Cassette.load(source)
    assert [item.entry_hash for item in cassette.entries] == hashes
    for item in cassette.entries:
        assert "terminal_stream_fault" not in canonical_entry_payload(item)
        assert "terminal_stream_fault" not in item.model_dump_json()
    destination = tmp_path / "roundtrip.jsonl"
    cassette.save(destination)
    assert destination.read_bytes() == before
    assert [item.entry_hash for item in Cassette.load(destination).entries] == hashes


def test_serialization_schema_preserves_existing_model_fields() -> None:
    schema = RecordedResponse.model_json_schema(mode="serialization")
    assert set(schema["properties"]) == {
        "status_code",
        "headers",
        "body",
        "chunks",
        "chunk_delays_ms",
        "is_streaming",
        "is_base64",
        "http_version",
        "terminal_stream_fault",
        "synthetic_delay_ms",
    }
    assert schema["required"] == ["status_code"]
    assert schema["properties"]["terminal_stream_fault"]["default"] is None
    assert schema["properties"]["chunks"]["items"]["type"] == "string"


def test_unset_and_explicit_null_serialization() -> None:
    implicit = RecordedResponse(status_code=200)
    explicit = RecordedResponse(status_code=200, terminal_stream_fault=None)
    assert implicit.model_dump() == explicit.model_dump()
    assert implicit.model_dump_json() == explicit.model_dump_json()
    assert "terminal_stream_fault" not in implicit.model_dump()
    assert implicit.model_dump()["body"] == ""
    assert implicit.model_dump()["is_streaming"] is False
    assert (
        "terminal_stream_fault"
        not in CassetteEntry(step=1, response=explicit).model_dump()["response"]
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"terminal_stream_fault": "unknown", "is_streaming": True, "chunks": ["x"]},
        {"terminal_stream_fault": "connection_drop", "is_streaming": False, "chunks": ["x"]},
        {"terminal_stream_fault": "connection_drop", "is_streaming": True, "chunks": []},
        {"terminal_stream_fault": "connection_drop", "is_streaming": True, "chunks": [""]},
        {
            "terminal_stream_fault": "connection_drop",
            "is_streaming": True,
            "is_base64": True,
            "chunks": ["x"],
        },
    ],
)
def test_invalid_terminal_fault_rejected(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RecordedResponse.model_validate({"status_code": 200, **fields})


@pytest.mark.parametrize("provider", [CHAT, RESPONSES, ANTHROPIC])
def test_abort_variant_contract(tmp_path: Path, provider: str) -> None:
    source = save(tmp_path / "source.jsonl", streaming_entry(1, provider), entry(2, provider))
    before = source.read_bytes()
    destination = tmp_path / "fault.jsonl"
    result = fuzz_cassette(source, destination, strategy=FaultStrategy.STREAM_ABORT)
    assert result.eligible == result.mutated == 1
    assert result.total == 2
    c = Cassette.load(destination)
    response = c.entries[0].response
    assert response is not None
    assert response.terminal_stream_fault == "connection_drop"
    assert response.model_dump()["terminal_stream_fault"] == "connection_drop"
    assert response.body == "".join(response.chunks) == PREFIX
    assert response.chunk_delays_ms == [0.0, 0.1, 0.2][: len(response.chunks)]
    assert response.is_streaming
    assert response.status_code == 200
    assert {k.lower() for k in response.headers} == {"content-type"}
    assert c.entries[0].request == Cassette.load(source).entries[0].request
    assert c.entries[1].response == Cassette.load(source).entries[1].response
    assert "terminal_stream_fault" in canonical_entry_payload(c.entries[0])
    assert "terminal_stream_fault" not in canonical_entry_payload(c.entries[1])
    assert source.read_bytes() == before
    # Removing a non-default fault marker without re-chaining is tampering.
    lines = destination.read_text(encoding="utf-8").splitlines()
    data = json.loads(lines[1])
    del data["response"]["terminal_stream_fault"]
    lines[1] = json.dumps(data)
    tampered = tmp_path / "tampered.jsonl"
    tampered.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(CassetteError, match="Integrity"):
        Cassette.load(tampered)


def fault_and_control(tmp_path: Path) -> tuple[Path, Path]:
    source = save(tmp_path / "source.jsonl", streaming_entry(1), entry(2))
    fault = tmp_path / "fault.jsonl"
    fuzz_cassette(source, fault, strategy=FaultStrategy.STREAM_ABORT)
    # Same exact truncated prefix, same HTTP status and timings, no terminal fault.
    c = Cassette.load(fault)
    assert c.entries[0].response is not None
    c.entries[0].response.terminal_stream_fault = None
    control = tmp_path / "control.jsonl"
    clean = Cassette(control, metadata=c.metadata)
    for item in c.entries:
        clean.append_entry(item)
    clean.save()
    return fault, control


@pytest.mark.parametrize("aborted", [False, True])
def test_sync_fault_is_not_eof(tmp_path: Path, aborted: bool) -> None:
    fault, control = fault_and_control(tmp_path)
    seen: list[bytes] = []
    with httpx.Client(
        transport=CassetteTransport(fault if aborted else control), trust_env=False
    ) as client:
        with client.stream("POST", CHAT, content=REQUEST) as response:
            assert response.status_code == 200
            iterator = response.iter_raw()
            if aborted:
                with pytest.raises(httpx.RemoteProtocolError):
                    for chunk in iterator:
                        seen.append(chunk)
            else:
                seen.extend(iterator)
        assert b"".join(seen) == PREFIX.encode()
        assert client.post(CHAT, content=REQUEST).json()["choices"]


@pytest.mark.asyncio
@pytest.mark.parametrize("aborted", [False, True])
async def test_async_fault_is_not_eof(tmp_path: Path, aborted: bool) -> None:
    fault, control = fault_and_control(tmp_path)
    seen: list[bytes] = []
    async with httpx.AsyncClient(
        transport=AsyncCassetteTransport(fault if aborted else control), trust_env=False
    ) as client:
        async with client.stream("POST", CHAT, content=REQUEST) as response:
            assert response.status_code == 200
            if aborted:
                with pytest.raises(httpx.RemoteProtocolError):
                    async for chunk in response.aiter_raw():
                        seen.append(chunk)
            else:
                async for chunk in response.aiter_raw():
                    seen.append(chunk)
        assert b"".join(seen) == PREFIX.encode()
        assert (await client.post(CHAT, content=REQUEST)).json()["choices"]


@pytest.mark.parametrize("aborted", [False, True])
def test_proxy_fault_is_real_incomplete_http_message(tmp_path: Path, aborted: bool) -> None:
    fault, control = fault_and_control(tmp_path)
    server = RerunnerProxyServer(fault if aborted else control, port=0).start_in_thread()
    seen: list[bytes] = []
    try:
        with httpx.Client(trust_env=False, timeout=3.0) as client:
            target = server.base_url + "/v1/chat/completions"
            with client.stream("POST", target, content=REQUEST) as response:
                assert response.status_code == 200
                if aborted:
                    assert response.headers["transfer-encoding"] == "chunked"
                    assert "content-length" not in response.headers
                    with pytest.raises(httpx.RemoteProtocolError):
                        for chunk in response.iter_raw():
                            seen.append(chunk)
                else:
                    seen.extend(response.iter_raw())
            assert b"".join(seen) == PREFIX.encode()
            assert client.post(target, content=REQUEST).json()["choices"]
    finally:
        server.shutdown()


def test_abort_seed_and_rate(tmp_path: Path) -> None:
    source = save(tmp_path / "source.jsonl", *[streaming_entry(i) for i in range(1, 21)])
    before = source.read_bytes()
    paths = [tmp_path / f"variant-{i}.jsonl" for i in range(4)]
    reports = [
        fuzz_cassette(source, p, strategy=FaultStrategy.STREAM_ABORT, rate=rate, seed=seed)
        for p, rate, seed in zip(paths, [0.5, 0.5, 0.5, 0.0], [42, 42, 99, 42], strict=True)
    ]
    assert reports[0].mutated == reports[1].mutated == 11
    assert paths[0].read_bytes() == paths[1].read_bytes()
    assert paths[0].read_bytes() != paths[2].read_bytes()
    assert reports[3].mutated == 0
    assert paths[3].read_bytes() == before
    assert source.read_bytes() == before
    for p in paths:
        Cassette.load(p)
    assert (
        sum(
            item.response is not None and item.response.terminal_stream_fault is not None
            for item in Cassette.load(paths[0]).entries
        )
        == 11
    )


def test_abort_ineligible_and_cli(tmp_path: Path) -> None:
    nonstream = entry(1)
    empty = streaming_entry(2)
    assert empty.response is not None
    empty.response.chunks = [""]
    empty.response.body = ""
    one_char = streaming_entry(3)
    assert one_char.response is not None
    one_char.response.chunks = ["x"]
    one_char.response.body = "x"
    base64 = streaming_entry(4)
    assert base64.response is not None
    base64.response.is_base64 = True
    unsupported = streaming_entry(5, "https://example.invalid/v1/chat/completions")
    source = save(tmp_path / "ineligible.jsonl", nonstream, empty, one_char, base64, unsupported)
    destination = tmp_path / "fault.jsonl"
    with pytest.raises(ValueError, match="No eligible"):
        fuzz_cassette(source, destination, strategy=FaultStrategy.STREAM_ABORT)
    assert not destination.exists()
    source = save(tmp_path / "eligible.jsonl", streaming_entry(1))
    result = CliRunner().invoke(
        app, ["fuzz", str(source), "-o", str(destination), "--strategy", "stream-abort"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"eligible": 1, "mutated": 1, "total": 1}
    with pytest.raises(ValueError, match="No eligible"):
        fuzz_cassette(destination, tmp_path / "again.jsonl", strategy=FaultStrategy.STREAM_ABORT)
