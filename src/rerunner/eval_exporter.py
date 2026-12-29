"""Dataset and benchmark evaluation exporter for Rerunner cassettes.

Extracts recorded agent conversations and transforms them into standard
LLM fine-tuning and evaluation formats:
- OpenAI ChatCompletion JSONL (`messages`: `[{role, content}, ...]`)
- ShareGPT JSONL (`conversations`: `[{from, value}, ...]`)
- Hugging Face Dataset (optional ``datasets`` package)
- HuggingFace Alpaca JSONL (`instruction`, `input`, `output`)
- Promptfoo external test-suite YAML (`vars`, `assert`, `metadata`)
- DeepEval `LLMTestCase` JSON fixtures (`input`, `expected_output`, `expected_tools`, `additional_metadata`)
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from rerunner.cassette import Cassette
from rerunner.cassette_ops import extract_detailed_tokens_from_body
from rerunner.models import CassetteEntry

if TYPE_CHECKING:
    from datasets import Dataset

EvalFormatType = Literal["openai", "sharegpt", "huggingface", "promptfoo", "deepeval"]


@dataclass(frozen=True)
class _ExtractedToolCall:
    """Normalized tool call recorded in a chat turn or assistant response."""

    name: str
    arguments: dict[str, Any] | None = None
    raw_arguments: Any = None
    call_id: str | None = None

    def to_deepeval_tool(self) -> dict[str, Any]:
        """Serialize as keyword arguments for ``deepeval.test_case.ToolCall``."""
        tool: dict[str, Any] = {"name": self.name}
        if self.arguments is not None:
            tool["input_parameters"] = self.arguments
        return tool

    def to_metadata_dict(self) -> dict[str, Any]:
        """Serialize full recorded call details for metadata and history messages."""
        item: dict[str, Any] = {}
        if self.call_id is not None:
            item["id"] = self.call_id
        item["name"] = self.name
        if self.arguments is not None:
            item["arguments"] = self.arguments
        elif self.raw_arguments is not None:
            item["raw_arguments"] = self.raw_arguments
        return item

    def to_assertion_dict(self) -> dict[str, Any]:
        """Serialize deterministic call name and arguments for tool-only assertions."""
        if self.arguments is not None:
            return {"name": self.name, "arguments": self.arguments}
        if self.raw_arguments is not None:
            return {"name": self.name, "arguments": self.raw_arguments}
        return {"name": self.name}


@dataclass(frozen=True)
class _ExtractedInteraction:
    """Structured chat/agent interaction extracted from a recorded HTTP entry."""

    step: int
    provider: str
    model: str | None
    system_prompt: str | None
    messages: list[dict[str, Any]]
    input_text: str
    expected_output: str | None
    tool_calls: list[_ExtractedToolCall]


def _parse_tool_arguments(raw: Any) -> tuple[dict[str, Any] | None, Any]:
    """Parse tool arguments into a JSON object dict or preserve raw non-dict/malformed input."""
    if raw is None:
        return None, None
    if isinstance(raw, dict):
        return raw, None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}, None
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return None, raw
        if isinstance(parsed, dict):
            return parsed, None
        return None, raw
    return None, raw


def _stringify_tool_content(content: Any) -> str:
    """Normalize tool result content into a string without losing structured data."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts = [
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        if text_parts:
            return "\n".join(text_parts)
    if isinstance(content, (dict, list)):
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def _extract_text_from_blocks(blocks: list[Any], *, joiner: str = "\n") -> str | None:
    """Extract concatenated text from a list of content block dicts."""
    text_parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type is not None and block_type not in ("text", "input_text", "output_text"):
            continue
        text = block.get("text")
        if isinstance(text, str):
            text_parts.append(text)
    if not text_parts:
        return None
    return joiner.join(text_parts)


