"""Opt-in public CrewAI lifecycle metadata, separate from HTTP/tool cassettes."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from rerunner.sanitizer import PiiRedactor, sanitize_string

if TYPE_CHECKING:
    from crewai import Crew

_SUPPORTED = frozenset({"1.15.55", "1.15.56"})
_scope: ContextVar[object | None] = ContextVar("rerunner_crewai_trace", default=None)
_DELEGATION_NAMES = frozenset({"delegate_work_to_coworker", "ask_question_to_coworker"})
_Row = dict[str, str | int]


def _validate_task_lifecycle(rows: list[_Row], task_count: int) -> None:
    """Check the known synchronous sequential task lifecycle before publishing."""
    next_task = 0
    active = False
    failed = False
    for row in rows[1:-1]:
        kind = row.get("event")
        index = row.get("task_index")
        if failed or index != next_task or next_task >= task_count:
            raise RuntimeError("Unexpected CrewAI task order; sidecar not written")
        if kind == "task_started" and not active:
            active = True
        elif kind == "delegation_started" and active:
            continue
        elif kind == "task_completed" and active:
            next_task += 1
            active = False
        elif kind == "task_failed" and active:
            failed = True
            active = False
        else:
            raise RuntimeError("Incomplete CrewAI task lifecycle; sidecar not written")
    succeeded = rows[-1]["event"] == "crew_completed"
    if (
        active
        or (succeeded and (failed or next_task != task_count))
        or (not succeeded and not failed and next_task != task_count)
    ):
        raise RuntimeError("Incomplete CrewAI task lifecycle; sidecar not written")


@contextmanager
def crewai_trace(
    crew: Crew,
    cassette_path: Path | str,
    *,
    include_public_outputs: bool = False,
    pii_redactor: PiiRedactor | None = None,
) -> Iterator[Path]:
    """Record one synchronous sequential Crew kickoff to a new JSONL sidecar.

    Use inside a regular Rerunner Session, with the same local cassette path.
    This does not change the Session, cassette or replay behavior. The sidecar
    is diagnostic only, not replay input. Task descriptions, messages, context,
    thoughts, tool arguments/results and exception messages are never read.
    Public completion-event task and crew outputs are omitted by default; opt in only if safe to retain.
    The crew event occurs before after-kickoff callbacks, so it is not guaranteed to match the returned value.
    The configured Rerunner sanitizer runs before any output reaches the file.
    """
    try:
        installed = version("crewai")
    except PackageNotFoundError as exc:
        raise ImportError("CrewAI tracing requires CrewAI 1.15.55 or 1.15.56") from exc
    if installed not in _SUPPORTED:
        raise ValueError("CrewAI tracing supports only CrewAI 1.15.55 or 1.15.56")
    from crewai import Crew, Process, Task
    from crewai.events import (
        CrewKickoffCompletedEvent,
        CrewKickoffFailedEvent,
        CrewKickoffStartedEvent,
        TaskCompletedEvent,
        TaskFailedEvent,
        TaskStartedEvent,
        ToolUsageStartedEvent,
        crewai_event_bus,
    )
    from crewai.events.base_events import BaseEvent
    from crewai.utilities.string_utils import sanitize_tool_name

    if not isinstance(crew, Crew) or crew.stream or crew.process != Process.sequential:
        raise ValueError("Expected a non-streaming sequential Crew")
    tasks = tuple(crew.tasks)
    if not tasks or any(type(task) is not Task or task.async_execution for task in tasks):
        raise ValueError(
            "Expected ordinary synchronous Tasks; conditional or custom tasks are unsupported"
        )
    if len({id(task) for task in tasks}) != len(tasks):
        raise ValueError("Crew tasks must be distinct objects")
    if "://" in str(cassette_path):
        raise ValueError("CrewAI tracing requires a local cassette path")
    path = Path(str(cassette_path) + ".crewai.jsonl")
    if path.exists():
        raise FileExistsError(path)
    identity = object()
    token = _scope.set(identity)
    rows: list[_Row] = []
    failures: list[str] = []
    lock = Lock()
    accepting = True
    registrations: list[tuple[type[BaseEvent], Callable[[object, object], None]]] = []

    def handle(source: object, event: object) -> None:
        if _scope.get() is not identity:
            return
        with lock:
            if not accepting:
                return
            try:
                kind: str
                row: _Row = {}
                if isinstance(
                    event,
                    (CrewKickoffStartedEvent, CrewKickoffCompletedEvent, CrewKickoffFailedEvent),
                ):
                    if source is not crew:
                        return
                    kind = {
                        CrewKickoffStartedEvent: "crew_started",
                        CrewKickoffCompletedEvent: "crew_completed",
                        CrewKickoffFailedEvent: "crew_failed",
                    }[type(event)]
                    if isinstance(event, CrewKickoffCompletedEvent) and include_public_outputs:
                        raw = getattr(event.output, "raw", None)
                        if isinstance(raw, str):
                            row["crew_event_output"] = sanitize_string(
                                raw, pii_redactor=pii_redactor
                            )
                elif isinstance(event, (TaskStartedEvent, TaskCompletedEvent, TaskFailedEvent)):
                    matches = [
                        i for i, task in enumerate(tasks) if source is task and event.task is task
                    ]
                    if len(matches) != 1:
                        return
                    row["task_index"] = matches[0]
                    kind = {
                        TaskStartedEvent: "task_started",
                        TaskCompletedEvent: "task_completed",
                        TaskFailedEvent: "task_failed",
                    }[type(event)]
                    if isinstance(event, TaskCompletedEvent) and include_public_outputs:
                        raw = getattr(event.output, "raw", None)
                        if isinstance(raw, str):
                            row["task_output"] = sanitize_string(raw, pii_redactor=pii_redactor)
                elif isinstance(event, ToolUsageStartedEvent):
                    matches = [
                        i
                        for i, task in enumerate(tasks)
                        if getattr(source, "task", None) is task
                        and event.task_id == str(getattr(task, "id", None))
                    ]
                    if len(matches) != 1 or not isinstance(event.tool_name, str):
                        return
                    tool = sanitize_tool_name(event.tool_name)
                    if tool not in _DELEGATION_NAMES:
                        return
                    row["task_index"] = matches[0]
                    row["delegation"] = tool
                    kind = "delegation_started"
                else:
                    return
                sequence = event.emission_sequence
                if not isinstance(sequence, int) or sequence < 1:
                    failures.append("event sequence unavailable")
                    return
                rows.append({"schema_version": 1, "event": kind, "sequence": sequence, **row})
            except Exception:
                # SDK handlers can swallow exceptions; never store error messages,
                # and fail closed instead of publishing a potentially incomplete trace.
                failures.append("CrewAI event capture failed")

    def finish() -> None:
        nonlocal accepting
        drained = crewai_event_bus.flush()
        with lock:
            accepting = False
            if not drained or failures:
                raise RuntimeError("CrewAI event capture incomplete; sidecar not written")
            if not rows:
                raise RuntimeError("No CrewAI lifecycle events captured")
            ordered = sorted(rows, key=lambda row: int(row["sequence"]))
            starts = sum(row["event"] == "crew_started" for row in ordered)
            ends = sum(row["event"] in {"crew_completed", "crew_failed"} for row in ordered)
            if (
                starts != 1
                or ends != 1
                or ordered[0]["event"] != "crew_started"
                or ordered[-1]["event"] not in {"crew_completed", "crew_failed"}
                or len({row["sequence"] for row in ordered}) != len(ordered)
            ):
                raise RuntimeError(
                    "Expected exactly one complete CrewAI kickoff; sidecar not written"
                )
            _validate_task_lifecycle(ordered, len(tasks))
            payload = "".join(json.dumps(row, ensure_ascii=True) + "\n" for row in ordered)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(payload)
            except BaseException:
                path.unlink(missing_ok=True)
                raise

    try:
        for event_type in (
            CrewKickoffStartedEvent,
            CrewKickoffCompletedEvent,
            CrewKickoffFailedEvent,
            TaskStartedEvent,
            TaskCompletedEvent,
            TaskFailedEvent,
            ToolUsageStartedEvent,
        ):
            crewai_event_bus.on(event_type)(handle)
            registrations.append((event_type, handle))
        try:
            yield path
        except BaseException as original:
            try:
                finish()
            except Exception:
                original.add_note("CrewAI event capture failed; sidecar not written")
            raise
        else:
            finish()
    finally:
        with lock:
            accepting = False
        try:
            for registered_type, handler in reversed(registrations):
                crewai_event_bus.off(registered_type, handler)
        finally:
            _scope.reset(token)
