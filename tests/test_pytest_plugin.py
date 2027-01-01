"""Tests for the Rerunner pytest plugin CLI flags and marker precedence."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rerunner.cassette import Cassette
from rerunner.matcher import compute_request_key
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
from rerunner.pytest_plugin import (
    _resolve_pytest_cassette_and_mode,
    merge_worker_shards,
)

pytest_plugins = ["pytester"]


def test_pytest_rerunner_mode_flag_overrides_marker(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "missing_strict.jsonl"
    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="auto")
        def test_strict_replay_fails_when_missing():
            httpx.get("https://api.example.com/hello")
        """
    )

    result = pytester.runpytest("--rerunner-mode=replay")
    # Fixture setup raises CassetteMissingError because --rerunner-mode=replay overrides mode="auto"
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*CassetteMissingError*"])


def test_pytest_rerunner_mode_precedence_over_record_flag(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "precedence.jsonl"
    cassette_path.write_text("", encoding="utf-8")
    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="auto")
        def test_session_mode(rerunner_session):
            assert rerunner_session.mode == "replay"
        """
    )

    # Empty cassette still raises CassetteMissingError in replay mode even if --rerunner-record is passed
    result = pytester.runpytest("--rerunner-record", "--rerunner-mode=replay")
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*CassetteMissingError*"])


def test_pytest_rerunner_transport_respects_mode_flag(pytester: pytest.Pytester) -> None:
    cassette_path = Path(pytester.path) / "transport_mode.jsonl"
    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="auto")
        def test_transport_mode(rerunner_transport):
            assert rerunner_transport.mode == "record"
        """
    )

    result = pytester.runpytest("--rerunner-mode=record")
    assert result.ret == 0


def _make_dummy_entry(step: int, text: str) -> CassetteEntry:
    req_body = json.dumps({"query": text})
    url = "https://api.example.com/data"
    return CassetteEntry(
        step=step,
        entry_type="http",
        request=RecordedRequest(
            method="POST",
            url=url,
            headers={"content-type": "application/json"},
            body=req_body,
            request_key=compute_request_key("POST", url, req_body),
        ),
        response=RecordedResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=json.dumps({"result": f"ack_{text}"}),
        ),
    )


def test_pytest_xdist_worker_sharding_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cassette_file = tmp_path / "parallel_suite.jsonl"
    fake_node: Any = SimpleNamespace(
        nodeid="tests/test_worker.py::test_one",
        name="test_one",
        get_closest_marker=lambda _name: SimpleNamespace(
            args=(str(cassette_file),), kwargs={"mode": "record"}
        ),
    )
    fake_request: Any = SimpleNamespace(
        node=fake_node,
        config=SimpleNamespace(getoption=lambda _opt, default=None: default),
    )

    # 1. Without PYTEST_XDIST_WORKER: uses base path
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    path_no_worker, _, _ = _resolve_pytest_cassette_and_mode(fake_request)
    assert path_no_worker == str(cassette_file)

    # 2. With PYTEST_XDIST_WORKER="gw0" in record mode: shards to parallel_suite.gw0.jsonl
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    path_gw0, _, _ = _resolve_pytest_cassette_and_mode(fake_request)
    assert path_gw0 == str(tmp_path / "parallel_suite.gw0.jsonl")

    # 3. With PYTEST_XDIST_WORKER="gw1" in record mode: shards to parallel_suite.gw1.jsonl
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    path_gw1, _, _ = _resolve_pytest_cassette_and_mode(fake_request)
    assert path_gw1 == str(tmp_path / "parallel_suite.gw1.jsonl")

    # 4. In replay mode when base file already exists, workers share the base cassette
    cassette_file.write_text("{}", encoding="utf-8")
    replay_node: Any = SimpleNamespace(
        nodeid="tests/test_worker.py::test_one",
        name="test_one",
        get_closest_marker=lambda _name: SimpleNamespace(
            args=(str(cassette_file),), kwargs={"mode": "replay"}
        ),
    )
    replay_request: Any = SimpleNamespace(
        node=replay_node,
        config=SimpleNamespace(getoption=lambda _opt, default=None: default),
    )
    path_replay, _, _ = _resolve_pytest_cassette_and_mode(replay_request)
    assert path_replay == str(cassette_file)