def _extract_openai_tool_calls(msg: dict[str, Any]) -> list[_ExtractedToolCall]:
    """Extract normalized tool calls from an OpenAI assistant message dict."""
    extracted: list[_ExtractedToolCall] = []

    raw_tool_calls = msg.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        for tc in raw_tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function")
            if not isinstance(fn, dict):
                continue
            name = fn.get("name")
            if not isinstance(name, str) or not name:
                continue
            call_id = tc.get("id")
            parsed_args, raw_args = _parse_tool_arguments(fn.get("arguments"))
            extracted.append(
                _ExtractedToolCall(
                    name=name,
                    arguments=parsed_args,
                    raw_arguments=raw_args,
                    call_id=call_id if isinstance(call_id, str) and call_id else None,
                )
            )

    raw_fn_call = msg.get("function_call")
    if isinstance(raw_fn_call, dict):
        name = raw_fn_call.get("name")
        if isinstance(name, str) and name:
            parsed_args, raw_args = _parse_tool_arguments(raw_fn_call.get("arguments"))
            extracted.append(
                _ExtractedToolCall(
                    name=name,
                    arguments=parsed_args,
                    raw_arguments=raw_args,
                )
            )

    return extracted


def _extract_gemini_function_call(part: dict[str, Any]) -> _ExtractedToolCall | None:
    """Extract a Gemini ``functionCall`` / ``function_call`` part if present."""
    fn_call = part.get("functionCall")
    if not isinstance(fn_call, dict):
        fn_call = part.get("function_call")
    if not isinstance(fn_call, dict):
        return None
    name = fn_call.get("name")
    if not isinstance(name, str) or not name:
        return None
    parsed_args, raw_args = _parse_tool_arguments(fn_call.get("args"))
    call_id = fn_call.get("id")
    return _ExtractedToolCall(
        name=name,
        arguments=parsed_args,
        raw_arguments=raw_args,
        call_id=call_id if isinstance(call_id, str) and call_id else None,
    )


