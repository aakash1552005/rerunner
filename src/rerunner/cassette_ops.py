"""UI-agnostic cassette inspection, verification, diffing, scrubbing, and fork helpers."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from rerunner.cassette import Cassette
from rerunner.integrity import compute_entry_hash, verify_cassette_integrity
from rerunner.models import CassetteEntry
from rerunner.sanitizer import (
    Pseudonymizer,
    find_sensitive_leaks,
    sanitize_chunks,
    sanitize_headers,
    sanitize_payload,
    sanitize_string,
    sanitize_url,
)

CASSETTE_EXTENSIONS = (".jsonl", ".json", ".jsonl.zst", ".cassette.zst", ".zst", ".jsonl.gz", ".gz")
DEFAULT_COST_PER_M_TOKENS_USD = 10.0
DEFAULT_LIVE_CALL_LATENCY_SECONDS = 1.8

# Blended (input_usd_per_1M, output_usd_per_1M) reference rates for common LLM models
MODEL_PRICING_PER_1M_USD: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4.1": (2.00, 8.00),
    "o3-mini": (1.10, 4.40),
    "o1": (15.00, 60.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-3-7-sonnet": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-3-opus": (15.00, 75.00),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "command-a": (2.50, 10.00),
    "command-r-plus": (2.50, 10.00),
    "command-r": (0.15, 0.60),
}
DEFAULT_INPUT_OUTPUT_PRICING_USD = (2.50, 10.00)


def model_from_endpoint(url: str) -> str | None:
    """Recognize model IDs only in known public inference endpoint shapes."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return None
    if host == "generativelanguage.googleapis.com":
        match = re.fullmatch(
            r"/v1(?:beta)?/models/([A-Za-z0-9][A-Za-z0-9._-]{0,127}):(?:streamGenerateContent|generateContent)",
            parsed.path,
        )
    elif host and re.fullmatch(r"bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?", host):
        match = re.fullmatch(
            r"/model/([A-Za-z0-9][A-Za-z0-9._:-]{0,127})/(?:invoke|invoke-with-response-stream|converse|converse-stream)",
            parsed.path,
        )
    else:
        return None
    return match.group(1) if match else None


def gemini_usage(data: dict[str, Any]) -> dict[str, int | None] | None:
    """Normalize observed Gemini usage; cached content is a subset of prompt tokens."""
    if "usageMetadata" not in data:
        return None
    if "usage" in data or data.get("error") is not None:
        raise ValueError("Conflicting or failed Gemini usage")
    usage = data["usageMetadata"]
    if not isinstance(usage, dict):
        raise ValueError("Invalid Gemini usage")

    def count(name: str) -> int | None:
        if name not in usage:
            return None
        value = usage[name]
        if type(value) is not int or not 0 <= value < 2**63:
            raise ValueError("Invalid Gemini token count")
        return int(value)

    prompt = count("promptTokenCount")
    tool = count("toolUsePromptTokenCount")
    candidates = count("candidatesTokenCount")
    thoughts = count("thoughtsTokenCount")
    cached = count("cachedContentTokenCount")
    total = count("totalTokenCount")
    incoming = prompt + (tool or 0) if prompt is not None else None
    outgoing = candidates + (thoughts or 0) if candidates is not None else None
    known = (prompt or 0) + (tool or 0) + (candidates or 0) + (thoughts or 0)
    if cached is not None and (
        (prompt is not None and cached > prompt) or (total is not None and cached > total)
    ):
        raise ValueError("Invalid Gemini cache count")
    if known >= 2**63 or (
        total is not None
        and (known > total or (incoming is not None and outgoing is not None and known != total))
    ):
        raise ValueError("Inconsistent Gemini token total")
    return {
        "prompt": incoming,
        "completion": outgoing,
        "total": total,
        "cache_creation_input_tokens": None,
        "cache_read_input_tokens": cached,
        "reasoning": thoughts,
    }


