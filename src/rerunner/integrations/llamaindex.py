"""Record LlamaIndex workflows through explicitly injected HTTPX clients."""

from __future__ import annotations

import contextvars
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar

import httpx

from rerunner.async_transport import AsyncCassetteTransport
from rerunner.cassette import Cassette, CassetteError
from rerunner.side_effects import reset_active_cassette, set_active_cassette
from rerunner.transport import CassetteTransport

if TYPE_CHECKING:
    from llama_index.core.agent.workflow import FunctionAgent, ReActAgent

    from rerunner.integrations._llamaindex_tools import LlamaIndexAgentRun

T = TypeVar("T")
_Mode = Literal["record", "replay"]
_ResponseCheck = Callable[[httpx.Response], None]
_IN_TOOL: ContextVar[_Run | None] = ContextVar("_rerunner_llamaindex_in_tool", default=None)


class LlamaIndexReplayError(CassetteError):
    """A LlamaIndex run cannot complete with the recorded interactions."""


@dataclass(frozen=True)
class LlamaIndexClients:
    """Clients for the SDK's public HTTP client constructor parameters."""

    sync: httpx.Client
    _async: httpx.AsyncClient | None = None

    @property
    def async_client(self) -> httpx.AsyncClient:
        """Return the asynchronous client provided by an async wrapper scope."""
        if self._async is None:
            raise RuntimeError("Use async with to inject an async LlamaIndex HTTP client.")
        return self._async


class _Run:
    def __init__(self, path: Path, mode: _Mode, response_check: _ResponseCheck | None) -> None:
        self.mode = mode
        self.cassette = Cassette.load(path) if mode == "replay" else Cassette(path)
        self.response_check = response_check
        self._failure: CassetteError | None = None
        self._lock = threading.Lock()

    def fail(self, message: str) -> CassetteError:
        error = LlamaIndexReplayError(message) if self.mode == "replay" else CassetteError(message)
        with self._lock:
            if self._failure is None:
                self._failure = error
        return error

    def check(self) -> None:
        with self._lock:
            failure = self._failure
        if failure is not None:
            raise failure from None

    @contextmanager
    def tool_body(self) -> Iterator[None]:
        token = _IN_TOOL.set(self)
        try:
            yield
        finally:
            _IN_TOOL.reset(token)


class _CheckedSyncUpstream(httpx.BaseTransport):
    def __init__(self, upstream: httpx.BaseTransport, run: _Run, check: _ResponseCheck) -> None:
        self.upstream = upstream
        self.run = run
        self.check = check

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.upstream.handle_request(request)
        if _IN_TOOL.get() is self.run:
            return response
        try:
            if "text/event-stream" in response.headers.get("content-type", "").lower():
                raise ValueError("Streaming model responses cannot be checked.")
            response.read()
            self.check(response)
        except ValueError:
            response.close()
            raise self.run.fail("Unsafe or unsupported LlamaIndex model response.") from None
        except BaseException:
            response.close()
            raise
        return response

    def close(self) -> None:
        self.upstream.close()


class _CheckedAsyncUpstream(httpx.AsyncBaseTransport):
    def __init__(
        self, upstream: httpx.AsyncBaseTransport, run: _Run, check: _ResponseCheck
    ) -> None:
        self.upstream = upstream
        self.run = run
        self.check = check

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.upstream.handle_async_request(request)
        if _IN_TOOL.get() is self.run:
            return response
        try:
            if "text/event-stream" in response.headers.get("content-type", "").lower():
                raise ValueError("Streaming model responses cannot be checked.")
            await response.aread()
            self.check(response)
        except ValueError:
            await response.aclose()
            raise self.run.fail("Unsafe or unsupported LlamaIndex model response.") from None
        except BaseException:
            await response.aclose()
            raise
        return response

    async def aclose(self) -> None:
        await self.upstream.aclose()


class _SyncTransport(CassetteTransport):
    def __init__(self, run: _Run, upstream: httpx.BaseTransport | None) -> None:
        super().__init__(
            run.cassette.path, mode=run.mode, cassette=run.cassette, real_transport=upstream
        )
        self._run = run
        if run.mode == "record" and run.response_check is not None:
            self.real_transport = _CheckedSyncUpstream(self.real_transport, run, run.response_check)

    def next_step(self) -> int:
        return self.cassette.next_step()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self._run.check()
        if self.mode == "record" and _IN_TOOL.get() is self._run:
            return self.real_transport.handle_request(request)
        try:
            return super().handle_request(request)
        except (CassetteError, FileNotFoundError):
            if self.mode != "replay":
                raise
            raise self._run.fail("No recorded LlamaIndex HTTP response matched.") from None


