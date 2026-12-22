"""Tests for cassette persistence, integrity, and matching."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from rerunner.cassette import Cassette, CassetteError
from rerunner.integrity import compute_entry_hash
from rerunner.models import CassetteEntry, CassetteMetadata, RecordedRequest, RecordedResponse


def make_http_entry(step: int = 1, request_key: str | None = None) -> CassetteEntry:
    """Create a representative HTTP cassette entry."""
    request = RecordedRequest(
        method="POST",
        url="http://localhost:11434/api/chat",
        headers={"content-type": "application/json"},
        body='{"model":"llama3.2","stream":false}',
        request_key=request_key or f"request-key-{step}",
    )
    response = RecordedResponse(
        status_code=200,
        headers={"content-type": "application/json"},
        body='{"message":{"role":"assistant","content":"Hello"}}',
    )
    return CassetteEntry(
        step=step,
        entry_type="http",
        request=request,
        response=response,
    )


def test_plain_cassette_round_trip_preserves_metadata_entries_and_matching(
    tmp_path: Path,
) -> None:
    """Plain cassettes persist their data and remain searchable after loading."""
    cassette_path = tmp_path / "nested" / "session.jsonl"
    metadata = CassetteMetadata(agent_id="agent-007", sanitized=False)
    cassette = Cassette(cassette_path, metadata=metadata)
    first = make_http_entry(step=1, request_key="shared-key")
    second = make_http_entry(step=2, request_key="shared-key")
    cassette.append(first)
    cassette.append(second)

    cassette.save()
    loaded = Cassette.load(cassette_path)

    assert loaded.metadata.model_dump() == metadata.model_dump()
    assert [entry.model_dump() for entry in loaded] == [entry.model_dump() for entry in cassette]
    assert len(loaded) == 2
    assert loaded.find_http_match("shared-key") == loaded.entries[0]
    assert loaded.find_http_match("shared-key", step=2) == loaded.entries[1]
    assert loaded.find_http_match("missing-key") is None
    assert not cassette_path.with_suffix(".jsonl.tmp").exists()


def test_gzip_cassette_is_compressed_jsonl_and_round_trips(tmp_path: Path) -> None:
    """The .gz format contains compressed JSONL and loads transparently."""
    cassette_path = tmp_path / "session.jsonl.gz"
    cassette = Cassette(cassette_path)
    cassette.append(make_http_entry())
    cassette.save()

    assert cassette_path.read_bytes().startswith(b"\x1f\x8b")
    with gzip.open(cassette_path, "rt", encoding="utf-8") as file:
        lines = file.read().splitlines()

    assert len(lines) == 2
    assert json.loads(lines[0])["format_version"] == "1.1.0"
    assert json.loads(lines[1])["response"]["status_code"] == 200
    assert Cassette.load(cassette_path).entries[0].model_dump() == (
        cassette.entries[0].model_dump()
    )


def test_append_builds_chain_and_loading_allows_chain_to_continue(tmp_path: Path) -> None:
    """Append owns hash fields and a reopened cassette continues the existing chain."""
    cassette_path = tmp_path / "chain.jsonl"
    cassette = Cassette(cassette_path)
    first = make_http_entry(step=1)
    first.prev_hash = "untrusted previous hash"
    first.entry_hash = "untrusted entry hash"

    cassette.append(first)
    cassette.save()
    loaded = Cassette.load(cassette_path)
    loaded.append(make_http_entry(step=2))
    loaded.save()
    reloaded = Cassette.load(cassette_path)

    assert reloaded.entries[0].prev_hash == "GENESIS"
    assert reloaded.entries[0].entry_hash == compute_entry_hash(reloaded.entries[0], "GENESIS")
    assert reloaded.entries[1].prev_hash == reloaded.entries[0].entry_hash
    assert reloaded.entries[1].entry_hash == compute_entry_hash(
        reloaded.entries[1], reloaded.entries[0].entry_hash
    )


def test_load_rejects_missing_empty_and_malformed_cassettes(tmp_path: Path) -> None:
    """Load failures distinguish absent, empty, bad-header, and bad-entry files."""
    missing_path = tmp_path / "missing.jsonl"
    with pytest.raises(FileNotFoundError, match="Cassette file not found"):
        Cassette.load(missing_path)

    empty_path = tmp_path / "empty.jsonl"
    empty_path.write_text("", encoding="utf-8")
    with pytest.raises(CassetteError, match="Cassette file is empty"):
        Cassette.load(empty_path)

    bad_header_path = tmp_path / "bad-header.jsonl"
    bad_header_path.write_text("not json\n", encoding="utf-8")
    with pytest.raises(CassetteError, match="Invalid cassette metadata header"):
        Cassette.load(bad_header_path)

    bad_entry_path = tmp_path / "bad-entry.jsonl"
    bad_entry_path.write_text(
        f"{CassetteMetadata().model_dump_json()}\n\nnot json\n",
        encoding="utf-8",
    )
    with pytest.raises(CassetteError, match="Malformed entry on line 3"):
        Cassette.load(bad_entry_path)


@pytest.mark.parametrize("filename", ["tampered.jsonl", "tampered.jsonl.gz"])
def test_load_detects_tampering_unless_verification_is_disabled(
    tmp_path: Path,
    filename: str,
) -> None:
    """Plain and compressed cassettes detect tampering unless verification is disabled."""
    cassette_path = tmp_path / filename
    cassette = Cassette(cassette_path)
    cassette.append(make_http_entry())
    cassette.save()

    if cassette_path.name.endswith(".gz"):
        with gzip.open(cassette_path, "rt", encoding="utf-8") as file:
            lines = file.read().splitlines()
    else:
        lines = cassette_path.read_text(encoding="utf-8").splitlines()

    entry = json.loads(lines[1])
    entry["response"]["status_code"] = 503
    lines[1] = json.dumps(entry)

    if cassette_path.name.endswith(".gz"):
        with gzip.open(cassette_path, "wt", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")
    else:
        cassette_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(CassetteError, match="Integrity check failed"):
        Cassette.load(cassette_path)

    loaded = Cassette.load(cassette_path, verify_integrity=False)
    assert loaded.entries[0].response is not None
    assert loaded.entries[0].response.status_code == 503


def test_cassette_zstd_compression_roundtrip(tmp_path: Path) -> None:
    """Cassettes ending in .zst are saved and loaded transparently using zstandard."""
    pytest.importorskip("zstandard")

    cassette_path = tmp_path / "compressed.jsonl.zst"
    cassette = Cassette(cassette_path)
    entry = make_http_entry(step=1)
    cassette.append(entry)
    cassette.save()

    assert cassette_path.exists()
    assert not cassette_path.read_bytes().startswith(b"{")

    reloaded = Cassette.load(cassette_path)
    assert len(reloaded.entries) == 1
    assert reloaded.entries[0].entry_hash == entry.entry_hash
    assert reloaded.entries[0].response is not None
    assert reloaded.entries[0].response.body == '{"message":{"role":"assistant","content":"Hello"}}'


def test_cassette_zstd_missing_dependency_raises_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing zstandard dependency raises a clear descriptive CassetteError."""
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "zstandard":
            raise ImportError("No module named 'zstandard'")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", fake_import)

    cassette = Cassette(tmp_path / "test.jsonl.zst")
    cassette.append(make_http_entry())
    with pytest.raises(CassetteError, match="zstandard is required"):
        cassette.save()

    dummy_zst = tmp_path / "dummy.jsonl.zst"
    dummy_zst.write_bytes(b"dummy")
    with pytest.raises(CassetteError, match="zstandard is required"):
        Cassette.load(dummy_zst)


