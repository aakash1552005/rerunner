"""Validated, versioned policies for deterministic offline fault injection."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Match(_PolicyModel):
    """Select recorded HTTP exchanges by original step and sanitized URL."""

    step: int | None = Field(default=None, ge=1)
    entry_type: Literal["http"] = "http"
    url_contains: str | None = Field(default=None, min_length=1)


class Latency(_PolicyModel):
    """Add a bounded, seeded delay before response headers arrive."""

    min_ms: int = Field(ge=0, le=60_000)
    max_ms: int = Field(ge=0, le=60_000)

    @model_validator(mode="after")
    def validate_bounds(self) -> Self:
        if self.min_ms > self.max_ms:
            raise ValueError("min_ms must not exceed max_ms")
        return self


class Action(_PolicyModel):
    """Replace an HTTP response or truncate an SSE stream after N chunks."""

    inject_status: int | None = Field(default=None, ge=400, le=599)
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    drop_stream_chunk_at: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if (self.inject_status is None) == (self.drop_stream_chunk_at is None):
            raise ValueError("Specify exactly one of inject_status and drop_stream_chunk_at")
        if self.inject_status is None and (self.headers or self.body is not None):
            raise ValueError("headers and body apply only to inject_status")
        seen = set()
        for key, value in self.headers.items():
            lower = key.lower()
            if lower in seen:
                raise ValueError("Duplicate case-insensitive response header")
            seen.add(lower)
            if (
                not key
                or not key.isascii()
                or not all(char.isalnum() or char in "!#$%&'*+-.^`_|~" for char in key)
            ):
                raise ValueError("Invalid HTTP response header name")
            if any(ord(char) < 32 or ord(char) == 127 for char in value) or not value.isascii():
                raise ValueError("Invalid HTTP response header value")
            if lower in {
                "content-length",
                "content-encoding",
                "transfer-encoding",
                "connection",
                "trailer",
                "upgrade",
                "keep-alive",
                "proxy-authenticate",
                "proxy-authorization",
                "te",
            }:
                raise ValueError("Synthetic responses cannot set transport framing headers")
        return self


class Rule(_PolicyModel):
    """Apply one response fault and/or latency to matching entries."""

    match: Match = Field(default_factory=Match)
    probability: float = Field(default=1.0, ge=0, le=1, allow_inf_nan=False)
    action: Action | None = None
    latency: Latency | None = None

    @model_validator(mode="after")
    def validate_rule(self) -> Self:
        if self.action is None and self.latency is None:
            raise ValueError("A rule needs an action or latency")
        return self


class ChaosPolicy(_PolicyModel):
    """Ordered rules; first selected response-changing action wins, delays accumulate."""

    version: Literal["1.0"] = "1.0"
    seed: int = 42
    rules: list[Rule] = Field(min_length=1, max_length=1000)

    @classmethod
    def from_yaml(cls, path: Path) -> ChaosPolicy:
        """Read a local YAML scenario without executing arbitrary YAML objects."""
        try:
            import yaml
        except ImportError as exc:
            raise ImportError(
                "YAML scenarios require PyYAML: pip install 'rerunner[chaos]'"
            ) from exc
        with path.open(encoding="utf-8") as source:
            return cls.model_validate(yaml.safe_load(source))
