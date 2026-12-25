"""Shared stream handling for synchronous and asynchronous HTTPX transports."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from rerunner.sanitizer import sanitize_body, sanitize_chunks

if TYPE_CHECKING:
    import httpx

    from rerunner.sanitizer import PiiRedactor


def stream_kind(headers: httpx.Headers) -> Literal["sse", "ndjson"] | None:
    media_type = headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type == "text/event-stream":
        return "sse"
    if media_type in {"application/x-ndjson", "application/ndjson"}:
        return "ndjson"
    return None


def sanitize_stream(
    chunks: list[bytes], *, ndjson: bool, pii_redactor: PiiRedactor | None
) -> tuple[str, list[str]]:
    if not ndjson:
        body = b"".join(chunks).decode("utf-8", errors="replace")
        return sanitize_body(body, pii_redactor=pii_redactor), sanitize_chunks(
            [chunk.decode("utf-8", errors="replace") for chunk in chunks],
            pii_redactor=pii_redactor,
        )

    # Decode and sanitize whole JSON records, even when a field or UTF-8 code point
    # spans reads. Keep each line in the chunk that completes it for replay timing.
    pending = bytearray()
    cleaned = []
    for chunk in chunks:
        parts = chunk.split(b"\n")
        lines = []
        for part in parts[:-1]:
            pending.extend(part)
            lines.append(
                sanitize_body(pending.decode(errors="replace"), pii_redactor=pii_redactor) + "\n"
            )
            pending.clear()
        pending.extend(parts[-1])
        cleaned.append("".join(lines))
    if pending:
        cleaned[-1] += sanitize_body(pending.decode(errors="replace"), pii_redactor=pii_redactor)
    return "".join(cleaned), cleaned