def _extract_request_details(
    req_data: dict[str, Any],
) -> tuple[str, str | None, list[dict[str, Any]], str | None]:
    """Extract provider hint, system prompt, normalized messages, and model from a request JSON."""
    provider_hint = "unknown"
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []

    raw_model = req_data.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

    # Anthropic top-level `system` string or list of text blocks
    if "system" in req_data:
        raw_system = req_data["system"]
        sys_text: str | None = None
        if isinstance(raw_system, str) and raw_system:
            sys_text = raw_system
        elif isinstance(raw_system, list):
            sys_text = _extract_text_from_blocks(raw_system, joiner="\n")
        if sys_text:
            provider_hint = "anthropic"
            system_parts.append(sys_text)
            messages.append({"role": "system", "content": sys_text})

    # Gemini top-level `systemInstruction` / `system_instruction`
    raw_sys_inst = req_data.get("systemInstruction")
    if raw_sys_inst is None:
        raw_sys_inst = req_data.get("system_instruction")
    if raw_sys_inst is not None:
        gemini_sys: str | None = None
        if isinstance(raw_sys_inst, str) and raw_sys_inst:
            gemini_sys = raw_sys_inst
        elif isinstance(raw_sys_inst, dict) and isinstance(raw_sys_inst.get("parts"), list):
            gemini_sys = _extract_text_from_blocks(raw_sys_inst["parts"], joiner="\n")
        if gemini_sys:
            provider_hint = "gemini"
            system_parts.append(gemini_sys)
            messages.append({"role": "system", "content": gemini_sys})

    # OpenAI / Anthropic `messages`
    if "messages" in req_data and isinstance(req_data["messages"], list):
        if provider_hint == "unknown":
            provider_hint = "openai"
        for msg in req_data["messages"]:
            if not isinstance(msg, dict):
                continue
            raw_role = msg.get("role", "user")
            role = raw_role if isinstance(raw_role, str) and raw_role else "user"
            content = msg.get("content")

            if isinstance(content, list) and role not in ("tool", "function"):
                text_parts: list[str] = []
                tool_use_calls = _extract_openai_tool_calls(msg)
                tool_results: list[dict[str, Any]] = []

                for block in content:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    if block_type == "tool_use":
                        name = block.get("name")
                        if isinstance(name, str) and name:
                            provider_hint = "anthropic"
                            call_id = block.get("id")
                            parsed_args, raw_args = _parse_tool_arguments(block.get("input"))
                            tool_use_calls.append(
                                _ExtractedToolCall(
                                    name=name,
                                    arguments=parsed_args,
                                    raw_arguments=raw_args,
                                    call_id=call_id
                                    if isinstance(call_id, str) and call_id
                                    else None,
                                )
                            )
                    elif block_type == "tool_result":
                        provider_hint = "anthropic"
                        tool_res_msg: dict[str, Any] = {
                            "role": "tool",
                            "content": _stringify_tool_content(block.get("content")),
                        }
                        tool_use_id = block.get("tool_use_id")
                        if isinstance(tool_use_id, str) and tool_use_id:
                            tool_res_msg["tool_call_id"] = tool_use_id
                        if block.get("is_error") is True:
                            tool_res_msg["is_error"] = True
                        tool_results.append(tool_res_msg)
                    elif block_type in (None, "text", "input_text", "output_text"):
                        text = block.get("text")
                        if isinstance(text, str):
                            text_parts.append(text)

                messages.extend(tool_results)
                joined_text = "\n".join(text_parts) if text_parts else None
                if role == "assistant" and tool_use_calls:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": joined_text,
                            "tool_calls": [tc.to_metadata_dict() for tc in tool_use_calls],
                        }
                    )
                elif joined_text is not None:
                    if role in ("system", "developer") and joined_text:
                        system_parts.append(joined_text)
                    messages.append({"role": role, "content": joined_text})
                elif not tool_results:
                    messages.append({"role": role, "content": ""})
                continue

            msg_tool_calls = _extract_openai_tool_calls(msg)
            if role in ("tool", "function"):
                tool_msg: dict[str, Any] = {
                    "role": "tool",
                    "content": _stringify_tool_content(content),
                }
                tool_call_id = msg.get("tool_call_id")
                if isinstance(tool_call_id, str) and tool_call_id:
                    tool_msg["tool_call_id"] = tool_call_id
                tool_name = msg.get("name")
                if isinstance(tool_name, str) and tool_name:
                    tool_msg["name"] = tool_name
                messages.append(tool_msg)
            elif role == "assistant" and msg_tool_calls:
                asst_content = (
                    content
                    if isinstance(content, str)
                    else (None if content is None else str(content))
                )
                messages.append(
                    {
                        "role": "assistant",
                        "content": asst_content,
                        "tool_calls": [tc.to_metadata_dict() for tc in msg_tool_calls],
                    }
                )
            else:
                text_content = (
                    content
                    if isinstance(content, str)
                    else ("" if content is None else str(content))
                )
                if role in ("system", "developer") and text_content:
                    system_parts.append(text_content)
                messages.append({"role": role, "content": text_content})

    # Google Gemini / GenAI `contents`
    elif "contents" in req_data and isinstance(req_data["contents"], list):
        provider_hint = "gemini"
        for item in req_data["contents"]:
            if not isinstance(item, dict):
                continue
            raw_role = item.get("role", "user")
            parts = item.get("parts")
            if not isinstance(parts, list):
                continue

            text_parts = []
            fn_calls: list[_ExtractedToolCall] = []
            fn_responses: list[dict[str, Any]] = []

            for part in parts:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                fn_call = _extract_gemini_function_call(part)
                if fn_call is not None:
                    fn_calls.append(fn_call)
                fn_resp = part.get("functionResponse")
                if not isinstance(fn_resp, dict):
                    fn_resp = part.get("function_response")
                if isinstance(fn_resp, dict):
                    resp_msg: dict[str, Any] = {
                        "role": "tool",
                        "content": _stringify_tool_content(fn_resp.get("response")),
                    }
                    response_id = fn_resp.get("id")
                    if isinstance(response_id, str) and response_id:
                        resp_msg["tool_call_id"] = response_id
                    fn_name = fn_resp.get("name")
                    if isinstance(fn_name, str) and fn_name:
                        resp_msg["name"] = fn_name
                    fn_responses.append(resp_msg)

            messages.extend(fn_responses)
            joined = "\n".join(text_parts) if text_parts else None
            if raw_role == "model":
                if fn_calls:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": joined,
                            "tool_calls": [tc.to_metadata_dict() for tc in fn_calls],
                        }
                    )
                elif joined is not None:
                    messages.append({"role": "assistant", "content": joined})
            else:
                if joined is not None:
                    messages.append({"role": "user", "content": joined})
                elif fn_calls:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [tc.to_metadata_dict() for tc in fn_calls],
                        }
                    )

    # Legacy single-prompt completion format
    elif "prompt" in req_data and isinstance(req_data["prompt"], str):
        messages.append({"role": "user", "content": req_data["prompt"]})

    system_prompt = "\n\n".join(system_parts) if system_parts else None
    return provider_hint, system_prompt, messages, model