def decode_usage_response(body: str) -> dict[str, Any]:
    """Decode JSON or a terminal SSE event with unambiguous usage.

    Responses API uses completed/incomplete events. Chat Completions needs
    one final usage chunk followed by [DONE]. Gemini requires every observed
    candidate to finish, with usage at or after that evidence. Never sum chunks.
    """
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        data = None
    else:
        if isinstance(data, dict):
            return data
        raise ValueError("Expected a JSON response object")

    terminal: dict[str, Any] | None = None
    chat_usage = False
    gemini = False
    non_gemini = False
    gemini_seen: set[int] = set()
    gemini_finished: set[int] = set()
    gemini_terminal: dict[str, Any] | None = None
    gemini_model: str | None = None
    gemini_counts: dict[str, int] = {}
    done = False
    event_name = ""
    lines: list[str] = []
    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith("event:"):
            event_name = line[6:].removeprefix(" ")
        elif line.startswith("data:"):
            lines.append(line[5:].removeprefix(" "))
        elif not line:
            if lines:
                raw = "\n".join(lines)
                if done:
                    raise ValueError("Unexpected event after [DONE]")
                if raw == "[DONE]":
                    if gemini:
                        raise ValueError("Unexpected Gemini sentinel")
                    done = True
                else:
                    event = json.loads(raw)
                    if not isinstance(event, dict):
                        raise ValueError("Invalid SSE event")
                    kind = event.get("type")
                    if event_name and event_name != kind:
                        raise ValueError("Conflicting SSE event type")
                    if event.get("error") is not None or kind in ("response.failed", "error"):
                        raise ValueError("Failed SSE response")
                    if any(key in event for key in ("modelVersion", "candidates", "usageMetadata")):
                        if non_gemini or "object" in event or "type" in event or "usage" in event:
                            raise ValueError("Mixed SSE formats")
                        gemini = True
                        if "modelVersion" in event:
                            model = event["modelVersion"]
                            if (
                                not isinstance(model, str)
                                or not model.strip()
                                or (gemini_model is not None and model != gemini_model)
                            ):
                                raise ValueError("Invalid or conflicting Gemini model")
                            gemini_model = model
                        if "candidates" in event:
                            candidates = event["candidates"]
                            if not isinstance(candidates, list):
                                raise ValueError("Invalid Gemini candidates")
                            frame_indexes: set[int] = set()
                            for candidate in candidates:
                                if not isinstance(candidate, dict):
                                    raise ValueError("Invalid Gemini candidate")
                                index = candidate.get("index", 0 if len(candidates) == 1 else None)
                                if (
                                    type(index) is not int
                                    or index < 0
                                    or index in frame_indexes
                                    or index in gemini_finished
                                ):
                                    raise ValueError("Invalid or repeated Gemini candidate")
                                frame_indexes.add(index)
                                gemini_seen.add(index)
                                if "finishReason" in candidate:
                                    reason = candidate["finishReason"]
                                    if not isinstance(reason, str) or not reason.strip():
                                        raise ValueError("Invalid Gemini finish reason")
                                    if reason == "FINISH_REASON_UNSPECIFIED":
                                        continue
                                    if reason not in {
                                        "STOP",
                                        "MAX_TOKENS",
                                        "SAFETY",
                                        "RECITATION",
                                        "LANGUAGE",
                                        "OTHER",
                                        "BLOCKLIST",
                                        "PROHIBITED_CONTENT",
                                        "SPII",
                                        "MALFORMED_FUNCTION_CALL",
                                        "IMAGE_SAFETY",
                                        "UNEXPECTED_TOOL_CALL",
                                        "TOO_MANY_TOOL_CALLS",
                                        "MISSING_THOUGHT_SIGNATURE",
                                        "IMAGE_PROHIBITED_CONTENT",
                                        "NO_IMAGE",
                                        "IMAGE_RECITATION",
                                    }:
                                        raise ValueError("Unknown Gemini finish reason")
                                    gemini_finished.add(index)
                            # Candidate evidence after prior terminal usage requires fresh usage.
                            if candidates:
                                gemini_terminal = None
                        if "usageMetadata" in event:
                            gemini_usage(event)
                            counts = {
                                key: event["usageMetadata"][key]
                                for key in (
                                    "promptTokenCount",
                                    "toolUsePromptTokenCount",
                                    "candidatesTokenCount",
                                    "thoughtsTokenCount",
                                    "cachedContentTokenCount",
                                    "totalTokenCount",
                                )
                                if key in event["usageMetadata"]
                            }
                            if any(
                                value < gemini_counts.get(key, 0) for key, value in counts.items()
                            ):
                                raise ValueError("Decreasing cumulative Gemini usage")
                            gemini_counts.update(counts)
                            if gemini_seen and gemini_seen == gemini_finished:
                                # A later terminal snapshot must not erase previously
                                # observed counters or invent a missing total.
                                if (
                                    "totalTokenCount" not in counts
                                    or not gemini_counts.keys() <= counts.keys()
                                ):
                                    raise ValueError("Incomplete cumulative Gemini usage")
                                gemini_terminal = {"usageMetadata": event["usageMetadata"]}
                    elif gemini:
                        raise ValueError("Unexpected Gemini SSE event")
                    elif kind in ("response.completed", "response.incomplete"):
                        non_gemini = True
                        response = event.get("response")
                        if not isinstance(response, dict) or terminal is not None:
                            raise ValueError("Invalid or ambiguous terminal response")
                        terminal = response
                    elif terminal is not None:
                        raise ValueError("Unexpected event after terminal response")
                    elif (
                        event.get("object") == "chat.completion.chunk"
                        and event.get("usage") is not None
                    ):
                        if not isinstance(event["usage"], dict):
                            raise ValueError("Invalid chat usage")
                        terminal = event
                        chat_usage = True
                        non_gemini = True
                    else:
                        non_gemini = True
            lines = []
            event_name = ""
    if gemini:
        if lines or gemini_terminal is None or gemini_seen != gemini_finished:
            raise ValueError("Missing complete Gemini terminal usage")
        if gemini_model is not None:
            gemini_terminal["modelVersion"] = gemini_model
        return gemini_terminal
    if lines or terminal is None or (chat_usage and not done):
        raise ValueError("Missing complete terminal SSE response")
    return terminal


