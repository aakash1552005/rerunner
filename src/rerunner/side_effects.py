"""Safe execution stubbing for external agent side-effects (DB writes, Slack, payments) and deterministic tool decorators.

Enforces fail-closed safety during replay, argument-hash based matching,
sanitization of sensitive arguments/results, and thread/async context safety via contextvars.
"""

from __future__ import annotations

import contextvars
import dataclasses
import functools
import hashlib
import inspect
import json
import threading
from time import perf_counter_ns, time
import typing
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, overload

from pydantic import BaseModel

from rerunner.cassette import Cassette
from rerunner.models import CassetteEntry
from rerunner.sanitizer import sanitize_payload, sanitize_string

if TYPE_CHECKING:
    pass

F = TypeVar("F", bound=Callable[..., Any])


class SideEffectError(Exception):
    """Raised when an unrecorded side-effect is encountered in replay mode or replay is unconfigured."""


_ACTIVE_CASSETTE: contextvars.ContextVar[Cassette | None] = contextvars.ContextVar(
    "active_cassette", default=None
)
_ACTIVE_MODE_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_rerunner_mode", default="replay"
)
_ACTIVE_FORK_STEP_VAR: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_rerunner_fork_step", default=None
)
_CURRENT_SIDE_EFFECT_STEP_VAR: contextvars.ContextVar[int] = contextvars.ContextVar(
    "_rerunner_se_step", default=0
)
_SIDE_EFFECT_CURSORS_VAR: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "_rerunner_se_cursors", default=None
)
_CURSOR_LOCK = threading.Lock()


def _rehydrate_result(func: Callable[..., Any], result: Any) -> Any:
    """Reconstruct Pydantic BaseModel or dataclass instances from serialized dicts during replay."""
    if not isinstance(result, dict):
        return result

    ret_type: Any = None
    try:
        closure_vars = inspect.getclosurevars(func)
        localns = {**closure_vars.globals, **closure_vars.nonlocals}
        hints = typing.get_type_hints(func, localns=localns)
        ret_type = hints.get("return")
    except Exception:  # nosec B110
        pass

    if ret_type is None:
        annotations = getattr(func, "__annotations__", {})
        raw_ret = annotations.get("return")
        if isinstance(raw_ret, type):
            ret_type = raw_ret
        elif isinstance(raw_ret, str):
            closure_vars = inspect.getclosurevars(func)
            if raw_ret in closure_vars.nonlocals:
                candidate = closure_vars.nonlocals[raw_ret]
                if isinstance(candidate, type):
                    ret_type = candidate
            elif raw_ret in closure_vars.globals:
                candidate = closure_vars.globals[raw_ret]
                if isinstance(candidate, type):
                    ret_type = candidate

    if ret_type is None:
        return result

    try:
        origin = typing.get_origin(ret_type)
        candidate_types = [ret_type]
        if origin is typing.Union or (hasattr(typing, "UnionType") and origin is typing.UnionType):
            candidate_types = [arg for arg in typing.get_args(ret_type) if arg is not type(None)]

        for target in candidate_types:
            if isinstance(target, type):
                if issubclass(target, BaseModel):
                    return target.model_validate(result)
                if dataclasses.is_dataclass(target):
                    return target(**result)
    except Exception:  # nosec B110
        pass
    return result


def _get_and_advance_cursor(
    call_key: str,
    matching_entries: list[CassetteEntry],
) -> CassetteEntry | None:
    """Thread-safe and async-safe cursor lookup and increment for side-effects and tools."""
    with _CURSOR_LOCK:
        cursors = _SIDE_EFFECT_CURSORS_VAR.get()
        if cursors is None:
            cursors = {}
            _SIDE_EFFECT_CURSORS_VAR.set(cursors)
        cursor = cursors.get(call_key, 0)
        if cursor < len(matching_entries):
            matched = matching_entries[cursor]
            cursors[call_key] = cursor + 1
            return matched
        return None


