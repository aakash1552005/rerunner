"""OpenTelemetry (OTel) trace and metrics exporter for Rerunner cassettes.

Allows exporting recorded agent execution steps into standardized OpenTelemetry
OTLP-compliant trace structures and metrics for Datadog, Jaeger, Grafana Tempo, Dynatrace,
and Prometheus.
"""

from __future__ import annotations

import hashlib
import json
import os
from bisect import bisect_left
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from rerunner.cassette_ops import decode_usage_response, gemini_usage, model_from_endpoint
from rerunner.sanitizer import sanitize_string

if TYPE_CHECKING:
    import httpx
    from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse
    from rerunner.cassette import Cassette


def _detect_genai_system(url: str) -> str | None:
    """Identify the GenAI provider from a parsed URL hostname."""
    host = (urlparse(url).hostname or "").lower()
    if host == "api.anthropic.com" or host.endswith(".api.anthropic.com"):
        return "anthropic"
    if host == "api.openai.com" or host.endswith(".api.openai.com"):
        return "openai"
    if host == "googleapis.com" or host.endswith(".googleapis.com"):
        return "google_genai"
    if host == "api.groq.com":
        return "groq"
    if host == "openrouter.ai":
        return "openrouter"
    return None


def _generate_deterministic_id(seed: str, length: int) -> str:
    """Generate a deterministic hex ID from a seed string."""
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return digest[:length]


def _text(key: str, value: str) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": sanitize_string(value)}}


def _inference(
    request: RecordedRequest, response: RecordedResponse, provider: str
) -> list[dict[str, Any]]:
    """Only enrich known inference endpoints. Never infer usage from text length."""
    path = urlparse(request.url).path.rstrip("/")
    gemini_model = model_from_endpoint(request.url) if provider == "google_genai" else None
    if (
        not gemini_model
        and (provider, path)
        not in {
            ("openai", "/v1/responses"),
            ("openai", "/v1/chat/completions"),
            ("anthropic", "/v1/messages"),
            ("groq", "/openai/v1/chat/completions"),
            ("openrouter", "/api/v1/chat/completions"),
        }
    ) or request.method.upper() != "POST":
        return []
    attributes = [_text("gen_ai.provider.name", provider), _text("gen_ai.operation.name", "chat")]
    if provider == "openai":
        api = "responses" if path == "/v1/responses" else "chat_completions"
        attributes.append(_text("openai.api.type", api))
    try:
        model = json.loads(request.body).get("model")
    except (ValueError, AttributeError, RecursionError):
        model = None
    if gemini_model:
        model = gemini_model
    if isinstance(model, str) and model.strip():
        attributes.append(_text("gen_ai.request.model", model.strip()))
    if (
        response.is_base64
        or response.terminal_stream_fault
        or not 200 <= response.status_code < 300
    ):
        return attributes
    try:
        data = decode_usage_response(response.body)
    except (ValueError, RecursionError):
        return attributes
    if data.get("error") is not None:
        return attributes
    model = data.get("modelVersion" if gemini_model else "model")
    if isinstance(model, str) and model.strip():
        attributes.append(_text("gen_ai.response.model", model.strip()))
    if gemini_model:
        try:
            normalized = gemini_usage(data)
        except ValueError:
            return attributes
        if normalized is not None:
            for direction, field in (("input", "prompt"), ("output", "completion")):
                n = normalized[field]
                if n is not None:
                    attributes.append(
                        {"key": f"gen_ai.usage.{direction}_tokens", "value": {"intValue": str(n)}}
                    )
        return attributes
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return attributes

    # Pricing helpers intentionally default some missing counters to zero.
    # Here absence must survive, even when just one counter was reported.
    def count(*names: str) -> int | None:
        values = [usage[k] for k in names if k in usage]
        if not values:
            return None
        if any(type(n) is not int or not 0 <= n < 2**63 for n in values) or len(set(values)) != 1:
            raise ValueError("Invalid or conflicting usage")
        return int(values[0])

    try:
        incoming = count("input_tokens", "prompt_tokens")
        outgoing = count("output_tokens", "completion_tokens")
        total = count("total_tokens")
        if incoming is not None and provider == "anthropic":
            # Anthropic reports cache usage separately. OpenAI includes it in the total.
            incoming += (count("cache_creation_input_tokens") or 0) + (
                count("cache_read_input_tokens") or 0
            )
            if incoming >= 2**63:
                return attributes
        if total is not None:
            known = (incoming or 0) + (outgoing or 0)
            if known > total or (None not in (incoming, outgoing) and known != total):
                return attributes
    except ValueError:
        return attributes
    for direction, n in (("input", incoming), ("output", outgoing)):
        if n is not None:
            attributes.append(
                {"key": f"gen_ai.usage.{direction}_tokens", "value": {"intValue": str(n)}}
            )
    return attributes


