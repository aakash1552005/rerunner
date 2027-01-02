"""Offline tests for R2 and MinIO S3-compatible cassette storage presets."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import MagicMock

import pytest

from rerunner.storage import (
    CachedRemoteBackend,
    S3CompatibleStorageBackend,
    S3StorageBackend,
    StorageBackendError,
    get_storage_backend,
    is_remote_uri,
    resolve_cassette_ref,
)


@pytest.mark.parametrize("scheme", ["r2", "minio"])
def test_s3_compatible_resolution_and_operations(scheme: Literal["r2", "minio"]) -> None:
    uri = f"{scheme}://cassette-bucket/prefix/run.jsonl"
    backend = get_storage_backend(uri, use_cache=False)
    assert isinstance(backend, S3CompatibleStorageBackend)
    assert is_remote_uri(uri)
    assert resolve_cassette_ref(uri) == (uri, uri)

    client = MagicMock()
    client.get_object.return_value = {"Body": MagicMock(read=lambda: b"recording")}
    backend = S3CompatibleStorageBackend(scheme, s3_client=client)
    args = {"Bucket": "cassette-bucket", "Key": "prefix/run.jsonl"}
    assert backend.read_bytes(uri) == b"recording"
    client.get_object.assert_called_once_with(**args)
    backend.write_bytes(uri, b"updated")
    client.put_object.assert_called_once_with(**args, Body=b"updated")
    assert backend.exists(uri)
    client.head_object.assert_called_once_with(**args)
    backend.delete(uri)
    client.delete_object.assert_called_once_with(**args)

    for bad_uri in (
        "s3://cassette-bucket/key",
        f"{scheme}:///key",
        f"{scheme}://cassette-bucket/",
        f"{scheme}://user:secret@cassette-bucket/key",
        f"{scheme}://cassette-bucket/key?token=secret",
    ):
        with pytest.raises(StorageBackendError, match="Invalid") as exc:
            backend.read_bytes(bad_uri)
        assert "secret" not in str(exc.value)
    assert client.get_object.call_count == 1


@pytest.mark.parametrize(
    ("scheme", "endpoint", "region"),
    [
        ("r2", "https://example-account.r2.cloudflarestorage.com", "auto"),
        ("minio", "http://localhost:9000", "us-east-1"),
    ],
)
def test_s3_compatible_client_configuration(
    scheme: Literal["r2", "minio"], endpoint: str, region: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    boto3 = pytest.importorskip("boto3")
    prefix = f"RERUNNER_{scheme.upper()}"
    monkeypatch.setenv(f"{prefix}_ENDPOINT_URL", endpoint)
    monkeypatch.setenv(f"{prefix}_ACCESS_KEY_ID", "synthetic-key")
    monkeypatch.setenv(f"{prefix}_SECRET_ACCESS_KEY", "synthetic-secret")
    monkeypatch.setenv(f"{prefix}_SESSION_TOKEN", "synthetic-token")
    monkeypatch.delenv(f"{prefix}_REGION", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "unrelated-aws-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "unrelated-aws-secret")
    mock_factory = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(boto3, "client", mock_factory)

    backend = get_storage_backend(f"{scheme}://bucket/key", use_cache=False)
    assert isinstance(backend, S3CompatibleStorageBackend)
    backend.exists(f"{scheme}://bucket/key")
    backend.exists(f"{scheme}://bucket/other")
    mock_factory.assert_called_once()
    assert mock_factory.call_args.args == ("s3",)
    options = mock_factory.call_args.kwargs
    assert options["endpoint_url"] == endpoint
    assert options["region_name"] == region
    assert options["aws_access_key_id"] == "synthetic-key"
    assert options["aws_secret_access_key"] == "synthetic-secret"
    assert options["aws_session_token"] == "synthetic-token"
    assert options["config"].signature_version == "s3v4"
    assert options["config"].s3["addressing_style"] == "path"


@pytest.mark.parametrize("scheme", ["r2", "minio"])
def test_s3_compatible_missing_config_fails_closed(
    scheme: Literal["r2", "minio"], monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = f"RERUNNER_{scheme.upper()}"
    monkeypatch.delenv(f"{prefix}_ENDPOINT_URL", raising=False)
    monkeypatch.delenv(f"{prefix}_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv(f"{prefix}_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "unrelated-aws-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "unrelated-aws-secret")
    backend = S3CompatibleStorageBackend(scheme)
    with pytest.raises(StorageBackendError, match=f"{prefix}_ENDPOINT_URL"):
        _ = backend.endpoint_url
    for bad_endpoint in ("file:///etc/passwd", "https://user:secret@example.com", "not-a-url"):
        monkeypatch.setenv(f"{prefix}_ENDPOINT_URL", bad_endpoint)
        with pytest.raises(StorageBackendError, match=f"{prefix}_ENDPOINT_URL") as exc:
            _ = backend.endpoint_url
        assert "secret" not in str(exc.value)

    monkeypatch.setenv(f"{prefix}_ENDPOINT_URL", "https://storage.example.invalid")
    with pytest.raises(StorageBackendError, match=f"{prefix}_ACCESS_KEY_ID"):
        backend._client_options()


def test_s3_compatible_cache_is_scoped_to_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RERUNNER_CACHE_DIR", str(tmp_path))
    uri = "minio://shared-bucket/key"
    monkeypatch.setenv("RERUNNER_MINIO_ENDPOINT_URL", "http://localhost:9000")
    one = get_storage_backend(uri, use_cache=True)
    assert isinstance(one, CachedRemoteBackend)
    # Simulate a previous cache fill with distinct bytes; no live storage calls.
    one._write_cache_file(one._cache_path(uri), b"first-server")
    assert one.read_bytes(uri) == b"first-server"

    monkeypatch.setenv("RERUNNER_MINIO_ENDPOINT_URL", "http://localhost:9001")
    two = get_storage_backend(uri, use_cache=True)
    assert isinstance(two, CachedRemoteBackend)
    assert one._cache_path(uri) != two._cache_path(uri)
    assert not two._cache_path(uri).exists()

    assert isinstance(
        get_storage_backend("s3://shared-bucket/key", use_cache=False), S3StorageBackend
    )


@pytest.mark.parametrize("scheme", ["r2", "minio"])
def test_s3_compatible_boto3_transport_is_offline(
    scheme: Literal["r2", "minio"], monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("boto3")
    from botocore.response import StreamingBody
    from botocore.stub import Stubber

    prefix = f"RERUNNER_{scheme.upper()}"
    endpoint = "https://r2.example.invalid" if scheme == "r2" else "http://localhost:9000"
    monkeypatch.setenv(f"{prefix}_ENDPOINT_URL", endpoint)
    monkeypatch.setenv(f"{prefix}_ACCESS_KEY_ID", "synthetic-key")
    monkeypatch.setenv(f"{prefix}_SECRET_ACCESS_KEY", "synthetic-secret")
    monkeypatch.delenv(f"{prefix}_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("RERUNNER_MINIO_REGION", "eu-west-1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    backend = S3CompatibleStorageBackend(scheme)
    client = cast(Any, backend._get_client())
    assert client.meta.endpoint_url == endpoint
    assert client.meta.region_name == ("auto" if scheme == "r2" else "eu-west-1")

    uri = f"{scheme}://cassette-bucket/prefix/run.jsonl"
    keys = {"Bucket": "cassette-bucket", "Key": "prefix/run.jsonl"}
    payload = b"synthetic cassette"
    with Stubber(client) as stub:
        stub.add_response(
            "get_object", {"Body": StreamingBody(io.BytesIO(payload), len(payload))}, keys
        )
        stub.add_response("put_object", {}, {**keys, "Body": payload})
        stub.add_response("head_object", {}, keys)
        stub.add_client_error(
            "head_object",
            service_error_code="NoSuchKey",
            http_status_code=404,
            expected_params=keys,
        )
        stub.add_response("delete_object", {}, keys)
        assert backend.read_bytes(uri) == payload
        backend.write_bytes(uri, payload)
        assert backend.exists(uri)
        assert not backend.exists(uri)
        backend.delete(uri)
        stub.assert_no_pending_responses()
