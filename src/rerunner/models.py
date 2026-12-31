"""Pydantic v2 data models for Rerunner cassette recordings."""

from __future__ import annotations

import base64
import time
from typing import Any, Literal, Self
from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)


class RecordedRequest(BaseModel):
    """Normalized recorded HTTP request."""

    method: str
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    request_key: str = ""


TerminalStreamFault = Literal["connection_drop"]


class RecordedResponse(BaseModel):
    """Recorded HTTP response, supporting both buffered and streaming chunked payloads."""

    status_code: int
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = ""
    chunks: list[str] = Field(default_factory=list)
    chunk_delays_ms: list[float] = Field(default_factory=list)
    is_streaming: bool = False
    is_base64: bool = False
    http_version: str = "HTTP/1.1"
    # Only explicit synthetic transport failures change the serialized contract.
    terminal_stream_fault: TerminalStreamFault | None = None
    synthetic_delay_ms: int | None = Field(default=None, strict=True, ge=0, le=60_000)

    def body_bytes(self) -> bytes:
        """Return the buffered response payload for replay."""
        if self.is_base64:
            return base64.b64decode(self.body, validate=True)
        return self.body.encode("utf-8")

    @model_validator(mode="after")
    def _validate_terminal_stream_fault(self) -> Self:
        if self.terminal_stream_fault is not None and (
            not self.is_streaming or self.is_base64 or not any(self.chunks)
        ):
            raise ValueError("A terminal stream fault requires a nonempty text stream")
        return self

    @model_serializer(mode="wrap")
    def _serialize_response(self, handler: SerializerFunctionWrapHandler):  # type: ignore[no-untyped-def]
        # An explicit dict return annotation would erase the model's field-level
        # serialization JSON schema in Pydantic. The wrapper preserves that schema.
        data: dict[str, Any] = handler(self)
        # Omit only the new unset field, including in nested entry serialization.
        # Excluding all defaults/None would invalidate historical hash chains.
        if self.terminal_stream_fault is None:
            data.pop("terminal_stream_fault", None)
        if self.synthetic_delay_ms is None:
            data.pop("synthetic_delay_ms", None)
        return data


class CassetteMetadata(BaseModel):
    """Metadata header written as the first line of every cassette."""

    format_version: str = "1.1.0"
    created_at: float = Field(default_factory=time.time)
    agent_id: str | None = None
    hash_algorithm: str = "sha256"
    sanitized: bool = True


class CassetteEntry(BaseModel):
    """A single recorded event in the agent flight recorder (HTTP call or side-effect)."""

    step: int
    entry_type: Literal["http", "side_effect", "tool"] = "http"
    request: RecordedRequest | None = None
    response: RecordedResponse | None = None
    side_effect_name: str | None = None
    side_effect_args: list[Any] | None = None
    side_effect_kwargs: dict[str, Any] | None = None
    side_effect_result: Any | None = None
    side_effect_exception: str | None = None
    prev_hash: str = "GENESIS"
    entry_hash: str = ""
    timestamp: float = Field(default_factory=time.time)

    # Measured around the live call only. Older entries have no timing evidence.
    tool_duration_ns: int | None = Field(default=None, strict=True, ge=0, le=2**63 - 1)

    @model_serializer(mode="wrap")
    def _serialize_entry(self, handler: SerializerFunctionWrapHandler):  # type: ignore[no-untyped-def]
        data: dict[str, Any] = handler(self)
        if self.tool_duration_ns is None:
            data.pop("tool_duration_ns", None)
        return data
