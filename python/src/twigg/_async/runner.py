"""The tool loop: stream a turn, run the tools it asks for, submit their results, repeat until
the model answers without asking for more."""

from __future__ import annotations

import inspect
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, cast

from .._shared.result import ResponseResult, StreamEvent, ToolCall
from .._shared.tools import (
    Tool,
    ToolApproval,
    ToolContext,
    ToolHandler,
    ToolRunResult,
    error_text,
    result_fields,
    to_approval,
)
from ..errors import ConflictError, NotFoundError, StreamError
from ._support import Lock, call_tool, gather_limited, try_acquire

if TYPE_CHECKING:
    from .resources import ChatRef
    from .responses import AsyncResponses
    from .stream import AsyncResponseStream


@dataclass(frozen=True)
class TurnStarted:
    iteration: int
    stream: AsyncResponseStream
    type: Literal["turn"] = "turn"


@dataclass(frozen=True)
class TurnEvent:
    iteration: int
    event: StreamEvent
    type: Literal["event"] = "event"


@dataclass(frozen=True)
class ToolResultSubmitted:
    iteration: int
    call: ToolCall
    result: dict[str, Any]
    type: Literal["tool_result"] = "tool_result"
    #: True for a call denied by `approvals`: it did not run, and `result` says why.
    denied: bool = False


@dataclass(frozen=True)
class ApprovalRequested:
    """The loop stopped because these calls need approval. None of the step's calls ran."""

    iteration: int
    calls: list[ToolCall]
    type: Literal["approval_request"] = "approval_request"


#: What the loop did, in order. `ToolResultSubmitted` and `ApprovalRequested` carry the iteration
#: of the turn that made the calls; calls answered when a loop resumes carry `-1`.
ToolRunEvent = TurnStarted | TurnEvent | ToolResultSubmitted | ApprovalRequested