def _extract_response_details(
    resp_data: dict[str, Any],
) -> tuple[str, str | None, list[_ExtractedToolCall], str | None, bool]:
    """Extract provider, expected text output, tool calls, model, and recognition flag."""
    raw_model = resp_data.get("model") or resp_data.get("modelVersion")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

    # OpenAI Chat Completions format
    if "choices" in resp_data and isinstance(resp_data["choices"], list):
        if not resp_data["choices"] or not isinstance(resp_data["choices"][0], dict):
            return "openai", None, [], model, False
        msg = resp_data["choices"][0].get("message")
        if not isinstance(msg, dict):
            return "openai", None, [], model, False
        raw_content = msg.get("content")
        expected_output: str | None
        if isinstance(raw_content, str):
            expected_output = raw_content
        elif isinstance(raw_content, list):
            expected_output = _extract_text_from_blocks(raw_content, joiner="")
        else:
            expected_output = None
        tool_calls = _extract_openai_tool_calls(msg)
        return "openai", expected_output, tool_calls, model, True

    # Anthropic Messages format
    if "content" in resp_data and isinstance(resp_data["content"], list):
        text_blocks: list[str] = []
        tool_calls = []
        for block in resp_data["content"]:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text" and isinstance(block.get("text"), str):
                text_blocks.append(block["text"])
            elif block_type == "tool_use":
                name = block.get("name")
                if isinstance(name, str) and name:
                    call_id = block.get("id")
                    parsed_args, raw_args = _parse_tool_arguments(block.get("input"))
                    tool_calls.append(
                        _ExtractedToolCall(
                            name=name,
                            arguments=parsed_args,
                            raw_arguments=raw_args,
                            call_id=call_id if isinstance(call_id, str) and call_id else None,
                        )
                    )
        expected_output = "".join(text_blocks) if text_blocks else None
        return "anthropic", expected_output, tool_calls, model, True

    # Google Gemini / GenAI format
    if "candidates" in resp_data and isinstance(resp_data["candidates"], list):
        if not resp_data["candidates"] or not isinstance(resp_data["candidates"][0], dict):
            return "gemini", None, [], model, False
        content_obj = resp_data["candidates"][0].get("content")
        if not isinstance(content_obj, dict):
            return "gemini", None, [], model, False
        parts = content_obj.get("parts")
        if not isinstance(parts, list):
            return "gemini", None, [], model, False
        text_parts: list[str] = []
        tool_calls = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                text_parts.append(part["text"])
            fn_call = _extract_gemini_function_call(part)
            if fn_call is not None:
                tool_calls.append(fn_call)
        expected_output = "".join(text_parts) if text_parts else None
        return "gemini", expected_output, tool_calls, model, True

    return "unknown", None, [], model, False


