# Generated from src/twigg/_async/chat.py by scripts/unasync.py. Do not edit.
"""A handle on one chat, so the common case never touches `input` lists or repeats the model."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel
from typing_extensions import Unpack

from .._generated.models import (
    AbortAccepted,
    ChatCreated,
    ChatSummary,
    HistoryPart,
    HistoryPrompt,
    ImportChatResponse,
    ImportSkippedResponse,
    RunSummary,
)
from .._shared.input import MessageInput, to_parts
from .._shared.options import RetryFields, ToolLoopFields, TurnFields, pick
from .._shared.request import RequestOptions, compact
from .._shared.result import ResponseResult, ToolCall
from .pagination import HistoryPage, Page
from .resources import UNSET, ChatRef, Chats, ExternalRef, Id, _Unset, _update_body
from .responses import Responses
from .runner import ToolRunner
from .stream import ResponseStream


class _AsyncChatHandle:
    """What a chat handle's calls share, whichever way the handle addresses the chat."""

    _ref: ChatRef
    #: Sent with every turn, for a handle that creates its chat on first use.
    _create: Mapping[str, Any] | None = None

    def __init__(
        self,
        chats: Chats,
        responses: Responses,
        defaults: Mapping[str, Any] | None = None,
    ) -> None:
        self._chats = chats
        self._responses = responses
        #: Request fields filled in when a call leaves them out, such as `model`.
        self.defaults: dict[str, Any] = dict(defaults or {})

    def send(self, input: MessageInput, **fields: Unpack[TurnFields]) -> ResponseResult:
        """Send a message and wait for the full answer. `fields` are request fields such as
        `max_tokens`, or stream options such as `recover`; the chat's defaults fill the rest."""
        return self.stream(input, **fields).final()

    def stream(self, input: MessageInput, **fields: Unpack[TurnFields]) -> ResponseStream:
        """Send a message and stream the answer."""
        request: dict[str, Any] = {**pick(self.defaults, TurnFields), **fields}
        return self._responses._stream(
            self._ref, input=to_parts(input), chat=self._create, **request
        )

    def run_tools(self, input: MessageInput, **fields: Unpack[ToolLoopFields]) -> ToolRunner:
        """Send a message and run the tool loop until the model stops calling tools."""
        defaults = pick(self.defaults, ToolLoopFields)
        for one_turn in ("trigger", "message_id", "approvals"):
            defaults.pop(one_turn, None)
        request: dict[str, Any] = {**defaults, **fields}
        return self._responses._run_tools(
            self._ref, input=to_parts(input), chat=self._create, **request
        )

    def retry(self, run_id: Id, **fields: Unpack[RetryFields]) -> ResponseStream:
        """Retry the latest failed run without adding input."""
        request: dict[str, Any] = {**pick(self.defaults, RetryFields), **fields}
        return self._responses._stream(self._ref, input=[], retry_of=run_id, **request)

    def regenerate(self, message_id: Id, **fields: Unpack[TurnFields]) -> ResponseStream:
        """Answer the chat's last prompt again. Everything after the prompt is deleted from
        history and replaced by the new answer. `message_id` is a part from the latest turn, as
        `history()` returns it: the last prompt (see `last_prompt()`) or any part after it. An
        older id is refused with 422 `rewind_not_latest`, which also guards against a stale view
        of the chat."""
        request: dict[str, Any] = {**pick(self.defaults, TurnFields), **fields}
        return self._responses._stream(
            self._ref,
            input=[],
            chat=self._create,
            trigger="regenerate",
            message_id=message_id,
            **request,
        )

    def edit(
        self, message_id: Id, input: MessageInput, **fields: Unpack[TurnFields]
    ) -> ResponseStream:
        """Replace the chat's last prompt with `input` and answer it. The old prompt and
        everything after it are deleted from history. `message_id` must be the last prompt's id
        (see `last_prompt()`); an older one is refused with 422 `rewind_not_latest`."""
        request: dict[str, Any] = {**pick(self.defaults, TurnFields), **fields}
        return self._responses._stream(
            self._ref,
            input=to_parts(input),
            chat=self._create,
            trigger="edit",
            message_id=message_id,
            **request,
        )

    def last_prompt(self, *, options: RequestOptions | None = None) -> HistoryPart | None:
        """The chat's last prompt, read from history, or None for a chat never prompted. Its id
        is what `regenerate` and `edit` take; its `client_data` is what it was sent with."""
        # Walking back from the newest page yields parts newest first.
        query = {"limit": 50, "include_client_data": True}
        page = self._chats._history_at(self._ref, query, options)
        for part in page:
            if isinstance(part.part, HistoryPrompt):
                return part
        return None

    def pending_tool_calls(self, *, options: RequestOptions | None = None) -> list[ToolCall]:
        """Tool calls the chat is waiting on, oldest first: calls since the last prompt with no
        `tool_result` yet, such as client-side tools or calls awaiting approval. Answer them with
        `tool_result` parts, or resume a tool loop with `run_tools(..., approvals=...)`."""
        return self._chats._pending_tool_calls_at(self._ref, options)

    def history(
        self,
        *,
        before_ordinal: int | None = None,
        after_ordinal: int | None = None,
        limit: int | None = None,
        include: Literal["stubs", "none", "full"] | None = None,
        include_client_data: bool | None = None,
        options: RequestOptions | None = None,
    ) -> HistoryPage[HistoryPart]:
        """Read the chat's parts; see `chats.history`. `after_ordinal=-1` reads from the start,
        oldest first."""
        query = compact(
            before_ordinal=before_ordinal,
            after_ordinal=after_ordinal,
            limit=limit,
            include=include,
            include_client_data=include_client_data,
        )
        return self._chats._history_at(self._ref, query, options)

    def get(
        self, *, include: Literal["usage"] | None = None, options: RequestOptions | None = None
    ) -> ChatSummary:
        """The chat's record. `include="usage"` adds its cost and token totals as `usage`."""
        return self._chats._get_at(self._ref, include, options)

    def update(
        self,
        *,
        title: str | _Unset | None = UNSET,
        description: str | _Unset | None = UNSET,
        user_metadata: Mapping[str, Any] | _Unset | None = UNSET,
        options: RequestOptions | None = None,
    ) -> ChatSummary:
        """Change the chat's title, description or user_metadata; see `chats.update`."""
        body = _update_body(title, description, user_metadata)
        return self._chats._update_at(self._ref, body, options)

    def runs(
        self,
        *,
        after_id: Id | None = None,
        before_id: Id | None = None,
        limit: int | None = None,
        options: RequestOptions | None = None,
    ) -> Page[RunSummary]:
        """The chat's runs, newest first; see `chats.runs`."""
        query = compact(after_id=after_id, before_id=before_id, limit=limit)
        return self._chats._runs_at(self._ref, query, options)

    def delete(self, *, options: RequestOptions | None = None) -> None:
        self._chats._delete_at(self._ref, options)

    def abort(
        self, run_id: Id | None = None, *, options: RequestOptions | None = None
    ) -> AbortAccepted:
        """Stop the turn in progress, or only `run_id` when given."""
        return self._responses._aborts.abort(self._ref, run_id=run_id, options=options)