def compute_side_effect_key(name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 key identifying a side-effect call by name and arguments."""
    try:
        payload = json.dumps(
            {"name": name, "args": args, "kwargs": kwargs},
            sort_keys=True,
            default=str,
            ensure_ascii=True,
        )
    except Exception:
        payload = f"{name}:{args!r}:{kwargs!r}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _clean_arguments(
    args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[list[Any], dict[str, Any]]:
    return sanitize_payload(list(args)), sanitize_payload(kwargs)


def _match_recorded_call(
    cassette: Cassette, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[str, CassetteEntry | None]:
    """Consume only a call with the same name and sanitized arguments."""
    cleaned_args, cleaned_kwargs = _clean_arguments(args, kwargs)
    call_key = compute_side_effect_key(name, tuple(cleaned_args), cleaned_kwargs)
    # Stored arguments have already passed through the sanitizer.
    matches = [
        entry
        for entry in cassette.entries
        if entry.entry_type in ("side_effect", "tool")
        and entry.side_effect_name == name
        and compute_side_effect_key(
            name, tuple(entry.side_effect_args or []), entry.side_effect_kwargs or {}
        )
        == call_key
    ]
    return call_key, _get_and_advance_cursor(call_key, matches)


@dataclasses.dataclass(frozen=True)
class CassetteToken:
    """Context bindings to restore when leaving a cassette scope."""

    cassette: contextvars.Token[Cassette | None]
    mode: contextvars.Token[str]
    fork_step: contextvars.Token[int | None]
    step: contextvars.Token[int]
    cursors: contextvars.Token[dict[str, int] | None]


def set_active_cassette(
    cassette: Cassette | Path | str | None,
    mode: str = "replay",
    fork_step: int | None = None,
) -> CassetteToken:
    """Activate a cassette and return the token for reset_active_cassette."""
    if isinstance(cassette, (Path, str)):
        cassette = Cassette.load(cassette) if mode == "replay" else Cassette(cassette)

    return CassetteToken(
        cassette=_ACTIVE_CASSETTE.set(cassette),
        mode=_ACTIVE_MODE_VAR.set(mode),
        fork_step=_ACTIVE_FORK_STEP_VAR.set(fork_step),
        step=_CURRENT_SIDE_EFFECT_STEP_VAR.set(0),
        cursors=_SIDE_EFFECT_CURSORS_VAR.set({}),
    )


def reset_active_cassette(token: CassetteToken) -> None:
    """Restore the cassette and its side-effect state in the enclosing context."""
    _SIDE_EFFECT_CURSORS_VAR.reset(token.cursors)
    _CURRENT_SIDE_EFFECT_STEP_VAR.reset(token.step)
    _ACTIVE_FORK_STEP_VAR.reset(token.fork_step)
    _ACTIVE_MODE_VAR.reset(token.mode)
    _ACTIVE_CASSETTE.reset(token.cassette)


def get_active_cassette() -> Cassette | None:
    """Return the active Cassette in the current context."""
    return _ACTIVE_CASSETTE.get()


def side_effect(name: str | None = None) -> Callable[[F], F]:
    """Decorator preventing destructive actions (DB writes, webhooks, payments) during replay.

    FAILS CLOSED: If no matching side-effect is recorded in the cassette, raises
    SideEffectError rather than executing live during replay.
    """

    def decorator(func: F) -> F:
        fn_name = name or func.__name__

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            cassette = _ACTIVE_CASSETTE.get()
            mode = _ACTIVE_MODE_VAR.get()
            fork_step = _ACTIVE_FORK_STEP_VAR.get()
            step = (
                cassette.next_interaction_step(fork=mode == "fork")
                if cassette
                else _CURRENT_SIDE_EFFECT_STEP_VAR.get() + 1
            )
            _CURRENT_SIDE_EFFECT_STEP_VAR.set(step)

            should_replay = mode == "replay" or (
                mode == "fork" and fork_step is not None and step <= fork_step
            )

            if should_replay:
                if cassette is None:
                    raise SideEffectError(
                        f"Cannot replay side-effect '{fn_name}': no active cassette is configured."
                    )

                call_key, matched_entry = _match_recorded_call(cassette, fn_name, args, kwargs)
                if matched_entry is not None:
                    return _rehydrate_result(func, matched_entry.side_effect_result)

                raise SideEffectError(
                    f"[Replay Step {step}] Unrecorded side effect '{fn_name}' (call_key: {call_key[:8]}). "
                    f"Side effects fail closed during replay to prevent unauthorized live execution."
                )

            timestamp = time()
            start = perf_counter_ns()
            result = func(*args, **kwargs)
            duration = perf_counter_ns() - start

            if cassette is not None and mode in ("record", "fork", "auto"):
                cleaned_args, cleaned_kwargs = _clean_arguments(args, kwargs)
                cleaned_result = sanitize_payload(result)

                entry = CassetteEntry(
                    timestamp=timestamp,
                    tool_duration_ns=duration,
                    step=step,
                    entry_type="side_effect",
                    side_effect_name=fn_name,
                    side_effect_args=cleaned_args,
                    side_effect_kwargs=cleaned_kwargs,
                    side_effect_result=cleaned_result,
                )
                cassette.append(entry)
                cassette.save()

            return result

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            cassette = _ACTIVE_CASSETTE.get()
            mode = _ACTIVE_MODE_VAR.get()
            fork_step = _ACTIVE_FORK_STEP_VAR.get()
            step = (
                cassette.next_interaction_step(fork=mode == "fork")
                if cassette
                else _CURRENT_SIDE_EFFECT_STEP_VAR.get() + 1
            )
            _CURRENT_SIDE_EFFECT_STEP_VAR.set(step)

            should_replay = mode == "replay" or (
                mode == "fork" and fork_step is not None and step <= fork_step
            )

            if should_replay:
                if cassette is None:
                    raise SideEffectError(
                        f"Cannot replay side-effect '{fn_name}': no active cassette is configured."
                    )

                call_key, matched_entry = _match_recorded_call(cassette, fn_name, args, kwargs)
                if matched_entry is not None:
                    return _rehydrate_result(func, matched_entry.side_effect_result)

                raise SideEffectError(
                    f"[Replay Step {step}] Unrecorded side effect '{fn_name}' (call_key: {call_key[:8]}). "
                    f"Side effects fail closed during replay to prevent unauthorized live execution."
                )

            timestamp = time()
            start = perf_counter_ns()
            result = await func(*args, **kwargs)
            duration = perf_counter_ns() - start

            if cassette is not None and mode in ("record", "fork", "auto"):
                cleaned_args, cleaned_kwargs = _clean_arguments(args, kwargs)
                cleaned_result = sanitize_payload(result)

                entry = CassetteEntry(
                    timestamp=timestamp,
                    tool_duration_ns=duration,
                    step=step,
                    entry_type="side_effect",
                    side_effect_name=fn_name,
                    side_effect_args=cleaned_args,
                    side_effect_kwargs=cleaned_kwargs,
                    side_effect_result=cleaned_result,
                )
                cassette.append(entry)
                cassette.save()

            return result

        if inspect.iscoroutinefunction(func):
            return async_wrapper  # type: ignore[return-value]
        return wrapper  # type: ignore[return-value]

    return decorator


@overload
def record_tool(func: F, /) -> F: ...


@overload
def record_tool(name: str, /) -> Callable[[F], F]: ...


@overload
def record_tool(*, name: str | None = None) -> Callable[[F], F]: ...


def record_tool(
    func_or_name: F | str | None = None,
    /,
    *,
    name: str | None = None,
) -> Any:
    """Record and replay external tools, functions, and DB queries deterministically.

    During 'record' mode, executes the wrapped function, serializes return value
    (or raised exception) to the active cassette, and returns the result.
    During 'replay' mode, bypasses live execution and returns the recorded result deterministically.
    """

    def create_decorator(tool_name: str | None) -> Callable[[F], F]:
        def decorator(func: F) -> F:
            fn_name = tool_name or func.__name__

            @functools.wraps(func)
            def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                cassette = _ACTIVE_CASSETTE.get()
                mode = _ACTIVE_MODE_VAR.get()
                fork_step = _ACTIVE_FORK_STEP_VAR.get()

                if cassette is None:
                    return func(*args, **kwargs)

                step = cassette.next_interaction_step(fork=mode == "fork")
                should_replay = mode == "replay" or (
                    mode == "fork" and fork_step is not None and step <= fork_step
                )

                if should_replay:
                    call_key, match = _match_recorded_call(cassette, fn_name, args, kwargs)
                    if match is not None:
                        if match.side_effect_exception is not None:
                            raise RuntimeError(match.side_effect_exception)
                        return _rehydrate_result(func, match.side_effect_result)

                    raise SideEffectError(
                        f"[Replay Step {step}] No recorded tool execution found for '{fn_name}' "
                        f"(key: {call_key[:8]}). Cannot execute live during replay."
                    )

                # Record mode execution
                exc: Exception | None = None
                timestamp = time()
                start = perf_counter_ns()
                try:
                    result = func(*args, **kwargs)
                except Exception as e:
                    exc = e
                    result = None
                duration = perf_counter_ns() - start

                cleaned_args, cleaned_kwargs = _clean_arguments(args, kwargs)
                cleaned_result = sanitize_payload(result) if exc is None else None
                exc_str = sanitize_string(str(exc)) if exc is not None else None

                entry = CassetteEntry(
                    timestamp=timestamp,
                    tool_duration_ns=duration,
                    step=step,
                    entry_type="tool",
                    side_effect_name=fn_name,
                    side_effect_args=cleaned_args,
                    side_effect_kwargs=cleaned_kwargs,
                    side_effect_result=cleaned_result,
                    side_effect_exception=exc_str,
                )
                cassette.append(entry)
                cassette.save()

                if exc is not None:
                    raise exc
                return result

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                cassette = _ACTIVE_CASSETTE.get()
                mode = _ACTIVE_MODE_VAR.get()
                fork_step = _ACTIVE_FORK_STEP_VAR.get()

                if cassette is None:
                    return await func(*args, **kwargs)

                step = cassette.next_interaction_step(fork=mode == "fork")
                should_replay = mode == "replay" or (
                    mode == "fork" and fork_step is not None and step <= fork_step
                )

                if should_replay:
                    call_key, match = _match_recorded_call(cassette, fn_name, args, kwargs)
                    if match is not None:
                        if match.side_effect_exception is not None:
                            raise RuntimeError(match.side_effect_exception)
                        return _rehydrate_result(func, match.side_effect_result)

                    raise SideEffectError(
                        f"[Replay Step {step}] No recorded tool execution found for '{fn_name}' "
                        f"(key: {call_key[:8]}). Cannot execute live during replay."
                    )

                exc: Exception | None = None
                timestamp = time()
                start = perf_counter_ns()
                try:
                    result = await func(*args, **kwargs)
                except Exception as e:
                    exc = e
                    result = None
                duration = perf_counter_ns() - start

                cleaned_args, cleaned_kwargs = _clean_arguments(args, kwargs)
                cleaned_result = sanitize_payload(result) if exc is None else None
                exc_str = sanitize_string(str(exc)) if exc is not None else None

                entry = CassetteEntry(
                    timestamp=timestamp,
                    tool_duration_ns=duration,
                    step=step,
                    entry_type="tool",
                    side_effect_name=fn_name,
                    side_effect_args=cleaned_args,
                    side_effect_kwargs=cleaned_kwargs,
                    side_effect_result=cleaned_result,
                    side_effect_exception=exc_str,
                )
                cassette.append(entry)
                cassette.save()

                if exc is not None:
                    raise exc
                return result

            if inspect.iscoroutinefunction(func):
                return async_wrapper  # type: ignore[return-value]
            return sync_wrapper  # type: ignore[return-value]

        return decorator

    if callable(func_or_name):
        return create_decorator(name)(func_or_name)
    if isinstance(func_or_name, str):
        return create_decorator(func_or_name)
    return create_decorator(name)
