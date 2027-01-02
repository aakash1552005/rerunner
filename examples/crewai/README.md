# CrewAI Multi-Agent Deterministic Replay with Rerunner

This tutorial demonstrates how to use **Rerunner** to record and deterministically replay multi-agent workflows created with **CrewAI** (or custom multi-agent architectures).

## Why Deterministic Replay for Multi-Agent Systems?

Multi-agent frameworks like CrewAI involve sequential or hierarchical interactions across multiple specialized agents (e.g. Researcher $\rightarrow$ Writer $\rightarrow$ Reviewer). Testing them in CI or during local development normally causes:
1. **Flaky assertions** due to non-deterministic model completions.
2. **High API costs** ($$$) spent repeating the same agent turns.
3. **Slow test suites** bound by LLM generation latencies.

With Rerunner, you record the crew's interactions **once** into a lightweight compressed cassette (`.zst`). Future CI runs and regression tests replay the entire multi-turn exchange **in milliseconds with zero API costs**.

---

## Quickstart

### 1. Run the Standalone Example
```bash
python examples/crewai/05_crewai_multi_agent.py
```

### 2. Run the Pytest Test
```bash
pytest examples/crewai/test_crewai_replay.py
```

---

## How It Works

### Wrapping Crew Execution with a Rerunner Session

```python
from rerunner import Session

# 1. Record Mode (Live execution)
with Session(cassette_path="crew_session.zst", mode="record") as session:
    # Any HTTP client used by CrewAI (or LiteLLM/OpenAI) is recorded
    client = session.get_client()
    ...

# 2. Replay Mode (CI / Offline test)
with Session(cassette_path="crew_session.zst", mode="replay") as session:
    client = session.get_client()
    # Replays sequential multi-agent prompts with 100% fidelity & zero network access!
```


## Opt-in public lifecycle metadata

Install one of the tested SDK releases with `pip install 'crewai==1.15.55'` or
`pip install 'crewai==1.15.56'`. For this checkout, run the optional test group
with `pip install -e '.[dev,crewai-tests]'` (exact 1.15.56) and
`pytest tests/test_crewai_trace.py`. In a separate Python 3.11–3.13 environment,
use `pip install -e '.[dev]' 'crewai==1.15.55'` and rerun that same test file. On CrewAI 1.15.55 or 1.15.56, a non-streaming sequential crew with synchronous tasks can
write a separate diagnostic trace next to its local cassette:

```python
from rerunner import Session
from rerunner.integrations import crewai_trace

# crew is an existing Crew configured for your usual recording workflow.
with Session("crew_session.zst", mode="record") as session:
    with crewai_trace(crew, "crew_session.zst", pii_redactor=session.pii_redactor):
        result = crew.kickoff()
```

The new `crew_session.zst.crewai.jsonl` contains versioned, sequenced crew and
task start/completion/failure events (task indices, not descriptions), plus
allowlisted delegation-start tool identifiers when the event can be attributed
to a configured task. The supported task lifecycle must match the known sequential
task list before a successful trace is written. It does not capture private thoughts, prompts, raw context,
tool arguments/results or exception messages. It never changes cassette matching,
recording or replay and is not a replay input.

`include_public_outputs=True` additionally records public raw task and crew completion-event
outputs after Rerunner's sanitizer and optional configured PII backend. Leave it
off unless that output is safe to store; the crew event precedes after-kickoff callbacks and may differ from the
actual returned result. Pattern-based sanitization does not
guarantee that arbitrary sensitive information is removed. The sidecar uses a new
private local file and refuses to overwrite an existing file. It requires one
complete kickoff per context; capture failures are reported rather than silently
claiming a complete trace. Only the adapter's own event handlers are removed.
Events from another crew are ignored; concurrent kickoffs have not been tested.
Do not use conditional/custom tasks, streaming/async/hierarchical runs, remote paths,
CrewAI replay/from-checkpoint or checkpoint restoration with
this adapter. Other CrewAI versions are rejected until tested.
