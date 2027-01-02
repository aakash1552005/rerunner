<div align="center">

# 📼 Rerunner

**Deterministic flight recorder, replay engine, and CI test runner for AI agents.**

[![CI](https://img.shields.io/badge/CI-passing-brightgreen.svg)](https://github.com/aakash1552005/rerunner/actions)
[![Release](https://img.shields.io/github/v/release/aakash1552005/rerunner?color=blue)](https://github.com/aakash1552005/rerunner/releases)
[![PyPI](https://img.shields.io/pypi/v/rerunner.svg)](https://pypi.org/project/rerunner/)
[![Python Version](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue.svg)](pyproject.toml)
[![GitHub Action](https://img.shields.io/badge/GitHub%20Action-ready-orange.svg)](action.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)
[![Type Checked: mypy](https://img.shields.io/badge/type%20checked-mypy%20strict-blue.svg)](https://mypy-lang.org/)
[![Docs](https://img.shields.io/badge/docs-mkdocs--material-526CFE.svg)](https://aakash1552005.github.io/rerunner/)

**English** · [中文](docs/readme/README_zh.md) · [日本語](docs/readme/README_ja.md) · [한국어](docs/readme/README_ko.md) · [Español](docs/readme/README_es.md) · [Deutsch](docs/readme/README_de.md)

*Record your AI agent once. Replay forever in CI in 0ms with $0 API tokens.*

</div>

```bash
# 1-Line Quickstart: install + wire Rerunner MCP into Claude Code, Cursor & Codex
pip install rerunner && rerunner setup --clients claude,cursor,codex
```

![Rerunner Replay vs Live Latency](docs/assets/benchmark-latency.svg)

```text
  ┌────────────────────────────────────────────────────────────────────────┐
  │  $ pytest tests/test_agent.py -v                                       │
  │                                                                        │
  │  tests/test_agent.py::test_rag_pipeline ....................... [100%] │
  │                                                                        │
  │  📼 [rerunner] Loaded cassette: tests/cassettes/rag_eval.jsonl        │
  │  ⚡ Replayed: 8 LLM calls (OpenAI gpt-4o + Anthropic Claude 3.7)      │
  │  🛡️ PII Check: 0 leaks | Hash Chain: Verified [3a8f9c1b]              │
  │  ⏱️ Duration: 0.04s (Saved 18.4s of live network calls)               │
  │  💰 Token Cost: $0.00 (Saved $0.24 API credits)                       │
  │                                                                        │
  │  ========================= 1 passed in 0.04s ========================= │
  └────────────────────────────────────────────────────────────────────────┘
```

---

## 🏗️ Architecture

```text
  ┌─────────────────────────────────────────────────────────────────────────────┐
  │                            AGENT APPLICATION                                │
  │    Claude Code · OpenAI · AutoGen · Semantic Kernel · LangGraph · MCP       │
  └──────────────────────────────────────┬──────────────────────────────────────┘
                                         │  (Zero-Touch Outbound Interception)
                                         ▼
  ┌─────────────────────────────────────────────────────────────────────────────┐
  │                       RERUNNER ENGINE & TRANSPORTS                          │
  │     CassetteTransport · AsyncCassetteTransport · RerunnerMCPClient          │
  └──────────────────┬───────────────────────────────────┬──────────────────────┘
                     │ [RECORD MODE]                     │ [REPLAY MODE]
                     ▼                                   ▼
  ┌──────────────────────────────────────┐  ┌───────────────────────────────────┐
  │         SECURITY & INTEGRITY         │  │       DETERMINISTIC RUNTIME       │
  │  • PII & Luhn Credit Card Sanitizer  │  │  • 0ms Network Latency            │
  │  • Presidio & SSN Redaction          │  │  • $0 API Token Costs             │
  │  • Tamper-Evident SHA-256 Chaining   │  │  • Fail-Closed Side-Effect Guard  │
  │  • HMAC-SHA256 Digital Signature     │  │  • Per-Key Cursor Replay Matching │
  └──────────────────┬───────────────────┘  └───────────────────▲───────────────┘
                     │                                          │
                     ▼                                          │
  ┌─────────────────────────────────────────────────────────────┴───────────────┐
  │                      CASSETTE PERSISTENCE STORAGE                           │
  │       Streaming JSONL · Zstandard (.zst) · Gzip (.gz) · AWS S3 · GCS        │
  └─────────────────────────────────────────────────────────────────────────────┘
```

---

## ⚡ The Problem

Testing production AI agents and running them in Continuous Integration (CI) creates major bottlenecks:

1. **Flaky CI Builds**: LLMs are non-deterministic. Small model drift breaks downstream assertions across pull requests.
2. **High API Costs**: Running an 8-step agent across dozens of CI runs drains thousands of dollars in LLM API credits.
3. **Reproducibility & Debugging**: When an agent fails at **Step 5**, you cannot reproduce the bug locally without re-running Steps 1 through 4 live.

**Rerunner** solves this by providing a lightweight cassette recorder that intercepts `httpx`, `requests`, and `aiohttp` traffic natively across the **Anthropic Claude SDK**, **OpenAI SDK**, **Google GenAI SDK**, **Cohere SDK**, **AWS Bedrock**, **Model Context Protocol (MCP)**, **Microsoft AutoGen**, **Semantic Kernel**, and **LangChain / LangGraph** — plus a universal HTTP/SSE proxy (`rerunner serve`) for TypeScript, Go, Rust, and browser agents.

---

## 🚀 Key Features

* **$0 CI Replays**: Record agent interactions to append-only JSONL cassettes and replay in CI with zero network latency and $0 token spend.
* **Model Context Protocol (MCP) Replay**: Deterministically record and replay MCP tool invocations, prompts, and resources without launching local servers.
* **Official GitHub Action**: Zero-config marketplace composite action (`aakash1552005/rerunner@main`) caching cassettes and reporting token savings directly on PRs.
* **CI Token & Cost Estimator**: Built-in `rerunner cost` calculating avoided API dollar expenses and posting markdown summaries to `$GITHUB_STEP_SUMMARY`.
* **Fork-from-Step Replay**: Replay steps 1..N from tape for free, and execute step N+1 live against the model with a modified prompt or code fix.
* **Fail-Closed Side-Effect Guard**: The `@side_effect` decorator prevents destructive external actions (database updates, payments, webhooks) during replays.
* **Per-Key Cursor Matching**: Accurately replays repeated identical requests and retry loops in recorded sequential order.
* **Streaming SSE Replay**: Records `text/event-stream` chunks and replays token-by-token with simulated network latency (`chunk_delay_ms`).
* **JSON-Safe Secret Redaction**: Automatically scrubs API keys, Bearer tokens, emails, phone numbers, and SSNs while strictly preserving JSON syntax.
* **Tamper-Evident Integrity**: SHA-256 hash chaining detects accidental line edits, with optional HMAC-SHA256 digital signing.
* **Pytest Integration**: Seamless `@pytest.mark.rerunner` marker and `rerunner_transport` fixture.
* **Pluggable Remote Storage**: Store cassettes locally, in compressed formats (`.jsonl.gz`, `.jsonl.zst`), or directly in AWS S3 (`s3://`), Google Cloud Storage (`gs://`), and Microsoft Azure Blob Storage (`az://`, `azure://`).
* **Interactive Terminal Flight Deck**: Visually scrub and inspect multi-turn agent execution steps, tokens, and cryptographic security audits via `rerunner tui`.

---

## 📊 Comparison

| Feature | `rerunner` | `vcrpy` / `pytest-recording` | `respx` | `LangGraph` Checkpoints |
| :--- | :---: | :---: | :---: | :---: |
| **Primary Focus** | **Deterministic Agent CI Replay** | Generic HTTP recording | Manual HTTPX mocking | Orchestration State |
| **LLM Streaming (SSE) Support** | ✅ **Native SSE token stream replay** | ⚠️ Buffers raw byte stream | ⚠️ Manual stream setup | N/A |
| **Fork-from-Step Execution** | ✅ **Replay 1..N, execute live from N+1** | ❌ No | ❌ No | ⚠️ Subgraph re-execution |
| **Fail-Closed Side-Effect Guard** | ✅ **Yes (`@side_effect`)** | ❌ No | ❌ No | ❌ No |
| **Secret & URL Redaction** | ✅ **Built-in JSON & URL redactor** | ⚠️ Custom filter functions | ❌ No | ❌ No |
| **Pluggable Cloud Storage** | ✅ **Local, S3, GCS, Azure Blob** | ✅ Local YAML | ✅ In-memory | ⚠️ Postgres / Redis required |
| **Framework Agnostic** | ✅ **Any HTTPX-based SDK** | ✅ HTTP socket level | ✅ HTTPX | ❌ Locked to LangGraph |

---

## ⚡ Performance & Cost Reduction Benchmarks

Every AI agent test run in CI consumes live network round-trips and expensive model tokens. Rerunner eliminates both completely:

| Metric | Live LLM Calls (OpenAI/Anthropic) | Rerunner Replay (Air-Gapped) | Improvement |
| :--- | :---: | :---: | :---: |
| **Average Step Latency** | `~350 ms` | **`0.22 ms - 0.57 ms`** | **⚡ 600x – 1,600x Faster** |
| **Token Cost** | `~$5.00 / 100k tokens` | **$0.00** | **💰 100% Token Cost Reduction** |
| **Network Flakiness** | High (Rate limits, DNS, Outages) | **Zero (0 network calls)** | **🔒 100% Deterministic** |
| **Side-Effect Risk** | High (Accidental DB mutations) | **Guarded (`@side_effect`)** | **🛡️ Fail-Closed Safety** |

> Measured on Python 3.12 across 10 sequential agent reasoning steps. Run locally with `uv run python benchmarks/bench_replay_latency.py`.

---

## 📚 Runnable Cookbooks & Examples

Explore standalone, ready-to-run cookbooks in the [`examples/`](examples/) directory:

| Cookbook | Framework | Description |
| :--- | :--- | :--- |
| **[`01_openai_quickstart.py`](examples/01_openai_quickstart.py)** | OpenAI SDK | End-to-end recording and replay of chat completions with zero network access. |
| **[`02_anthropic_sse_streaming.py`](examples/02_anthropic_sse_streaming.py)** | Anthropic Claude SDK | Token-by-token Server-Sent Events (SSE) streaming replay with configurable latency pacing. |
| **[`03_mcp_sqlite_replayer.py`](examples/03_mcp_sqlite_replayer.py)** | Model Context Protocol | Deterministic MCP tool invocation record/replay without starting database servers. |
| **[`04_chaos_fault_injection.py`](examples/04_chaos_fault_injection.py)** | Chaos Engineering | Simulating upstream HTTP 429 rate limits, exponential backoff, and agent model fallback. |
| **[`05_before_after_visual_demo.py`](examples/05_before_after_visual_demo.py)** | **Visual Before vs After Demo** | Self-contained live vs air-gapped replay demo generating interactive HTML dashboards (`--open`). |

### 🎬 Visual "Before vs After" Live Demo (1 Command, $0 API Key)

Run a complete side-by-side live proof in seconds showing what changes when an AI billing agent runs **before** vs **after** Rerunner:

```bash
# Terminal Before vs After table + generates 3 offline HTML dashboards
uv run python examples/05_before_after_visual_demo.py

# Same demo + opens the interactive Chrome dashboard automatically
uv run python examples/05_before_after_visual_demo.py --open
```

The demo runs a 4-step support agent (HTTP `429` retry + `200` completion + `@side_effect` refund write) and proves locally:
- **Speed & Air-Gapped CI:** Live simulated network RTT drops from hundreds of milliseconds (`3` HTTP calls) down to milliseconds (`0` outbound network calls, enforced by an offline failing transport).
- **Zero Side-Effect Mutations:** Live mode records `1` database write via `@side_effect`; replay executes **`0` database writes** and raises `SideEffectError` (fail-closed) for unrecorded tools.
- **Secret Scrubbing & Tamper Detection:** Strips `Authorization: Bearer` headers and masks emails into `[REDACTED_EMAIL]` (`0` leaks under strict audit), compresses JSONL to `.zst`, and proves a single tampered line triggers `CassetteError`.
- **Interactive Browser Dashboards (Zero CDN):** Writes `before_after_demo.html`, `flight_trace.html`, and `cost_report.html` for visual inspection.

---

## 🔍 Scope & Limitations

* **Transport Layer**: Rerunner intercepts `httpx.BaseTransport` and `httpx.AsyncBaseTransport`. This covers the official Python SDKs for Anthropic Claude, OpenAI, and Google GenAI.
The patched `aiohttp` response supports lazy streaming byte reads, async line iteration,
`readline()`, `iter_chunked()`, and `iter_any()`. These methods consume one shared
stream. `iter_chunks()` returns decoded bytes with a false HTTP-chunk-boundary
flag because HTTPX does not expose the original wire boundaries.

* **Other HTTP Libraries**: SDKs that rely exclusively on standard library `urllib`, `requests`, or raw gRPC (such as AWS Bedrock via `boto3` or Vertex AI gRPC channels) require configuring custom HTTPX client wrappers or transport bridges.

---

## 📦 Installation

```bash
# Standard installation
pip install rerunner

# With optional extras
pip install "rerunner[s3]"         # AWS S3 remote storage
pip install "rerunner[gcs]"        # Google Cloud Storage
pip install "rerunner[zstd]"       # Zstandard compression (.zst)
pip install "rerunner[all]"        # All storage & compression extras
```

---

## 🛠️ Quickstart

### 1. Recording an Agent Session
Rerunner transparently attaches to SDK clients via `httpx.Client(transport=...)`:

```python
import anthropic
import httpx
from rerunner import CassetteTransport

# 1. Record live interactions to a cassette
transport = CassetteTransport("session.jsonl", mode="record")
client = anthropic.Anthropic(http_client=httpx.Client(transport=transport))

response = client.messages.create(
    model="claude-3-7-sonnet-20250219",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Analyze quarterly revenue report."}],
)
print(response.content[0].text)
```

### 2. Deterministic $0 Replay in CI
```python
# 2. Replay locally or in CI without spending API tokens or waiting on network
transport = CassetteTransport("session.jsonl", mode="replay")
client = anthropic.Anthropic(http_client=httpx.Client(transport=transport))

# Instant response, zero cost, completely reproducible
response = client.messages.create(
    model="claude-3-7-sonnet-20250219",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Analyze quarterly revenue report."}],
)
```

### 3. Forking from Step 3
```python
from rerunner import fork

# Replay steps 1 through 3 from cassette; run step 4 live with your modified prompt
with fork("session.jsonl", step=3) as session:
    client = session.get_client()
    # Steps 1..3 replayed from tape
    # Step 4 executed live against model
```

### 4. Streaming SSE Replay
Rerunner records responses with `text/event-stream` headers as individual chunks and yields them through HTTPX's streaming interface during replay:

```python
import httpx
import openai
from rerunner import CassetteTransport

transport = CassetteTransport("agent_run.jsonl", mode="replay", chunk_delay_ms=20)
client = openai.OpenAI(
    api_key="not-used-during-replay",
    http_client=httpx.Client(transport=transport),
)

stream = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Summarize this report."}],
    stream=True,
)

for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="")
```

---

## 🛡️ Guarding External Side-Effects

Use `@side_effect` to prevent destructive actions (database writes, notifications, payment charges) during replay:

Both `@side_effect` and `@record_tool` match the call name and sanitized arguments. A different argument list raises `SideEffectError` if no matching call remains. Values that redact to the same placeholder are indistinguishable, so include a non-sensitive identifier when calls need distinct results. `@record_tool` sanitizes exception messages before saving them and raises the original exception to the live caller.

```python
from rerunner import side_effect


@side_effect(name="charge_customer")
def charge_card(user_id: str, amount: float) -> str:
    # Runs live during recording.
    # During replay, returns recorded result and never touches Stripe.
    # If no recorded call matches, fails closed by raising SideEffectError!
    return stripe.charge(user_id, amount)
```

---

## 🧪 Pytest Integration

Mark your tests with `@pytest.mark.rerunner`:

```python
import httpx
import openai
import pytest


@pytest.mark.rerunner("tests/fixtures/agent_run.jsonl")
def test_agent_decision(rerunner_transport):
    client = openai.OpenAI(http_client=httpx.Client(transport=rerunner_transport))
    completion = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": "Evaluate risk factor"}],
    )
    assert "low risk" in completion.choices[0].message.content.lower()
```

Run tests from the terminal:

```bash
# Run test suite in replay mode (0 network calls, $0 token cost)
pytest

# Re-record cassettes when prompts change intentionally
pytest --rerunner-record
```

---

## ⚡ 1-Line Client Wrappers

Wrap existing SDK clients directly:

```python
import anthropic
import openai
from rerunner.integrations import wrap_anthropic, wrap_openai

# Wrap Anthropic Claude client (sync or async)
client_claude = wrap_anthropic(anthropic.Anthropic(), "agent_run.jsonl", mode="replay")

# Wrap OpenAI client (sync or async)
client_openai = wrap_openai(openai.OpenAI(), "agent_run.jsonl", mode="replay")
```

For the optional Mistral Python SDK (`pip install mistralai`), wrap the client
before calling its sync or async chat methods. The two clients share one
cassette, including streaming responses and tool calls.

```python
from mistralai.client import Mistral
from rerunner.integrations import wrap_mistral_client

with Mistral(api_key="offline") as client:
    wrap_mistral_client(client, "cassettes/mistral.jsonl", mode="replay")
    reply = client.chat.complete(
        model="mistral-small-latest",
        messages=[{"role": "user", "content": "Hello"}],
    )
```

Record once with `mode="record"` and valid credentials. Replay uses the
existing cassette without contacting the provider.

Cohere (`pip install "rerunner[cohere]"`) works the same way, for `cohere.Client`, `cohere.ClientV2` and their async variants:

```python
import cohere
from rerunner.integrations import wrap_cohere

client_cohere = wrap_cohere(cohere.ClientV2(), "agent_run.jsonl", mode="replay")
```

For Ollama, record once with a local model. Run the same calls with `mode="replay"`
in CI without starting Ollama or pulling model weights. Both `ollama.Client` and
`ollama.AsyncClient` support buffered and streaming responses.

```python
import ollama
from rerunner.integrations import wrap_ollama

client = wrap_ollama(ollama.Client(), "ollama.jsonl", mode="record")
for part in client.generate(model="llama3.2", prompt="Hello", stream=True):
    print(part.response, end="")
```

### 1-Line Framework Adapters

#### 🤖 Model Context Protocol (MCP) Replay
Record and replay MCP tool invocations, prompts, and resources without spinning up local servers or subprocesses:

```python
from rerunner.integrations import RerunnerMCPClient, record_mcp_tool

# 1. Context manager for MCP tool calls
with RerunnerMCPClient("cassettes/mcp_agent.jsonl", mode="replay") as mcp:
    result = mcp.call_tool("read_file", {"path": "/workspace/data.json"})


# 2. Or decorate Python functions as deterministic MCP tools
@record_mcp_tool(name="fetch_weather")
def fetch_weather(city: str) -> dict: ...
```

In `mode="fork"`, `RerunnerMCPClient` replays through `fork_step` (inclusive) and records subsequent calls in place of the old tail. Once an MCP call joins a recording or fork, HTTP and MCP calls on that cassette share step numbers. HTTP-only sessions keep independent sync and async counters. Tool arguments and results go through `sanitize_payload` before recording. Pass `pii_redactor=` to the client for additional redaction. The live caller receives the original result, while replay returns the stored version.

#### 🤝 Microsoft AutoGen (AG2)
```python
from autogen import AssistantAgent
from rerunner.integrations import wrap_autogen_agent

assistant = AssistantAgent("assistant", llm_config=llm_config)
wrap_autogen_agent(assistant, "cassettes/autogen_debate.jsonl", mode="replay")
```

#### 🧠 Microsoft Semantic Kernel
```python
import semantic_kernel as sk
from rerunner.integrations import wrap_semantic_kernel

kernel = sk.Kernel()
# ... configure connectors ...
wrap_semantic_kernel(kernel, "cassettes/sk_flight.jsonl", mode="replay")
```

#### 🛡️ AWS Bedrock
```python
from rerunner.integrations import wrap_bedrock_client

# Direct HTTP client configured for Amazon Bedrock
client = wrap_bedrock_client(bedrock_client, "cassettes/bedrock.jsonl", mode="replay")
```

#### 🦜️🔗 LangChain & LangGraph State Checkpointing

```python
# 1. Multi-Agent State Checkpointing for LangGraph
from rerunner.integrations.langgraph import RerunnerCheckpointer, wrap_langgraph_graph

# Deterministically record or replay multi-agent cyclic decision graphs
app = wrap_langgraph_graph(workflow.compile(), "cassettes/langgraph.jsonl", mode="replay")
output = app.invoke({"messages": [("user", "Summarize research paper")]})

# 2. Or wrap LangChain chat models directly
from langchain_openai import ChatOpenAI
from rerunner.integrations import wrap_langchain_model

llm = wrap_langchain_model(ChatOpenAI(model="gpt-4o"), "cassettes/langchain.jsonl", mode="replay")

# 3. Or callback handler for graph nodes
from rerunner.integrations import RerunnerCallbackHandler

handler = RerunnerCallbackHandler("cassettes/langchain_callbacks.jsonl", mode="replay")
graph.invoke({"input": "research quantum computing"}, config={"callbacks": [handler]})
```

#### OpenAI Agents SDK: deterministic tool and handoff replay

Install the optional SDK: `pip install rerunner 'openai-agents>=0.30,<0.31'`.
Use model **names** on your agents and share a scoped `RunConfig` across
turns and handoffs. The adapter records model HTTP calls (Responses API by
default, or Chat Completions with `use_responses=False`) and the results of
explicitly decorated function tools into the same cassette.

```python
from agents import Agent, Runner, function_tool
from rerunner.integrations import openai_agents_session
from rerunner.side_effects import record_tool


@function_tool(failure_error_function=None)
@record_tool
async def lookup_booking(reference: str) -> str:
    return "confirmed"  # Replace with your application's lookup.


agent = Agent(
    name="Booking specialist",
    model="gpt-4.1-mini",
    tools=[lookup_booking],
)

# Use mode="record" once with OPENAI_API_KEY to record real model requests.
async with openai_agents_session("booking.jsonl", mode="replay") as config:
    result = await Runner.run(agent, "Check booking DEMO-123", run_config=config)
```

The SDK runs its normal orchestrator, while the cassette supplies model
responses and decorated tool results. Replay does not require an API key.
Unrecorded model requests or decorated tool calls fail closed; passing
`failure_error_function=None` prevents the SDK from converting that failure
into a model-visible error message. Tracing export is disabled for the scoped
run, and no SDK-wide default client is modified.

For deterministic replay, decorate each external function tool and make inputs
and outputs JSON-serializable. Tools whose outputs depend on mutable context
must externalize that state; tool bodies are not executed during replay. Custom
model objects, hosted/WebSocket transports, user hooks, guardrails and other
unwrapped external I/O are outside this adapter's guarantee. This is a replay
integration, not an execution sandbox. Review and scrub recorded cassettes
before sharing them.

See [the booking handoff example](examples/06_openai_agents_sdk.py) for a
two-agent workflow. The test suite exercises both HTTP APIs with real SDK
handoffs and tool execution against synthetic, network-free responses.

#### PydanticAI: structured output and function-tool replay

The optional OpenAI Chat integration is tested with
`pydantic-ai-slim[openai]==2.85.0` and `openai==3.77.0`.
These versions retain the legacy HTTPX compatibility path (deprecated in
PydanticAI 2.x, planned removal in 3.x). The adapter rejects other versions
before creating a session; broader SDK compatibility is not established.

```sh
pip install rerunner 'pydantic-ai-slim[openai]==2.85.0' 'openai==3.77.0'
export PYDANTIC_AI_NO_VERSION_CHECK=1
```

```python
from pydantic import BaseModel
from pydantic_ai import Agent
from rerunner.integrations import pydantic_ai_session
from rerunner.side_effects import record_tool


class Booking(BaseModel):
    reference: str
    status: str


@record_tool
async def lookup_booking(reference: str) -> str:
    """Read the booking status."""
    return "confirmed"  # Replace with your application's lookup.


# First use mode="record" with OPENAI_API_KEY to create a cassette.
async with pydantic_ai_session("booking.jsonl", model_name="gpt-4.1-mini", mode="replay") as model:
    agent = Agent(model, output_type=Booking, tools=[lookup_booking])
    result = await agent.run("Check booking DEMO-123")
```

The scoped model and explicitly decorated function tools share one cassette.
The SDK performs normal tool orchestration and output validation, while
replay supplies recorded HTTP responses and tool results without repeating
decorated I/O. Replay does not require an API key. Missing recorded requests
or tool executions fail closed. Keep all runs using the model inside the
context, and use serializable tool arguments and results.

Before starting your process, opt out of the SDK's independent update check
with `PYDANTIC_AI_NO_VERSION_CHECK=1` (or `DO_NOT_TRACK=1`); replay rejects
a missing opt-out and remote cassette URIs; use a local cassette file for
offline replay. It never changes process-wide settings. Do not enable
external instrumentation, telemetry exporters, unwrapped I/O tools,
custom model instances, or other out-of-band network calls in an offline
run: this adapter is not a sandbox and does not intercept those paths.
No Responses API, streaming, or non-OpenAI providers are claimed here.
Scrub recorded cassettes before sharing them externally.

#### LlamaIndex query engines, retrievers, and agents

The workflow wrappers support **llama-index-core 0.14.26** (the range
`>=0.14.26,<0.14.27`). They record and replay model and embedding requests sent
through the injected HTTPX clients. The engine or retriever runs normally on replay, so
you can regression-test retrieval and response synthesis offline. The existing
`LlamaIndexRerunnerHandler` remains available for callback event counting.

Pass a builder so the SDK objects can receive the scoped clients through their public
constructors. The OpenAI example and provider tests use
`llama-index-llms-openai==0.9.1` and `llama-index-embeddings-openai==0.8.0`.
A preconfigured index can supply its persisted nodes or local vector store to the builder.

```python
from llama_index.core import VectorStoreIndex
from llama_index.embeddings.openai import OpenAIEmbedding
from llama_index.llms.openai import OpenAI

from rerunner.integrations import wrap_llamaindex_query_engine


def build_engine(clients):
    embedder = OpenAIEmbedding(http_client=clients.sync)
    model = OpenAI(model="gpt-4o-mini", http_client=clients.sync)
    return VectorStoreIndex(nodes, embed_model=embedder).as_query_engine(llm=model)


with wrap_llamaindex_query_engine(build_engine, "rag.jsonl", mode="record") as engine:
    recorded = engine.query("What is in the knowledge base?")

with wrap_llamaindex_query_engine(build_engine, "rag.jsonl", mode="replay") as engine:
    replayed = engine.query("What is in the knowledge base?")
```

Use `wrap_llamaindex_retriever` with a builder returning a retriever and call
`retrieve()` or `aretrieve()`. For async calls, use `async with` and inject
`clients.async_client` via the provider's `async_http_client` argument. Consume
responses and streams within the scope. Tests can provide `httpx.MockTransport` via
`transport` and `async_transport`. For offline runs, make the tokenizer vocabulary
available locally before starting the scope.

`wrap_llamaindex_agent` accepts a builder returning a fresh `FunctionAgent` or
`ReActAgent` with statically registered tools. Use `async with` and call
`await wrapped.run(user_msg)`. An HTTP or tool replay miss raises
`LlamaIndexReplayError` before the wrapper returns an agent result, even when
LlamaIndex catches the original error. Tool bodies and tool callbacks are skipped
during replay. Tool inputs must be JSON-compatible. For an agent with tools, pass the
same `tool_fingerprint_key` of exactly 32 cryptographically random bytes when recording
and replaying. Keep it in your test secret store, separately from the cassette. Tool
entries store an HMAC-SHA256 fingerprint without raw arguments or the key. Credential
fields are excluded from the fingerprint so configured tool credentials can rotate.
Changing the fingerprint key requires re-recording, as do older unkeyed agent cassettes.
The replayed output omits `ToolOutput.raw_input` and preserves its content blocks
and JSON-compatible raw values, a raw SDK content block, or a list of raw SDK content
blocks. Pass tool credentials through `FunctionTool.partial_params` or closures and
keep them out of model prompts and tool schemas. Keep credentials out of tool results,
exceptions, and logs too. Output scrubbing is best-effort. In stored tool results,
the wrapper redacts recognized fields in structured data. In text, including exception
messages, it applies the cassette sanitizer and replaces literal string credentials
it can see in configured tool arguments. These checks can miss opaque or transformed
credentials, numeric credentials echoed under ordinary field names, and credentials
held only in closures. Tool code and SDK instrumentation can emit their own logs
outside the wrapper's control.

HTTP-backed agent recording supports buffered OpenAI-compatible Chat Completions
responses through the injected clients. Set `streaming=False` on the agent. Recording
stops before saving model responses with recognized credential fields in tool arguments,
malformed arguments, or arguments that the cassette sanitizer would change. At tool
dispatch, both HTTP-backed and in-process models are blocked from supplying recognized
credential fields before their arguments are combined with configured tool parameters.
The check covers nested fields regardless of value type. A secret supplied under an
ordinary input name is indistinguishable from ordinary model data.

Supported scopes are local cassettes in explicit record or replay mode. Use a
separate cassette path for each concurrent recording. Dynamic tool
retrievers, custom agent subclasses, multi-agent workflows, context-aware tools,
custom ReAct output parsers, and custom structured-output callbacks are rejected.
The agent wrapper exposes the awaited SDK result. Workflow event streams are outside
this interface. Recording covers the
injected provider clients and registered tool calls. Other network I/O, such as
calls by a remote vector store or a provider that uses a different client, is outside
the replay scope.

---

## ⚡ Official GitHub Action

Add zero-latency deterministic caching and automated token savings reports to your GitHub Actions CI with 3 lines:

```yaml
- name: Checkout Code
  uses: actions/checkout@v4

- name: Rerunner CI Replay & Cache
  uses: aakash1552005/rerunner@main
  with:
    cassette-dir: 'tests/cassettes'
    report-savings: 'true'
```

Optionally enable a recorded cost regression gate by preparing a trusted baseline
directory (for example, cassettes from the base commit in a separate checkout)
and candidate cassettes before invoking the action:

For example, in a pull request job after checking out the candidate and installing
Rerunner:

```yaml
- uses: actions/checkout@v4
  with:
    ref: ${{ github.event.pull_request.base.sha }}
    path: .rerunner-baseline
    persist-credentials: false

- uses: aakash1552005/rerunner@main
  with:
    cassette-dir: 'tests/cassettes'
    cost-baseline-dir: '.rerunner-baseline/tests/cassettes'
    cost-tolerance-pct: '15'
```

The opt-in gate runs before cassette cache restoration. It compares mean recorded
tokens and estimated USD per cassette, using the same current pricing configuration
for both sets. Keep the workload and relative cassette paths identical; matching
paths do not prove semantic equivalence, so the caller must ensure the scenarios
are comparable. For an enforced policy, keep the baseline, comparator and pricing
configuration trusted by the caller. All HTTP responses must have explicit, valid recorded input and output
token counts with consistent totals (including separately reported cache tokens).
Total-only usage, mixed non-model HTTP traffic, unsupported streaming usage formats,
corrupt or missing cassettes make the comparison unavailable rather than treating
missing data as zero or using blended rates for incomplete usage.
Nonzero nested cache hits (`prompt_tokens_details.cached_tokens` or
`input_tokens_details.cached_tokens`) are rejected: the existing estimator
does not price these included input tokens correctly. Explicit zero nested hits
are accepted. Custom pricing must specify both numeric, finite, non-negative
rates; incomplete, invalid or conflicting entries fail the gate instead of
silently falling back. This stricter validation applies only to cost regression,
not to the existing savings reports.
No model requests are made. USD values are estimates (including reference-rate
fallbacks), not actual billed costs or offline replay costs.

The gate writes a Markdown comparison to the GitHub step summary and exits nonzero
if either metric increases by more than the tolerance (exact threshold is allowed;
estimated USD comparisons allow relative floating-point noise of 1e-12 at the boundary).
A positive value against a measured zero baseline is a regression with no defined
percentage. Missing or invalid comparisons also fail the gate. Without the baseline
input the original action behavior is unchanged. Run locally with
`rerunner cost-regression .rerunner-baseline/tests/cassettes tests/cassettes --tolerance-pct 15`.

Automatically renders an executive savings table directly on your GitHub Actions summary:

| Metric | Offline Replay | Live API Estimate | Savings / Benefit |
| :--- | :---: | :---: | :---: |
| **Total Steps Replayed** | `124` | `124` | 100% Deterministic |
| **HTTP / Model Calls** | `88` | `88` | Zero flaky fails |
| **Tokens Replayed** | `142,500` | `142,500` | **100% Token Savings** |
| **Estimated Cost** | **$0.00** | ~$0.7125 | **Saved ~$0.7125** |
| **CI Execution Time** | **0.8s** | ~48.2s | **~47.4s Faster** |

---

## 🔒 Automated Secret & URL Sanitization

Rerunner automatically redacts sensitive data before persisting cassettes:
* **Anthropic Keys** (`sk-ant-...`) $\rightarrow$ `[REDACTED_ANTHROPIC_KEY]`
* **OpenAI Keys** (`sk-proj-...`, `sk-...`) $\rightarrow$ `[REDACTED_OPENAI_KEY]`
* **Google API Keys** (`AIza...`) $\rightarrow$ `[REDACTED_GOOGLE_API_KEY]`
* **URL Query Parameters** (`?key=...`, `?api_key=...`, `?token=...`) $\rightarrow$ `[REDACTED_API_KEY]`
* **Authorization Headers** (`Bearer ...`) $\rightarrow$ `Bearer [REDACTED_TOKEN]`
* **Credit Cards** (validated with Luhn checksum) $\rightarrow$ `[REDACTED_CREDIT_CARD]`
* **JSON Structure Preservation**: Numeric fields (like `"created": 1730000000`) remain valid numbers.
* **Streamed Responses**: SSE chunks are checked against the sanitized joined text, so a value split across network chunks is still redacted. The placeholder lands in the chunk where enough of the value has arrived to recognise it (normally the chunk where it completes), earlier fragments become empty chunks, other chunks are untouched, and chunk counts stay aligned with recorded delays.
* **Colliding Keys**: when two JSON keys sanitize to the same placeholder, later ones get a `#2`, `#3` suffix so no record is dropped. Names of keys that are not redacted are never reused for a suffix.

### Optional Sether backend

Install the `sether` extra to run [Sether](https://pypi.org/project/sether/) detectors after the built-in patterns. Nothing changes unless `pii_redactor` is set, and `sether` is never imported on the default path.

```bash
pip install "rerunner[sether]"
```

```python
from rerunner import CassetteTransport, SetherRedactor

transport = CassetteTransport(
    "cassettes/support_agent.jsonl",
    mode="record",
    pii_redactor=SetherRedactor(),
)
```

`Session`, `record()` and `fork()` accept the same `pii_redactor` argument.

* **Entities**: `EMAIL_ADDRESS`, `PHONE_NUMBER`, `CREDIT_CARD` and `US_SSN`, emitting the same `[REDACTED_*]` placeholders. `IP_ADDRESS` stays on the built-in version-aware regex. Select a subset with `SetherRedactor(entities=[...])`.
* **What it adds**: international `+` phone numbers for any country, Luhn-valid 13 to 19 digit cards (for example 15-digit Amex), and emails whose TLD is longer than seven characters. `US_SSN` adds nothing beyond the built-in pattern and is accepted for entity selection only.
* **Phone regions**: `PHONE_NUMBER` matches international numbers only by default. `SetherRedactor(phone_regions=["NG", "GB"])` also matches national formats for those countries (ISO 3166-1 alpha-2), at the cost of more false positives on bare 10-digit identifiers.

---

## 💻 CLI Commands

Run replay-marked pytest tests automatically during development:

```sh
rerunner watch
rerunner watch --path src --path tests --path cassettes --debounce 0.5
rerunner watch --test-target tests/test_agent.py::test_booking
```

Start from your project's working directory. The command first runs the
selected tests in replay mode, then polls `src/`, `tests/`, `cassettes/`
and a locally configured cassette directory for changes. Repeat `--path`
to replace the default watched paths, including individual files. Directory
polling watches Python files and supported cassette extensions, skips
common generated directories and symbolic links, and compares file metadata
rather than reading file contents. Paths and explicit test targets must
stay inside the project. Use narrower paths for very large trees.

The watcher coalesces saves until the quiet period (`--debounce`, default
0.5 seconds) after the most recent observed change; the polling interval
defaults to 0.25 seconds. It runs one test process at a time and retains
observed changes that occur while tests are running for the next run. An
isolated change to existing conventionally named test files under `tests/`
runs those files; other changes (including source, cassette, deletion or
`conftest.py`) conservatively run the normal marked suite. Repeat
`--test-target` to constrain every run to specific paths or node IDs.
There is no guessing which cassette a test depends on.

Each child runs pytest with `--rerunner-mode replay -m rerunner` and
`RERUNNER_MODE=replay`. Only tests selected by the `rerunner` marker
are executed; mark fixture-only tests to include them. The watch execution
profile ignores inherited PYTEST_ADDOPTS and project addopts so options such
as --collect-only or --setup-only cannot silently prevent test execution.
Other pytest project settings (including testpaths) are preserved. A
temporary JUnit report distinguishes a passing result from no selected
tests, all skipped results (including expected failures), and invalid
reports. Reports containing DTDs or larger than 16 MiB are invalid.
These outcomes are reported separately with elapsed time, and watching
continues on the next change. Press Ctrl+C to stop. Tests that write watched
files may trigger additional runs. Polling cannot detect transient edits
that are already reverted when sampled. This command is not a sandbox:
pytest collection and test code are trusted local code, and unwrapped I/O
or remote cassette backends are not prevented by replay mode.

`rerunner completion <shell>` prints a tab-completion script to standard output.
To enable completion for the current session, run the command for your shell.

| Shell | Command |
| --- | --- |
| Bash | `source <(rerunner completion bash)` |
| Zsh | `source <(rerunner completion zsh)` |
| Fish | `rerunner completion fish \| source` |
| PowerShell | `rerunner completion powershell \| Out-String \| Invoke-Expression` |

For persistent completion, add the same command to your shell’s startup file
after `rerunner` is on `PATH`. In Zsh, load `compinit` first.

```bash
# Calculate CI cost reductions, token savings, and generate GitHub step summaries
rerunner cost tests/cassettes --ci-summary

# Audit system dependencies, environment variables, and active transports
rerunner doctor

# Audit recorded cassettes for broken hash chains and unredacted secrets
rerunner doctor session.jsonl session.jsonl.zst session.jsonl.gz

# Scrub secrets and re-sign cryptographic SHA-256 hash chains across existing cassettes
rerunner scrub session.jsonl

# Preserve supported PII formats using deterministic synthetic values
rerunner scrub session.jsonl --pseudonymize --output synthetic.jsonl

# Launch interactive terminal flight deck to visually inspect multi-turn agent steps
rerunner tui session.jsonl

# Inspect cassette details, step sequences, and metadata
rerunner inspect session.jsonl

# Compare prompt and response divergences between two cassettes with drift detection
rerunner diff session_v1.jsonl session_v2.jsonl --fail-on-drift

# Verify cryptographic SHA-256 and HMAC-SHA256 integrity chains
rerunner verify session.jsonl

# Verify every cassette in a directory (recursive); exits 1 on the first failure
rerunner verify cassettes/

# Export cassette into OpenTelemetry (OTel) OTLP trace JSON format
rerunner export-otel session.jsonl -o session.otel.json

# Export recorded conversations into fine-tuning & evaluation datasets
# Formats: openai, sharegpt, huggingface, promptfoo, deepeval
rerunner export-eval session.jsonl -o session.eval.jsonl --format openai
rerunner export-eval session.jsonl -o session.promptfoo.yaml --format promptfoo
rerunner export-eval session.jsonl -o session.deepeval.json --format deepeval

# Visually play back agent execution steps in terminal with Rich styling
rerunner play session.jsonl

# Export a self-contained interactive HTML flight trace (zero CDN)
rerunner inspect session.jsonl --export-html trace.html

# Start cross-language HTTP/SSE replay proxy for TypeScript, Go, Rust, or Docker agents
rerunner serve session.jsonl --mode replay --port 8080

# Replay 50 concurrent copies of a recorded HTTP session locally
rerunner load-gen session.jsonl --concurrency 50 --json

# Start stdio MCP server or auto-configure Claude Code, Cursor, and Codex
rerunner mcp
rerunner setup --clients claude,cursor,codex

# Merge sharded cassettes into one re-numbered, SHA-256-chained cassette
rerunner merge shard1.jsonl shard2.jsonl -o combined.jsonl

# Filter HTTP entries by model identifier or endpoint URL, not prompt text
rerunner filter session.jsonl gpt4o.jsonl --model gpt-4o

# Generate Ed25519 keys and sign/verify a cassette Merkle root
rerunner keygen -o .keys
rerunner sign session.jsonl --private-key .keys/rerunner_ed25519.key
```

In a color-capable terminal, `rerunner diff` highlights added steps in green and
removed steps in red. Redirected output stays plain; set `NO_COLOR=1` to disable
colors in the terminal.

With `--pseudonymize`, scrub replaces recognized emails, UUIDs, US SSNs and
Luhn-valid 16-digit card strings with deterministic synthetic values. Emails use
the reserved documentation domain `example.org` so Pydantic `EmailStr` accepts
them. Credentials, sensitive headers, query parameters and matching payload keys, plus custom redaction
patterns still use redaction; unsupported PII continues to use existing
redaction where detected. The default scrub mode is unchanged.

Use `RERUNNER_PSEUDONYM_SEED` with a private, high-entropy seed for sensitive
work; `--seed` is useful for synthetic tests but is visible in command history
and process arguments. Without a seed the existing public default is used.
Pseudonymization is not anonymization, and the strict leak scanner intentionally
continues to flag PII-shaped synthetic values. Review the output before sharing.
The original request matching keys are retained, as in ordinary scrub, so replay
with the original test requests remains possible; this does not re-key requests
for a new pseudonymized input corpus. `--dry-run` does not write output.

### Cassette health and usage

```bash
rerunner stats session.jsonl
rerunner stats tests/cassettes --json
```

Point `stats` at a local file or a directory of recordings. It scans supported
files recursively, including gzip and Zstandard, without contacting providers
or changing the cassettes. A missing, empty or unreadable input fails the
command instead of printing partial totals.

The JSON report keeps the single-file model totals in `models` and adds
`provider_models` for endpoint and model breakdowns. Unrecognized endpoints
share the `unknown` label. Costs use the existing model pricing estimates.
Latency percentiles use individual positive recorded chunk-delay sums across
all files. CSV keeps its model rows and total row. Both `stats` and `cost`
estimate HTTP time saved using a positive recorded chunk-delay sum when
available, otherwise the same 1.8-second fallback; this is not a measured
end-to-end runtime. Tool durations are separate and excluded from that HTTP
estimate. Models with missing usage still count as calls. `estimated_tokens_saved`
remains a text-length heuristic, not the observed `total_tokens`.

Gemini terminal SSE does not require a `[DONE]` sentinel: every observed
candidate must finish and valid cumulative `usageMetadata` including the
reported total must arrive at or after that point. Counters cannot decrease
or be erased by a terminal snapshot. Incomplete/failed streams do not contribute usage. Gemini
input includes tool-prompt tokens; output includes thought tokens, and cached
content is a subset of prompt tokens rather than extra input. Cost uses the
existing reference-rate estimate with cache tokens counted once, not a provider
invoice. The recorded `totalTokenCount` is kept separately. For known Gemini
and Bedrock POST inference routes the model ID can also come from the URL path,
including unsuccessful responses without a model field.

- `mcp_steps` counts tools marked `mcp:` within `tool_steps`.
- Chat Completions streams need a single final usage chunk and `[DONE]` to
  count toward token and cost totals. Partial or ambiguous usage is ignored.
- `status_codes` counts recorded HTTP responses. `timeouts` counts 408/504
  responses and recorded timeout exceptions. A `stream_aborts` event requires
  an explicit terminal stream fault. These counters can overlap.
- `storage.compression_ratio` divides total uncompressed bytes by total bytes on disk.

### SQLite metrics export

```bash
rerunner export-metrics session.jsonl -o session.metrics.sqlite3
sqlite3 session.metrics.sqlite3 "SELECT entry_type, COUNT(*), SUM(total_tokens) FROM steps GROUP BY entry_type;"
```

Export one existing local cassette (including gzip or Zstandard) into a **new**
SQLite database. The cassette remains unchanged; the database is for offline
analysis, not replay storage. Existing output paths and symlink inputs are
rejected. The destination filesystem must support hard links; an unsupported
filesystem fails without publishing a partial output. The source uses the same streaming reader as `stats`, not a separate
integrity verification; use `rerunner verify` when needed.

Schema version 1 is recorded in `PRAGMA user_version` and the single-row
`session` table (`id`, `schema_version`, `created_at` in epoch seconds and
the recorded `sanitized` flag; missing metadata is NULL). The `steps` table holds a one-based `ordinal`
in file order, recorded `step`, `entry_type`, `http_call` (a complete request
and response), `http_status_code`, and prompt, completion, total, cache
creation/read and reasoning token counts. `http_latency_ms` is the sum of
recorded chunk delays when positive (the same samples as `stats`), not an
estimated live duration. `tool_duration_ns` is a distinct measured duration
on tool or side-effect entries. Missing evidence is SQL NULL; if the usage
parser yields only zero counts, all token fields are NULL. Use
`COALESCE(SUM(total_tokens), 0)` for parity with the stats total.

The export deliberately excludes raw headers, URLs, bodies, credentials,
agent IDs, model names, tool names, exception text and hashes. Recorded
numeric measurements and timestamps may still be sensitive; review the
database before sharing. No network is needed.

### Observed OpenTelemetry data

`export-otel` stays file-only. New `@record_tool`, `@side_effect` and live MCP calls store a monotonic
`tool_duration_ns` alongside the call start timestamp. The optional key is omitted
when unknown, preserving existing hash chains. Use an updated reader for newly
timed recordings. Older entries and calls without timing evidence become point
spans marked `rerunner.timing=unknown` and contribute no latency samples.
This includes simulated MCP results and opaque LlamaIndex recordings.
The session span bounds the recorded events. It does not measure total runtime.

For OpenAI Chat Completions, Responses (including complete terminal SSE events),
Anthropic Messages JSON, Gemini generate-content routes, and the exact Groq
and OpenRouter chat-completion routes, available model and usage attributes
come from the recording. Missing or invalid usage is never estimated. Recorded cache
tokens are included once.

After the session ends, use a trusted collector explicitly:

```python
import httpx
from rerunner import Cassette
from rerunner.otel import send_otlp

with httpx.Client(base_url="http://localhost:4318") as client:
    send_otlp(Cassette.load("session.jsonl"), client=client)
```

This posts OTLP JSON traces and, when measured, per-tool
[`gen_ai.execute_tool.duration`](https://github.com/open-telemetry/semantic-conventions-genai/blob/2094b1f7788e73dad56a0d13de1a430dbd6f3712/docs/gen-ai/registry/metrics/gen_ai.execute_tool.duration.md)
delta histograms in seconds. Use `rerunner.otel.export_tool_metrics` for offline
inspection. Review agent, tool and model names before sharing. A second export
can duplicate samples. A failed metrics POST does not roll back an accepted trace.

### Exporting cassettes to Promptfoo and DeepEval

Export recorded OpenAI, Anthropic, or Gemini chat and tool-calling turns directly into
Promptfoo test suites (YAML 1.2) or DeepEval `LLMTestCase` JSON fixtures using the CLI or
Python helpers (`export_promptfoo`, `export_deepeval`):

```bash
rerunner export-eval session.jsonl --format promptfoo -o tests.promptfoo.yaml
rerunner export-eval session.jsonl --format deepeval -o cases.deepeval.json
```

```python
from rerunner.eval_exporter import export_deepeval, export_promptfoo

export_promptfoo("session.jsonl", "tests.promptfoo.yaml")
export_deepeval("session.jsonl", "cases.deepeval.json")
```

Load the exported Promptfoo file directly from `promptfooconfig.yaml`:

```yaml
prompts:
  - "{{messages}}"
providers:
  - openai:gpt-4o
tests: tests.promptfoo.yaml
```

Use your own `run_agent` function to supply `actual_output`. DeepEval reads the recorded
answer and tool calls as `expected_output` and `expected_tools`.

```python
import json
from pathlib import Path
from deepeval.test_case import LLMTestCase, ToolCall

raw_cases = json.loads(Path("cases.deepeval.json").read_text(encoding="utf-8"))
test_cases = []
for item in raw_cases:
    kwargs = dict(item)
    if "expected_tools" in kwargs:
        kwargs["expected_tools"] = [ToolCall(**t) for t in kwargs["expected_tools"]]
    test_cases.append(LLMTestCase(**kwargs, actual_output=run_agent(item["input"])))
```

Exported Promptfoo and DeepEval fixtures preserve system instructions, normalized message
history, tool arguments/results, and tool-only responses (including OpenAI `content: null`),
and omit HTTP headers and request URLs. Review message content and tool arguments for
sensitive data before sharing an export. For tool-only responses the Promptfoo equality
check expects a JSON string containing the ordered tool names and arguments. Adapt your
provider output to that format before running the assertion.

### Deterministic chaos scenarios

```bash
rerunner chaos cassettes/agent.jsonl --rate-limit-rate 0.20 --retry-after 2.5 \
  --latency-jitter-ms 250 --seed 42 -o cassettes/agent-chaos.jsonl
```

Compile deterministic HTTP errors, delayed responses, and interrupted SSE
streams into a new offline replay cassette. YAML rules target recorded steps
or URLs and can combine seeded probabilities with bounded latency. The
original cassette and its integrity chain remain unchanged. Replay the
generated cassette using the usual sync/async transports or local proxy.
See [Chaos engineering](docs/CHAOS_ENGINEERING.md) for policy examples,
timeout behavior, and retry/fallback limitations.

### Synthetic cassette fault injection

```bash
rerunner fuzz synthetic.jsonl -o synthetic-429.jsonl --strategy rate-limit --seed 42 --rate 0.5
rerunner fuzz synthetic.jsonl -o synthetic-context.jsonl --strategy context-spill
rerunner fuzz synthetic.jsonl -o synthetic-corrupt.jsonl --strategy corrupt-json
rerunner fuzz synthetic.jsonl -o synthetic-abort.jsonl --strategy stream-abort
```

Use only sanitized, local, uncompressed JSONL cassettes. The output must be a
new file in an existing directory. The command verifies the input hash chain,
preserves request keys and entry ordering, regenerates the output hash chain,
and never contacts an upstream provider. It emits eligible, mutated and total
entry counts as JSON. `--rate` is a probability per eligible entry (0 to 1),
not a fixed percentage. The same source bytes, seed and options produce the
same output bytes.

`rate-limit` (HTTP 429 with Retry-After) and `context-spill` (HTTP 400) support
successful POST responses from the canonical OpenAI Chat Completions, OpenAI
Responses and Anthropic Messages endpoints. `corrupt-json` truncates one
valid string-encoded function argument in a buffered OpenAI Chat Completions
or Responses payload while preserving the outer JSON envelope. Other
providers, already-failed responses, and unsupported argument representations
are not mutated. A strategy with no eligible entries fails without writing
an output. These are synthetic representative error fixtures, not a guarantee
of every provider's possible response.

`stream-abort` supports text SSE streams with at least two recorded characters
at the same three endpoints. It retains the first half of the recorded text (on Unicode character
boundaries), preserving the retained chunk delays, and marks the response
with `terminal_stream_fault: "connection_drop"`. Sync and async HTTPX replay
yield the prefix then raise `httpx.RemoteProtocolError`; proxy replay sends an
incomplete HTTP/1.1 chunked response and closes the connection without a
terminating chunk. Normal streams still end normally.

The optional fault field is omitted entirely when unset, so existing serialized
entries and their SHA-256/HMAC chains remain unchanged. Fault-injected cassettes
require a reader that supports the new field: older integrity-checking readers
reject the changed hash, and older readers with verification disabled may
ignore the field and replay an ordinary EOF. Use the supported HTTPX or proxy
replay paths to exercise the injected transport failure. This does not change
record-mode capture of real transport failures.

### Synthetic load generation

`rerunner load-gen` replays the HTTP interactions of a local, integrity-checked
cassette once per concurrent session (1–100). Each session uses an independent
replay-only mock proxy bound to loopback, preserving the order of its HTTP
requests and isolating its replay cursors. No provider requests or redirects are made, recorded request headers are not
forwarded, and tool executions or side effects are not performed. Non-HTTP steps
are counted as skipped. Unsupported HTTP methods or base64 responses are rejected
before the run. Strict request matching is used: a cassette whose sanitized
request no longer matches its recorded key is reported as a replay mismatch.

Use `--timeout` to set the socket I/O timeout in seconds (default: 10).
The report contains request counts, HTTP errors (non-2xx recorded responses),
replay mismatches, transport errors, end-to-end throughput (including mock server
startup and shutdown), and nearest-rank p50/p95 request latency. The latency
includes the complete response read, including streamed content; recorded
timing is not simulated. Use `--json` for CI automation. The command exits
nonzero on invalid input or any failed request. This measures the local replay
stack, not the live provider or the agent's decision-making performance.

### Pre-commit cassette security audit

Install [pre-commit](https://pre-commit.com/), then add the official hook to your project's
`.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/aakash1552005/rerunner
    rev: v0.3.2
    hooks:
      - id: rerunner-doctor
```

Run `pre-commit install` to check staged `.jsonl`, `.zst`, and `.gz` cassettes before commits.
The hook exits nonzero if any cassette cannot be loaded, fails its SHA-256 integrity chain,
or contains patterns matching unredacted API keys or PII. Set `RERUNNER_HMAC_KEY` when
verifying HMAC-signed cassettes; without that key, the check is SHA-256 integrity only and
does not provide HMAC-based tamper resistance. The check reports issues but never edits cassettes.

---

## 🤝 Contributing & Community

We are building a welcoming, world-class community for agent reliability and deterministic testing:

* 🗺️ **[Contributor Quest Board](CONTRIBUTING.md#contributor-quest-board)**: Pick up beginner, intermediate, or advanced open-source quests.
* 🛠️ **Developer Setup**: Read [CONTRIBUTING.md](CONTRIBUTING.md) for quick setup and testing guides.
* 🏷️ **Starter Issues**: Look for tasks labeled [`good first issue`](https://github.com/aakash1552005/rerunner/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).
* 🗺️ **Roadmap**: Check [ROADMAP.md](ROADMAP.md) for upcoming milestones and RFCs.
* 📜 **Governance**: Review [GOVERNANCE.md](GOVERNANCE.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
* 🏆 **Contributor Hall of Fame**: Every merged PR is celebrated in [AUTHORS.md](AUTHORS.md) and official release notes!

---

### Condensed cassette audits

Use `rerunner doctor session.jsonl session.jsonl.gz --summary-only` (or `-s`) for aggregate CI output instead of per-cassette detail.

The summary reports **Total Cassettes**, **Passed**, **Failed**, and **Compromised**. Failed includes invalid integrity, detected sensitive data, and missing/unreadable files. Compromised is a subset of Failed: an inspected cassette with invalid integrity or detected secrets/PII; missing/unreadable files are not presumed compromised. Any failure returns exit code 1. With no cassette paths, the original environment diagnostic is displayed, even with `-s`.

For GitHub code scanning, run `rerunner doctor tests/cassettes/*.jsonl* --format sarif > doctor.sarif` from the repository root.
The command writes one SARIF 2.1.0 report to stdout and exits with status 1 if any cassette fails the audit. Run the upload step even on failure.
Findings identify files by path and report unreadable files, integrity failures and potential sensitive data without including payloads or exception text.
This format requires cassette paths and cannot be combined with `--watch` or `--summary-only`.

## 📜 License

Rerunner is licensed under the [Apache 2.0 License](LICENSE).