def test_strict_order_cursor_invariants_non_consuming_and_mismatch_recovery(
    tmp_path: Path,
) -> None:
    """Verify consume=False, non-consumption on mismatch, attempt indexing, and reset_cursors."""
    cassette = Cassette(tmp_path / "strict_unit.jsonl")
    cassette.append(make_http_entry(step=1, request_key="key-a"))
    cassette.append(
        CassetteEntry(step=2, entry_type="tool", side_effect_name="noop_tool", side_effect_args=[])
    )
    cassette.append(make_http_entry(step=3, request_key="key-b"))

    # Non-consuming peek does not advance cursor or attempt counter
    assert (
        cassette.find_http_match("key-a", consume=False, strict_order=True) == cassette.entries[0]
    )
    assert (
        cassette.find_http_match("key-a", consume=False, strict_order=True) == cassette.entries[0]
    )

    # Non-consuming mismatch does not consume or bump attempt counter
    with pytest.raises(CassetteError, match=r"HTTP call #1.*expected recorded HTTP call #1"):
        cassette.find_http_match("key-b", consume=False, strict_order=True)

    # Consuming match advances to next HTTP entry (skipping tool at index 1)
    assert cassette.find_http_match("key-a", consume=True, strict_order=True) == cassette.entries[0]

    # Consuming mismatch does NOT consume key-b, but increments attempt index (#2 -> #3)
    with pytest.raises(
        CassetteError,
        match=r"HTTP call #2.*expected recorded HTTP call #2 \(step 3\)",
    ):
        cassette.find_http_match("key-wrong", consume=True, strict_order=True)

    # Retrying expected key-b now succeeds at attempt #3
    assert cassette.find_http_match("key-b", consume=True, strict_order=True) == cassette.entries[2]

    # Explicit step lookup still works regardless of cursor
    assert cassette.find_http_match("key-a", step=1, strict_order=True) == cassette.entries[0]

    # Exhausted cassette reports clear attempt count and total recorded HTTP calls
    with pytest.raises(
        CassetteError, match=r"cassette exhausted at HTTP call #4 \(recorded HTTP calls: 2\)"
    ):
        cassette.find_http_match("key-a", consume=True, strict_order=True)

    # reset_cursors restores strict-order cursor and attempt counter
    cassette.reset_cursors()
    assert cassette.find_http_match("key-a", consume=True, strict_order=True) == cassette.entries[0]


