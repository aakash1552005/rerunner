"""Export allowlisted numeric cassette metrics to a new local SQLite file."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from rerunner.cassette import open_cassette
from rerunner.cassette_ops import extract_detailed_tokens_from_body
from rerunner.models import CassetteEntry

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE session (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    schema_version INTEGER NOT NULL,
    created_at REAL,
    sanitized INTEGER
);
CREATE TABLE steps (
    ordinal INTEGER PRIMARY KEY,
    step INTEGER NOT NULL,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('http', 'tool', 'side_effect')),
    http_call INTEGER NOT NULL,
    http_status_code INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    cache_creation_input_tokens INTEGER,
    cache_read_input_tokens INTEGER,
    reasoning_tokens INTEGER,
    http_latency_ms REAL,
    tool_duration_ns INTEGER
);
"""


def _step_metrics(ordinal: int, entry: CassetteEntry) -> tuple[int | str | float | None, ...]:
    response = entry.response if entry.entry_type == "http" else None
    http_call = response is not None and entry.request is not None
    usage: dict[str, int] = {}
    latency = None
    if http_call and response is not None:
        parsed = extract_detailed_tokens_from_body(response.body)
        # The existing parser returns a zero-filled result without usable usage.
        # Preserve its nonzero counts without estimating absent measurements.
        if any(parsed.values()):
            usage = parsed
        delay = float(sum(response.chunk_delays_ms))
        if delay > 0:
            latency = delay
    return (
        ordinal,
        entry.step,
        entry.entry_type,
        int(http_call),
        response.status_code if response is not None else None,
        usage.get("prompt"),
        usage.get("completion"),
        usage.get("total"),
        usage.get("cache_creation_input_tokens"),
        usage.get("cache_read_input_tokens"),
        usage.get("reasoning"),
        latency,
        entry.tool_duration_ns if entry.entry_type in ("tool", "side_effect") else None,
    )


def export_cassette_metrics(cassette_path: Path, output_path: Path) -> None:
    """Export one local cassette without changing it or an existing destination.

    Read using the same streaming cassette reader as stats. The database is
    built off to the side and only published once complete, using a hard link
    that fails if the requested destination already exists.
    """
    if cassette_path.is_symlink() or not cassette_path.is_file():
        raise ValueError("Expected one local cassette file, not a symlink or directory")
    if output_path.exists() or output_path.is_symlink():
        raise FileExistsError("Metrics destination already exists")
    source_path = cassette_path.resolve(strict=True)
    with TemporaryDirectory(prefix=".rerunner-metrics-", dir=output_path.parent) as staging:
        database = Path(staging) / "metrics.sqlite3"
        # SQLite inherits this private mode instead of creating a world-readable DB.
        database.touch(mode=0o600, exist_ok=False)
        with open_cassette(source_path) as source, closing(sqlite3.connect(database)) as db, db:
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            db.executescript(_SCHEMA)
            # The reader supplies convenient metadata defaults for legacy
            # headers; the export must not present those as recorded facts.
            metadata = source.metadata
            db.execute(
                "INSERT INTO session VALUES (1, ?, ?, ?)",
                (
                    SCHEMA_VERSION,
                    metadata.created_at if "created_at" in metadata.model_fields_set else None,
                    int(metadata.sanitized) if "sanitized" in metadata.model_fields_set else None,
                ),
            )
            db.executemany(
                "INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_step_metrics(index, entry) for index, entry in enumerate(source, start=1)),
            )
        os.link(database, output_path)