class Chat(_AsyncChatHandle):
    def __init__(
        self,
        chats: Chats,
        responses: Responses,
        chat_id: Id,
        defaults: Mapping[str, Any] | None = None,
        data: ChatCreated | ChatSummary | None = None,
    ) -> None:
        super().__init__(chats, responses, defaults)
        self.id = str(chat_id)
        self._ref = self.id
        #: The chat's record, when this handle came from `chats.open`, or from a listing or
        #: `get` passed to `twigg.chat`.
        self.data = data

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.id!r})"


class ExternalChat(_AsyncChatHandle):
    """A handle on the chat holding an external id, your own identifier for it such as a phone
    number. Every call addresses the chat by that id, so none needs Twigg's chat id, and the
    first turn creates the chat if no chat holds the id yet: one request per message."""

    def __init__(
        self,
        chats: Chats,
        responses: Responses,
        external_id: str,
        defaults: Mapping[str, Any] | None = None,
        chat: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(chats, responses, defaults)
        self.external_id = external_id
        self._ref = ExternalRef(external_id)
        #: How to create the chat if no chat holds the id yet. On an existing chat it is
        #: ignored, except that a differing `namespace` is refused with 409.
        self._create = chat

    def import_history(
        self,
        parts: Sequence[Mapping[str, Any] | BaseModel],
        *,
        options: RequestOptions | None = None,
    ) -> ImportChatResponse | ImportSkippedResponse:
        """Store an existing conversation as this chat's history, creating the chat from the
        handle's `chat` if no chat holds the id yet; see `chats.import_by_external_id`. A chat
        that already has history answers `skipped=True` and is left as it was."""
        return self._chats.import_by_external_id(
            self.external_id, parts, chat=self._create, options=options
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.external_id!r})"