def _extract_interaction(entry: CassetteEntry) -> _ExtractedInteraction | None:
    """Extract a structured chat/agent interaction from a cassette entry, or None if non-chat."""
    if entry.entry_type != "http" or not entry.request or not entry.response:
        return None
    if entry.response.status_code >= 400:
        return None

    try:
        req_data = json.loads(entry.request.body)
        resp_data = json.loads(entry.response.body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None

    if not isinstance(req_data, dict) or not isinstance(resp_data, dict):
        return None

    req_provider, system_prompt, messages, req_model = _extract_request_details(req_data)
    if not messages:
        return None

    resp_provider, expected_output, tool_calls, resp_model, recognized = _extract_response_details(
        resp_data
    )
    if not recognized:
        return None
    if expected_output is None and not tool_calls:
        return None

    input_text = ""
    for msg in reversed(messages):
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            input_text = msg["content"]
            break

    provider = resp_provider if resp_provider != "unknown" else req_provider
    model = resp_model or req_model

    return _ExtractedInteraction(
        step=entry.step,
        provider=provider,
        model=model,
        system_prompt=system_prompt,
        messages=messages,
        input_text=input_text,
        expected_output=expected_output,
        tool_calls=tool_calls,
    )


def _load_cassette(cassette_path: Path | str | Cassette) -> tuple[Cassette, str]:
    """Load a cassette from path or return an already-loaded Cassette with its source label."""
    if isinstance(cassette_path, Cassette):
        return cassette_path, str(cassette_path.path)
    return Cassette.load(cassette_path, verify_integrity=False), str(cassette_path)


def _dump_yaml_flow(data: Any) -> str:
    """Serialize data as readable YAML 1.2 JSON flow style without external YAML dependencies."""
    text = json.dumps(data, indent=2, ensure_ascii=False)
    # Escape Unicode line-break controls that YAML 1.1 parsers normalize inside double-quoted strings.
    text = (
        text.replace("\u0085", "\\u0085").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    )
    return text + "\n"


def _build_promptfoo_case(interaction: _ExtractedInteraction) -> dict[str, Any]:
    """Convert one extracted interaction into a Promptfoo external test-case object."""
    vars_dict: dict[str, Any] = {"input": interaction.input_text}
    if interaction.system_prompt is not None:
        vars_dict["system"] = interaction.system_prompt
    vars_dict["messages"] = interaction.messages

    assertions: list[dict[str, Any]] = []
    if interaction.expected_output is not None and (
        interaction.expected_output != "" or not interaction.tool_calls
    ):
        assertions.append({"type": "equals", "value": interaction.expected_output})
    elif interaction.tool_calls:
        assertions.append(
            {
                "type": "equals",
                "value": json.dumps(
                    [tc.to_assertion_dict() for tc in interaction.tool_calls],
                    ensure_ascii=False,
                ),
            }
        )

    metadata: dict[str, Any] = {
        "step": interaction.step,
        "provider": interaction.provider,
    }
    if interaction.model is not None:
        metadata["model"] = interaction.model
    if interaction.system_prompt is not None:
        metadata["system_prompt"] = interaction.system_prompt
    if interaction.expected_output is None:
        metadata["expected_output"] = None
    if interaction.tool_calls:
        metadata["tool_calls"] = [tc.to_metadata_dict() for tc in interaction.tool_calls]

    description = (
        f"Step {interaction.step} ({interaction.model})"
        if interaction.model is not None
        else f"Step {interaction.step}"
    )

    return {
        "description": description,
        "vars": vars_dict,
        "assert": assertions,
        "metadata": metadata,
    }


def _build_deepeval_case(interaction: _ExtractedInteraction) -> dict[str, Any]:
    """Convert one extracted interaction into DeepEval ``LLMTestCase`` keyword arguments."""
    metadata: dict[str, Any] = {
        "step": interaction.step,
        "provider": interaction.provider,
        "messages": interaction.messages,
    }
    if interaction.model is not None:
        metadata["model"] = interaction.model
    if interaction.system_prompt is not None:
        metadata["system_prompt"] = interaction.system_prompt
    if interaction.tool_calls:
        metadata["tool_calls"] = [tc.to_metadata_dict() for tc in interaction.tool_calls]

    case: dict[str, Any] = {
        "input": interaction.input_text,
        "expected_output": interaction.expected_output,
    }
    if interaction.tool_calls:
        case["expected_tools"] = [tc.to_deepeval_tool() for tc in interaction.tool_calls]
    case["additional_metadata"] = metadata
    return case


def _hf_tool(call: dict[str, Any]) -> dict[str, Any]:
    # Different tools may give the same argument incompatible Arrow types.
    args = call.get("arguments", call.get("raw_arguments"))
    if args is not None and not isinstance(args, str):
        args = json.dumps(args, ensure_ascii=False, sort_keys=True)
    return {"id": call.get("id"), "name": call["name"], "arguments": args}


def export_to_hf_dataset(
    cassettes: Iterable[Path | str | Cassette] | Path | str | Cassette,
    output_path: Path | str | None = None,
) -> Dataset:
    """Build a local Hugging Face Dataset from cassette paths or loaded cassettes.

    Each recognized chat turn yields one row. ``messages`` contains the input history,
    ``system_prompt`` the extracted instructions, and ``tools_called`` the reply's calls
    with arguments stored as text. ``final_output`` is null for tool-only replies.
    ``tokens_used`` is zero when usage is unavailable.

    Install ``datasets`` to use this exporter. Pass ``output_path`` to save an Arrow
    dataset locally and reopen it with ``datasets.load_from_disk(output_path)``.
    """
    try:
        from datasets import Dataset, Features, Value
    except ImportError as exc:
        raise ImportError(
            "Hugging Face export requires 'datasets'. Run: pip install datasets"
        ) from exc

    text = Value("string")
    tool = {"id": text, "name": text, "arguments": text}
    message = {
        "role": text,
        "content": text,
        "name": text,
        "tool_call_id": text,
        "is_error": Value("bool"),
        "tool_calls": [tool],
    }
    features = Features(
        {
            "messages": [message],
            "system_prompt": text,
            "tools_called": [tool],
            "final_output": text,
            "tokens_used": Value("int64"),
        }
    )
    columns: dict[str, list[Any]] = {name: [] for name in features}
    sources = [cassettes] if isinstance(cassettes, (Path, str, Cassette)) else cassettes
    for source in sources:
        cassette, _ = _load_cassette(source)
        for entry in cassette.entries:
            turn = _extract_interaction(entry)
            if turn is None or entry.response is None:
                continue
            columns["messages"].append(
                [
                    {**msg, "tool_calls": [_hf_tool(tc) for tc in msg.get("tool_calls", [])]}
                    for msg in turn.messages
                ]
            )
            columns["system_prompt"].append(turn.system_prompt)
            columns["tools_called"].append(
                [_hf_tool(tc.to_metadata_dict()) for tc in turn.tool_calls]
            )
            columns["final_output"].append(turn.expected_output)
            usage = extract_detailed_tokens_from_body(entry.response.body)
            columns["tokens_used"].append(usage["total"])

    dataset = Dataset.from_dict(columns, features=features)
    if output_path is not None:
        dataset.save_to_disk(str(output_path))
    return dataset


def export_promptfoo(
    cassette_path: Path | str | Cassette,
    output_path: Path | str,
) -> dict[str, Any]:
    """Export recorded chat and tool interactions into a Promptfoo YAML tests file.

    Args:
        cassette_path: Source cassette path (``.jsonl``, ``.zst``, ``.gz``) or loaded ``Cassette``.
        output_path: Destination YAML file path suitable for ``tests: <file>`` in Promptfoo.

    Returns:
        Summary dict containing format, exported record count, source, and destination.
    """
    cassette, source_label = _load_cassette(cassette_path)
    test_cases = [
        _build_promptfoo_case(interaction)
        for entry in cassette.entries
        if (interaction := _extract_interaction(entry)) is not None
    ]

    target_file = Path(output_path)
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(_dump_yaml_flow(test_cases), encoding="utf-8")

    return {
        "format": "promptfoo",
        "exported_records": len(test_cases),
        "source": source_label,
        "destination": str(target_file),
    }


def export_deepeval(
    cassette_path: Path | str | Cassette,
    output_path: Path | str,
) -> dict[str, Any]:
    """Export recorded chat and tool interactions into DeepEval ``LLMTestCase`` JSON fixtures.

    Each item in the emitted JSON array is a dictionary of ``LLMTestCase`` keyword arguments
    with recorded outputs stored as expectations (``expected_output``, ``expected_tools``)
    rather than fabricated model outputs.

    Args:
        cassette_path: Source cassette path (``.jsonl``, ``.zst``, ``.gz``) or loaded ``Cassette``.
        output_path: Destination JSON file path.

    Returns:
        Summary dict containing format, exported record count, source, and destination.
    """
    cassette, source_label = _load_cassette(cassette_path)
    test_cases = [
        _build_deepeval_case(interaction)
        for entry in cassette.entries
        if (interaction := _extract_interaction(entry)) is not None
    ]

    target_file = Path(output_path)
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(
        json.dumps(test_cases, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    return {
        "format": "deepeval",
        "exported_records": len(test_cases),
        "source": source_label,
        "destination": str(target_file),
    }


def _extract_messages_from_entry(entry: CassetteEntry) -> tuple[list[dict[str, str]], str | None]:
    """Extract input message history and assistant output from a recorded HTTP cassette entry."""
    if entry.entry_type != "http" or not entry.request or not entry.response:
        return [], None

    messages: list[dict[str, str]] = []
    assistant_output: str | None = None

    # 1. Parse Request Body
    try:
        req_data = json.loads(entry.request.body)
        if isinstance(req_data, dict):
            # OpenAI / Anthropic / Standard chat format
            if "messages" in req_data and isinstance(req_data["messages"], list):
                for msg in req_data["messages"]:
                    role = msg.get("role", "user")
                    content = msg.get("content", "")
                    if isinstance(content, list):
                        # Multi-modal / block contents: extract text parts
                        text_parts = [
                            p.get("text", "")
                            for p in content
                            if isinstance(p, dict) and "text" in p
                        ]
                        content = " ".join(text_parts) if text_parts else str(content)
                    messages.append({"role": role, "content": str(content)})
            elif "contents" in req_data and isinstance(req_data["contents"], list):
                # Google Gemini / GenAI format
                for item in req_data["contents"]:
                    role = "assistant" if item.get("role") == "model" else "user"
                    parts = item.get("parts", [])
                    text = " ".join(
                        p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p
                    )
                    messages.append({"role": role, "content": text})
            elif "prompt" in req_data and isinstance(req_data["prompt"], str):
                messages.append({"role": "user", "content": req_data["prompt"]})
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):  # nosec B110
        # If not JSON, ignore request body
        pass

    # 2. Parse Response Body
    try:
        resp_data = json.loads(entry.response.body)
        if isinstance(resp_data, dict):
            # OpenAI format
            if (
                "choices" in resp_data
                and isinstance(resp_data["choices"], list)
                and resp_data["choices"]
            ):
                choice = resp_data["choices"][0]
                if isinstance(choice, dict):
                    msg = choice.get("message", {})
                    if isinstance(msg, dict):
                        assistant_output = msg.get("content")
            # Anthropic Claude format
            elif "content" in resp_data and isinstance(resp_data["content"], list):
                text_blocks = [
                    block.get("text", "")
                    for block in resp_data["content"]
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                if text_blocks:
                    assistant_output = "".join(text_blocks)
            # Google Gemini format
            elif "candidates" in resp_data and isinstance(resp_data["candidates"], list):
                candidate = resp_data["candidates"][0]
                content_obj = candidate.get("content", {})
                parts = content_obj.get("parts", [])
                assistant_output = "".join(
                    p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p
                )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):  # nosec B110
        # If not JSON or raw string
        pass

    return messages, assistant_output


def export_cassette_to_eval_format(
    cassette_path: Path | str,
    output_path: Path | str,
    format_type: EvalFormatType = "openai",
) -> dict[str, Any]:
    """Convert recorded cassette conversations into standard dataset formats.

    Args:
        cassette_path: Source cassette path (.jsonl, .zst, .gz)
        output_path: Destination file path (.jsonl, .yaml, or .json)
        format_type: One of 'openai', 'sharegpt', 'huggingface', 'promptfoo', or 'deepeval'

    Returns:
        Summary dict containing counts and export metadata.
    """
    if format_type == "promptfoo":
        return export_promptfoo(cassette_path, output_path)
    if format_type == "deepeval":
        return export_deepeval(cassette_path, output_path)
    if format_type not in ("openai", "sharegpt", "huggingface"):
        raise ValueError(f"Unsupported eval export format: {format_type!r}")

    cassette = Cassette.load(cassette_path, verify_integrity=False)
    output_records: list[dict[str, Any]] = []

    for entry in cassette.entries:
        input_messages, assistant_output = _extract_messages_from_entry(entry)
        if not input_messages or assistant_output is None:
            continue

        if format_type == "openai":
            record_messages = list(input_messages)
            record_messages.append({"role": "assistant", "content": assistant_output})
            output_records.append({"messages": record_messages})

        elif format_type == "sharegpt":
            conversations = []
            for msg in input_messages:
                sender = "human" if msg["role"] == "user" else msg["role"]
                conversations.append({"from": sender, "value": msg["content"]})
            conversations.append({"from": "gpt", "value": assistant_output})
            output_records.append({"conversations": conversations})

        elif format_type == "huggingface":
            # Extract last user query as instruction and keep only messages before it as context
            last_user_idx = next(
                (
                    i
                    for i in range(len(input_messages) - 1, -1, -1)
                    if input_messages[i]["role"] == "user"
                ),
                None,
            )
            if last_user_idx is not None:
                last_user_msg = input_messages[last_user_idx]["content"]
                context_msgs = input_messages[:last_user_idx]
            else:
                last_user_msg = ""
                context_msgs = list(input_messages)
            context = "\n".join(f"{m['role']}: {m['content']}" for m in context_msgs)

            output_records.append(
                {
                    "instruction": last_user_msg,
                    "input": context,
                    "output": assistant_output,
                }
            )

    target_file = Path(output_path)
    target_file.parent.mkdir(parents=True, exist_ok=True)

    with target_file.open("w", encoding="utf-8") as f:
        for rec in output_records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    return {
        "format": format_type,
        "exported_records": len(output_records),
        "source": str(cassette_path),
        "destination": str(target_file),
    }
