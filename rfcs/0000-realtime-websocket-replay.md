# RFC 0000: Deterministic bidirectional WebSocket recording and replay

* **RFC PR:** This proposal
* **RFC discussion:** [#293](https://github.com/aakash1552005/rerunner/issues/293)
* **Target Release:** To be agreed with maintainers
* **Author(s):** @S-hil
* **Status:** Draft
* **Created:** 2026-12-30
* **Related issue:** [#113](https://github.com/aakash1552005/rerunner/issues/113)

## 1. Summary

Extend Rerunner beyond request/response HTTP and unidirectional SSE to capture
bidirectional WebSocket messages, their ordering, connection lifecycle and timing.
An explicitly scoped Python client adapter would record real Realtime API
conversations once, replay them hermetically in CI, and exchange the same fixture
with an optional local WebSocket endpoint for non-Python clients. The proposal
keeps cryptographic cassette verification, sanitization, and deterministic replay
as first-class constraints instead of attempting to tunnel WebSockets through
HTTPX's HTTP-only transport.

## 2. Motivation & Enterprise Problem Statement

Voice and other full-duplex agents use WebSockets, e.g., OpenAI Realtime and
Gemini Live. These interactions include client audio, server deltas, tool calls,
interrupts and acknowledgements. SSE replay cannot represent the causal
interleaving of both directions. A naive mock that emits all recorded server
messages immediately can hide races, turn-taking defects, interruption failures,
or a model response emitted before the client request it depended on.

Teams testing conversational agents need deterministic regressions and fault
reproduction without repeated API calls or production customer recordings. This
extends Rerunner's existing agent CI workflow to another transport class rather
than introducing a second recorder.

## 3. Detailed Technical Specification

### 3.1 Public API design (proposal; names open to feedback)

Start with an explicit context manager rather than global monkey-patching:

```python
from rerunner.integrations.websocket import websocket_session

async with websocket_session(
    "cassettes/synthetic-voice.jsonl",
    mode="replay",
    timing="instant",  # or "recorded"
) as ws:
    async with ws.connect("wss://example.test/realtime") as connection:
        await connection.send('{"type":"session.update","session":{}}')
        event = await connection.recv()
```

The async interface is first; add a sync client with the same protocol only
after semantics stabilize. Connect options and subprotocols should mirror the
supported upstream `websockets` library surface, not pretend to support arbitrary
SDK-specific extensions. Explicitly accept record/replay only initially; no
implicit network fallback or fork mode. Invalid mode overrides, missing
cassettes and mismatched sends fail before opening any network connection in
replay. Context cancellation releases transports and wakes blocked receivers.

A later local proxy can expose a replay-only `ws://127.0.0.1:<port>/realtime`
endpoint. Cross-language clients must use a configured cassette or connection
selector; this is not a general-purpose outbound proxy, TLS MITM or an open
relay. An optional native SDK example for OpenAI Realtime and Gemini Live
should validate the public adapter without live credentials.

### 3.2 Data models & architecture

Proposed additive cassette variants:

| Entry type | Required WebSocket fields |
| --- | --- |
| `ws_open` | Stable connection ID, sanitized endpoint, selected subprotocol |
| `ws_send` | Connection ID, message kind, typed payload or digest, elapsed nanoseconds |
| `ws_recv` | Connection ID, message kind, typed payload or digest, elapsed nanoseconds |
| `ws_close` | Connection ID, close initiator, close code, sanitized reason |
| `ws_error` | Connection ID, bounded classified transport error, elapsed nanoseconds |

These are application messages, not raw RFC 6455 network frames: the dependency
handles fragmentation, ping/pong and wire protocol correctness. Capture distinct
text versus binary message boundaries, direction, and order. Never serialize
a live exception object, arbitrary repr, raw authorization headers, or client
cookies. Use stable per-connection identity allocated by the recorder, not a
provider-specific session ID. Mixed HTTP/tool/WS entries share the existing
cassette integrity chain; serialize the optional payload only for new entry
types so legacy entries retain exactly their previous canonical bytes. Older
readers reject unknown event types rather than silently ignore them.

```
  SDK / explicit client
      | send / recv / close
  scoped transport (record OR replay)
      |                    |
  upstream websocket       | replay: no upstream object or dial
      |                    |
  validated/sanitized message event
      |
  cassette step allocation -> hash chain -> local storage
```

The domain schema and state validator must not import a networking package.
Use existing architecture boundaries: schema in models; validation, matching,
per-connection cursors, and cassette append in core; optional dependency and
connection wrappers in transport/integrations. Keep CLI and pytest code above
the transport layer. Audit `inspect`, `verify`, `diff`, `scrub`, merge/split,
exporters and metrics for new types rather than allowing legacy assumptions to
misclassify them as HTTP or tools. Preserve old cassette tests and use a format
version increment only if maintainers require it.

### 3.3 Ordering, concurrency and timing

Replay is a state machine over a verified cassette. Open establishes the next
expected connection identity and endpoint. The per-connection cursor will
release recorded receives only after every earlier expected send on that
connection matches, while allowing the sender and receiver to operate
concurrently. For mismatches, report connection ID, event position, type and
a sanitized bounded diagnostic; never proceed or read upstream. Close and error
events terminate pending tasks. Exhausted or manually truncated tapes are
explicitly incomplete, not silently successful. Tests assert no orphan tasks
or lock waits on close/cancel and no cross-session leakage under parallel
replays.

Use a monotonic per-connection elapsed timestamp rather than wall-clock
scheduling. Instant mode releases eligible events without sleeps; recorded
mode uses a cancellable monotonic clock and pacing. Do not sleep while holding
cassette locks. Do not promise live scheduling equivalence when two events race
across connections; preserve recorded order deterministically and document
what counts as a causal boundary. Initial version uses an exact normalized
JSON key comparison and strict byte digest comparison, not fuzzy matching.
Provider-generated identifiers should only be normalized through explicit,
documented rules with tests.

For CI, replay never constructs a real connector. Any blocked read that
requires an unmet send must be cancellable; the test harness can set explicit
timeouts and should identify an unmet send when appropriate. No raw sleep
in the async path; use a clock/sleeper abstraction for deterministic tests.

### 3.4 Security & compliance

Binary audio and base64 audio inside JSON are not automatically free of
personal data. Default recording must not persist unsanitizable audio or other
opaque payloads. Initial support is synthetic binary fixtures and explicitly
provided application-level redaction policies: distinguish (a) inbound replay
payloads safe to persist, (b) outbound match-only data represented by a
digest, and (c) blocked payloads. A digest is not anonymization. Unknown
opaque data should fail closed with documentation, not be marked sanitized.
Allow synthetic audio only via explicit opt-in in an isolated test recording;
never claim that arbitrary real voice recordings are anonymized. Provide an
inspect/scrub audit path and ensure partially recorded but invalid tapes
are not published as successful. Use existing sanitize_url, sanitize_headers,
sanitize_payload and hash append mechanisms with tests that split secrets and
audio fields across permitted messages.

Local proxy binds only to loopback by default, never forwards to a live host
in replay, enforces message/connection limits and validates handshakes.
No TLS interception or credential capture. Do not include raw content in error
messages or telemetry. Examples use fabricated audio data, public dummy
endpoints and no API keys. Test redaction, mutated digest/chain failures,
unexpected send, missing tape, invalid close and endpoint mismatch.

### 3.5 Acceptance tests and instrumentation

* A deterministic scripted duplex server, with text JSON and synthetic binary
  messages, records a dialogue and replays it under a socket-connection
  prohibition. Assert that the same tool request and interrupt ordering occur.
* Repeated and interleaved sends, receive-before-send, two concurrent connections,
  concurrent sessions, close/error/cancellation, intentional stream interruption,
  and exhaustion. Use deterministic clock tests, not wall-time thresholds.
* Prove server replies cannot be observed before the required client event;
  prove a wrong/extra/missing send cannot silently lead to successful completion.
* Prove legacy cassette round trips, SHA-256/HMAC verification and malformed/
  unsanitized WebSocket payload rejection. Add fixtures for new types to existing
  report/doctor commands.
* Limit bytes per message/session and pending buffer growth; measure and report
  memory and p50/p95 replay overhead using synthetic loopback fixtures, not
  fabricated performance numbers.

## 4. Drawbacks & performance impact

An optional `websockets` dependency and cassette format extensions create a new
maintenance burden. Large audio messages can bloat JSONL recordings; strict
size bounds and a match-only outbound option reduce that risk. Initial
implementation can record bounded messages and use local storage, then evaluate
compression/remote support once schema and performance are validated. Record
latency overhead separately from replay pacing and benchmark actual costs
before setting thresholds.

## 5. Alternatives considered

* Extend the HTTPX SSE format: insufficient for bidirectional message
  dependencies and connection lifecycle.
* Transparent monkey-patching all WebSocket libraries: brittle across SDKs,
  risks live connection escapes and changes unrelated sessions. Explicit
  adapters are safer, with native SDK integration after conformance testing.
* Raw packet/frame capture or WebSocket MITM: unnecessary for application-level
  agent regressions; larger security, TLS and portability burden.
* Only replay SDK event objects: simpler for one provider, but couples cassettes
  to a particular SDK/version and cannot serve a cross-language client.

## 6. Implementation & rollout plan (after RFC approval)

1. Schema, lifecycle validation, deterministic per-connection cursor, integrity
   compatibility, secret-safe payload policies, focused tests. No new network
   dependency in the core.
2. Explicit asynchronous client recording/replay, timeout/cancellation behavior,
   sealed offline mode and real synthetic loopback conformance tests.
3. Synchronous client or documented adapter boundary, plus replay-only loopback
   WebSocket server for non-Python clients, if agreed.
4. CLI/pytest and reports/doctor integrations; issue #54 chaos integration
   considered separately after its own review, not an implementation
   dependency.
5. Examples for one supported Realtime SDK, then another after the shared
   transport is stable; documentation, optional dependency CI tests on
   supported Python versions, and measured benchmark results.

Each increment is independently testable and reviewable. The goal is one
complete subsystem, not a target line count. Before implementation, I would
like maintainer feedback on: (1) additive cassette event variants and version,
(2) async-first explicit adapter and replay-only proxy boundaries, (3) the
binary/audio safety policy and (4) scope of the initial SDK support.
