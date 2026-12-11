"""Capture public LlamaIndex tool calls. Imported only for the agent adapter."""

from __future__ import annotations

import hmac
import inspect
import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import httpx
from llama_index.core.agent.react.output_parser import ReActOutputParser, extract_tool_use
from llama_index.core.agent.workflow import FunctionAgent, ReActAgent
from llama_index.core.agent.workflow.workflow_events import AgentOutput
from llama_index.core.base.llms.types import ContentBlock
from llama_index.core.tools import AsyncBaseTool, BaseTool, FunctionTool, ToolMetadata, ToolOutput
from llama_index.core.tools.types import adapt_to_async_tool
from pydantic import JsonValue, TypeAdapter, ValidationError

from rerunner.models import CassetteEntry
from rerunner.sanitizer import sanitize_string

if TYPE_CHECKING:
    from rerunner.integrations.llamaindex import _Run

_JSON = TypeAdapter[JsonValue](JsonValue)
_BLOCKS = TypeAdapter[ContentBlock | list[ContentBlock]](ContentBlock | list[ContentBlock])
_PAYLOAD = TypeAdapter[dict[str, JsonValue]](dict[str, JsonValue])
_AGENT_LOCK = threading.Lock()
_SECRET_SUFFIXES = (
    "accesskey",
    "apikey",
    "accesstoken",
    "authtoken",
    "authorization",
    "clientsecret",
    "credential",
    "credentials",
    "password",
    "privatekey",
    "refreshtoken",
    "secret",
    "secretkey",
    "sessiontoken",
    "bearertoken",
    "securitytoken",
)


def _secret_field(name: str) -> bool:
    normalized = re.sub(r"[^a-z]", "", name.lower())
    return normalized == "token" or normalized.endswith(_SECRET_SUFFIXES)


def _has_credential_field(data: JsonValue) -> bool:
    if isinstance(data, dict):
        return any(
            _secret_field(key) or _has_credential_field(value) for key, value in data.items()
        )
    if isinstance(data, list):
        return any(_has_credential_field(item) for item in data)
    return False