class _AsyncTransport(AsyncCassetteTransport):
    def __init__(self, run: _Run, upstream: httpx.AsyncBaseTransport | None) -> None:
        super().__init__(
            run.cassette.path, mode=run.mode, cassette=run.cassette, real_transport=upstream
        )
        self._run = run
        if run.mode == "record" and run.response_check is not None:
            self.real_transport = _CheckedAsyncUpstream(
                self.real_transport, run, run.response_check
            )

    def next_step(self) -> int:
        return self.cassette.next_step()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._run.check()
        if self.mode == "record" and _IN_TOOL.get() is self._run:
            return await self.real_transport.handle_async_request(request)
        try:
            return await super().handle_async_request(request)
        except (CassetteError, FileNotFoundError):
            if self.mode != "replay":
                raise
            raise self._run.fail("No recorded LlamaIndex HTTP response matched.") from None


class _WorkflowScope(Generic[T]):
    def __init__(
        self,
        build: Callable[[LlamaIndexClients, _Run], AbstractContextManager[T]],
        cassette_path: Path | str,
        mode: _Mode,
        transport: httpx.BaseTransport | None,
        async_transport: httpx.AsyncBaseTransport | None,
        response_check: _ResponseCheck | None = None,
    ) -> None:
        if mode not in ("record", "replay"):
            raise ValueError("LlamaIndex mode must be record or replay.")
        if isinstance(cassette_path, str) and "://" in cassette_path:
            raise ValueError("LlamaIndex wrappers require a local cassette path.")
        self._build = build
        self._path = Path(cassette_path)
        self._mode = mode
        self._transport = transport
        self._async_transport = async_transport
        self._response_check = response_check
        self._entry_lock = threading.Lock()
        self._sync_scope: AbstractContextManager[T] | None = None
        self._async_scope: AbstractAsyncContextManager[T] | None = None

    @contextmanager
    def _run(self) -> Iterator[_Run]:
        if not self._entry_lock.acquire(blocking=False):
            raise RuntimeError("This LlamaIndex wrapper is already active.")
        try:
            run = _Run(self._path, self._mode, self._response_check)
            try:
                yield run
            finally:
                if self._mode == "record" and (run.cassette.entries or not self._path.exists()):
                    run.cassette.save()
                run.check()
        finally:
            self._entry_lock.release()

    @contextmanager
    def _open(self) -> Iterator[T]:
        with self._run() as run, ExitStack() as stack:
            sync_client = stack.enter_context(
                httpx.Client(transport=_SyncTransport(run, self._transport), trust_env=False)
            )
            yield stack.enter_context(self._build(LlamaIndexClients(sync_client), run))

    @asynccontextmanager
    async def _aopen(self) -> AsyncIterator[T]:
        with self._run() as run:
            async with AsyncExitStack() as stack:
                sync_client = stack.enter_context(
                    httpx.Client(transport=_SyncTransport(run, self._transport), trust_env=False)
                )
                async_client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=_AsyncTransport(run, self._async_transport), trust_env=False
                    )
                )
                yield stack.enter_context(
                    self._build(LlamaIndexClients(sync_client, async_client), run)
                )

    def __enter__(self) -> T:
        scope = self._open()
        target = scope.__enter__()
        self._sync_scope = scope
        return target

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._sync_scope is None:
            raise RuntimeError("Sync scope was not entered.")
        scope, self._sync_scope = self._sync_scope, None
        scope.__exit__(exc_type, exc_value, traceback)

    async def __aenter__(self) -> T:
        scope = self._aopen()
        target = await scope.__aenter__()
        self._async_scope = scope
        return target

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._async_scope is None:
            raise RuntimeError("Async scope was not entered.")
        scope, self._async_scope = self._async_scope, None
        await scope.__aexit__(exc_type, exc_value, traceback)