def _tool_error(entry: CassetteEntry) -> bool:
    result = entry.side_effect_result
    return entry.side_effect_exception is not None or (
        isinstance(result, dict)
        and (result.get("isError") is True or result.get("is_error") is True)
    )


def _tool_name(entry: CassetteEntry) -> str | None:
    name = entry.side_effect_name
    # LlamaIndex stores a per-call matching fingerprint, not a public tool name.
    if not name or not name.strip() or name.startswith("llamaindex:hmac-v1:"):
        return None
    return sanitize_string(name)


def _tool_attrs(entry: CassetteEntry) -> list[dict[str, Any]]:
    name = _tool_name(entry)
    attributes = [_text("gen_ai.tool.name", name)] if name else []
    if _tool_error(entry):
        attributes.append(_text("error.type", "_OTHER"))
    return attributes


# OpenTelemetry GenAI execute_tool duration boundaries, expressed in milliseconds.
_BOUNDS_MS = (10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000)


def export_tool_metrics(cassette: Cassette, service_name: str = "rerunner-agent") -> dict[str, Any]:
    """Build OTLP delta histograms from recorded calls with measured durations."""
    groups: dict[tuple[str, bool], list[CassetteEntry]] = {}
    for entry in cassette.entries:
        if (
            entry.entry_type in ("tool", "side_effect")
            and entry.tool_duration_ns is not None
            and (name := _tool_name(entry))
        ):
            groups.setdefault((name, _tool_error(entry)), []).append(entry)
    if not groups:
        return {"resourceMetrics": []}
    points = []
    for entries in groups.values():
        durations = [e.tool_duration_ns for e in entries if e.tool_duration_ns is not None]
        buckets = [0] * (len(_BOUNDS_MS) + 1)
        for ns in durations:
            buckets[bisect_left(_BOUNDS_MS, ns / 1_000_000)] += 1
        starts = [int(e.timestamp * 1_000_000_000) for e in entries]
        points.append(
            {
                "attributes": _tool_attrs(entries[0]),
                "startTimeUnixNano": str(min(starts)),
                "timeUnixNano": str(max(t + d for t, d in zip(starts, durations, strict=True))),
                "count": str(len(durations)),
                "sum": sum(durations) / 1_000_000_000,
                "explicitBounds": [ms / 1000 for ms in _BOUNDS_MS],
                "bucketCounts": [str(n) for n in buckets],
            }
        )
    metric = {
        "name": "gen_ai.execute_tool.duration",
        "unit": "s",
        "histogram": {"aggregationTemporality": 1, "dataPoints": points},
    }
    return {
        "resourceMetrics": [
            {
                "resource": {"attributes": [_text("service.name", service_name)]},
                "scopeMetrics": [{"scope": {"name": "rerunner.tracer"}, "metrics": [metric]}],
            }
        ]
    }