def extract_model_from_bodies(
    req_body: str, resp_body: str, request_url: str = "", request_method: str = ""
) -> str | None:
    """Extract model identifier from recorded HTTP response or request JSON payloads."""
    for raw in (resp_body, req_body):
        if not raw:
            continue
        try:
            data = decode_usage_response(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            model = data.get("model") or data.get("modelVersion")
            if isinstance(model, str) and model.strip():
                return model.strip()
    return model_from_endpoint(request_url) if request_method.upper() == "POST" else None


def resolve_model_pricing(
    model: str | None,
    custom_pricing: dict[str, tuple[float, float]] | None = None,
) -> tuple[float, float]:
    """Return ``(input_usd_per_1M, output_usd_per_1M)`` for ``model`` with prefix matching.

    Prioritizes rates configured via ``custom_pricing`` (or ``[tool.rerunner.pricing]`` in pyproject.toml)
    before falling back to built-in reference rates.
    """
    if custom_pricing is None:
        try:
            from rerunner.config import config_pricing

            custom_pricing = config_pricing()
        except Exception:
            custom_pricing = {}

    if not model:
        return DEFAULT_INPUT_OUTPUT_PRICING_USD
    norm = model.lower().strip()

    # 1. Custom rates from pyproject.toml
    if custom_pricing:
        for prefix in sorted(custom_pricing.keys(), key=len, reverse=True):
            if norm == prefix or norm.startswith(f"{prefix}-") or norm.startswith(prefix):
                return custom_pricing[prefix]

    # 2. Built-in defaults
    for prefix in sorted(MODEL_PRICING_PER_1M_USD.keys(), key=len, reverse=True):
        if norm == prefix or norm.startswith(f"{prefix}-") or norm.startswith(prefix):
            return MODEL_PRICING_PER_1M_USD[prefix]
    return DEFAULT_INPUT_OUTPUT_PRICING_USD


def estimate_entry_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    model: str | None = None,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    custom_pricing: dict[str, tuple[float, float]] | None = None,
) -> float:
    """Calculate estimated API USD cost for a single recorded step, accounting for prompt caching."""
    in_rate, out_rate = resolve_model_pricing(model, custom_pricing=custom_pricing)
    if (
        prompt_tokens > 0
        or completion_tokens > 0
        or cache_creation_input_tokens > 0
        or cache_read_input_tokens > 0
    ):
        base_cost = (prompt_tokens / 1_000_000.0) * in_rate
        completion_cost = (completion_tokens / 1_000_000.0) * out_rate
        cache_write_cost = (cache_creation_input_tokens / 1_000_000.0) * (in_rate * 1.25)
        cache_read_cost = (cache_read_input_tokens / 1_000_000.0) * (in_rate * 0.10)
        return base_cost + completion_cost + cache_write_cost + cache_read_cost
    blended_rate = (in_rate + out_rate) / 2.0
    return (max(0, total_tokens) / 1_000_000.0) * blended_rate


def extract_detailed_tokens_from_body(body_str: str) -> dict[str, int]:
    """Extract prompt, completion, total, and prompt-caching token counts from JSON or terminal Responses API SSE."""
    result = {
        "prompt": 0,
        "completion": 0,
        "total": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "reasoning": 0,
    }
    if not body_str:
        return result
    try:
        data = decode_usage_response(body_str)
        if isinstance(data, dict):
            if data.get("error") is not None:
                return result
            normalized = gemini_usage(data)
            if normalized is not None:
                return {key: value if value is not None else 0 for key, value in normalized.items()}
            usage = data.get("usage")
            if isinstance(usage, dict):
                prompt = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
                comp = usage.get("completion_tokens") or usage.get("output_tokens") or 0
                cache_creation = (
                    usage.get("cache_creation_input_tokens")
                    or usage.get("cache_creation_tokens")
                    or 0
                )
                cache_read = (
                    usage.get("cache_read_input_tokens") or usage.get("cache_read_tokens") or 0
                )
                reasoning = 0
                details = usage.get("completion_tokens_details", usage.get("output_tokens_details"))
                if isinstance(details, dict):
                    reasoning = details.get("reasoning_tokens") or 0
                total = usage.get("total_tokens")
                if total is None or not isinstance(total, int):
                    total = int(prompt) + int(comp) + int(cache_creation) + int(cache_read)
                result["prompt"] = int(prompt) if isinstance(prompt, (int, float)) else 0
                result["completion"] = int(comp) if isinstance(comp, (int, float)) else 0
                result["cache_creation_input_tokens"] = (
                    int(cache_creation) if isinstance(cache_creation, (int, float)) else 0
                )
                result["cache_read_input_tokens"] = (
                    int(cache_read) if isinstance(cache_read, (int, float)) else 0
                )
                result["reasoning"] = int(reasoning) if isinstance(reasoning, (int, float)) else 0
                result["total"] = int(total)
    except (json.JSONDecodeError, TypeError, ValueError, KeyError, OverflowError, RecursionError):
        pass
    return result


def recorded_http_metrics(entry: CassetteEntry) -> tuple[str, dict[str, int], float]:
    """Extract recorded call usage and estimated cost consistently for reporting."""
    response = entry.response
    request = entry.request
    body = response.body if response is not None else ""
    model = (
        extract_model_from_bodies(
            request.body if request else "",
            body,
            request.url if request else "",
            request.method if request else "",
        )
        or "unknown"
    )
    usage = extract_detailed_tokens_from_body(
        body
        if response
        and not response.is_base64
        and not response.terminal_stream_fault
        and 200 <= response.status_code < 300
        else ""
    )
    prompt = usage["prompt"]
    # Gemini cache hits are already included in promptTokenCount. The inherited
    # estimate accepts separately billed cache counts; remove the subset first.
    try:
        gemini = gemini_usage(decode_usage_response(body))
    except (ValueError, TypeError, RecursionError):
        gemini = None
    if gemini is not None:
        prompt = max(0, prompt - usage["cache_read_input_tokens"])
    cost = estimate_entry_cost_usd(
        prompt,
        usage["completion"],
        usage["total"],
        model=model,
        cache_creation_input_tokens=usage["cache_creation_input_tokens"],
        cache_read_input_tokens=usage["cache_read_input_tokens"],
    )
    return model, usage, cost