def test_merge_worker_shards_produces_unified_verified_cassette(tmp_path: Path) -> None:
    cassette_dir = tmp_path / "cassettes"
    cassette_dir.mkdir(parents=True)
    target_cassette = cassette_dir / "xdist_merged.jsonl"
    shard0 = cassette_dir / "xdist_merged.gw0.jsonl"
    shard1 = cassette_dir / "xdist_merged.gw1.jsonl"

    c0 = Cassette(shard0)
    c0.append_entry(_make_dummy_entry(1, "worker_0_call"))
    c0.save()

    c1 = Cassette(shard1)
    c1.append_entry(_make_dummy_entry(1, "worker_1_call"))
    c1.save()

    assert shard0.exists()
    assert shard1.exists()
    assert not target_cassette.exists()

    # Run merge_worker_shards
    results = merge_worker_shards(root_dir=cassette_dir)
    assert len(results) == 1
    assert results[0]["merged_steps"] == 2

    # Target cassette must now exist and verify 100% cryptographic SHA-256 hash chaining
    assert target_cassette.exists()
    loaded = Cassette.load(target_cassette, verify_integrity=True)
    assert len(loaded.entries) == 2
    assert [e.step for e in loaded.entries] == [1, 2]
    assert loaded.entries[0].prev_hash == "GENESIS"
    assert loaded.entries[1].prev_hash == loaded.entries[0].entry_hash

    # Worker shards should be cleaned up
    assert not shard0.exists()
    assert not shard1.exists()


def test_pytest_sessionfinish_hook_executes_on_controller(pytester: pytest.Pytester) -> None:
    cassette_dir = pytester.path / "cassettes"
    cassette_dir.mkdir(parents=True)
    target_cassette = cassette_dir / "controller_merge.jsonl"
    shard0 = cassette_dir / "controller_merge.gw0.jsonl"
    shard1 = cassette_dir / "controller_merge.gw1.jsonl"

    c0 = Cassette(shard0)
    c0.append_entry(_make_dummy_entry(1, "first"))
    c0.save()

    c1 = Cassette(shard1)
    c1.append_entry(_make_dummy_entry(1, "second"))
    c1.save()

    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.rerunner(cassette={str(target_cassette)!r}, mode="auto")
        def test_dummy():
            pass
        """
    )

    # Controller run executes pytest_sessionfinish
    res = pytester.runpytest()
    assert res.ret == 0

    assert target_cassette.exists()
    loaded = Cassette.load(target_cassette, verify_integrity=True)
    assert len(loaded.entries) == 2
    assert not shard0.exists()
    assert not shard1.exists()


def _write_http_cassette(path: Path, entries: list[CassetteEntry]) -> None:
    cassette = Cassette(path)
    for entry in entries:
        cassette.append(entry)
    cassette.save()


def test_pytest_help_exposes_strict_order_flag(pytester: pytest.Pytester) -> None:
    result = pytester.runpytest("--help")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*--rerunner-strict-order*"])


def test_strict_order_passes_in_order_and_sequential_repeats(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "in_order.jsonl"
    entry1 = _make_dummy_entry(1, "first")
    entry2 = _make_dummy_entry(2, "first")
    assert entry2.response is not None
    entry2.response.body = json.dumps({"result": "ack_first_second_call"})
    entry3 = _make_dummy_entry(3, "second")
    _write_http_cassette(cassette_path, [entry1, entry2, entry3])

    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        def test_replay_in_order():
            r1 = httpx.post("https://api.example.com/data", json={{"query": "first"}})
            r2 = httpx.post("https://api.example.com/data", json={{"query": "first"}})
            r3 = httpx.post("https://api.example.com/data", json={{"query": "second"}})
            assert r1.json()["result"] == "ack_first"
            assert r2.json()["result"] == "ack_first_second_call"
            assert r3.json()["result"] == "ack_second"
        """
    )

    result = pytester.runpytest("--rerunner-strict-order")
    assert result.ret == 0