def send_otlp(
    cassette: Cassette, *, client: httpx.Client, service_name: str = "rerunner-agent"
) -> None:
    """Explicit post-session OTLP/HTTP JSON export to a caller-configured base URL.

    No automatic retries. A failed metrics request does not undo an accepted trace.
    """
    from rerunner.side_effects import get_active_cassette

    if get_active_cassette() is not None or os.getenv("RERUNNER_MODE", "").lower() == "replay":
        raise RuntimeError("OTLP export requires an offline cassette outside a session")
    traces = export_to_otlp(cassette, service_name=service_name)
    # Local files retain endpoint paths. Exclude them from network export.
    for span in traces["resourceSpans"][0]["scopeSpans"][0]["spans"]:
        if span["kind"] == 3:
            values = {a["key"]: a["value"] for a in span["attributes"]}
            operation = values.get("gen_ai.operation.name", {}).get("stringValue", "HTTP")
            model = values.get("gen_ai.request.model", {}).get("stringValue", "")
            span["name"] = f"{operation} {model}".strip()
            span["attributes"] = [a for a in span["attributes"] if a["key"] != "http.url"]
    metrics = export_tool_metrics(cassette, service_name=service_name)
    for signal, payload in (("traces", traces), ("metrics", metrics)):
        if signal == "metrics" and not metrics["resourceMetrics"]:
            continue
        response = client.post(f"/v1/{signal}", json=payload, follow_redirects=False)
        response.raise_for_status()
        ack = response.json() if response.status_code == 200 else None
        if not isinstance(ack, dict) or ack.get("partialSuccess"):
            raise RuntimeError(f"OTLP {signal} export was not fully acknowledged")


