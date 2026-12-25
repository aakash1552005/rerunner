"""Bridge Rerunner's HTTPX responses to the HTTPX2 streams used by Mistral 3."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import httpx
import httpx2


class _Stream(httpx2.SyncByteStream, httpx2.AsyncByteStream):  # type: ignore[misc]
    """Keep SSE delivery lazy and forward close even when the consumer stops early."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response

    def __iter__(self) -> Iterator[bytes]:
        return self.response.iter_raw()

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self.response.aiter_raw()

    def close(self) -> None:
        self.response.close()

    async def aclose(self) -> None:
        await self.response.aclose()


def mistral_response(response: httpx.Response) -> httpx2.Response:
    """Wrap only the return value, leaving SDK requests on their native transport."""
    # Buffered responses were already read by the cassette transport.
    if response.is_stream_consumed:
        return httpx2.Response(
            response.status_code, headers=response.headers.raw, content=response.content
        )
    return httpx2.Response(
        response.status_code, headers=response.headers.raw, stream=_Stream(response)
    )