def test_strict_order_rejects_out_of_order_and_allows_without_flag(
    pytester: pytest.Pytester,
) -> None:
    cassette_path = pytester.path / "out_of_order.jsonl"
    _write_http_cassette(
        cassette_path,
        [_make_dummy_entry(1, "first"), _make_dummy_entry(2, "second")],
    )

    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        def test_replay_swapped():
            r1 = httpx.post("https://api.example.com/data", json={{"query": "second"}})
            r2 = httpx.post("https://api.example.com/data", json={{"query": "first"}})
            assert r1.json()["result"] == "ack_second"
            assert r2.json()["result"] == "ack_first"
        """
    )

    # Backward compatibility: default non-strict mode passes out-of-order
    default_res = pytester.runpytest()
    assert default_res.ret == 0

    # Strict order fails on call #1 with expected vs actual diagnostics
    strict_res = pytester.runpytest("--rerunner-strict-order")
    assert strict_res.ret != 0
    output = strict_res.stdout.str() + strict_res.stderr.str()
    exp_key = compute_request_key("POST", "https://api.example.com/data", '{"query":"first"}')[:12]
    act_key = compute_request_key("POST", "https://api.example.com/data", '{"query":"second"}')[:12]
    assert "CassetteError: Strict-order replay mismatch at HTTP call #1:" in output
    assert (
        "expected recorded HTTP call #1 (step 1) POST https://api.example.com/<path omitted>"
        in output
    )
    assert f"body=<json object: 1 key, 18 bytes> (key={exp_key}...)" in output
    assert (
        f"got actual POST https://api.example.com/<path omitted> "
        f"body=<json object: 1 key, 18 bytes> (key={act_key}...)"
    ) in output


def test_strict_order_prevents_interleaved_skip_ahead(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "interleaved.jsonl"
    _write_http_cassette(
        cassette_path,
        [
            _make_dummy_entry(1, "alpha"),
            _make_dummy_entry(2, "beta"),
            _make_dummy_entry(3, "alpha"),
        ],
    )

    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        def test_interleaved_skip():
            r1 = httpx.post("https://api.example.com/data", json={{"query": "alpha"}})
            assert r1.json()["result"] == "ack_alpha"
            # Attempting 'alpha' again must NOT skip over 'beta' at call #2
            httpx.post("https://api.example.com/data", json={{"query": "alpha"}})
        """
    )

    # Without strict order, 'alpha' skips 'beta' and matches step 3
    assert pytester.runpytest().ret == 0

    strict_res = pytester.runpytest("--rerunner-strict-order")
    assert strict_res.ret != 0
    output = strict_res.stdout.str() + strict_res.stderr.str()
    exp_key = compute_request_key("POST", "https://api.example.com/data", '{"query":"beta"}')[:12]
    act_key = compute_request_key("POST", "https://api.example.com/data", '{"query":"alpha"}')[:12]
    assert "CassetteError: Strict-order replay mismatch at HTTP call #2:" in output
    assert (
        "expected recorded HTTP call #2 (step 2) POST https://api.example.com/<path omitted>"
        in output
    )
    assert f"body=<json object: 1 key, 17 bytes> (key={exp_key}...)" in output
    assert (
        f"got actual POST https://api.example.com/<path omitted> "
        f"body=<json object: 1 key, 17 bytes> (key={act_key}...)"
    ) in output


