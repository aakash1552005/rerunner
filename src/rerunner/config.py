"""Project-level default options loaded from ``pyproject.toml`` and ``rerunner.toml``."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

VALID_MODES = ("auto", "record", "replay", "fork")

DEFAULT_CASSETTE_DIR = ".rerunner/cassettes"

_table_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
_pattern_cache: dict[str, tuple[bytes, tuple[tuple[re.Pattern[str], str], ...]]] = {}


def _find_upward(filename: str, start: Path | str | None = None) -> Path | None:
    """Return the nearest ``filename`` walking upward from ``start`` (defaults to cwd)."""
    current = Path(start) if start is not None else Path.cwd()
    if current.is_file():
        current = current.parent
    current = current.resolve()
    for directory in (current, *current.parents):
        candidate = directory / filename
        if candidate.is_file():
            return candidate
    return None


def find_pyproject(start: Path | str | None = None) -> Path | None:
    """Return the nearest ``pyproject.toml`` walking upward from ``start`` (defaults to cwd)."""
    return _find_upward("pyproject.toml", start)


def find_rerunner_toml(start: Path | str | None = None) -> Path | None:
    """Return the nearest ``rerunner.toml`` walking upward from ``start`` (defaults to cwd)."""
    return _find_upward("rerunner.toml", start)


def load_tool_config(start: Path | str | None = None) -> dict[str, Any]:
    """Return the ``[tool.rerunner]`` table of the nearest ``pyproject.toml`` ({} when absent)."""
    pyproject = find_pyproject(start)
    if pyproject is None:
        return {}
    key = str(pyproject)
    try:
        stat = pyproject.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        cached = _table_cache.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        raw = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        table = raw.get("tool", {}).get("rerunner", {})
        result = dict(table) if isinstance(table, dict) else {}
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    _table_cache[key] = (stamp, result)
    return result


def config_cassette_dir(start: Path | str | None = None) -> str | None:
    """Return ``cassette_dir`` from ``[tool.rerunner]`` (None when unset or invalid)."""
    value = load_tool_config(start).get("cassette_dir")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def config_ignore_fields(start: Path | str | None = None) -> set[str]:
    """Return ``ignore_fields`` from ``[tool.rerunner]`` as a set of field names."""
    value = load_tool_config(start).get("ignore_fields")
    if isinstance(value, str):
        return {item.strip() for item in value.split(",") if item.strip()}
    if isinstance(value, list):
        return {str(item).strip() for item in value if str(item).strip()}
    return set()


def config_mode(start: Path | str | None = None) -> str | None:
    """Return a validated ``mode`` from ``[tool.rerunner]`` (None when unset or invalid)."""
    value = load_tool_config(start).get("mode")
    if isinstance(value, str) and value.strip().lower() in VALID_MODES:
        return value.strip().lower()
    return None


def config_pricing(start: Path | str | None = None) -> dict[str, tuple[float, float]]:
    """Return custom model pricing from ``[tool.rerunner.pricing]`` in ``pyproject.toml``.

    Supports:
    - Lists/tuples: ``"gpt-4o" = [2.50, 10.00]``
    - Tables: ``[tool.rerunner.pricing.custom-model] input = 1.5; output = 6.0``
    """
    raw_pricing = load_tool_config(start).get("pricing")
    if not isinstance(raw_pricing, dict):
        return {}

    rates: dict[str, tuple[float, float]] = {}
    for model_key, val in raw_pricing.items():
        if not isinstance(model_key, str) or not model_key.strip():
            continue
        norm_key = model_key.lower().strip()
        if isinstance(val, (list, tuple)) and len(val) >= 2:
            try:
                rates[norm_key] = (float(val[0]), float(val[1]))
            except (ValueError, TypeError):
                continue
        elif isinstance(val, dict):
            in_rate = (
                val.get("input") or val.get("input_usd_per_1m") or val.get("input_tokens") or 0.0
            )
            out_rate = (
                val.get("output") or val.get("output_usd_per_1m") or val.get("output_tokens") or 0.0
            )
            try:
                rates[norm_key] = (float(in_rate), float(out_rate))
            except (ValueError, TypeError):
                continue
    return rates


def _extract_sanitizer_section(
    raw: dict[str, Any], source: Path, *, allow_top_level: bool
) -> dict[str, Any] | None:
    """Extract the ``sanitizer`` configuration table from parsed TOML, or None if absent."""
    if allow_top_level and "sanitizer" in raw:
        section = raw["sanitizer"]
        if not isinstance(section, dict):
            raise ValueError(
                f"Invalid [sanitizer] config in {source}: expected a table, got {type(section).__name__}"
            )
        return section

    tool_table = raw.get("tool")
    if isinstance(tool_table, dict):
        rerunner_table = tool_table.get("rerunner")
        if isinstance(rerunner_table, dict) and "sanitizer" in rerunner_table:
            section = rerunner_table["sanitizer"]
            if not isinstance(section, dict):
                raise ValueError(
                    f"Invalid [tool.rerunner.sanitizer] config in {source}: expected a table, got {type(section).__name__}"
                )
            return section
    return None


def _compile_custom_patterns(
    raw_patterns: Any, source: Path
) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Compile and validate ``custom_patterns`` entries from TOML config."""
    if not isinstance(raw_patterns, list):
        raise ValueError(
            f"Invalid custom_patterns in {source}: expected a list, got {type(raw_patterns).__name__}"
        )

    compiled: list[tuple[re.Pattern[str], str]] = []
    for idx, item in enumerate(raw_patterns):
        if isinstance(item, str):
            pattern, replacement = item, "[REDACTED]"
        elif isinstance(item, (list, tuple)):
            if len(item) != 2 or not isinstance(item[0], str) or not isinstance(item[1], str):
                raise ValueError(
                    f"Invalid custom_patterns[{idx}] in {source}: expected [pattern, replacement] of strings"
                )
            pattern, replacement = item[0], item[1]
        elif isinstance(item, dict):
            if "pattern" not in item or not isinstance(item["pattern"], str):
                raise ValueError(
                    f"Invalid custom_patterns[{idx}] in {source}: table entry must define string 'pattern'"
                )
            repl_val = item.get("replacement", "[REDACTED]")
            if not isinstance(repl_val, str):
                raise ValueError(
                    f"Invalid custom_patterns[{idx}] in {source}: 'replacement' must be a string, got {type(repl_val).__name__}"
                )
            pattern, replacement = item["pattern"], repl_val
        else:
            raise ValueError(
                f"Invalid custom_patterns[{idx}] in {source}: expected regex string, "
                f"[pattern, replacement], or {{pattern, replacement}} table, got {type(item).__name__}"
            )

        if not pattern:
            raise ValueError(
                f"Invalid custom_patterns[{idx}] in {source}: pattern must not be empty"
            )

        try:
            compiled.append((re.compile(pattern), replacement))
        except re.error as exc:
            raise ValueError(
                f"Invalid regex in custom_patterns[{idx}] ({pattern!r}) in {source}: {exc}"
            ) from exc

    return tuple(compiled)


