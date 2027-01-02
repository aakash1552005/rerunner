"""Run actual supported CrewAI with a deterministic local custom LLM."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from importlib.metadata import version

import pytest

from rerunner.integrations.crewai import crewai_trace


def test_real_two_task_crew(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("offline fixture attempted network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    pytest.importorskip("crewai")
    if version("crewai") not in {"1.15.55", "1.15.56"}:
        pytest.skip("real SDK integration test only for supported version")
    from crewai import Agent, Crew, Process, Task
    from crewai.llms.base_llm import BaseLLM
    from crewai.events import TaskStartedEvent, crewai_event_bus

    class OfflineLLM(BaseLLM):
        scripted: list[str]

        def call(self, *args: object, **kwargs: object) -> str:
            return self.scripted.pop(0)

    # Actual CrewAI, actual delegation tool and two Task executions. The
    # fake LLM returns text only; no SDK lifecycle events are synthesized.
    lead_llm = OfflineLLM(
        model="offline",
        scripted=[
            'Thought: debug thought PRIVATE_THOUGHT\nAction: Delegate work to coworker\nAction Input: {"coworker": "Worker", "task": "PRIVATE_DELEGATION", "context": "PRIVATE_CONTEXT"}',
            "Thought: done\nFinal Answer: lead complete",
        ],
    )
    worker_llm = OfflineLLM(
        model="offline",
        scripted=[
            "Thought: hidden PRIVATE_WORKER_THOUGHT\nFinal Answer: delegated result",
            "Thought: hidden PRIVATE_THOUGHT_2\nFinal Answer: public final contact@example.com",
        ],
    )
    lead = Agent(
        role="Lead",
        goal="private goal",
        backstory="private backstory",
        allow_delegation=True,
        llm=lead_llm,
    )
    worker = Agent(
        role="Worker",
        goal="worker goal",
        backstory="worker backstory",
        allow_delegation=False,
        llm=worker_llm,
    )
    first = Task(description="PRIVATE_TASK_1", expected_output="lead output", agent=lead)
    second = Task(description="PRIVATE_TASK_2", expected_output="worker output", agent=worker)
    crew = Crew(
        agents=[lead, worker],
        tasks=[first, second],
        process=Process.sequential,
        memory=False,
        tracing=False,
    )

    # Public completion-event output is not the after-kickoff return value.
    def after_callback(output):
        output.raw = "POST_CALLBACK_RESULT"
        return output

    crew.after_kickoff_callbacks = [after_callback]
    other_llm = OfflineLLM(model="offline", scripted=["Final Answer: OTHER_CREW"])
    outsider = Agent(role="Outside", goal="g", backstory="b", llm=other_llm)
    outside_task = Task(description="outside", expected_output="outside output", agent=outsider)
    other_crew = Crew(agents=[outsider], tasks=[outside_task], memory=False, tracing=False)
    seen = []

    @crewai_event_bus.on(TaskStartedEvent)
    def existing_listener(source: object, event: object) -> None:
        seen.append(source)

    try:
        cassette = tmp_path / "existing.jsonl"
        cassette.write_bytes(b"untouched")
        with crewai_trace(crew, cassette, include_public_outputs=True) as sidecar:
            result = crew.kickoff()
            other_crew.kickoff()
        assert cassette.read_bytes() == b"untouched"
        assert result.raw == "POST_CALLBACK_RESULT"
        rows = [json.loads(line) for line in sidecar.read_text().splitlines()]
        events = [r["event"] for r in rows]
        assert events == [
            "crew_started",
            "task_started",
            "delegation_started",
            "task_completed",
            "task_started",
            "task_completed",
            "crew_completed",
        ]
        assert [(r["event"], r.get("task_index")) for r in rows[1:-1]] == [
            ("task_started", 0),
            ("delegation_started", 0),
            ("task_completed", 0),
            ("task_started", 1),
            ("task_completed", 1),
        ]
        assert rows[-1]["crew_event_output"] == "public final [REDACTED_EMAIL]"
        assert [r["task_output"] for r in rows if r["event"] == "task_completed"] == [
            "lead complete",
            "public final [REDACTED_EMAIL]",
        ]
        assert "PRIVATE_" not in sidecar.read_text()
        assert "OTHER_CREW" not in sidecar.read_text()
        assert first in seen and second in seen and outside_task in seen
    finally:
        crewai_event_bus.off(TaskStartedEvent, existing_listener)


def test_unsupported_version_rejected_without_crewai_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("rerunner.integrations.crewai.version", lambda package: "1.15.54")
    with (
        pytest.raises(ValueError, match=r"only CrewAI 1\.15\.55 or 1\.15\.56"),
        crewai_trace(object(), tmp_path / "cassette"),
    ):
        pytest.fail("unsupported SDK started")
    assert not list(tmp_path.iterdir())


def test_real_failure_and_teardown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("offline fixture attempted network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    pytest.importorskip("crewai")
    if version("crewai") not in {"1.15.55", "1.15.56"}:
        pytest.skip("real SDK integration test only for supported version")
    from crewai import Agent, Crew, Task
    from crewai.llms.base_llm import BaseLLM
    from crewai.events import TaskStartedEvent, crewai_event_bus

    class OfflineLLM(BaseLLM):
        fail: bool = True

        def call(self, *args: object, **kwargs: object) -> str:
            if self.fail:
                raise ValueError("PRIVATE_FAILURE_MESSAGE")
            return "Final Answer: DEFAULT_OUTPUT_NOT_PERSISTED"

    llm = OfflineLLM(model="offline")
    agent = Agent(role="Worker", goal="g", backstory="b", llm=llm, max_retry_limit=0)
    task = Task(description="private", expected_output="answer", agent=agent)
    crew = Crew(agents=[agent], tasks=[task], memory=False, tracing=False)
    seen = []

    @crewai_event_bus.on(TaskStartedEvent)
    def existing(source: object, event: object) -> None:
        seen.append(source)

    try:
        cassette = tmp_path / "failed.jsonl"
        with (
            pytest.raises(ValueError, match="PRIVATE_FAILURE_MESSAGE"),
            crewai_trace(crew, cassette) as sidecar,
        ):
            crew.kickoff()
        rows = [json.loads(line) for line in sidecar.read_text().splitlines()]
        assert [r["event"] for r in rows] == [
            "crew_started",
            "task_started",
            "task_failed",
            "crew_failed",
        ]
        assert "PRIVATE_FAILURE_MESSAGE" not in sidecar.read_text()
        original = sidecar.read_bytes()
        with pytest.raises(FileExistsError), crewai_trace(crew, cassette):
            pytest.fail("existing trace must not be overwritten")
        llm.fail = False
        with crewai_trace(crew, tmp_path / "success.jsonl") as second:
            crew.kickoff()
        assert "DEFAULT_OUTPUT_NOT_PERSISTED" not in second.read_text()
        assert sidecar.read_bytes() == original
        assert len(seen) == 2
        assert all(s is task for s in seen)

        # A supported Crew can still lose a handler event; do not publish a
        # nominally complete trace on crew bookends alone.
        from crewai.events import TaskCompletedEvent

        original_on = crewai_event_bus.on

        def without_task_completion(event_type, *args, **kwargs):
            if event_type is TaskCompletedEvent:
                return lambda handler: handler
            return original_on(event_type, *args, **kwargs)

        monkeypatch.setattr(crewai_event_bus, "on", without_task_completion)
        incomplete = tmp_path / "incomplete.jsonl"
        with (
            pytest.raises(RuntimeError, match="Incomplete CrewAI task lifecycle"),
            crewai_trace(crew, incomplete) as incomplete_sidecar,
        ):
            crew.kickoff()
        assert not incomplete_sidecar.exists()
        assert len(seen) == 3
        monkeypatch.setattr(crewai_event_bus, "on", original_on)

        # Actual conditional task objects are explicitly outside the scoped API.
        from crewai.tasks.conditional_task import ConditionalTask

        conditional = ConditionalTask(
            description="conditional",
            expected_output="answer",
            agent=agent,
            condition=lambda output: False,
        )
        conditional_crew = Crew(
            agents=[agent], tasks=[task, conditional], memory=False, tracing=False
        )
        with (
            pytest.raises(ValueError, match="conditional or custom tasks"),
            crewai_trace(conditional_crew, tmp_path / "conditional.jsonl"),
        ):
            pytest.fail("conditional kickoff should not start")
    finally:
        crewai_event_bus.off(TaskStartedEvent, existing)


@pytest.mark.parametrize(
    "body,ending",
    [
        ([], "crew_completed"),
        ([], "crew_failed"),
        ([{"event": "task_started", "task_index": 0}], "crew_completed"),
        ([{"event": "task_completed", "task_index": 0}], "crew_completed"),
        ([{"event": "task_started", "task_index": 1}], "crew_failed"),
        ([{"event": "task_started", "task_index": 0}], "crew_failed"),
        (
            [
                {"event": "task_started", "task_index": 0},
                {"event": "task_started", "task_index": 0},
            ],
            "crew_failed",
        ),
    ],
)
def test_missing_or_unexpected_task_lifecycle_is_not_complete(
    body: list[dict[str, str | int]], ending: str
) -> None:
    from rerunner.integrations.crewai import _validate_task_lifecycle

    with pytest.raises(RuntimeError, match="sidecar not written"):
        _validate_task_lifecycle([{"event": "crew_started"}, *body, {"event": ending}], 2)
