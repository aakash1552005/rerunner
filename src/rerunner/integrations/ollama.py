"""Record and replay Ollama clients without importing the optional SDK."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, TypeVar

import httpx

from rerunner.integrations.base import HTTPXAdapter

if TYPE_CHECKING:
    from pathlib import Path

ClientT = TypeVar("ClientT")


def wrap_ollama(
    client: ClientT,
    cassette_path: Path | str,
    mode: Literal["record", "replay", "fork"] = "replay",
    fork_step: int | None = None,
) -> ClientT:
    """Wrap the existing HTTPX client of an ollama.Client or ollama.AsyncClient in place."""
    http = getattr(client, "_client", None)
    if not isinstance(http, (httpx.Client, httpx.AsyncClient)):
        raise TypeError("Expected an Ollama client backed by httpx.Client or httpx.AsyncClient")
    HTTPXAdapter.wrap(http, cassette_path, mode=mode, fork_step=fork_step)
    return client