def _load_sanitizer_patterns_from_file(
    candidate: Path, *, allow_top_level: bool
) -> tuple[tuple[re.Pattern[str], str], ...] | None:
    """Load and validate custom sanitizer patterns from one TOML file, or None if not configured."""
    key = str(candidate)
    try:
        raw_bytes = candidate.read_bytes()
    except OSError as exc:
        raise ValueError(f"Failed to read rerunner config {candidate}: {exc}") from exc

    cached = _pattern_cache.get(key)
    if cached is not None and cached[0] == raw_bytes:
        return cached[1]

    try:
        raw = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Invalid TOML in {candidate}: {exc}") from exc

    section = _extract_sanitizer_section(raw, candidate, allow_top_level=allow_top_level)
    if section is None:
        return None
    if "custom_patterns" not in section:
        result: tuple[tuple[re.Pattern[str], str], ...] = ()
    else:
        result = _compile_custom_patterns(section["custom_patterns"], candidate)

    _pattern_cache[key] = (raw_bytes, result)
    return result


def config_sanitizer_patterns(start: Path | str | None = None) -> list[tuple[re.Pattern[str], str]]:
    """Return compiled ``custom_patterns`` from ``rerunner.toml`` or ``pyproject.toml``.

    Walks upward from ``start`` (defaults to cwd). In each directory, ``rerunner.toml``
    (``[sanitizer]`` or ``[tool.rerunner.sanitizer]``) takes precedence over
    ``pyproject.toml`` (``[tool.rerunner.sanitizer]``). Raises ``ValueError`` with a
    helpful message if the config or any regex pattern is invalid.
    """
    current = Path(start) if start is not None else Path.cwd()
    if current.is_file():
        current = current.parent
    current = current.resolve()

    for directory in (current, *current.parents):
        for filename, allow_top_level in (("rerunner.toml", True), ("pyproject.toml", False)):
            candidate = directory / filename
            if candidate.is_file():
                patterns = _load_sanitizer_patterns_from_file(
                    candidate, allow_top_level=allow_top_level
                )
                if patterns is not None:
                    return list(patterns)
    return []
