"""Scoped PydanticAI OpenAI Chat model recording and replay."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import httpx

from rerunner.session import Session
from rerunner.storage import is_remote_uri

if TYPE_CHECKING:
    from pydantic_ai.models.openai import OpenAIChatModel


@asynccontextmanager
async def pydantic_ai_session(
    cassette_path: Path | str,
    *,
    model_name: str,
    mode: Literal["record", "replay"] = "replay",
    api_key: str | None = None,
    base_url: str | None = None,
) -> AsyncIterator[OpenAIChatModel]:
    """Yield an OpenAI Chat model sharing a cassette with decorated tools.

    Use the yielded model for Agent.run and keep runs inside this context.
    This integration uses the PydanticAI/OpenAI legacy HTTPX compatibility
    path, tested with PydanticAI 2.85 and OpenAI 3.77. It does not support
    arbitrary model providers. Apply @record_tool beneath @agent.tool_plain
    to external I/O tools with serializable arguments and return values.
    Set PYDANTIC_AI_NO_VERSION_CHECK=1 before starting the process. Replay
    rejects missing version-check opt-out and remote cassette URIs. Other code and telemetry exporters
    are not sandboxed.
    """
    if mode not in ("record", "replay"):
        raise ValueError("PydanticAI mode must be 'record' or 'replay'")
    override = os.getenv("RERUNNER_MODE", "").strip().lower()
    if override and override != mode:
        raise ValueError(f"RERUNNER_MODE={override!r} conflicts with requested mode={mode!r}")

    if mode == "replay" and is_remote_uri(cassette_path):
        raise ValueError("Offline PydanticAI replay requires a local cassette file")

    # PydanticAI 2.85 performs an independent HTTPX2 version check. Require
    # users to opt out before importing/running the SDK in offline mode.
    if (
        mode == "replay"
        and "PYDANTIC_AI_NO_VERSION_CHECK" not in os.environ
        and os.getenv("DO_NOT_TRACK", "").lower() in ("", "0", "false")
    ):
        raise ValueError(
            "Offline PydanticAI replay requires PYDANTIC_AI_NO_VERSION_CHECK=1 "
            "or DO_NOT_TRACK=1 before starting the process."
        )

    # Limit this adapter to the tested legacy transport compatibility pair.
    # Importing a later incompatible SDK must fail before Session touches data.
    required_versions = {"pydantic-ai-slim": "2.85.0", "openai": "3.77.0"}
    try:
        supported = all(
            version(package) == expected for package, expected in required_versions.items()
        )
    except PackageNotFoundError:
        supported = False
    if not supported:
        raise ImportError(
            "PydanticAI integration requires the tested legacy HTTPX SDK versions. "
            "Install with: pip install 'pydantic-ai-slim[openai]==2.85.0' 'openai==3.77.0'"
        )

    try:
        from openai import AsyncOpenAI
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.openai import OpenAIProvider
    except ImportError as exc:
        raise ImportError(
            "PydanticAI integration requires the optional SDK. "
            "Install with: pip install 'pydantic-ai-slim[openai]==2.85.0' 'openai==3.77.0'"
        ) from exc

    async with (
        Session(cassette_path, mode=mode, auto_patch=False) as session,
        httpx.AsyncClient(transport=session.async_transport, trust_env=False) as http_client,
    ):
        # OpenAI 3 retains runtime compatibility with legacy HTTPX, although
        # its amended type signature advertises HTTPX2. Avoid changing global
        # SDK clients or introducing a separate HTTPX2 transport.
        client = AsyncOpenAI(
            api_key="rerunner-offline-replay" if mode == "replay" else api_key,
            base_url=base_url,
            max_retries=0,
            http_client=http_client,  # type: ignore[arg-type]
        )
        yield OpenAIChatModel(model_name, provider=OpenAIProvider(openai_client=client))


__all__ = ["pydantic_ai_session"]