def estimated_http_latency_seconds(entry: CassetteEntry) -> float:
    """Use observed positive chunk delay sum, otherwise the shared HTTP estimate."""
    delays = entry.response.chunk_delays_ms if entry.response else []
    measured = sum(delays)
    return measured / 1000 if measured > 0 else DEFAULT_LIVE_CALL_LATENCY_SECONDS


def extract_tokens_from_body(body_str: str) -> int | None:
    """Return total tokens reported in ``body_str`` or ``None`` if unavailable."""
    tokens = extract_detailed_tokens_from_body(body_str)["total"]
    return tokens if tokens > 0 else None


def extract_entry_info(entry: CassetteEntry) -> dict[str, Any]:
    """Build a compact summary dictionary for a single cassette entry."""
    step = entry.step
    if entry.entry_type == "http" and entry.request and entry.response:
        entry_type = "HTTP"
        target = f"{entry.request.method} {entry.request.url}"
        status = str(entry.response.status_code)
        streaming = "Yes" if entry.response.is_streaming else "No"
        tokens = extract_tokens_from_body(entry.response.body)
        latency = (
            f"{sum(entry.response.chunk_delays_ms):.1f}ms"
            if entry.response.chunk_delays_ms and sum(entry.response.chunk_delays_ms) > 0
            else "-"
        )
    elif entry.entry_type in ("side_effect", "tool"):
        entry_type = "Tool"
        target = f"{entry.side_effect_name or 'tool'}(...)"
        status = "Error" if entry.side_effect_exception else "OK"
        streaming = "-"
        tokens = None
        latency = "-"
    else:
        entry_type = "Unknown"
        target = "Unknown payload"
        status = "-"
        streaming = "-"
        tokens = None
        latency = "-"

    return {
        "step": step,
        "type": entry_type,
        "target": target,
        "status": status,
        "streaming": streaming,
        "tokens": tokens,
        "latency": latency,
        "entry": entry,
    }


def scan_entry_leaks(entry: CassetteEntry, *, include_url_and_chunks: bool = True) -> list[str]:
    """Return deduplicated sensitive-data leak descriptions found in ``entry``."""
    leaks: list[str] = []
    if entry.entry_type == "http" and entry.request and entry.response:
        if include_url_and_chunks:
            leaks.extend(find_sensitive_leaks(entry.request.url))
        leaks.extend(find_sensitive_leaks(entry.request.headers))
        leaks.extend(find_sensitive_leaks(entry.request.body))
        leaks.extend(find_sensitive_leaks(entry.response.headers))
        leaks.extend(find_sensitive_leaks(entry.response.body))
        if include_url_and_chunks and entry.response.chunks:
            leaks.extend(find_sensitive_leaks(entry.response.chunks))
    elif entry.entry_type in ("side_effect", "tool"):
        if entry.side_effect_args:
            leaks.extend(find_sensitive_leaks(entry.side_effect_args))
        if entry.side_effect_kwargs:
            leaks.extend(find_sensitive_leaks(entry.side_effect_kwargs))
        if entry.side_effect_result:
            leaks.extend(find_sensitive_leaks(entry.side_effect_result))
        if include_url_and_chunks and entry.side_effect_exception:
            leaks.extend(find_sensitive_leaks(entry.side_effect_exception))
    return list(dict.fromkeys(leaks))


def scan_cassette_leaks(cassette: Cassette, *, include_url_and_chunks: bool = True) -> list[str]:
    """Scan all entries in ``cassette`` for unredacted API keys or PII."""
    leaks: list[str] = []
    for entry in cassette.entries:
        leaks.extend(scan_entry_leaks(entry, include_url_and_chunks=include_url_and_chunks))
    return list(dict.fromkeys(leaks))


