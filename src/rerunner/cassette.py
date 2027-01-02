"""Cassette storage engine for streaming plain, gzip/zstd-compressed, and remote JSONL reading and writing."""

from __future__ import annotations

import contextlib
import gzip
import io
from itertools import chain
import json
from pathlib import Path
import re
import threading
from typing import TYPE_CHECKING, Any, BinaryIO, TextIO
from urllib.parse import urlsplit, urlunsplit

from rerunner.integrity import compute_entry_hash, verify_cassette_integrity
from rerunner.matcher import (
    MatchingStrategy,
    compute_semantic_similarity,
    normalize_url,
)
from rerunner.models import CassetteEntry, CassetteMetadata
from rerunner.sanitizer import sanitize_string
from rerunner.storage import detect_compression, get_storage_backend, is_remote_uri

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from rerunner.sanitizer import PiiRedactor


class CassetteError(Exception):
    """Raised when cassette file operations fail or integrity is violated."""


# A small input block limits the transient output of highly compressible frames.
_ZSTD_READ_CHUNK_SIZE = 1024


def _zstd_blocks(blocks: Iterator[bytes], uri: str) -> Iterator[bytes]:
    """Decode consecutive frames and reject incomplete frames, even after a valid JSON line."""
    try:
        import zstandard as zstd  # type: ignore[import-untyped]
    except ImportError as err:
        raise CassetteError(
            "zstandard is required to load .zst cassettes. Install it via `pip install zstandard`."
        ) from err

    # stream_reader can return EOF on truncated data. The incremental API
    # distinguishes a completed frame from the input stream running dry.
    dctx = zstd.ZstdDecompressor()
    decoder = None
    try:
        for block in blocks:
            while block:
                if decoder is None:
                    decoder = dctx.decompressobj()
                if data := decoder.decompress(block):
                    yield data
                if not decoder.eof:
                    break
                block = decoder.unused_data
                decoder = None
    except zstd.ZstdError as err:
        raise CassetteError(f"Cannot decompress {uri}: {err}") from err
    if decoder is not None:
        raise CassetteError(f"Truncated zstd frame in {uri}")


class _BlockReader(io.RawIOBase):
    """Adapt byte chunks to TextIOWrapper for incremental UTF-8 and newline handling."""

    def __init__(self, blocks: Iterator[bytes]) -> None:
        self.blocks = blocks
        self.remaining = memoryview(b"")

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if not self.remaining:
            self.remaining = memoryview(next(self.blocks, b""))
        n = min(len(buffer), len(self.remaining))
        buffer[:n] = self.remaining[:n]
        self.remaining = self.remaining[n:]
        return n


@contextlib.contextmanager
def _open_cassette_text_stream(stream: BinaryIO, comp: str, uri: str) -> Iterator[TextIO]:
    size = _ZSTD_READ_CHUNK_SIZE if comp == "zstd" else io.DEFAULT_BUFFER_SIZE
    first = stream.read(size)
    if not first:
        raise CassetteError(f"Cassette file is empty: {uri}")
    blocks: Iterator[bytes] = chain((first,), iter(lambda: stream.read(size), b""))
    if comp == "zstd":
        blocks = _zstd_blocks(blocks, uri)
    with io.BufferedReader(_BlockReader(blocks)) as reader:
        if comp == "gzip":
            with gzip.open(reader, "rt", encoding="utf-8", newline="") as text:
                yield text
        else:
            with io.TextIOWrapper(reader, encoding="utf-8", newline="") as text:
                yield text


class CassetteReader:
    """Read the header once and consume the entries in order, without retaining bodies."""

    def __init__(self, stream: TextIO, uri: str, measure: bool) -> None:
        self._stream = stream
        self._uri = uri
        self._measure = measure
        header = next(stream, None)
        if header is None:
            raise CassetteError(f"Cassette file has no valid lines: {uri}")
        self.uncompressed_bytes = len(header.encode("utf-8")) if measure else 0
        try:
            self.metadata = CassetteMetadata(**json.loads(header))
        except Exception as exc:
            raise CassetteError(f"Invalid cassette metadata header in {uri}: {exc}") from exc

    def __iter__(self) -> Iterator[CassetteEntry]:
        for number, line in enumerate(self._stream, start=2):
            if self._measure:
                self.uncompressed_bytes += len(line.encode("utf-8"))
            if not line.strip():
                continue
            try:
                entry = CassetteEntry(**json.loads(line))
            except Exception as exc:
                raise CassetteError(
                    f"Malformed entry on line {number} in {self._uri}: {exc}"
                ) from exc
            yield entry


