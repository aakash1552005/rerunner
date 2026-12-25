"""Record and replay the sync and async transports of an official Mistral client."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import httpx

from rerunner.async_transport import AsyncCassetteTransport
from rerunner.transport import CassetteTransport


def wrap_mistral_client(
    client: Any,
    cassette_path: Path | str,
    mode: Literal["record", "replay", "fork"] = "replay",
    fork_step: int | None = None,
) -> Any:
    """Install one shared cassette on both HTTP clients owned by the Mistral SDK."""
    config = getattr(client, "sdk_configuration", None)
    sync = getattr(config, "client", None)
    asynchronous = getattr(config, "async_client", None)
    sync_cls = CassetteTransport
    async_cls = AsyncCassetteTransport
    if not (isinstance(sync, httpx.Client) and isinstance(asynchronous, httpx.AsyncClient)):
        try:
            import httpx2
        except ImportError as exc:
            raise TypeError("Expected a Mistral SDK client") from exc
        if not (isinstance(sync, httpx2.Client) and isinstance(asynchronous, httpx2.AsyncClient)):
            raise TypeError("Expected a Mistral client with HTTPX or HTTPX2 transports")
        from rerunner.patchers.mistral import mistral_response

        # The SDK supplies a native HTTPX2 request. Pass it through to the
        # user's transport unchanged, then return native HTTPX2 stream types.
        class MistralTransport(CassetteTransport):
            def handle_request(self, request: Any) -> Any:
                return mistral_response(super().handle_request(request))

        class AsyncMistralTransport(AsyncCassetteTransport):
            async def handle_async_request(self, request: Any) -> Any:
                return mistral_response(await super().handle_async_request(request))

        sync_cls, async_cls = MistralTransport, AsyncMistralTransport

    # Keep user-supplied transports, including mocks, and intercept proxy mounts
    # as well as the default route. Never stack two recorders when rewrapping.
    shared = None

    def attach(transport: Any, cls: type[CassetteTransport] | type[AsyncCassetteTransport]) -> Any:
        nonlocal shared
        if isinstance(transport, (CassetteTransport, AsyncCassetteTransport)):
            transport = transport.real_transport
        wrapper = cls(
            cassette_path=cassette_path,
            mode=mode,
            fork_step=fork_step,
            real_transport=transport,
            cassette=shared,
        )
        shared = wrapper.cassette
        return wrapper

    for http_client, transport_class in ((sync, sync_cls), (asynchronous, async_cls)):
        http_client._transport = attach(http_client._transport, transport_class)
        mounts: dict[Any, Any] = http_client._mounts
        for pattern, transport in mounts.items():
            if transport is not None:
                mounts[pattern] = attach(transport, transport_class)
    return client