def wrap_llamaindex_query_engine(
    build: Callable[[LlamaIndexClients], T],
    cassette_path: Path | str,
    mode: _Mode = "replay",
    *,
    transport: httpx.BaseTransport | None = None,
    async_transport: httpx.AsyncBaseTransport | None = None,
) -> _WorkflowScope[T]:
    """Build a query engine with scoped HTTP clients for recording or replay."""
    return _WorkflowScope(
        lambda clients, _: nullcontext(build(clients)),
        cassette_path,
        mode,
        transport,
        async_transport,
    )


def wrap_llamaindex_retriever(
    build: Callable[[LlamaIndexClients], T],
    cassette_path: Path | str,
    mode: _Mode = "replay",
    *,
    transport: httpx.BaseTransport | None = None,
    async_transport: httpx.AsyncBaseTransport | None = None,
) -> _WorkflowScope[T]:
    """Build a retriever with scoped HTTP clients for recording or replay."""
    return wrap_llamaindex_query_engine(
        build, cassette_path, mode, transport=transport, async_transport=async_transport
    )


def wrap_llamaindex_agent(
    build: Callable[[LlamaIndexClients], FunctionAgent | ReActAgent],
    cassette_path: Path | str,
    mode: _Mode = "replay",
    *,
    tool_fingerprint_key: bytes | None = None,
    transport: httpx.BaseTransport | None = None,
    async_transport: httpx.AsyncBaseTransport | None = None,
) -> _WorkflowScope[LlamaIndexAgentRun]:
    """Build a LlamaIndex agent runner that checks replay before returning a result."""
    from rerunner.integrations._llamaindex_tools import (
        check_agent_model_response,
        record_agent_tools,
    )

    def open_agent(
        clients: LlamaIndexClients, run: _Run
    ) -> AbstractContextManager[LlamaIndexAgentRun]:
        if clients._async is None:
            raise RuntimeError("Use async with for LlamaIndex agents.")
        return record_agent_tools(build(clients), run, tool_fingerprint_key)

    return _WorkflowScope(
        open_agent, cassette_path, mode, transport, async_transport, check_agent_model_response
    )


try:
    from llama_index.core.callbacks.base_handler import BaseCallbackHandler
except ImportError:
    # Graceful fallback when llama-index-core is not installed
    class BaseCallbackHandler:  # type: ignore[no-redef]
        def __init__(
            self,
            event_starts_to_ignore: list[Any] | None = None,
            event_ends_to_ignore: list[Any] | None = None,
        ) -> None:
            self.event_starts_to_ignore = event_starts_to_ignore or []
            self.event_ends_to_ignore = event_ends_to_ignore or []


class LlamaIndexRerunnerHandler(BaseCallbackHandler):  # type: ignore[misc]
    """Callback handler compatible with LlamaIndex query engines, agents, and RAG pipelines."""

    def __init__(
        self,
        cassette_path: str,
        mode: str = "replay",
        fork_step: int | None = None,
        event_starts_to_ignore: list[Any] | None = None,
        event_ends_to_ignore: list[Any] | None = None,
    ) -> None:
        super().__init__(
            event_starts_to_ignore=event_starts_to_ignore or [],
            event_ends_to_ignore=event_ends_to_ignore or [],
        )
        self.cassette_path = cassette_path
        self.mode = mode
        self.fork_step = fork_step
        self.event_count = 0
        self._token: contextvars.Token[Cassette | None] | None = set_active_cassette(
            cassette_path, mode=mode, fork_step=fork_step
        )

    def __enter__(self) -> LlamaIndexRerunnerHandler:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Reset the active cassette ContextVar token to avoid leaking state across tests."""
        if hasattr(self, "_token") and self._token is not None:
            reset_active_cassette(self._token)
            self._token = None

    def on_event_start(
        self,
        event_type: Any,
        payload: dict[str, Any] | None = None,
        event_id: str = "",
        parent_id: str = "",
        **kwargs: Any,
    ) -> str:
        """Invoked when a LlamaIndex event (LLM, Embedding, Query, Retrieve) starts."""
        self.event_count += 1
        return event_id

    def on_event_end(
        self,
        event_type: Any,
        payload: dict[str, Any] | None = None,
        event_id: str = "",
        **kwargs: Any,
    ) -> None:
        """Invoked when a LlamaIndex event completes."""
        pass

    def start_trace(self, trace_id: str | None = None) -> None:
        """Invoked when a trace starts."""
        pass

    def end_trace(
        self,
        trace_id: str | None = None,
        trace_map: dict[str, list[str]] | None = None,
    ) -> None:
        """Invoked when a trace ends."""
        pass