def verify_cassette_report(
    cassette_path: Path | str,
    *,
    strict_security: bool = True,
) -> dict[str, Any]:
    """Verify hash chaining, scan for leaked secrets/PII, and compute savings."""
    cassette = Cassette.load(cassette_path, verify_integrity=False)
    is_valid, integrity_error = verify_cassette_integrity(cassette.entries)
    leaks = scan_cassette_leaks(cassette, include_url_and_chunks=True)

    total_chars = 0
    http_steps = 0
    side_effect_steps = 0
    for entry in cassette.entries:
        if entry.entry_type == "http" and entry.request and entry.response:
            http_steps += 1
            total_chars += len(entry.request.body) + len(entry.response.body)
        elif entry.entry_type in ("side_effect", "tool"):
            side_effect_steps += 1

    est_tokens = max(0, total_chars // 4)
    est_dollars_saved = (est_tokens / 1_000_000) * DEFAULT_COST_PER_M_TOKENS_USD
    est_duration_saved = http_steps * DEFAULT_LIVE_CALL_LATENCY_SECONDS
    security_passed = len(leaks) == 0

    return {
        "cassette": str(cassette_path),
        "integrity_valid": is_valid,
        "integrity_error": integrity_error,
        "security_passed": security_passed,
        "strict_security": strict_security,
        "valid": is_valid and (security_passed or not strict_security),
        "leaks": leaks,
        "total_steps": len(cassette.entries),
        "http_steps": http_steps,
        "side_effect_steps": side_effect_steps,
        "estimated_tokens_saved": est_tokens,
        "estimated_cost_saved_usd": round(est_dollars_saved, 4),
        "estimated_time_saved_seconds": round(est_duration_saved, 2),
    }


def _truncate_preview(text: str, max_chars: int = 1200) -> dict[str, Any]:
    """Return bounded text with truncation metadata for token-efficient agent inspection."""
    if len(text) <= max_chars:
        return {"text": text, "truncated": False, "total_chars": len(text)}
    return {
        "text": text[:max_chars],
        "truncated": True,
        "total_chars": len(text),
    }


def inspect_cassette_summary(
    cassette_path: Path | str,
    *,
    limit: int = 20,
    offset: int = 0,
    entry_type: str | None = None,
) -> dict[str, Any]:
    """Return bounded step summaries and cassette metadata without full payload bloat."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if offset < 0:
        raise ValueError("offset must be >= 0")

    cassette = Cassette.load(cassette_path, verify_integrity=False)
    filtered: list[CassetteEntry] = cassette.entries
    if entry_type:
        norm = entry_type.strip().lower()
        if norm in ("tool", "side_effect"):
            filtered = [e for e in filtered if e.entry_type in ("tool", "side_effect")]
        else:
            filtered = [e for e in filtered if e.entry_type.lower() == norm]

    sliced = filtered[offset : offset + limit]
    steps = []
    for entry in sliced:
        info = extract_entry_info(entry)
        steps.append(
            {
                "step": info["step"],
                "entry_type": entry.entry_type,
                "type_label": info["type"],
                "target": info["target"],
                "status": info["status"],
                "streaming": info["streaming"] == "Yes",
                "tokens": info["tokens"],
                "latency": info["latency"],
            }
        )

    return {
        "cassette": str(cassette_path),
        "metadata": cassette.metadata.model_dump(),
        "total_entries": len(cassette.entries),
        "filtered_entries": len(filtered),
        "offset": offset,
        "limit": limit,
        "has_more": offset + limit < len(filtered),
        "steps": steps,
    }


def read_cassette_step_detail(
    cassette_path: Path | str,
    step: int,
    *,
    max_body_chars: int = 4000,
) -> dict[str, Any]:
    """Return detailed request/response or tool payload for a single recorded step."""
    cassette = Cassette.load(cassette_path, verify_integrity=False)
    match = next((entry for entry in cassette.entries if entry.step == step), None)
    if match is None:
        available = [entry.step for entry in cassette.entries[:25]]
        raise ValueError(f"Step {step} not found in cassette. Available sample steps: {available}")

    result: dict[str, Any] = {
        "cassette": str(cassette_path),
        "step": match.step,
        "entry_type": match.entry_type,
        "timestamp": match.timestamp,
        "entry_hash": match.entry_hash,
        "prev_hash": match.prev_hash,
    }
    if match.entry_type == "http" and match.request and match.response:
        result["request"] = {
            "method": match.request.method,
            "url": match.request.url,
            "request_key": match.request.request_key,
            "headers": match.request.headers,
            "body": _truncate_preview(match.request.body, max_chars=max_body_chars),
        }
        result["response"] = {
            "status_code": match.response.status_code,
            "http_version": match.response.http_version,
            "is_streaming": match.response.is_streaming,
            "chunk_count": len(match.response.chunks),
            "headers": match.response.headers,
            "tokens": extract_detailed_tokens_from_body(match.response.body),
            "body": _truncate_preview(match.response.body, max_chars=max_body_chars),
        }
    else:
        result["side_effect"] = {
            "name": match.side_effect_name,
            "args": match.side_effect_args,
            "kwargs": match.side_effect_kwargs,
            "result": match.side_effect_result,
            "exception": match.side_effect_exception,
        }
    return result


def diff_cassettes_report(cassette_a: Path | str, cassette_b: Path | str) -> dict[str, Any]:
    """Compare two cassettes step-by-step and return structured drift telemetry."""
    c1 = Cassette.load(cassette_a, verify_integrity=False)
    c2 = Cassette.load(cassette_b, verify_integrity=False)

    max_len = max(len(c1.entries), len(c2.entries))
    has_drift = False
    tokens_a = 0
    tokens_b = 0
    added_steps = 0
    removed_steps = 0
    prompt_diffs = 0
    status_diffs = 0
    steps_diff: list[dict[str, Any]] = []

    for i in range(max_len):
        e1 = c1.entries[i] if i < len(c1.entries) else None
        e2 = c2.entries[i] if i < len(c2.entries) else None

        info1 = extract_entry_info(e1) if e1 else None
        info2 = extract_entry_info(e2) if e2 else None

        if info1 and info1["tokens"]:
            tokens_a += info1["tokens"]
        if info2 and info2["tokens"]:
            tokens_b += info2["tokens"]

        step_type = info1["type"] if info1 else (info2["type"] if info2 else "Unknown")
        step_drift = False
        drift_reasons: list[str] = []

        if e1 is None:
            has_drift = True
            step_drift = True
            added_steps += 1
            drift_reasons.append("Added in B")
        elif e2 is None:
            has_drift = True
            step_drift = True
            removed_steps += 1
            drift_reasons.append("Removed from B")
        else:
            if info1 and info2 and info1["type"] != info2["type"]:
                has_drift = True
                step_drift = True
                drift_reasons.append("Type mismatch")
            elif info1 and info2 and info1["target"] != info2["target"]:
                has_drift = True
                step_drift = True
                drift_reasons.append("Target modified")
            elif info1 and info2 and info1["status"] != info2["status"]:
                has_drift = True
                step_drift = True
                status_diffs += 1
                drift_reasons.append(f"Status ({info1['status']} != {info2['status']})")

            if e1.entry_type == "http" and e2.entry_type == "http":
                if e1.request and e2.request and e1.request.body != e2.request.body:
                    has_drift = True
                    step_drift = True
                    prompt_diffs += 1
                    drift_reasons.append("Prompt modified")
            elif e1.entry_type in ("side_effect", "tool") and e2.entry_type in (
                "side_effect",
                "tool",
            ):
                if (
                    e1.side_effect_args != e2.side_effect_args
                    or e1.side_effect_kwargs != e2.side_effect_kwargs
                ):
                    has_drift = step_drift = True
                    prompt_diffs += 1
                    drift_reasons.append("Tool args modified")
                if (
                    json.dumps(e1.side_effect_result, sort_keys=True)
                    != json.dumps(e2.side_effect_result, sort_keys=True)
                    or e1.side_effect_exception != e2.side_effect_exception
                ):
                    has_drift = step_drift = True
                    drift_reasons.append("Tool output modified")

        steps_diff.append(
            {
                "index": i + 1,
                "type": step_type,
                "a_target": info1["target"] if info1 else None,
                "a_status": info1["status"] if info1 else None,
                "b_target": info2["target"] if info2 else None,
                "b_status": info2["status"] if info2 else None,
                "drift": step_drift,
                "reasons": drift_reasons,
            }
        )

    return {
        "cassette_a": str(cassette_a),
        "cassette_b": str(cassette_b),
        "steps_a": len(c1.entries),
        "steps_b": len(c2.entries),
        "tokens_a": tokens_a,
        "tokens_b": tokens_b,
        "token_delta": tokens_b - tokens_a,
        "added_steps": added_steps,
        "removed_steps": removed_steps,
        "prompt_diffs": prompt_diffs,
        "status_diffs": status_diffs,
        "has_drift": has_drift,
        "steps": steps_diff,
    }


def _sanitize_json_or_text(raw_body: str, *, pseudonymizer: Pseudonymizer | None = None) -> str:
    """Scrub structured JSON payloads when valid JSON, otherwise sanitize plain text."""
    try:
        body_json = json.loads(raw_body)
        return json.dumps(
            sanitize_payload(body_json, pseudonymizer=pseudonymizer), separators=(",", ":")
        )
    except Exception:
        return sanitize_string(raw_body, pseudonymizer=pseudonymizer)


def scrub_cassette_file(
    cassette_path: Path | str,
    *,
    output_path: Path | str | None = None,
    dry_run: bool = False,
    pseudonymize: bool = False,
    seed: str | None = None,
) -> dict[str, Any]:
    """Scrub secrets and PII, optionally preserving supported PII formats."""
    if seed is not None and not pseudonymize:
        raise ValueError("seed requires pseudonymize=True")
    pseudonymizer = Pseudonymizer(seed, email_domain="example.org") if pseudonymize else None
    cassette = Cassette.load(cassette_path, verify_integrity=False)
    initial_leaks = scan_cassette_leaks(cassette, include_url_and_chunks=True)

    scrubbed_count = 0
    expected_prev = "GENESIS"

    for entry in cassette.entries:
        if entry.entry_type == "http" and entry.request and entry.response:
            entry.request.url = sanitize_url(entry.request.url, pseudonymizer=pseudonymizer)
            entry.request.headers = sanitize_headers(
                entry.request.headers, pseudonymizer=pseudonymizer
            )
            entry.request.body = _sanitize_json_or_text(
                entry.request.body, pseudonymizer=pseudonymizer
            )

            entry.response.headers = sanitize_headers(
                entry.response.headers, pseudonymizer=pseudonymizer
            )
            entry.response.body = _sanitize_json_or_text(
                entry.response.body, pseudonymizer=pseudonymizer
            )

            if entry.response.chunks:
                entry.response.chunks = sanitize_chunks(
                    entry.response.chunks, pseudonymizer=pseudonymizer
                )
            scrubbed_count += 1
        elif entry.entry_type in ("side_effect", "tool"):
            if entry.side_effect_args:
                entry.side_effect_args = sanitize_payload(
                    entry.side_effect_args, pseudonymizer=pseudonymizer
                )
            if entry.side_effect_kwargs:
                entry.side_effect_kwargs = sanitize_payload(
                    entry.side_effect_kwargs, pseudonymizer=pseudonymizer
                )
            if entry.side_effect_result:
                entry.side_effect_result = sanitize_payload(
                    entry.side_effect_result, pseudonymizer=pseudonymizer
                )
            if entry.side_effect_exception:
                entry.side_effect_exception = sanitize_string(
                    entry.side_effect_exception, pseudonymizer=pseudonymizer
                )
            scrubbed_count += 1

        entry.prev_hash = expected_prev
        entry.entry_hash = compute_entry_hash(entry, expected_prev)
        expected_prev = entry.entry_hash

    cassette._last_hash = expected_prev
    target = output_path if output_path is not None else cassette_path

    if not dry_run:
        cassette.save(target)

    return {
        "cassette": str(cassette_path),
        "target": str(target),
        "dry_run": dry_run,
        "total_steps": len(cassette.entries),
        "scrubbed_steps": scrubbed_count,
        "initial_leaks": initial_leaks,
        "remaining_leaks": scan_cassette_leaks(cassette, include_url_and_chunks=True),
        "new_head_hash": expected_prev,
    }


def _default_fork_destination(cassette_path: Path | str, step: int) -> str:
    """Derive a non-destructive forked cassette filename next to ``cassette_path``."""
    raw = str(cassette_path)
    for ext in CASSETTE_EXTENSIONS:
        if raw.endswith(ext):
            stem = raw[: -len(ext)]
            return f"{stem}.fork_step_{step}{ext}"
    return f"{raw}.fork_step_{step}.jsonl"


def fork_cassette_at_step(
    cassette_path: Path | str,
    step: int,
    *,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Create a forked cassette truncated after ``step`` ready for deterministic fork-replay."""
    if step < 0:
        raise ValueError("step must be >= 0")

    cassette = Cassette.load(cassette_path, verify_integrity=False)
    original_steps = len(cassette.entries)
    cassette.truncate_after_step(step)
    retained_steps = len(cassette.entries)

    destination = (
        output_path if output_path is not None else _default_fork_destination(cassette_path, step)
    )
    cassette.save(destination)

    dest_str = str(destination)
    return {
        "source_cassette": str(cassette_path),
        "forked_cassette": dest_str,
        "fork_step": step,
        "original_steps": original_steps,
        "retained_steps": retained_steps,
        "truncated_steps": max(0, original_steps - retained_steps),
        "next_step": retained_steps + 1,
        "python_snippet": (f'with rerunner.fork("{dest_str}", step={step}):\n    run_agent()'),
    }


def _is_cassette_filename(name: str) -> bool:
    lower = name.lower()
    return any(lower.endswith(ext) for ext in CASSETTE_EXTENSIONS)


def estimate_savings_summary(target_path: Path | str = "tests/cassettes") -> dict[str, Any]:
    """Estimate token, USD cost, and CI latency savings for a cassette file or directory."""
    target = Path(target_path)
    if not target.exists():
        raise FileNotFoundError(f"Target path does not exist: {target_path}")

    files: list[Path]
    if target.is_file():
        files = [target]
    else:
        files = []
        for root, _, filenames in os.walk(target):
            for fname in sorted(filenames):
                if _is_cassette_filename(fname):
                    files.append(Path(root) / fname)

    total_steps = 0
    total_http = 0
    total_side_effects = 0
    total_tokens = 0
    total_cost = 0.0
    total_time = 0.0
    per_file: list[dict[str, Any]] = []
    warnings: list[str] = []

    for fpath in files:
        try:
            report = verify_cassette_report(fpath, strict_security=False)
        except Exception as exc:
            warnings.append(f"{fpath}: {exc}")
            continue
        total_steps += report["total_steps"]
        total_http += report["http_steps"]
        total_side_effects += report["side_effect_steps"]
        total_tokens += report["estimated_tokens_saved"]
        total_cost += report["estimated_cost_saved_usd"]
        total_time += report["estimated_time_saved_seconds"]
        if len(per_file) < 25:
            per_file.append(
                {
                    "cassette": str(fpath),
                    "total_steps": report["total_steps"],
                    "http_steps": report["http_steps"],
                    "estimated_tokens_saved": report["estimated_tokens_saved"],
                    "estimated_cost_saved_usd": report["estimated_cost_saved_usd"],
                    "integrity_valid": report["integrity_valid"],
                }
            )

    return {
        "target_path": str(target_path),
        "cassettes_analyzed": len(files) - len(warnings),
        "total_steps": total_steps,
        "http_steps": total_http,
        "side_effect_steps": total_side_effects,
        "estimated_tokens_saved": total_tokens,
        "estimated_cost_saved_usd": round(total_cost, 4),
        "estimated_time_saved_seconds": round(total_time, 2),
        "cassettes": per_file,
        "warnings": warnings,
    }


def scaffold_pytest_regression_code(
    cassette_path: Path | str,
    *,
    test_name: str = "test_agent_regression",
    mode: str = "replay",
) -> dict[str, Any]:
    """Generate a clean pytest regression test snippet for a recorded cassette."""
    clean_name = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in test_name).strip("_")
    if not clean_name:
        clean_name = "test_agent_regression"
    if not clean_name.startswith("test_"):
        clean_name = f"test_{clean_name}"

    cassette_str = str(cassette_path).replace("\\", "/")
    cassette = Cassette.load(cassette_path, verify_integrity=False)

    code = (
        "import rerunner\n\n\n"
        f"def {clean_name}() -> None:\n"
        '    """Deterministic regression test generated from recorded cassette."""\n'
        f'    with rerunner.replay("{cassette_str}"):\n'
        "        # Replace the body below with your agent entry point call\n"
        '        raise NotImplementedError("Invoke your agent workflow here")\n'
    )
    if mode != "replay":
        code = (
            "import rerunner\n\n\n"
            f"def {clean_name}() -> None:\n"
            '    """Deterministic session test generated from recorded cassette."""\n'
            f'    with rerunner.Session("{cassette_str}", mode="{mode}"):\n'
            "        # Replace the body below with your agent entry point call\n"
            '        raise NotImplementedError("Invoke your agent workflow here")\n'
        )

    return {
        "cassette": cassette_str,
        "test_name": clean_name,
        "recorded_steps": len(cassette.entries),
        "mode": mode,
        "pytest_code": code,
        "run_command": f"pytest -k {clean_name}",
    }


