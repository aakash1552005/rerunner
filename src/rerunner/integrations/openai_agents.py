"""Scoped OpenAI Agents SDK recording and replay with one shared cassette."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import httpx

from rerunner.session import Session

if TYPE_CHECKING:
    from agents import RunConfig


@asynccontextmanager
async def openai_agents_session(
    cassette_path: Path | str,
    *,
    mode: Literal["record", "replay"] = "replay",
    api_key: str | None = None,
    base_url: str | None = None,
    use_responses: bool = True,
) -> AsyncIterator[RunConfig]:
    """Yield an SDK RunConfig bound to a Rerunner model provider and cassette.

    Pass the configuration to Runner.run() or Runner.run_streamed(). Agents
    should specify model names, not preconstructed model instances: the latter
    supply their own client and bypass the provider. Use @record_tool beneath
    @agents.function_tool(failure_error_function=None) on tools that perform
    external I/O. These tools must have stable, serializable arguments and
    results and must not rely on replaying mutations to a run context.

    Replay uses an inert API key, an isolated HTTP transport and disables SDK
    tracing. The SDK runs the handoff and tool orchestration normally, with
    model HTTP responses and decorated tool results supplied from the cassette.
    Arbitrary custom models, unwrapped tools, handoff hooks and other user code
    are not sandboxed by this integration.
    """
    try:
        from agents import OpenAIProvider, RunConfig
        from openai import AsyncOpenAI
    except ImportError as exc:
        raise ImportError(
            "OpenAI Agents SDK integration requires openai-agents. "
            "Install with: pip install 'openai-agents>=0.30,<0.31'"
        ) from exc

    if mode not in ("record", "replay"):
        raise ValueError("OpenAI Agents SDK mode must be 'record' or 'replay'")
    # An environment override must not accidentally turn an explicitly offline
    # run into a live one (or overwrite a recording with replay data).
    override = os.getenv("RERUNNER_MODE", "").strip().lower()
    if override and override != mode:
        raise ValueError(f"RERUNNER_MODE={override!r} conflicts with requested mode={mode!r}")

    # A new Session owns one cassette shared by HTTP and @record_tool, rather
    # than constructing a separate recorder for every agent in a handoff chain.
    # An explicit transport takes priority over proxy environment settings.
    # Do not set the SDK's process-wide default client or tracing flags.
    async with (
        Session(cassette_path, mode=mode, auto_patch=False) as session,
        httpx.AsyncClient(transport=session.async_transport, trust_env=False) as http_client,
    ):
        client = AsyncOpenAI(
            api_key="rerunner-offline-replay" if mode == "replay" else api_key,
            base_url=base_url,
            max_retries=0,
            http_client=http_client,  # type: ignore[arg-type]
        )
        provider = OpenAIProvider(
            openai_client=client, use_responses=use_responses, use_responses_websocket=False
        )
        yield RunConfig(model_provider=provider, tracing_disabled=True)


__all__ = ["openai_agents_session"]
