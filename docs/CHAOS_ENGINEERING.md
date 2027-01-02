# Deterministic chaos testing

Test how an agent handles HTTP 429/5xx, delayed responses, and interrupted
server-sent events (SSE), without using a live model or changing a golden
recording. A chaos scenario compiles into a **new cassette** with the same
request keys, event order, and tool results as the source. Replay that variant
using the existing HTTPX transports, pytest plugin, or local replay proxy.

## Quick start

Record a sanitized successful workflow that includes any repeated requests
and fallback calls your recovery path is expected to make. Then run:

```bash
rerunner chaos cassettes/agent.jsonl -o cassettes/agent-faults.jsonl \
  --rate-limit-rate 0.20 --retry-after 2.5 --latency-jitter-ms 250 --seed 42
```

The command prints JSON counts for total, eligible, mutated, HTTP errors,
stream drops, and delayed exchanges. The default output is
`<source-stem>.chaos.jsonl`. It never overwrites an existing output or calls
a network provider. Retry-After is rounded up to a whole number of seconds,
as required for an HTTP delay-seconds header. The rate is an independent
probability per eligible entry, not an exact percentage.

In a test, replay the generated variant:

```python
from rerunner import replay

with replay("cassettes/agent-faults.jsonl") as session:
    with session.get_client() as client:
        # Model or tool endpoint and request must match the recorded workflow.
        response = client.post("https://example.test/v1/completions", json={"prompt": "hello"})
        if response.status_code == 429:
            delay_seconds = int(response.headers["retry-after"])
            # Assert the agent applies delay_seconds to its retry policy
            # (use an injected sleeper rather than waiting in unit tests).
        else:
            response.raise_for_status()
```

The cassette must contain the requests after a retry or fallback. A request
that wasn't recorded still fails closed; chaos does not synthesize successful
responses or enable network access. Each HTTPX replay transport honors
synthetic pre-response latency separately from recorded stream chunk timing.
If the configured read timeout is shorter than the synthetic delay,
the transport raises `httpx.ReadTimeout` instead of returning the response.
This also applies to explicit timeout values passed through the patched
`requests` (scalar or connect/read pair) and `aiohttp` clients
(the smaller enabled total or socket-read timeout; an explicit zero disables
the aiohttp timer).
Async replay awaits the delay, so unrelated coroutines need not block. For
local HTTP proxy replay, the explicit synthetic delay is applied before
response headers even when original chunk timing is disabled.

## Versioned YAML scenarios

Install the optional YAML dependency: `pip install 'rerunner[chaos]'`.

```yaml
version: "1.0"
seed: 1337
rules:
  - match:
      step: 2
      entry_type: http
    action:
      inject_status: 429
      headers:
        Retry-After: "3"
      body: '{"error":{"message":"Rate limit exceeded"}}'
  - match:
      url_contains: completions
    probability: 0.15
    action:
      drop_stream_chunk_at: 5
  - latency:
      min_ms: 100
      max_ms: 600
```

```bash
rerunner chaos cassettes/agent.jsonl --config scenario.yaml -o cassettes/chaos.jsonl
```

- Matching uses the original recorded step and sanitized URL substring.
  All supplied matching criteria must match. Tool and side-effect records
  are preserved. Omitting a match selects all HTTP exchanges.
- `inject_status` accepts HTTP 400–599. Custom response headers and bodies
  are optional and are sanitized before writing. Transport framing headers
  cannot be supplied. Use provider-specific JSON in the body if an SDK
  expects a particular error envelope.
- `drop_stream_chunk_at: N` retains exactly N original text SSE chunks
  and raises a terminal connection error, rather than a successful EOF.
  N must leave at least one original chunk unconsumed. Buffered,
  binary, non-SSE or already interrupted responses are ineligible.
- Response faults are exclusive: the first selected applicable action
  wins. Latency rules can combine; total synthetic delay per exchange is
  capped at 60 seconds, including any preexisting synthetic delay.
- The same input, policy and seed produce byte-identical output. Rules are
  evaluated in file order; a different seed can produce a different variant.
  An unmatched scenario fails without creating an output file.
- A YAML configuration and inline fault flags are mutually exclusive.
  `--seed` can override a YAML seed.

## Integrity and compatibility

Only local, sanitized, uncompressed JSONL/JSON cassettes are accepted.
The source hash chain is verified before mutation, all modified entries
are re-chained, and the candidate output is validated before publication.
Older cassettes omit the optional `synthetic_delay_ms` field and retain
their original serialized representation and digests. Chaos variants
containing latency require a Rerunner version that understands that field.
The feature models synthetic HTTP faults, not actual vendor outages,
TCP-level traffic shaping, or an agent's arbitrary external side effects.
Use Rerunner's existing `@record_tool` / side-effect guards for those.