def test_strict_order_preserves_semantic_and_key_matching_and_bounds_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strict order applies existing matching rules only to the next entry and bounds diagnostics."""
    from rerunner.matcher import compute_request_key

    cassette = Cassette(tmp_path / "strict_semantic.jsonl")
    url = "https://api.openai.com/v1/chat/completions"
    body1 = json.dumps({"messages": [{"role": "user", "content": "Extract customer sentiment"}]})
    body2 = json.dumps({"messages": [{"role": "user", "content": "Summarize quarterly report"}]})
    cassette.append(
        CassetteEntry(
            step=1,
            entry_type="http",
            request=RecordedRequest(
                method="POST",
                url=url,
                body=body1,
                request_key=compute_request_key("POST", url, body1),
            ),
            response=RecordedResponse(status_code=200, body="{}"),
        )
    )
    cassette.append(
        CassetteEntry(
            step=2,
            entry_type="http",
            request=RecordedRequest(
                method="POST",
                url=url,
                body=body2,
                request_key=compute_request_key("POST", url, body2),
            ),
            response=RecordedResponse(status_code=200, body="{}"),
        )
    )

    # Under semantic strategy, step 2's body must NOT skip step 1 even if semantically valid later
    with pytest.raises(CassetteError, match="expected recorded HTTP call #1"):
        cassette.find_http_match(
            "non-matching-key",
            strategy="semantic",
            incoming_method="POST",
            incoming_url=url,
            incoming_body=body2,
            strict_order=True,
        )

    # Tweaked prompt matching step 1 succeeds under semantic strategy
    tweaked_body1 = json.dumps(
        {"messages": [{"role": "user", "content": "Please extract customer sentiment"}]}
    )
    matched = cassette.find_http_match(
        "non-matching-key",
        strategy="semantic",
        incoming_method="POST",
        incoming_url=url,
        incoming_body=tweaked_body1,
        strict_order=True,
    )
    assert matched == cassette.entries[0]

    # Non-JSON bodies omit raw content cleanly and malformed URLs do not mask CassetteError
    huge_body = "secret_like_payload_" + ("x" * 1000)
    with pytest.raises(
        CassetteError,
        match=r"<malformed-url> body=<non-json body omitted, 1020 bytes>",
    ) as exc_info:
        cassette.find_http_match(
            "non-matching-key",
            strategy="strict",
            incoming_method="POST",
            incoming_url="http://[::1",
            incoming_body=huge_body,
            strict_order=True,
        )
    assert "secret_like_payload_" not in str(exc_info.value)

    # Deeply nested JSON does not raise RecursionError or mask CassetteError
    deep_json = ("[" * 2000) + ("]" * 2000)
    with pytest.raises(
        CassetteError,
        match=r"body=<(?:json array: 1 items|non-json body omitted), 4000 bytes>",
    ):
        cassette.find_http_match(
            "non-matching-key",
            strategy="strict",
            incoming_method="POST",
            incoming_url=url,
            incoming_body=deep_json,
            strict_order=True,
        )

    def _raise_recursion(_raw: str) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("rerunner.cassette.json.loads", _raise_recursion)
    with pytest.raises(
        CassetteError,
        match=r"body=<non-json body omitted, 4000 bytes>",
    ):
        cassette.find_http_match(
            "non-matching-key",
            strategy="strict",
            incoming_method="POST",
            incoming_url=url,
            incoming_body=deep_json,
            strict_order=True,
        )


def test_strict_order_preserves_content_fuzzy_key_semantics_and_pii_redactor(
    tmp_path: Path,
) -> None:
    """Content/fuzzy retain exact request_key equality and diagnostics apply pii_redactor."""
    from rerunner.matcher import compute_request_key

    class _MarkerRedactor:
        def redact(self, text: str) -> str:
            return text.replace("ticket-7781", "[REDACTED_TICKET]")

    url = "https://ticket-7781.example.com/tickets/ticket-7781?secret_q=ticket-7781"
    strict_body = '{"timestamp": "2026-01-01T00:00:00Z", "model": "gpt-ticket-7781", "q": "hi"}'
    tweaked_body = '{"timestamp": "2026-12-13T00:00:00Z", "model": "gpt-ticket-7781", "q": "hi"}'

    cassette = Cassette(tmp_path / "strict_strategies.jsonl")
    cassette.append(
        CassetteEntry(
            step=1,
            entry_type="http",
            request=RecordedRequest(
                method="POST",
                url=url,
                body=strict_body,
                request_key=compute_request_key("POST", url, strict_body, strategy="strict"),
            ),
            response=RecordedResponse(status_code=200, body="{}"),
        )
    )

    # Strict-recorded key does NOT broaden under content/fuzzy (matches HEAD find_http_match)
    for strategy in ("content", "fuzzy"):
        incoming_key = compute_request_key("POST", url, tweaked_body, strategy=strategy)
        with pytest.raises(CassetteError) as exc_info:
            cassette.find_http_match(
                incoming_key,
                strategy=strategy,
                incoming_method="POST",
                incoming_url=url,
                incoming_body=tweaked_body,
                strict_order=True,
                pii_redactor=_MarkerRedactor(),
            )
        msg = str(exc_info.value)
        assert "ticket-7781" not in msg
        assert "https://[REDACTED_TICKET].example.com/<path omitted>?<query omitted>" in msg
        assert "gpt-" not in msg
        assert "secret_q" not in msg

    # Cassette recorded with fuzzy key matches fuzzy replay under strict_order=True
    fuzzy_cassette = Cassette(tmp_path / "fuzzy_key.jsonl")
    fuzzy_key = compute_request_key("POST", url, strict_body, strategy="fuzzy")
    fuzzy_cassette.append(
        CassetteEntry(
            step=1,
            entry_type="http",
            request=RecordedRequest(
                method="POST", url=url, body=strict_body, request_key=fuzzy_key
            ),
            response=RecordedResponse(status_code=200, body="{}"),
        )
    )
    incoming_fuzzy = compute_request_key("POST", url, tweaked_body, strategy="fuzzy")
    assert (
        fuzzy_cassette.find_http_match(
            incoming_fuzzy,
            strategy="fuzzy",
            incoming_method="POST",
            incoming_url=url,
            incoming_body=tweaked_body,
            strict_order=True,
        )
        == fuzzy_cassette.entries[0]
    )


def _jsonl_payload(tmp_path: Path) -> tuple[Cassette, bytes]:
    source = Cassette(tmp_path / "source.jsonl", metadata=CassetteMetadata(agent_id="synthetic"))
    for step in range(1, 6):
        entry = make_http_entry(step)
        assert entry.response is not None
        entry.response.body = json.dumps({"text": "café-你好-🚀" * 3000}, ensure_ascii=False)
        source.append(entry)
    rows = [source.metadata.model_dump_json(), *(e.model_dump_json() for e in source.entries)]
    return source, "\r\n".join(rows).encode()


def test_zstd_unknown_size_and_split_utf8(tmp_path: Path) -> None:
    """A frame can finish inside a UTF-8 character, and the last line may lack a newline."""
    zstd = pytest.importorskip("zstandard")
    source, payload = _jsonl_payload(tmp_path)
    split = payload.index("你".encode()) + 1
    compressor = zstd.ZstdCompressor(write_content_size=False)
    path = tmp_path / "unknown.jsonl.zst"
    frame = compressor.compress(payload[:split])
    assert zstd.get_frame_parameters(frame).content_size == zstd.CONTENTSIZE_UNKNOWN
    path.write_bytes(frame + compressor.compress(payload[split:]))
    loaded = Cassette.load(path)
    assert loaded.metadata == source.metadata
    assert loaded.entries == source.entries


@pytest.mark.parametrize("checksum", [False, True])
def test_zstd_rejects_partial_frames(tmp_path: Path, checksum: bool) -> None:
    zstd = pytest.importorskip("zstandard")
    _, payload = _jsonl_payload(tmp_path)
    compressor = zstd.ZstdCompressor(write_content_size=False, write_checksum=checksum)
    frame = compressor.compress(payload)
    path = tmp_path / "truncated.jsonl.zst"
    for bad in (
        frame[:1],
        frame[:8],
        frame[: len(frame) // 2],
        frame[:-1],
        frame + b"\x28",
        b"bad frame",
    ):
        path.write_bytes(bad)
        with pytest.raises(CassetteError, match=r"(?i)truncat|decompress"):
            Cassette.load(path)
    path.write_bytes(compressor.compress(b""))
    with pytest.raises(CassetteError, match="Cassette file has no valid lines"):
        Cassette.load(path)


def test_zstd_replay_uses_only_incremental_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rerunner.session import Session
    from rerunner.storage import LocalStorageBackend

    pytest.importorskip("zstandard")
    source, _ = _jsonl_payload(tmp_path)
    path = tmp_path / "replay.jsonl.zst"
    source.save(path)

    def no_whole_file_read(self: LocalStorageBackend, uri: str) -> bytes:
        raise AssertionError(f"unexpected read_bytes({uri})")

    monkeypatch.setattr(LocalStorageBackend, "read_bytes", no_whole_file_read)
    with Session(path, mode="replay") as session:
        assert session.cassette is not None
        assert session.cassette.entries == source.entries


def test_zstd_nonseekable_reads_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib
    import io

    from rerunner.storage import LocalStorageBackend

    zstd = pytest.importorskip("zstandard")
    source, payload = _jsonl_payload(tmp_path)
    path = tmp_path / "stream.jsonl.zst"
    path.touch()

    class Stream(io.BytesIO):
        def seek(self, *args: object, **kwargs: object) -> int:
            raise AssertionError("cannot rewind")

        def read(self, size: int = -1) -> bytes:
            assert 0 < size <= 65536
            return super().read(size)

    stream = Stream(zstd.ZstdCompressor().compress(payload))
    monkeypatch.setattr(
        LocalStorageBackend, "open_read", lambda self, uri: contextlib.closing(stream)
    )
    assert Cassette.load(path).entries == source.entries
    assert stream.closed


@pytest.mark.parametrize("suffix", [".jsonl", ".jsonl.gz", ".jsonl.zst"])
def test_stream_errors_preserve_line_numbers_and_close(
    tmp_path: Path, suffix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib
    import io

    from rerunner.storage import LocalStorageBackend

    path = tmp_path / f"bad{suffix}"
    path.touch()
    with pytest.raises(CassetteError, match="Cassette file is empty"):
        Cassette.load(path)

    payload = f"{CassetteMetadata().model_dump_json()}\n\nnot-json\n".encode()
    if suffix.endswith(".gz"):
        payload = gzip.compress(payload)
    elif suffix.endswith(".zst"):
        payload = pytest.importorskip("zstandard").ZstdCompressor().compress(payload)

    stream = io.BytesIO(payload)
    monkeypatch.setattr(
        LocalStorageBackend, "open_read", lambda self, uri: contextlib.closing(stream)
    )
    with pytest.raises(CassetteError, match="Malformed entry on line 3"):
        Cassette.load(path)
    assert stream.closed