def test_strict_order_fails_on_exhausted_cassette(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "exhausted.jsonl"
    _write_http_cassette(cassette_path, [_make_dummy_entry(1, "only_one")])

    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        def test_exhausted():
            httpx.post("https://api.example.com/data", json={{"query": "only_one"}})
            httpx.post("https://api.example.com/data", json={{"query": "extra_call"}})
        """
    )

    strict_res = pytester.runpytest("--rerunner-strict-order")
    assert strict_res.ret != 0
    output = strict_res.stdout.str() + strict_res.stderr.str()
    assert (
        "CassetteError: Strict-order replay failed: cassette exhausted at HTTP call #2 "
        "(recorded HTTP calls: 1)."
    ) in output
    assert (
        "Actual: POST https://api.example.com/<path omitted> body=<json object: 1 key, 22 bytes>"
        in output
    )


def test_strict_order_standalone_fixtures_and_isolation(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "fixtures.jsonl"
    _write_http_cassette(
        cassette_path,
        [_make_dummy_entry(1, "first"), _make_dummy_entry(2, "second")],
    )

    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay", auto_patch=False)
        def test_standalone_transport_fails_out_of_order(rerunner_transport):
            with httpx.Client(transport=rerunner_transport) as client:
                client.post("https://api.example.com/data", json={{"query": "second"}})

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay", auto_patch=False)
        def test_standalone_session_succeeds_in_order(rerunner_session):
            client = rerunner_session.get_client()
            r1 = client.post("https://api.example.com/data", json={{"query": "first"}})
            r2 = client.post("https://api.example.com/data", json={{"query": "second"}})
            assert r1.json()["result"] == "ack_first"
            assert r2.json()["result"] == "ack_second"
        """
    )

    res = pytester.runpytest("--rerunner-strict-order")
    assert res.ret != 0
    res.stdout.fnmatch_lines(["*1 failed, 1 passed*"])
    assert "Strict-order replay mismatch at HTTP call #1" in res.stdout.str()


def test_strict_order_async_and_mixed_sync_async(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "mixed.jsonl"
    _write_http_cassette(
        cassette_path,
        [
            _make_dummy_entry(1, "sync_first"),
            _make_dummy_entry(2, "async_second"),
            _make_dummy_entry(3, "sync_third"),
        ],
    )

    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.asyncio
        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        async def test_mixed_in_order():
            r1 = httpx.post("https://api.example.com/data", json={{"query": "sync_first"}})
            async with httpx.AsyncClient() as ac:
                r2 = await ac.post("https://api.example.com/data", json={{"query": "async_second"}})
            r3 = httpx.post("https://api.example.com/data", json={{"query": "sync_third"}})
            assert r1.json()["result"] == "ack_sync_first"
            assert r2.json()["result"] == "ack_async_second"
            assert r3.json()["result"] == "ack_sync_third"

        @pytest.mark.asyncio
        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        async def test_async_out_of_order():
            async with httpx.AsyncClient() as ac:
                await ac.post("https://api.example.com/data", json={{"query": "async_second"}})
        """
    )

    res = pytester.runpytest("--rerunner-strict-order")
    assert res.ret != 0
    res.stdout.fnmatch_lines(["*1 failed, 1 passed*"])
    assert "Strict-order replay mismatch at HTTP call #1" in res.stdout.str()


def test_strict_order_non_http_entries_do_not_interfere(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "mixed_types.jsonl"
    _write_http_cassette(
        cassette_path,
        [
            _make_dummy_entry(1, "http_one"),
            CassetteEntry(
                step=2,
                entry_type="tool",
                side_effect_name="lookup_user",
                side_effect_args=["u1"],
                side_effect_result={"ok": True},
            ),
            _make_dummy_entry(3, "http_two"),
        ],
    )

    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        def test_skips_non_http():
            r1 = httpx.post("https://api.example.com/data", json={{"query": "http_one"}})
            r2 = httpx.post("https://api.example.com/data", json={{"query": "http_two"}})
            assert r1.json()["result"] == "ack_http_one"
            assert r2.json()["result"] == "ack_http_two"
        """
    )

    res = pytester.runpytest("--rerunner-strict-order")
    assert res.ret == 0