def _entry_dedup_key(entry: CassetteEntry) -> str:
    if entry.entry_type == "http" and entry.request:
        return f"http:{entry.request.method}:{entry.request.url}:{entry.request.request_key}"
    return (
        f"tool:{entry.entry_type}:{entry.side_effect_name}:"
        f"{json.dumps(entry.side_effect_args, sort_keys=True, default=str)}:"
        f"{json.dumps(entry.side_effect_kwargs, sort_keys=True, default=str)}"
    )


def verify_sources(input_paths: Sequence[Path | str]) -> None:
    """Verify SHA-256/HMAC integrity of every input shard, raising on the first failure."""
    for src in input_paths:
        try:
            Cassette.load(src, verify_integrity=True)
        except Exception as exc:
            raise ValueError(
                f"Integrity verification failed for input shard '{src}': {exc}"
            ) from exc


def merge_cassettes(
    input_paths: Sequence[Path | str],
    output_path: Path | str,
    *,
    deduplicate: bool = False,
    verify_all: bool = False,
) -> dict[str, Any]:
    """Merge multiple cassettes into one re-numbered, SHA-256 re-signed cassette."""
    if not input_paths:
        raise ValueError("At least one input cassette path is required.")

    if verify_all:
        verify_sources(input_paths)

    merged = Cassette(output_path)
    seen_keys: set[str] = set()
    deduplicated_removed = 0
    expected_prev = "GENESIS"
    step_num = 0

    for src in input_paths:
        loaded = Cassette.load(src, verify_integrity=False)
        for entry in loaded.entries:
            if deduplicate:
                key = _entry_dedup_key(entry)
                if key in seen_keys:
                    deduplicated_removed += 1
                    continue
                seen_keys.add(key)

            step_num += 1
            copied = entry.model_copy(deep=True)
            copied.step = step_num
            copied.prev_hash = expected_prev
            copied.entry_hash = compute_entry_hash(copied, expected_prev)
            expected_prev = copied.entry_hash
            merged.entries.append(copied)

    merged._last_hash = expected_prev
    merged._step_counter = step_num
    merged.save(output_path)

    return {
        "output_path": str(output_path),
        "input_cassettes": len(input_paths),
        "merged_steps": step_num,
        "deduplicated_removed": deduplicated_removed,
        "head_hash": expected_prev,
    }