@contextlib.contextmanager
def open_cassette(path: Path | str, *, measure: bool = False) -> Iterator[CassetteReader]:
    """Stream a cassette without checking integrity. Optionally count decoded UTF-8 bytes."""
    uri = str(path)
    backend = get_storage_backend(uri)
    if not backend.exists(uri):
        raise FileNotFoundError(f"Cassette file not found: {uri}")
    with (
        backend.open_read(uri) as stream,
        _open_cassette_text_stream(stream, detect_compression(uri), uri) as text_stream,
    ):
        yield CassetteReader(text_stream, uri, measure)


_DIAGNOSTIC_URL_MAX_LEN = 200
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _strip_control_chars(text: str) -> str:
    """Remove ANSI escape sequences and control characters to prevent log/terminal injection."""
    without_ansi = _ANSI_ESCAPE_RE.sub("", text)
    without_ctrl = _CONTROL_CHARS_RE.sub(" ", without_ansi)
    return " ".join(without_ctrl.split())


def _truncate_text(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return f"{text[:max_len]}..."


def _format_diagnostic_url(
    url: str,
    pii_redactor: PiiRedactor | None = None,
) -> str:
    """Format a safe endpoint summary omitting userinfo, path segments, query strings, and fragments."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<malformed-url>"

    clean_netloc = parts.netloc.rsplit("@", 1)[1] if "@" in parts.netloc else parts.netloc
    safe_host = _strip_control_chars(sanitize_string(clean_netloc, pii_redactor=pii_redactor))
    safe_scheme = _strip_control_chars(parts.scheme)
    if parts.path and parts.path != "/":
        safe_path = "/<path omitted>"
    elif parts.path == "/":
        safe_path = "/"
    else:
        safe_path = ""

    base = urlunsplit((safe_scheme, safe_host, safe_path, "", ""))
    if parts.query:
        base = f"{base}?<query omitted>"

    return _truncate_text(_strip_control_chars(base), _DIAGNOSTIC_URL_MAX_LEN)


def _format_diagnostic_body(body: bytes | str | None) -> str:
    """Format a conservative structural summary omitting raw values and arbitrary field names."""
    if body is None:
        return "<empty>"
    if isinstance(body, bytes):
        byte_len = len(body)
        if byte_len == 0:
            return "<empty>"
        try:
            body_str = body.decode("utf-8")
        except UnicodeDecodeError:
            return f"<binary, {byte_len} bytes>"
    else:
        byte_len = len(body.encode("utf-8", errors="replace"))
        if byte_len == 0:
            return "<empty>"
        body_str = body

    trimmed = body_str.strip()
    if (trimmed.startswith("{") and trimmed.endswith("}")) or (
        trimmed.startswith("[") and trimmed.endswith("]")
    ):
        try:
            parsed = json.loads(trimmed)
        except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
            return f"<non-json body omitted, {byte_len} bytes>"

        if isinstance(parsed, dict):
            key_label = "1 key" if len(parsed) == 1 else f"{len(parsed)} keys"
            details = [key_label]
            messages = parsed.get("messages")
            if isinstance(messages, list):
                details.append(f"messages={len(messages)}")
            stream = parsed.get("stream")
            if isinstance(stream, bool):
                details.append(f"stream={stream}")
            details.append(f"{byte_len} bytes")
            return f"<json object: {', '.join(details)}>"
        if isinstance(parsed, list):
            return f"<json array: {len(parsed)} items, {byte_len} bytes>"
        return f"<json scalar, {byte_len} bytes>"

    return f"<non-json body omitted, {byte_len} bytes>"


def _format_request_summary(
    method: str | None,
    url: str | None,
    body: bytes | str | None,
    request_key: str,
    pii_redactor: PiiRedactor | None = None,
) -> str:
    method_str = _strip_control_chars((method or "UNKNOWN").upper()) or "UNKNOWN"
    url_str = _format_diagnostic_url(url, pii_redactor=pii_redactor) if url else "<unknown-url>"
    body_str = _format_diagnostic_body(body)
    key_prefix = _strip_control_chars(request_key)[:12] or "unknown"
    return f"{method_str} {url_str} body={body_str} (key={key_prefix}...)"


def _http_entry_matches(
    entry: CassetteEntry,
    *,
    request_key: str,
    strategy: MatchingStrategy,
    incoming_method: str | None,
    incoming_url: str | None,
    incoming_body: bytes | str | None,
    semantic_threshold: float,
    embedding_fn: Callable[[str], list[float]] | None,
) -> bool:
    """Check whether a single HTTP cassette entry matches an incoming request."""
    if entry.request is None:
        return False
    if entry.request.request_key == request_key:
        return True
    if strategy == "semantic" and incoming_method is not None and incoming_url is not None:
        return (
            entry.request.method.upper() == incoming_method.upper()
            and normalize_url(entry.request.url) == normalize_url(incoming_url)
            and compute_semantic_similarity(
                entry.request.body, incoming_body, embedding_fn=embedding_fn
            )
            >= semantic_threshold
        )
    return False


class Cassette:
    """Represents a recorded agent session cassette stored as append-only JSONL (.jsonl, .json),

    zstandard (.zst, .cassette.zst), gzip (.gz, .jsonl.gz), or remote URIs (s3://, r2://, minio://, gs://, az://, azure://).
    """

    def __init__(self, path: Path | str, metadata: CassetteMetadata | None = None) -> None:
        self.set_destination(path)
        self.metadata = metadata or CassetteMetadata()
        self.entries: list[CassetteEntry] = []
        self._last_hash = "GENESIS"
        self._request_cursors: dict[str, int] = {}
        self._tool_cursors: dict[str, int] = {}
        self._fork_cursor = 0
        self._shared_steps = False
        self._strict_http_cursor: int = 0
        self._strict_http_attempts: int = 0
        self._lock = threading.RLock()
        self._step_counter = 0

    @property
    def path(self) -> Path:
        """Local filesystem path for the cassette, if applicable."""
        return self._path

    @path.setter
    def path(self, new_path: Path | str) -> None:
        self.set_destination(new_path)

    def set_destination(self, path: Path | str) -> None:
        """Update cassette target URI and local filesystem path."""
        self.uri = str(path)
        self._path = Path(self.uri.split("/")[-1]) if is_remote_uri(self.uri) else Path(path)

    @classmethod
    def load(cls, path: Path | str, verify_integrity: bool = True) -> Cassette:
        """Load an existing plain, compressed (.zst, .gz), or remote cassette and optionally verify its cryptographic chain.

        Local cassettes stream directly from disk without buffering the entire file
        or decompressed payload in memory. Remote storage backends that only implement
        ``read_bytes()`` buffer the compressed payload in memory while still streaming
        decompression and JSONL line parsing incrementally.
        """
        with open_cassette(path) as source:
            cassette = cls(str(path), metadata=source.metadata)
            cassette.entries.extend(source)

        if cassette.entries:
            cassette._last_hash = cassette.entries[-1].entry_hash
            cassette._step_counter = max((e.step for e in cassette.entries), default=0)

        if verify_integrity:
            is_valid, error = verify_cassette_integrity(cassette.entries)
            if not is_valid:
                raise CassetteError(f"Integrity check failed for {path}: {error}")

        return cassette

    def next_step(self) -> int:
        """Atomically return the next sequential execution step number."""
        with self._lock:
            self._step_counter += 1
            return self._step_counter

    def next_interaction_step(self, *, fork: bool, http_step: int | None = None) -> int:
        """Coordinate HTTP, MCP and decorated calls without counting the stored fork prefix."""
        with self._lock:
            # Pure HTTP sessions have independent sync and async prefixes. Track
            # their high-water mark until an MCP or decorated call joins the sequence.
            if http_step is not None and not self._shared_steps:
                if fork:
                    self._fork_cursor = max(self._fork_cursor, http_step)
                else:
                    self._step_counter = max(self._step_counter, http_step)
                return http_step

            self._shared_steps = True
            if fork:
                self._fork_cursor += 1
                return self._fork_cursor
            return self.next_step()

    def append_entry(self, entry: CassetteEntry) -> None:
        """Atomically append a new entry to the in-memory cassette with tamper-evident chaining."""
        with self._lock:
            entry.prev_hash = self._last_hash
            entry.entry_hash = compute_entry_hash(entry, self._last_hash)
            self.entries.append(entry)
            self._last_hash = entry.entry_hash
            if entry.step > self._step_counter:
                self._step_counter = entry.step

    def append(self, entry: CassetteEntry) -> None:
        """Alias for append_entry."""
        self.append_entry(entry)

    def truncate_after_step(self, step: int) -> None:
        """Truncate all entries recorded after a specific step (used for fork-from-step)."""
        with self._lock:
            self.entries = [e for e in self.entries if e.step <= step]
            if self.entries:
                self._last_hash = self.entries[-1].entry_hash
                self._step_counter = max((e.step for e in self.entries), default=0)
            else:
                self._last_hash = "GENESIS"
                self._step_counter = 0
            self.reset_cursors()

    def reset_cursors(self) -> None:
        """Reset replay cursors to the beginning of the recorded cassette."""
        with self._lock:
            self._request_cursors.clear()
            self._tool_cursors.clear()
            self._fork_cursor = 0
            self._shared_steps = False
            self._strict_http_cursor = 0
            self._strict_http_attempts = 0

    def save(self, destination: Path | str | None = None) -> None:
        """Write the complete cassette to disk or remote storage atomically, supporting .zst, .gz, .jsonl, .json."""
        with self._lock:
            if destination is not None:
                self.set_destination(destination)
            backend = get_storage_backend(self.uri)

            # Assemble formatted payload
            text_content = self.metadata.model_dump_json() + "\n"
            for entry in self.entries:
                text_content += entry.model_dump_json() + "\n"

            comp = detect_compression(self.uri)
            if comp == "gzip":
                buf = io.BytesIO()
                with gzip.open(buf, "wt", encoding="utf-8") as gz_file:
                    gz_file.write(text_content)
                data_bytes = buf.getvalue()
            elif comp == "zstd":
                try:
                    import zstandard as zstd  # type: ignore[import-untyped]
                except ImportError as err:
                    raise CassetteError(
                        "zstandard is required to save .zst cassettes. "
                        "Install it via `pip install zstandard`."
                    ) from err
                cctx = zstd.ZstdCompressor()
                data_bytes = cctx.compress(text_content.encode("utf-8"))
            else:
                data_bytes = text_content.encode("utf-8")

            backend.write_bytes(self.uri, data_bytes)

    def _next_http_index(self, start: int) -> int | None:
        for idx in range(start, len(self.entries)):
            entry = self.entries[idx]
            if entry.entry_type == "http" and entry.request is not None:
                return idx
        return None

    def _count_http_entries(self, end: int | None = None) -> int:
        entries = self.entries if end is None else self.entries[:end]
        return sum(
            1 for entry in entries if entry.entry_type == "http" and entry.request is not None
        )

    def find_http_match(
        self,
        request_key: str,
        step: int | None = None,
        consume: bool = True,
        strategy: MatchingStrategy = "strict",
        incoming_method: str | None = None,
        incoming_url: str | None = None,
        incoming_body: bytes | str | None = None,
        semantic_threshold: float = 0.80,
        embedding_fn: Callable[[str], list[float]] | None = None,
        strict_order: bool = False,
        pii_redactor: PiiRedactor | None = None,
    ) -> CassetteEntry | None:
        """Find a recorded HTTP response matching the request key with per-key cursor, strict FIFO, and semantic drift support."""
        with self._lock:
            if step is not None:
                for entry in self.entries:
                    if (
                        entry.entry_type == "http"
                        and entry.request
                        and entry.request.request_key == request_key
                        and entry.step == step
                    ):
                        return entry
                return None

            if strict_order:
                next_idx = self._next_http_index(self._strict_http_cursor)
                attempt_num = self._strict_http_attempts + 1
                if consume:
                    self._strict_http_attempts = attempt_num

                if next_idx is None:
                    actual_summary = _format_request_summary(
                        incoming_method,
                        incoming_url,
                        incoming_body,
                        request_key,
                        pii_redactor=pii_redactor,
                    )
                    total_http = self._count_http_entries()
                    raise CassetteError(
                        f"Strict-order replay failed: cassette exhausted at HTTP call #{attempt_num} "
                        f"(recorded HTTP calls: {total_http}). Actual: {actual_summary}"
                    )

                expected_entry = self.entries[next_idx]
                if _http_entry_matches(
                    expected_entry,
                    request_key=request_key,
                    strategy=strategy,
                    incoming_method=incoming_method,
                    incoming_url=incoming_url,
                    incoming_body=incoming_body,
                    semantic_threshold=semantic_threshold,
                    embedding_fn=embedding_fn,
                ):
                    if consume:
                        self._strict_http_cursor = next_idx + 1
                    return expected_entry

                expected_pos = self._count_http_entries(next_idx + 1)
                expected_req = expected_entry.request
                expected_summary = _format_request_summary(
                    expected_req.method if expected_req else None,
                    expected_req.url if expected_req else None,
                    expected_req.body if expected_req else None,
                    expected_req.request_key if expected_req else "",
                    pii_redactor=pii_redactor,
                )
                actual_summary = _format_request_summary(
                    incoming_method,
                    incoming_url,
                    incoming_body,
                    request_key,
                    pii_redactor=pii_redactor,
                )
                raise CassetteError(
                    f"Strict-order replay mismatch at HTTP call #{attempt_num}: "
                    f"expected recorded HTTP call #{expected_pos} (step {expected_entry.step}) "
                    f"{expected_summary}, got actual {actual_summary}"
                )

            matching_entries = [
                entry
                for entry in self.entries
                if (
                    entry.entry_type == "http"
                    and entry.request
                    and entry.request.request_key == request_key
                )
            ]

            if matching_entries:
                cursor = self._request_cursors.get(request_key, 0)
                if cursor < len(matching_entries):
                    entry = matching_entries[cursor]
                    if consume:
                        self._request_cursors[request_key] = cursor + 1
                    return entry

            # Fallback to semantic drift matching if enabled
            if strategy == "semantic" and incoming_method is not None and incoming_url is not None:
                norm_in_url = normalize_url(incoming_url)
                best_entry: CassetteEntry | None = None
                best_sim = -1.0
                best_key = ""

                for entry in self.entries:
                    if (
                        entry.entry_type == "http"
                        and entry.request
                        and entry.request.method.upper() == incoming_method.upper()
                        and normalize_url(entry.request.url) == norm_in_url
                    ):
                        entry_key = entry.request.request_key
                        # Check if this specific entry instance was already consumed
                        cur_idx = self._request_cursors.get(entry_key, 0)
                        # Find index of entry among entries with this key
                        same_key_entries = [
                            e
                            for e in self.entries
                            if e.request and e.request.request_key == entry_key
                        ]
                        if entry in same_key_entries and same_key_entries.index(entry) < cur_idx:
                            continue

                        sim = compute_semantic_similarity(
                            entry.request.body, incoming_body, embedding_fn=embedding_fn
                        )
                        if sim >= semantic_threshold and sim > best_sim:
                            best_sim = sim
                            best_entry = entry
                            best_key = entry_key

                if best_entry is not None:
                    if consume and best_key:
                        self._request_cursors[best_key] = self._request_cursors.get(best_key, 0) + 1
                    return best_entry

            return None

    def find_tool_match(
        self,
        name: str,
        side_effect_key: str | None = None,
        step: int | None = None,
        consume: bool = True,
    ) -> CassetteEntry | None:
        """Find a recorded tool/side-effect execution matching the name or argument key."""
        with self._lock:
            if step is not None:
                for entry in self.entries:
                    if (
                        entry.entry_type in ("side_effect", "tool")
                        and entry.side_effect_name == name
                        and entry.step == step
                    ):
                        return entry
                return None

            matching_entries = [
                entry
                for entry in self.entries
                if (entry.entry_type in ("side_effect", "tool") and entry.side_effect_name == name)
            ]

            if not matching_entries:
                return None

            cursor_key = f"{name}:{side_effect_key or 'default'}"
            cursor = self._tool_cursors.get(cursor_key, 0)
            if cursor < len(matching_entries):
                entry = matching_entries[cursor]
                if consume:
                    self._tool_cursors[cursor_key] = cursor + 1
                return entry

            return None

    def __len__(self) -> int:
        with self._lock:
            return len(self.entries)

    def __iter__(self) -> Iterator[CassetteEntry]:
        with self._lock:
            return iter(list(self.entries))