def export_to_otlp(
    cassette: Cassette,
    service_name: str = "rerunner-agent",
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Convert a loaded Rerunner Cassette into an OpenTelemetry OTLP JSON dictionary.

    Args:
        cassette: The loaded Cassette instance.
        service_name: Name of the service to report in OTel resource attributes.
        trace_id: Optional 32-character hex trace ID. If omitted, derived from cassette metadata.

    Returns:
        A dictionary compliant with the OpenTelemetry OTLP/HTTP trace payload specification.
    """
    from rerunner._version import __version__

    agent_id = cassette.metadata.agent_id or "default-agent"
    base_time_ns = int(cassette.metadata.created_at * 1_000_000_000)

    # 32-character hex string for OpenTelemetry traceId
    if not trace_id:
        seed = f"{agent_id}:{cassette.metadata.created_at}:{cassette.path.name}"
        trace_id = _generate_deterministic_id(seed, 32)
    else:
        trace_id = trace_id.lower().replace("-", "")[:32].zfill(32)

    root_span_id = _generate_deterministic_id(f"{trace_id}:root", 16)

    spans: list[dict[str, Any]] = []

    # 1. Root span representing the entire agent session
    first = last = base_time_ns
    root_span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": root_span_id,
        "parentSpanId": "",
        "name": f"agent.session:{sanitize_string(agent_id)}",
        "kind": 1,  # SPAN_KIND_INTERNAL
        "startTimeUnixNano": str(base_time_ns),
        "endTimeUnixNano": str(base_time_ns),
        "attributes": [
            {
                "key": "rerunner.format_version",
                "value": {"stringValue": cassette.metadata.format_version},
            },
            {"key": "rerunner.total_steps", "value": {"intValue": str(len(cassette.entries))}},
            {
                "key": "rerunner.hash_algorithm",
                "value": {"stringValue": cassette.metadata.hash_algorithm},
            },
        ],
        "status": {"code": 1},  # STATUS_CODE_OK
    }
    spans.append(root_span)

    # 2. Child spans for each step in the cassette
    for entry in cassette.entries:
        current_time_ns = int(entry.timestamp * 1_000_000_000)
        tool = entry.entry_type in ("tool", "side_effect")
        duration = entry.tool_duration_ns if tool else None
        end_time_ns = current_time_ns + (duration or 0)
        first = min(first, current_time_ns)
        last = max(last, end_time_ns)
        failed = (
            _tool_error(entry)
            if tool
            else bool(entry.response and entry.response.status_code >= 400)
        )
        step_span_id = _generate_deterministic_id(f"{trace_id}:step:{entry.step}", 16)

        span_attributes: list[dict[str, Any]] = [
            _text("rerunner.timing", "unknown" if duration is None else "observed"),
            {"key": "rerunner.step", "value": {"intValue": str(entry.step)}},
            {"key": "rerunner.entry_type", "value": {"stringValue": entry.entry_type}},
        ]
        if entry.entry_hash:
            span_attributes.append(
                {"key": "rerunner.entry_hash", "value": {"stringValue": entry.entry_hash}}
            )

        span_name: str
        if entry.entry_type == "http" and entry.request and entry.response:
            parsed = urlparse(entry.request.url)
            url = sanitize_string(f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path}")
            span_name = f"{entry.request.method} {url}"
            span_attributes.extend(
                [
                    {"key": "http.method", "value": {"stringValue": entry.request.method}},
                    {"key": "http.url", "value": {"stringValue": url}},
                    {
                        "key": "http.status_code",
                        "value": {"intValue": str(entry.response.status_code)},
                    },
                ]
            )
            # Detect model provider
            genai_system = _detect_genai_system(entry.request.url)
            if genai_system is not None:
                span_attributes.append(
                    {"key": "gen_ai.system", "value": {"stringValue": genai_system}}
                )
                span_attributes.extend(_inference(entry.request, entry.response, genai_system))
        elif tool:
            tool_name = _tool_name(entry) or "unknown_tool"
            span_name = (
                f"tool.execution:{tool_name}"
                if entry.entry_type == "side_effect"
                else f"execute_tool {tool_name}"
            )
            span_attributes.append(_text("gen_ai.operation.name", "execute_tool"))
            span_attributes.extend(_tool_attrs(entry))
        else:
            span_name = f"agent.step:{entry.step}"

        spans.append(
            {
                "traceId": trace_id,
                "spanId": step_span_id,
                "parentSpanId": root_span_id,
                "name": span_name,
                "kind": 3 if entry.entry_type == "http" else 1,  # SPAN_KIND_CLIENT or INTERNAL
                "startTimeUnixNano": str(current_time_ns),
                "endTimeUnixNano": str(end_time_ns),
                "attributes": span_attributes,
                "status": {"code": 2 if failed else 1},
            }
        )

    root_span["startTimeUnixNano"] = str(first)
    root_span["endTimeUnixNano"] = str(last)
    root_span["attributes"].append(_text("rerunner.timing", "envelope"))

    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _text("service.name", service_name),
                        {"key": "telemetry.sdk.name", "value": {"stringValue": "rerunner"}},
                        {"key": "telemetry.sdk.version", "value": {"stringValue": __version__}},
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {
                            "name": "rerunner.tracer",
                            "version": __version__,
                        },
                        "spans": spans,
                    }
                ],
            }
        ]
    }


def compute_cassette_metrics(cassette: Cassette) -> dict[str, Any]:
    """Compute OpenTelemetry-compliant metrics summary from cassette entries."""
    http_count = 0
    side_effect_count = 0
    status_distribution: dict[int, int] = {}
    provider_distribution: dict[str, int] = {}

    for entry in cassette.entries:
        if entry.entry_type == "http":
            http_count += 1
            if entry.response:
                status = entry.response.status_code
                status_distribution[status] = status_distribution.get(status, 0) + 1
            if entry.request:
                url = entry.request.url
                if "anthropic" in url:
                    provider_distribution["anthropic"] = (
                        provider_distribution.get("anthropic", 0) + 1
                    )
                elif "openai" in url:
                    provider_distribution["openai"] = provider_distribution.get("openai", 0) + 1
                elif "googleapis" in url:
                    provider_distribution["google"] = provider_distribution.get("google", 0) + 1
                else:
                    provider_distribution["other"] = provider_distribution.get("other", 0) + 1
        elif entry.entry_type in ("side_effect", "tool"):
            side_effect_count += 1

    return {
        "total_steps": len(cassette.entries),
        "http_requests_total": http_count,
        "side_effects_total": side_effect_count,
        "http_status_distribution": status_distribution,
        "model_provider_distribution": provider_distribution,
    }


def export_cassette_to_otel_file(
    cassette_path: Path | str,
    output_path: Path | str,
    service_name: str = "rerunner-agent",
    include_metrics: bool = False,
) -> None:
    """Load a cassette and export its contents to an OpenTelemetry JSON file."""
    from rerunner.cassette import Cassette

    cassette = Cassette.load(cassette_path, verify_integrity=False)
    payload = export_to_otlp(cassette, service_name=service_name)
    if include_metrics:
        payload["metrics"] = compute_cassette_metrics(cassette)

    with Path(output_path).open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