class AsyncToolRunner:
    """Call `final()` for the outcome, or iterate for every turn's events and every tool result
    submitted."""

    def __init__(
        self,
        responses: AsyncResponses,
        chat: ChatRef,
        request: dict[str, Any],
        *,
        tools: Sequence[Tool],
        handlers: Mapping[str, ToolHandler],
        max_iterations: int,
        tool_concurrency: int,
        on_tool_error: Literal["send", "throw"],
        idempotency_key: str | None,
        stream_options: dict[str, Any],
        first_turn: Mapping[str, Any] | None = None,
        approvals: Sequence[ToolApproval | Mapping[str, Any]] | None = None,
    ) -> None:
        self._responses = responses
        self._chat = chat
        self._request = request
        self._tools = {t.name: t for t in tools}
        self._handlers = dict(handlers)
        self._max_iterations = max_iterations
        self._tool_concurrency = _at_least_one(tool_concurrency)
        self._on_tool_error = on_tool_error
        self._idempotency_key = idempotency_key
        self._stream_options = stream_options
        #: Sent with the first turn only (`tool_choice`, `trigger`, `message_id`).
        self._first_turn = dict(first_turn or {})
        #: Decisions to resume with, before the first turn; None when not resuming.
        self._approvals = None if approvals is None else [to_approval(a) for a in approvals]
        self._events: list[ToolRunEvent] = []
        self._driver: AsyncGenerator[ToolRunEvent, None] | None = None
        self._lock = Lock()
        self._ended = False
        self._failure: BaseException | None = None
        self._outcome: ToolRunResult | None = None
        self._stream: AsyncResponseStream | None = None

    async def __aenter__(self) -> AsyncToolRunner:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Stop the loop and close the current turn's connection. A turn already submitted
        carries on server-side; `final()` then raises `StreamError` with `code="closed"`."""
        stream = self._stream
        if stream is not None:
            await stream.close()
        if self._ended:
            return
        async with try_acquire(self._lock) as acquired:
            # When the lock is busy a turn is being read; closing its stream above ends it.
            if acquired and not self._ended:
                self._ended = True
                self._failure = StreamError("The tool loop was closed", code="closed")
                if self._driver is not None:
                    await self._driver.aclose()

    async def __aiter__(self) -> AsyncIterator[ToolRunEvent]:
        index = 0
        while True:
            if index < len(self._events):
                yield self._events[index]
                index += 1
                continue
            if self._ended:
                if self._failure is not None:
                    raise self._failure
                return
            await self._advance()

    async def final(self) -> ToolRunResult:
        """Run the loop to the end."""
        while await self._advance():
            pass
        if self._failure is not None:
            raise self._failure
        assert self._outcome is not None
        return self._outcome

    async def _advance(self) -> bool:
        async with self._lock:
            if self._ended:
                return False
            if self._driver is None:
                self._driver = self._drive()
            try:
                event = await self._driver.__anext__()
            except StopAsyncIteration:
                self._ended = True
                return False
            except BaseException as error:
                self._ended = True
                self._failure = error
                raise
            self._events.append(event)
            return True

    async def _drive(self) -> AsyncGenerator[ToolRunEvent, None]:
        definitions = [t.definition for t in self._tools.values()]
        turns: list[ResponseResult] = []
        parts: list[Any] = list(self._request.pop("input"))
        if self._approvals is not None:
            resumed, ran, refused = await self._resume(parts, self._approvals)
            for call, part in refused:
                yield ToolResultSubmitted(-1, call, part, denied=True)
            for call, part in ran:
                yield ToolResultSubmitted(-1, call, part)
            parts.extend(resumed)
        iteration = 0
        while True:
            stream = self._responses._stream(
                self._chat,
                **self._request,
                **(self._first_turn if iteration == 0 else {}),
                input=parts,
                tools=definitions or None,
                idempotency_key=(
                    f"{self._idempotency_key}-{iteration}" if self._idempotency_key else None
                ),
                **self._stream_options,
            )
            self._stream = stream
            yield TurnStarted(iteration, stream)
            async for event in stream:
                yield TurnEvent(iteration, event)
            result = await stream.final()
            turns.append(result)

            pending = result.pending_tool_calls
            # A restarted loop recovered a turn whose calls a later submission already
            # answered. Resubmitting those same results under the next key reaches the turn
            # that followed (the key is used, so the API answers 409 naming it) without running
            # any tool again. Empty input would not do: the API validates input before the key.
            answered = result.answered_tool_results
            if answered and not pending and iteration + 1 < self._max_iterations:
                parts = list(answered)
                iteration += 1
                continue
            if result.stop_reason != "tool_use" or not pending:
                self._outcome = ToolRunResult(result, turns, result.stop_reason)
                return
            # A step with any call needing approval runs none of them: running the rest and
            # sending their results would start the next turn before anyone decided.
            requests = [
                c for c in pending if await self._needs_approval(c, result.chat_id, result.run_id)
            ]
            if requests:
                yield ApprovalRequested(iteration, requests)
                self._outcome = ToolRunResult(result, turns, "awaiting_approval", requests)
                return
            if not all(self._runnable(c) for c in pending):
                self._outcome = ToolRunResult(result, turns, "unhandled_tool_calls")
                return
            if iteration + 1 >= self._max_iterations:
                self._outcome = ToolRunResult(result, turns, "max_iterations")
                return

            async def run(call: ToolCall, turn: ResponseResult = result) -> dict[str, Any]:
                return await self._execute(call, turn.chat_id, turn.run_id)

            parts = await gather_limited(pending, self._tool_concurrency, run)
            for call, part in zip(pending, parts, strict=True):
                yield ToolResultSubmitted(iteration, call, part)
            iteration += 1

    def _runnable(self, call: ToolCall) -> bool:
        local = self._tools.get(call.name)
        return (local is not None and local.runnable) or call.name in self._handlers

    async def _needs_approval(self, call: ToolCall, chat_id: str, run_id: str) -> bool:
        """Whether this call's tool asks for approval of these arguments."""
        local = self._tools.get(call.name)
        if local is None or not local.asks_approval or call.input_error is not None:
            return False
        # Arguments that fail validation go back to the model as an error without running.
        ok, value = local.parse(call.input)
        if not ok:
            return False
        try:
            context = ToolContext(call, chat_id, run_id)
            return bool(await call_tool(local.needs_approval, value, context))
        except Exception:
            return True  # When the check itself fails, ask rather than run.

    async def _resume(
        self, parts: list[Any], approvals: list[ToolApproval]
    ) -> tuple[
        list[dict[str, Any]],
        list[tuple[ToolCall, dict[str, Any]]],
        list[tuple[ToolCall, dict[str, Any]]],
    ]:
        """Answer the calls a previous loop left pending, as `approvals` decide. Returns the
        results to submit alongside `parts`, the calls that ran, and the calls denied, each with
        its result."""
        chats = self._responses._chats
        options = self._stream_options.get("options")
        # Resuming runs tools before anything reaches the API, whose namespace check guards
        # writes. So when the request names a namespace, the chat must be in it before a tool
        # can run: otherwise a chat id from someone else's namespace would run their calls here.
        create: Mapping[str, Any] = self._request.get("chat") or {}
        namespace: str | None = create.get("namespace")
        if namespace is not None:
            try:
                held = await chats._get_at(self._chat, None, options)
            except NotFoundError:
                held = None
            if held is not None and held.namespace != namespace:
                raise ConflictError(
                    "This chat belongs to another namespace, so its tool calls cannot be"
                    " resumed here.",
                    code="external_id_namespace_mismatch",
                    status=409,
                )
        pending = await chats._pending_tool_calls_at(self._chat, options)
        by_id = {call.id: call for call in pending}
        decisions: dict[str, ToolApproval] = {}
        for approval in approvals:
            if approval.tool_use_id not in by_id:
                raise TypeError(
                    f"Tool call {approval.tool_use_id} is not waiting for approval in this chat."
                    " Reload the chat: it may already be answered."
                )
            decisions[approval.tool_use_id] = approval
        answered = {
            str(_field(part, "tool_use_id"))
            for part in parts
            if _field(part, "type") == "tool_result"
        }

        origin: tuple[str, str] | None = None

        async def find_origin() -> tuple[str, str]:
            nonlocal origin
            if origin is None:
                chat_id = (
                    self._chat
                    if isinstance(self._chat, str)
                    else str((await chats._get_at(self._chat, None, options)).id)
                )
                origin = (chat_id, await self._last_run_id())
            return origin

        to_run: list[ToolCall] = []
        results: list[dict[str, Any]] = []
        refused: list[tuple[ToolCall, dict[str, Any]]] = []
        undecided: list[ToolCall] = []
        for call in pending:
            if call.id in answered:
                continue
            decision = decisions.get(call.id)
            local = self._tools.get(call.name)
            runnable = self._runnable(call)
            if decision is not None and not decision.approved:
                part = _denied(call, decision.reason)
                results.append(part)
                refused.append((call, part))
            elif decision is not None and not runnable:
                raise TypeError(
                    f"{call.name} ({call.id}) was approved, but no tool or handler named"
                    f" {call.name} was passed. Pass the same tools when resuming."
                )
            elif runnable and (
                decision is not None
                or local is None
                or not local.asks_approval
                or not await self._needs_approval(call, *await find_origin())
            ):
                to_run.append(call)
            else:
                undecided.append(call)
        if undecided:
            names = ", ".join(f"{c.name} ({c.id})" for c in undecided)
            raise TypeError(
                f"These tool calls still need an answer: {names}. Approve or deny each one, or"
                " send a tool_result for a client-side tool."
            )
        ran: list[tuple[ToolCall, dict[str, Any]]] = []
        if to_run:
            chat_id, run_id = await find_origin()

            async def run(call: ToolCall) -> dict[str, Any]:
                return await self._execute(call, chat_id, run_id)

            outputs = await gather_limited(to_run, self._tool_concurrency, run)
            ran = list(zip(to_run, outputs, strict=True))
        # Submit in the order the model made the calls.
        by_call = {r["tool_use_id"]: r for r in results} | {p["tool_use_id"]: p for _, p in ran}
        return [by_call[c.id] for c in pending if c.id in by_call], ran, refused

    async def _last_run_id(self) -> str:
        """The chat's latest turn: the run whose calls are pending."""
        options = self._stream_options.get("options")
        page = await self._responses._chats._runs_at(self._chat, {"limit": 10}, options)
        async for run in page:
            if run.origin == "customer":
                return str(run.id)
        raise TypeError("This chat has no runs, so it has no tool calls to resume.")

    async def _execute(self, call: ToolCall, chat_id: str, run_id: str) -> dict[str, Any]:
        base: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": call.id,
            "tool_name": call.name,
        }
        if call.input_error is not None:
            text = f"The arguments were not valid JSON: {call.input_error}"
            return {**base, "text": text, "is_error": True}
        context = ToolContext(call, chat_id, run_id)
        try:
            local = self._tools.get(call.name)
            if local is not None and local.runnable:
                ok, value = local.parse(call.input)
                if not ok:
                    text = f"Invalid arguments for {call.name}: {value}"
                    return {**base, "text": text, "is_error": True}
                output = await call_tool(local.call, value, context, blocking=not local.is_async)
            else:
                handler = self._handlers[call.name]
                blocking = not inspect.iscoroutinefunction(handler)
                output = await call_tool(handler, call.input, context, blocking=blocking)
        except Exception as error:
            if self._on_tool_error == "throw":
                raise
            return {**base, "text": error_text(error), "is_error": True}
        return {**base, **result_fields(output)}


def _denied(call: ToolCall, reason: str | None) -> dict[str, Any]:
    """The result a denied call sends the model."""
    return {
        "type": "tool_result",
        "tool_use_id": call.id,
        "tool_name": call.name,
        "text": f"The user denied this tool call: {reason}"
        if reason
        else ("The user denied this tool call."),
        "is_error": True,
    }


def _field(part: Any, name: str) -> Any:
    """A field of a submitted part, given as a mapping or a model."""
    if isinstance(part, Mapping):
        return cast("Mapping[str, Any]", part).get(name)
    return getattr(part, name, None)


def _at_least_one(limit: object) -> int:
    """Concurrency as a whole number of at least one, whatever the caller passed."""
    try:
        return max(1, int(limit))  # pyright: ignore[reportArgumentType]
    except (TypeError, ValueError, OverflowError):
        return 1