def _unique_keys(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Model tool arguments contain duplicate keys.")
    return values


def _check_tool_arguments(arguments: str) -> None:
    decoded = json.loads(arguments, object_pairs_hook=_unique_keys)
    if _has_credential_field(_PAYLOAD.validate_python(decoded, strict=True)):
        raise ValueError("Credential fields are not supported in model tool arguments.")
    canonical = json.dumps(decoded, ensure_ascii=False)
    if sanitize_string(arguments) != arguments or sanitize_string(canonical) != canonical:
        raise ValueError("Cassette sanitization would change model tool arguments.")


def _check_function_call(call: object) -> None:
    if not isinstance(call, dict) or not isinstance(call.get("arguments"), str):
        raise ValueError("Unsupported function call in model response.")
    _check_tool_arguments(call["arguments"])


def check_agent_model_response(response: httpx.Response) -> None:
    """Validate buffered Chat Completions responses before recording their bodies."""
    body = response.json()
    if not isinstance(body, dict) or body.get("object") != "chat.completion":
        raise ValueError("Expected a buffered Chat Completions response.")
    choices = body.get("choices")
    if not isinstance(choices, list):
        raise ValueError("Expected model response choices.")
    for choice in choices:
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            raise ValueError("Expected a model response message.")
        if (calls := message.get("tool_calls")) is not None:
            if not isinstance(calls, list):
                raise ValueError("Expected a list of model tool calls.")
            for call in calls:
                if not isinstance(call, dict) or call.get("type") != "function":
                    raise ValueError("Unsupported model tool call.")
                _check_function_call(call.get("function"))
        if (function_call := message.get("function_call")) is not None:
            _check_function_call(function_call)
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise ValueError("Unsupported model response content.")
        if isinstance(content, str) and "Action Input:" in content:
            _, _, arguments = extract_tool_use(content)
            _check_tool_arguments(arguments)
            if sanitize_string(content) != content:
                raise ValueError("Cassette sanitization would change the ReAct action.")


def _match_arguments(data: JsonValue) -> JsonValue:
    """Ignore credential rotation without normalizing other argument values."""
    if isinstance(data, dict):
        return {
            key: None if _secret_field(key) else _match_arguments(value)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [_match_arguments(item) for item in data]
    return data


def _secrets(data: object, *, sensitive: bool = False) -> set[str]:
    if isinstance(data, str):
        return {data} if sensitive and data else set()
    if isinstance(data, dict):
        return {
            secret
            for name, value in data.items()
            for secret in _secrets(value, sensitive=sensitive or _secret_field(str(name)))
        }
    if isinstance(data, (tuple, list)):
        return {secret for item in data for secret in _secrets(item, sensitive=sensitive)}
    return set()


def _clean_text(text: str, secrets: set[str]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return sanitize_string(text)


def _clean(data: JsonValue, secrets: set[str]) -> JsonValue:
    if isinstance(data, str):
        return _clean_text(data, secrets)
    if isinstance(data, dict):
        return {
            _clean_text(key, secrets): "[REDACTED]"
            if _secret_field(key)
            else _clean(value, secrets)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [_clean(item, secrets) for item in data]
    return data


def _pack(output: ToolOutput, secrets: set[str]) -> JsonValue:
    payload = output.model_dump(mode="json", include={"blocks", "tool_name", "is_error"})
    raw: object = output.raw_output
    try:
        payload["raw_output"] = _JSON.validate_python(raw, strict=True)
    except ValidationError:
        blocks = _BLOCKS.validate_python(raw)
        payload["raw_output"] = _BLOCKS.dump_python(blocks, mode="json")
        payload["raw_is_block"] = True
    return _clean(_PAYLOAD.validate_python(payload), secrets)


def _unpack(payload: object) -> ToolOutput:
    data = _PAYLOAD.validate_python(payload)
    raw: object = data["raw_output"]
    if data.pop("raw_is_block", False):
        raw = _BLOCKS.validate_python(raw)
    return ToolOutput.model_validate({**data, "raw_input": {}, "raw_output": raw})


class _RecordedTool(AsyncBaseTool):  # type: ignore[misc]
    def __init__(self, tool: BaseTool, run: _Run, fingerprint_key: bytes) -> None:
        self._tool = adapt_to_async_tool(tool)
        self._run = run
        self._fingerprint_key = fingerprint_key
        self._function = tool if isinstance(tool, FunctionTool) else None
        self._signature = inspect.signature(
            self._function.real_fn if self._function is not None else tool
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._tool.metadata

    def _key(self, args: tuple[object, ...], kwargs: dict[str, object]) -> tuple[str, set[str]]:
        try:
            bound = self._signature.bind_partial(*args, **kwargs)
            arguments = _PAYLOAD.validate_python(bound.arguments, strict=True)
            if _has_credential_field(arguments):
                raise self._run.fail("Credential fields are not supported in model tool arguments.")
            if self._function is not None and self._function.partial_params:
                bound = self._signature.bind_partial(
                    *args, **{**self._function.partial_params, **kwargs}
                )
                arguments = _PAYLOAD.validate_python(bound.arguments, strict=True)
            payload = json.dumps(
                [self.metadata.get_name(), _match_arguments(arguments)],
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        except (TypeError, ValueError):
            raise self._run.fail("LlamaIndex tool arguments must be JSON-compatible.") from None
        bound.apply_defaults()
        secrets = _secrets(bound.arguments)
        key = hmac.digest(
            self._fingerprint_key, b"rerunner:llamaindex:tool:v1\0" + payload, "sha256"
        )
        return f"llamaindex:hmac-v1:{key.hex()}", secrets

    def _replay(self, key: str) -> ToolOutput:
        entry = self._run.cassette.find_tool_match(key)
        if entry is None:
            raise self._run.fail("No recorded LlamaIndex tool call matched.")
        if entry.side_effect_exception is not None:
            raise RuntimeError(entry.side_effect_exception)
        try:
            return _unpack(entry.side_effect_result)
        except (ValidationError, KeyError, TypeError, ValueError):
            raise self._run.fail("Invalid recorded LlamaIndex tool output.") from None

    @contextmanager
    def _capture(self, key: str, secrets: set[str]) -> Iterator[int]:
        step = self._run.cassette.next_step()
        try:
            with self._run.tool_body():
                yield step
        except Exception as error:
            message = str(error)
            cleaned = _clean_text(message, secrets)
            self._run.cassette.append(
                CassetteEntry(
                    step=step,
                    entry_type="tool",
                    side_effect_name=key,
                    side_effect_exception=cleaned,
                )
            )
            if cleaned != message:
                raise RuntimeError(cleaned) from None
            raise

    def _record(self, step: int, key: str, output: ToolOutput, secrets: set[str]) -> ToolOutput:
        try:
            payload = _pack(output, secrets)
            # A live tool result can become part of the next recorded model prompt.
            safe_output = _unpack(payload) if secrets else output
        except (ValidationError, TypeError, ValueError):
            raise self._run.fail("Unsupported LlamaIndex tool output for recording.") from None
        self._run.cassette.append(
            CassetteEntry(
                step=step, entry_type="tool", side_effect_name=key, side_effect_result=payload
            )
        )
        return safe_output

    def call(self, *args: object, **kwargs: object) -> ToolOutput:
        self._run.check()
        key, secrets = self._key(args, kwargs)
        if self._run.mode == "replay":
            return self._replay(key)
        with self._capture(key, secrets) as step:
            output = self._tool.call(*args, **kwargs)
        return self._record(step, key, output, secrets)

    async def acall(self, *args: object, **kwargs: object) -> ToolOutput:
        self._run.check()
        key, secrets = self._key(args, kwargs)
        if self._run.mode == "replay":
            return self._replay(key)
        with self._capture(key, secrets) as step:
            output = await self._tool.acall(*args, **kwargs)
        return self._record(step, key, output, secrets)


class LlamaIndexAgentRun:
    """Run a scoped agent and check the cassette before handing back its output."""

    def __init__(self, agent: FunctionAgent | ReActAgent, run: _Run) -> None:
        self._agent = agent
        self._run = run
        self._active = True

    async def run(self, user_msg: str) -> AgentOutput:
        """Await the SDK workflow and propagate any replay safety error."""
        if not self._active:
            raise RuntimeError("The LlamaIndex agent wrapper has exited.")
        self._run.check()
        try:
            return await self._agent.run(user_msg=user_msg)
        finally:
            self._run.check()


@contextmanager
def record_agent_tools(
    agent: FunctionAgent | ReActAgent, run: _Run, fingerprint_key: bytes | None
) -> Iterator[LlamaIndexAgentRun]:
    if type(agent) not in (FunctionAgent, ReActAgent):
        raise TypeError("Use a LlamaIndex FunctionAgent or ReActAgent.")
    if agent.tool_retriever is not None:
        raise ValueError("LlamaIndex tool_retriever is unsupported. Register static tools instead.")
    if agent.structured_output_fn is not None:
        raise ValueError("LlamaIndex structured_output_fn is unsupported by the agent wrapper.")
    if isinstance(agent, ReActAgent) and type(agent.output_parser) is not ReActOutputParser:
        raise ValueError("LlamaIndex agents require the default ReAct output parser.")
    if fingerprint_key is not None and (
        not isinstance(fingerprint_key, bytes) or len(fingerprint_key) != 32
    ):
        raise ValueError("Pass a tool_fingerprint_key of exactly 32 random bytes.")
    with _AGENT_LOCK:
        original = agent.tools
        tools = [
            tool if isinstance(tool, BaseTool) else FunctionTool.from_defaults(tool)
            for tool in original or ()
        ]
        if any(isinstance(tool, _RecordedTool) for tool in tools):
            raise RuntimeError("This LlamaIndex agent is already wrapped.")
        if any(isinstance(tool, FunctionTool) and tool.requires_context for tool in tools):
            raise ValueError("LlamaIndex tools that consume workflow Context are unsupported.")
        if tools:
            for tool in tools:
                if _has_credential_field(
                    _PAYLOAD.validate_python(tool.metadata.get_parameters_dict())
                ):
                    raise ValueError("LlamaIndex tool schemas cannot expose credential fields.")
            if fingerprint_key is None:
                raise ValueError("Pass a tool_fingerprint_key of exactly 32 random bytes.")
            agent.tools = [_RecordedTool(tool, run, fingerprint_key) for tool in tools]
    runner = LlamaIndexAgentRun(agent, run)
    try:
        yield runner
    finally:
        runner._active = False
        if original:
            with _AGENT_LOCK:
                agent.tools = original