def test_strict_order_mismatch_diagnostics_redact_secrets(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "redact_diag.jsonl"
    expected_entry = _make_dummy_entry(1, "expected_safe")
    assert expected_entry.request is not None
    expected_entry.request.url = "https://api.example.com/data\x1b[31m\r\nInjected"
    _write_http_cassette(cassette_path, [expected_entry])

    fake_google_key = "AIzaSy" + "B1234567890abcdefghijklmnopqrstuv"
    fake_bearer = "sk-" + "abcdefghijklmnopqrstuvwxyz1234567890"
    fake_password = "super-secret-password-999"
    fake_userinfo = "alice:topsecretpass@"
    fake_fragment = "secret_token=frag999"
    fake_refresh = "raw_refresh_tok_abc123"
    fake_path_secret = "ordinary_route_secret_444"
    fake_query_name = "secret_param_name_333"
    fake_model_secret = "secret_model_tok_888"
    fake_plain_secret = "opaque_vendor_tok_987654321"
    fake_malformed_secret = "malformed_json_secret_555"
    fake_ordinary_secret = "ordinary_field_secret_777"

    pytester.makepyfile(
        f"""
        import httpx
        import pytest
        from rerunner import CassetteError

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        @pytest.mark.parametrize(
            ("url", "headers", "content", "expected_fragments"),
            [
                (
                    "https://{fake_userinfo}api.example.com/v1/{fake_path_secret}"
                    "?{fake_query_name}={fake_refresh}&passwd=pw999#{fake_fragment}",
                    {{"Authorization": "Bearer {fake_bearer}", "Cookie": "sid=cookie_secret_1"}},
                    b'{{"custom_note":"{fake_ordinary_secret}","model":"{fake_model_secret}","messages":[{{"role":"user","content":"hi"}}]}}',
                    (
                        "https://api.example.com/<path omitted>?<query omitted>",
                        "<json object: 3 keys, messages=1,",
                    ),
                ),
                (
                    "https://api.example.com/data",
                    {{}},
                    b"{fake_plain_secret}",
                    ("https://api.example.com/<path omitted>", "<non-json body omitted,"),
                ),
                (
                    "https://api.example.com/data",
                    {{}},
                    b'{{"password": "{fake_malformed_secret}"',
                    ("https://api.example.com/<path omitted>", "<non-json body omitted,"),
                ),
            ],
        )
        def test_secret_redaction_in_error(url, headers, content, expected_fragments):
            with pytest.raises(CassetteError) as exc_info:
                httpx.post(url, headers=headers, content=content)
            msg = str(exc_info.value)
            assert "Strict-order replay mismatch at HTTP call #1" in msg
            for fragment in expected_fragments:
                assert fragment in msg
            for leaked in (
                {fake_google_key!r},
                {fake_bearer!r},
                {fake_password!r},
                "topsecretpass",
                "frag999",
                {fake_refresh!r},
                "pw999",
                "cookie_secret_1",
                {fake_path_secret!r},
                {fake_query_name!r},
                {fake_model_secret!r},
                {fake_plain_secret!r},
                {fake_malformed_secret!r},
                {fake_ordinary_secret!r},
                "custom_note",
                "expected_safe",
                "\\x1b",
                "[31m",
                "\\r",
                "\\n",
                "Injected",
            ):
                assert leaked not in msg
        """
    )

    res = pytester.runpytest("--rerunner-strict-order")
    assert res.ret == 0


def test_strict_order_flag_in_record_and_auto_modes(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "auto_mode.jsonl"
    _write_http_cassette(
        cassette_path,
        [_make_dummy_entry(1, "first"), _make_dummy_entry(2, "second")],
    )
    record_cassette = pytester.path / "recorded_mode.jsonl"

    pytester.makepyfile(
        f"""
        import httpx
        import pytest
        from rerunner import CassetteError

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="auto")
        def test_auto_existing_replays_strict():
            with pytest.raises(CassetteError, match="Strict-order replay mismatch at HTTP call #1"):
                httpx.post("https://api.example.com/data", json={{"query": "second"}})

        @pytest.mark.rerunner(cassette={str(record_cassette)!r}, mode="record")
        def test_record_mode_ignores_strict_order_and_records(rerunner_session):
            rerunner_session.transport.real_transport = httpx.MockTransport(
                lambda req: httpx.Response(200, json={{"ok": True}})
            )
            r = httpx.post("https://api.example.com/data", json={{"query": "new_call"}})
            assert r.status_code == 200
        """
    )

    res = pytester.runpytest("--rerunner-strict-order")
    assert res.ret == 0
    assert record_cassette.exists()


@pytest.mark.parametrize("suffix", [".jsonl.gz", ".cassette.zst"])
def test_sessionfinish_merges_compressed_worker_shards(
    pytester: pytest.Pytester, suffix: str
) -> None:
    if suffix.endswith(".zst"):
        pytest.importorskip("zstandard")
    target = pytester.path / f"recording{suffix}"
    shards = [target.with_name(f"{target.stem}.gw{i}{target.suffix}") for i in range(2)]
    for i, shard in enumerate(shards):
        cassette = Cassette(shard)
        cassette.append_entry(_make_dummy_entry(1, f"worker_{i}"))
        cassette.save()

    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.rerunner(cassette={str(target)!r}, mode="auto")
        def test_dummy():
            pass
        """
    )
    result = pytester.runpytest()
    assert result.ret == 0
    merged = Cassette.load(target, verify_integrity=True)
    assert [entry.step for entry in merged.entries] == [1, 2]
    assert [
        json.loads(entry.request.body)["query"] for entry in merged.entries if entry.request
    ] == ["worker_0", "worker_1"]
    assert all(not shard.exists() for shard in shards)


@pytest.mark.parametrize("suffix", [".gz", ".zst", ".json"])
def test_merge_worker_shards_discovers_supported_formats_only(tmp_path: Path, suffix: str) -> None:
    if suffix == ".zst":
        pytest.importorskip("zstandard")
    shard = tmp_path / f"session.gw0{suffix}"
    cassette = Cassette(shard)
    cassette.append_entry(_make_dummy_entry(1, "worker_0"))
    cassette.save()
    # Similar filenames are common in other tools; they are not cassettes.
    unrelated = tmp_path / f"artifact.gw0{suffix}"
    unrelated_data = b'{"format_version":"1.0","message":"unrelated artifact"}\n'
    if suffix == ".gz":
        import gzip

        unrelated_data = gzip.compress(unrelated_data)
    elif suffix == ".zst":
        zstd = pytest.importorskip("zstandard")
        unrelated_data = zstd.ZstdCompressor().compress(unrelated_data)
    unrelated.write_bytes(unrelated_data)
    unsupported = tmp_path / "artifact.gw0.zip"
    unsupported.write_bytes(b"unrelated archive")
    results = merge_worker_shards(root_dir=tmp_path)
    assert len(results) == 1
    assert not shard.exists()
    assert len(Cassette.load(tmp_path / f"session{suffix}", verify_integrity=True).entries) == 1
    assert unrelated.read_bytes() == unrelated_data
    assert unsupported.read_bytes() == b"unrelated archive"


def _make_llm_usage_entry(
    step: int,
    *,
    query: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_creation: int = 0,
    cache_read: int = 0,
    secret_marker: str = "",
) -> CassetteEntry:
    req_body = json.dumps({"model": model, "messages": [{"role": "user", "content": query}]})
    usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens + cache_creation + cache_read,
    }
    if cache_creation:
        usage["cache_creation_input_tokens"] = cache_creation
    if cache_read:
        usage["cache_read_input_tokens"] = cache_read
    resp_body = json.dumps(
        {
            "model": model,
            "choices": [{"message": {"role": "assistant", "content": secret_marker or "ok"}}],
            "usage": usage,
        }
    )
    url = "https://api.example.com/v1/chat/completions"
    return CassetteEntry(
        step=step,
        entry_type="http",
        request=RecordedRequest(
            method="POST",
            url=url,
            headers={"content-type": "application/json"},
            body=req_body,
            request_key=compute_request_key("POST", url, req_body),
        ),
        response=RecordedResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=resp_body,
        ),
    )


def test_pytest_help_exposes_max_cost_flag(pytester: pytest.Pytester) -> None:
    result = pytester.runpytest("--help")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*--rerunner-max-cost*"])


def test_max_cost_passes_under_budget_and_fails_over_budget_with_breakdown(
    pytester: pytest.Pytester,
) -> None:
    cassette_path = pytester.path / "cost_budget.jsonl"
    # claude-3-5-sonnet: $3/1M input, $15/1M output; cache write 1.25x, cache read 0.10x
    cheap_turn = _make_llm_usage_entry(
        1,
        query="cheap",
        model="gpt-4o-mini",
        prompt_tokens=1000,
        completion_tokens=500,
        secret_marker="TOP_SECRET_REPLY_BODY_DO_NOT_LEAK",
    )
    expensive_turn = _make_llm_usage_entry(
        2,
        query="expensive",
        model="claude-3-5-sonnet",
        prompt_tokens=10000,
        completion_tokens=2000,
        cache_creation=4000,
        cache_read=10000,
        secret_marker="ANOTHER_SECRET_BODY",
    )
    _write_http_cassette(cassette_path, [cheap_turn, expensive_turn])

    pytester.makepyfile(
        f"""
        import httpx
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay")
        def test_budget():
            httpx.post(
                "https://api.example.com/v1/chat/completions",
                json={{"model": "gpt-4o-mini", "messages": [{{"role": "user", "content": "cheap"}}]}},
            )
            httpx.post(
                "https://api.example.com/v1/chat/completions",
                json={{"model": "claude-3-5-sonnet", "messages": [{{"role": "user", "content": "expensive"}}]}},
            )
        """
    )

    assert pytester.runpytest("--rerunner-max-cost=0.10").ret == 0

    over = pytester.runpytest("--rerunner-max-cost=0.05")
    assert over.ret != 0
    output = over.stdout.str() + over.stderr.str()
    assert "Rerunner token cost budget exceeded for" in output
    assert "Highest-cost turns:" in output
    assert "step 2: model=claude-3-5-sonnet" in output
    assert "cache_write=4000" in output
    assert "cache_read=10000" in output
    assert output.index("step 2:") < output.index("step 1:")
    assert "TOP_SECRET_REPLY_BODY_DO_NOT_LEAK" not in output
    assert "ANOTHER_SECRET_BODY" not in output


def test_max_cost_marker_override_and_standalone_session(pytester: pytest.Pytester) -> None:
    cassette_path = pytester.path / "override.jsonl"
    expensive_turn = _make_llm_usage_entry(
        1,
        query="big",
        model="claude-3-5-sonnet",
        prompt_tokens=20000,
        completion_tokens=4000,
    )
    _write_http_cassette(cassette_path, [expensive_turn])

    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay", max_cost=0.50)
        def test_marker_raises_budget():
            pass

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay", max_cost=0.01)
        def test_marker_lowers_budget():
            pass

        @pytest.mark.rerunner(cassette={str(cassette_path)!r}, mode="replay", max_cost=None)
        def test_marker_disables_budget():
            pass
        """
    )

    res = pytester.runpytest("--rerunner-max-cost=0.02")
    assert res.ret != 0
    res.assert_outcomes(passed=3, errors=1)
    assert "ERROR at teardown of test_marker_lowers_budget" in (res.stdout.str() + res.stderr.str())
    assert "marker max_cost override" in (res.stdout.str() + res.stderr.str())

    pytester.makepyfile(
        f"""
        import pytest

        def test_standalone_session_budget(rerunner_session):
            from rerunner.cassette import Cassette
            loaded = Cassette.load({str(cassette_path)!r})
            rerunner_session.cassette.entries.extend(loaded.entries)
            assert rerunner_session.mode == "record"
        """
    )
    sess_res = pytester.runpytest(
        "--rerunner-max-cost=0.01", "-k", "test_standalone_session_budget"
    )
    assert sess_res.ret != 0
    assert "Rerunner token cost budget exceeded" in (sess_res.stdout.str() + sess_res.stderr.str())


@pytest.mark.parametrize("bad_value", ["-0.01", "nan", "inf"])
def test_max_cost_rejects_invalid_budget(pytester: pytest.Pytester, bad_value: str) -> None:
    res = pytester.runpytest(f"--rerunner-max-cost={bad_value}")
    assert res.ret != 0
    assert "--rerunner-max-cost must be a finite non-negative USD amount" in (
        res.stdout.str() + res.stderr.str()
    )