def _save_resigned_entries(entries: list[CassetteEntry], output_path: Path | str) -> str:
    """Re-number, re-sign SHA-256 chain, and save entries into a cassette file."""
    out = Cassette(output_path)
    expected_prev = "GENESIS"
    for step_num, entry in enumerate(entries, start=1):
        copied = entry.model_copy(deep=True)
        copied.step = step_num
        copied.prev_hash = expected_prev
        copied.entry_hash = compute_entry_hash(copied, expected_prev)
        expected_prev = copied.entry_hash
        out.entries.append(copied)
    out._last_hash = expected_prev
    out._step_counter = len(out.entries)
    out.save(output_path)
    return expected_prev


def filter_cassette(
    input_path: Path | str,
    output_path: Path | str,
    *,
    model: str | None = None,
    status_code: int | None = None,
    entry_type: str | None = None,
) -> dict[str, Any]:
    """Filter entries by HTTP model identifier, status code, or entry type and re-sign."""
    loaded = Cassette.load(input_path, verify_integrity=False)
    matched: list[CassetteEntry] = []
    for entry in loaded.entries:
        if entry_type is not None and entry.entry_type.lower() != entry_type.strip().lower():
            continue
        if status_code is not None and (
            not entry.response or entry.response.status_code != status_code
        ):
            continue
        if model:
            if entry.entry_type != "http" or entry.request is None:
                continue
            # Match model identifiers, not arbitrary prompt text. Some providers
            # (e.g. Gemini) encode the requested model in the endpoint URL.
            candidates = (
                entry.request.url,
                extract_model_from_bodies(entry.request.body, ""),
                extract_model_from_bodies("", entry.response.body if entry.response else ""),
            )
            if not any(
                candidate and model.lower() in candidate.lower() for candidate in candidates
            ):
                continue
        matched.append(entry)

    head_hash = _save_resigned_entries(matched, output_path)
    return {
        "output_path": str(output_path),
        "input_steps": len(loaded.entries),
        "matched_steps": len(matched),
        "head_hash": head_hash,
    }


def split_cassette(
    input_path: Path | str,
    output_dir: Path | str,
    *,
    chunk_size: int = 50,
    prefix: str = "part",
) -> dict[str, Any]:
    """Split a large cassette into fixed-size, SHA-256 re-signed shard cassettes."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    loaded = Cassette.load(input_path, verify_integrity=False)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    output_files: list[str] = []
    if not loaded.entries:
        return {"output_files": output_files, "total_steps": 0, "chunks": 0}

    for idx, start in enumerate(range(0, len(loaded.entries), chunk_size), start=1):
        chunk = loaded.entries[start : start + chunk_size]
        part_path = out_dir / f"{prefix}_{idx:03d}.jsonl"
        _save_resigned_entries(chunk, part_path)
        output_files.append(str(part_path))

    return {
        "output_files": output_files,
        "total_steps": len(loaded.entries),
        "chunks": len(output_files),
    }
