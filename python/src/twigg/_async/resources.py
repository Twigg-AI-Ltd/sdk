"""Resource namespaces. Each method describes one request and parses its answer."""

from __future__ import annotations

import builtins
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast
from uuid import UUID

from pydantic import BaseModel, TypeAdapter, ValidationError

from .._generated.models import (
    AbortAccepted,
    ApiVersion,
    Catalogue,
    CatalogueModel,
    CatalogueModelResponse,
    ChatCreated,
    ChatPage,
    ChatsDeleted,
    ChatSummary,
    ConfigDeletion,
    ConfigVersionResponse,
    ContextBudgetResponse,
    DeactivateResponse,
    DefaultPoliciesResponse,
    Discovery,
    HistoryPageResponse,
    HistoryPart,
    HistoryPrompt,
    HistoryToolCall,
    HistoryToolResult,
    ImportChatResponse,
    ImportSkippedResponse,
    InstructionResponse,
    NamespacePage,
    PublicPlatformUpdate,
    ResolvedBudget,
    ResolvedConfig,
    RetentionPolicyResponse,
    RunInspection,
    RunPage,
    RunSummary,
    ToolSchemaResponse,
    UsageReport,
)
from .._shared.options import TurnFields
from .._shared.recovery import is_finished
from .._shared.request import ApiRequest, RequestOptions, compact, dump, segment
from .._shared.result import ToolCall, parse_input
from ..errors import APITimeoutError, invalid_response
from .pagination import AsyncHistoryPage, AsyncPage
from .transport import AsyncTransport

if TYPE_CHECKING:
    from .chat import AsyncChat

M = TypeVar("M", bound=BaseModel)


Id = str | UUID
UsageDimension = Literal["model", "namespace", "api_key", "organisation", "entry_type", "run"]
_adapters: dict[Any, TypeAdapter[Any]] = {}


@dataclass(frozen=True)
class ExternalRef:
    """A chat addressed by the caller's own id. Every chat route has a twin under
    `/api/v1/chats/external/{external_id}`, so this reaches the same operations as a chat id."""

    external_id: str


#: A chat, by Twigg's id or by the caller's external id.
ChatRef = Id | ExternalRef


def chat_path(chat: ChatRef) -> str:
    """The path prefix of a chat's routes."""
    if isinstance(chat, ExternalRef):
        return f"/api/v1/chats/external/{segment(chat.external_id)}"
    return f"/api/v1/chats/{segment(chat)}"


class _Unset:
    """Marks an argument left out, where `None` is a value the API distinguishes from absence."""


UNSET = _Unset()


def _parse(model: type[M], data: Any) -> M:
    """Validate a response, as a TwiggError when it is not the shape the API documents."""
    try:
        return model.model_validate(data)
    except ValidationError as error:
        raise invalid_response(model.__name__, error) from error


def _list_of(model: type[M], data: Any) -> list[M]:
    adapter = _adapters.get(model)
    if adapter is None:
        adapter = _adapters[model] = TypeAdapter(list[model])  # pyright: ignore[reportInvalidTypeForm]
    try:
        return adapter.validate_python(data)
    except ValidationError as error:
        raise invalid_response(f"list of {model.__name__}", error) from error


class AsyncResource:
    def __init__(self, transport: AsyncTransport) -> None:
        self._transport = transport

    async def _get(
        self,
        path: str,
        query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
        *,
        auth: Literal["required", "optional"] = "required",
    ) -> Any:
        return await self._transport.json(
            ApiRequest("GET", path, query=query, auth=auth, idempotent=True), options
        )

    async def _post(
        self,
        path: str,
        body: Any = None,
        options: RequestOptions | None = None,
        *,
        query: Mapping[str, Any] | None = None,
        idempotent: bool = False,
    ) -> Any:
        return await self._transport.json(
            ApiRequest("POST", path, query=query, body=body, idempotent=idempotent), options
        )

    async def _put(self, path: str, body: Any, options: RequestOptions | None) -> Any:
        return await self._transport.json(ApiRequest("PUT", path, body=body), options)

    async def _patch(self, path: str, body: Any, options: RequestOptions | None) -> Any:
        # A merge: sending the same change again leaves the resource as the first left it.
        return await self._transport.json(
            ApiRequest("PATCH", path, body=body, idempotent=True), options
        )

    async def _delete(
        self, path: str, query: Mapping[str, Any] | None, options: RequestOptions | None
    ) -> Any:
        return await self._transport.json(ApiRequest("DELETE", path, query=query), options)


def _update_body(
    title: str | _Unset | None,
    description: str | _Unset | None,
    user_metadata: Mapping[str, Any] | _Unset | None,
) -> dict[str, Any]:
    """An update's body: the fields given, `None` included, since `None` removes a label."""
    fields = {"title": title, "description": description, "user_metadata": user_metadata}
    return {k: dump(v) for k, v in fields.items() if not isinstance(v, _Unset)}


async def _by_id(
    fetch: Callable[[dict[str, Any]], Awaitable[Any]],
    parse: Callable[[Any], ChatPage | RunPage],
    query: dict[str, Any],
) -> AsyncPage[Any]:
    """Page a listing whose items come newest first and whose cursors are ids: `last_id` pages
    older, `first_id` newer. Iteration follows the direction the first query chose."""
    newer = query.get("before_id") is not None

    async def load(query: dict[str, Any]) -> AsyncPage[Any]:
        page = parse(await fetch(query))
        cursor = page.first_id if newer else page.last_id
        if cursor is None:
            step = None
        else:
            other = "after_id" if newer else "before_id"
            nxt = {k: v for k, v in query.items() if k != other}
            nxt["before_id" if newer else "after_id"] = str(cursor)
            step = lambda: load(nxt)  # noqa: E731
        return AsyncPage(list(page.data), page.has_more, step, reverse=newer, response=page)

    return await load(query)


class AsyncChats(AsyncResource):
    #: Set by the client so `open` can return a chat handle.
    _handle: Callable[[ChatCreated | ChatSummary, TurnFields | None], AsyncChat] | None = None

    async def open(
        self,
        *,
        defaults: TurnFields | None = None,
        namespace: str | None = None,
        title: str | None = None,
        description: str | None = None,
        external_id: str | None = None,
        user_metadata: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> AsyncChat:
        """Create a chat and return a handle on it. `defaults` fill request fields such as
        `model` on every turn."""
        created = await self.create(
            namespace=namespace,
            title=title,
            description=description,
            external_id=external_id,
            user_metadata=user_metadata,
            options=options,
        )
        if self._handle is None:
            raise RuntimeError("chats.open needs a client")
        return self._handle(created, defaults)

    async def create(
        self,
        *,
        namespace: str | None = None,
        title: str | None = None,
        description: str | None = None,
        external_id: str | None = None,
        user_metadata: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> ChatCreated:
        """Open a chat. Every field is optional; the namespace is immutable once set. An
        `external_id` another chat holds is a 409; `open_by_external_id` creates or gets."""
        body = compact(
            namespace=namespace,
            title=title,
            description=description,
            external_id=external_id,
            user_metadata=user_metadata,
        )
        return _parse(ChatCreated, await self._post("/api/v1/chats", body, options))

    async def open_by_external_id(
        self,
        external_id: str,
        *,
        defaults: TurnFields | None = None,
        namespace: str | _Unset | None = UNSET,
        title: str | None = None,
        description: str | None = None,
        user_metadata: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> AsyncChat:
        """Return a handle on the chat holding `external_id`, your own identifier for it such
        as a phone number, creating the chat if there is none. On an existing chat the other
        fields are ignored, except that a `namespace` differing from the chat's (including
        `None` for a namespaced chat) is refused with 409 `external_id_namespace_mismatch`."""
        body = compact(title=title, description=description, user_metadata=user_metadata)
        if not isinstance(namespace, _Unset):
            body["namespace"] = namespace
        path = f"/api/v1/chats/external/{segment(external_id)}"
        chat = _parse(ChatSummary, await self._put(path, body, options))
        if self._handle is None:
            raise RuntimeError("chats.open_by_external_id needs a client")
        return self._handle(chat, defaults)

    async def get_by_external_id(
        self,
        external_id: str,
        *,
        include: Literal["usage"] | None = None,
        options: RequestOptions | None = None,
    ) -> ChatSummary:
        """The chat holding `external_id`. Unknown and deleted ids are a 404.
        `include="usage"` adds the chat's cost and token totals as `usage`."""
        return await self._get_at(ExternalRef(external_id), include, options)

    async def update_by_external_id(
        self,
        external_id: str,
        *,
        title: str | _Unset | None = UNSET,
        description: str | _Unset | None = UNSET,
        user_metadata: Mapping[str, Any] | _Unset | None = UNSET,
        options: RequestOptions | None = None,
    ) -> ChatSummary:
        """Change the chat holding `external_id`; see `update`. Its external id cannot be
        changed."""
        body = _update_body(title, description, user_metadata)
        return await self._update_at(ExternalRef(external_id), body, options)

    async def runs_by_external_id(
        self,
        external_id: str,
        *,
        after_id: Id | None = None,
        before_id: Id | None = None,
        limit: int | None = None,
        options: RequestOptions | None = None,
    ) -> AsyncPage[RunSummary]:
        """The runs on the chat holding `external_id`; see `runs`."""
        query = compact(after_id=after_id, before_id=before_id, limit=limit)
        return await self._runs_at(ExternalRef(external_id), query, options)

    async def delete_by_external_id(
        self, external_id: str, *, options: RequestOptions | None = None
    ) -> None:
        """Delete the chat holding `external_id`. The id is freed for a new chat."""
        await self._delete_at(ExternalRef(external_id), options)

    async def history_by_external_id(
        self,
        external_id: str,
        *,
        before_ordinal: int | None = None,
        after_ordinal: int | None = None,
        limit: int | None = None,
        include: Literal["stubs", "none", "full"] | None = None,
        include_client_data: bool | None = None,
        options: RequestOptions | None = None,
    ) -> AsyncHistoryPage[HistoryPart]:
        """Read the chat holding `external_id`'s parts; see `history`."""
        query = compact(
            before_ordinal=before_ordinal,
            after_ordinal=after_ordinal,
            limit=limit,
            include=include,
            include_client_data=include_client_data,
        )
        return await self._history_at(ExternalRef(external_id), query, options)

    async def import_by_external_id(
        self,
        external_id: str,
        parts: Sequence[Mapping[str, Any] | BaseModel],
        *,
        chat: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> ImportChatResponse | ImportSkippedResponse:
        """Store an existing conversation as the history of the chat holding `external_id`,
        creating the chat from `chat` if there is none. Only an empty chat is written to: one
        that already has history answers `skipped=True` and nothing is stored or charged, so a
        retry is safe. The API repairs the parts into a valid conversation and lists every
        change in `warnings`. At most 500 parts; charged per million estimated tokens stored."""
        body: dict[str, Any] = {
            "parts": [
                part.model_dump(mode="json", exclude_none=True)
                if isinstance(part, BaseModel)
                else dict(part)
                for part in parts
            ]
        }
        if chat is not None:
            body["chat"] = dict(chat)
        path = f"{chat_path(ExternalRef(external_id))}/import"
        data = await self._post(path, body, options, idempotent=True)
        if isinstance(data, dict) and cast("dict[str, Any]", data).get("skipped"):
            return _parse(ImportSkippedResponse, data)
        return _parse(ImportChatResponse, data)

    async def get(
        self,
        chat_id: Id,
        *,
        include: Literal["usage"] | None = None,
        options: RequestOptions | None = None,
    ) -> ChatSummary:
        """A chat owned by your organisation; another's, or a missing one, is a 404.
        `include="usage"` adds the chat's cost and token totals as `usage`."""
        return await self._get_at(chat_id, include, options)

    async def delete(self, chat_id: Id, *, options: RequestOptions | None = None) -> None:
        """Delete a chat and its history. A turn in progress is aborted, and the content is
        unrecoverable once this returns. Usage and cost records are kept, so `runs.get` still
        answers."""
        await self._delete_at(chat_id, options)

    async def update(
        self,
        chat_id: Id,
        *,
        title: str | _Unset | None = UNSET,
        description: str | _Unset | None = UNSET,
        user_metadata: Mapping[str, Any] | _Unset | None = UNSET,
        options: RequestOptions | None = None,
    ) -> ChatSummary:
        """Change a chat's `title`, `description` or `user_metadata`; fields left out are
        unchanged. A title or description passed as `None` or `""` is removed. `user_metadata`
        is merged one top-level key at a time: keys given replace the stored ones and keys given
        as `None` are removed. The namespace and external id cannot be changed. Returns the
        updated chat."""
        body = _update_body(title, description, user_metadata)
        return await self._update_at(chat_id, body, options)

    async def runs(
        self,
        chat_id: Id,
        *,
        after_id: Id | None = None,
        before_id: Id | None = None,
        limit: int | None = None,
        options: RequestOptions | None = None,
    ) -> AsyncPage[RunSummary]:
        """List a chat's runs, newest first: your turns and the compaction runs Twigg made for
        the chat, with status, model, usage, cost and timing. The context manifest is left out;
        `runs.get` has it.

        Iterating walks towards older runs by default. Passing `before_id` pages towards newer
        runs instead, and iteration then yields them oldest first."""
        query = compact(after_id=after_id, before_id=before_id, limit=limit)
        return await self._runs_at(chat_id, query, options)

    async def delete_by_namespace(
        self, namespace_prefix: str, *, options: RequestOptions | None = None
    ) -> ChatsDeleted:
        """Delete every chat in `namespace_prefix` and every namespace beneath it, by path
        segment: `swarm/run-abc` covers `swarm/run-abc/agent-17` but not `swarm/run-abcd`. Each
        is deleted as `delete` deletes one. Returns how many live chats were deleted. Pair it
        with `config.delete` to remove the subtree's configuration too."""
        query = {"namespace_prefix": namespace_prefix}
        return _parse(ChatsDeleted, await self._delete("/api/v1/chats", query, options))

    async def _get_at(
        self, chat: ChatRef, include: str | None, options: RequestOptions | None
    ) -> ChatSummary:
        data = await self._get(chat_path(chat), compact(include=include), options)
        return _parse(ChatSummary, data)

    async def _update_at(
        self, chat: ChatRef, body: dict[str, Any], options: RequestOptions | None
    ) -> ChatSummary:
        return _parse(ChatSummary, await self._patch(chat_path(chat), body, options))

    async def _runs_at(
        self, chat: ChatRef, query: dict[str, Any], options: RequestOptions | None
    ) -> AsyncPage[RunSummary]:
        path = f"{chat_path(chat)}/runs"
        return await _by_id(
            lambda q: self._get(path, q, options), lambda d: _parse(RunPage, d), query
        )

    async def _pending_tool_calls_at(
        self, chat: ChatRef, options: RequestOptions | None
    ) -> list[ToolCall]:
        """Tool calls the chat is waiting on: those since the last prompt with no `tool_result`
        yet, oldest first, read from history. A new prompt closes open calls, so nothing before
        it can be pending."""
        answered: set[str] = set()
        pending: list[ToolCall] = []
        # Walking back from the newest page yields parts newest first, so results come before
        # the calls they answer.
        page = await self._history_at(chat, {"limit": 50}, options)
        async for item in page:
            body = item.part
            if isinstance(body, HistoryPrompt):
                break
            if isinstance(body, HistoryToolResult):
                answered.add(str(body.tool_use_id))
            elif isinstance(body, HistoryToolCall) and str(body.tool_use_id) not in answered:
                call = ToolCall(str(body.tool_use_id), body.tool_name, None, body.arguments)
                parse_input(call)
                pending.insert(0, call)
        return pending

    async def _delete_at(self, chat: ChatRef, options: RequestOptions | None) -> None:
        await self._delete(chat_path(chat), None, options)

    async def list(
        self,
        *,
        namespace: str | None = None,
        after_id: Id | None = None,
        before_id: Id | None = None,
        limit: int | None = None,
        include: Literal["usage"] | None = None,
        options: RequestOptions | None = None,
    ) -> AsyncPage[ChatSummary]:
        """List chats, newest first. A `namespace` includes everything beneath it.
        `include="usage"` adds each chat's cost and token totals as `usage`.

        Iterating walks towards older chats by default. Passing `before_id` pages towards newer
        chats instead, and iteration then yields them oldest first."""
        query = compact(
            namespace=namespace,
            after_id=after_id,
            before_id=before_id,
            limit=limit,
            include=include,
        )
        return await _by_id(
            lambda q: self._get("/api/v1/chats", q, options), lambda d: _parse(ChatPage, d), query
        )

    async def history(
        self,
        chat_id: Id,
        *,
        before_ordinal: int | None = None,
        after_ordinal: int | None = None,
        limit: int | None = None,
        include: Literal["stubs", "none", "full"] | None = None,
        include_client_data: bool | None = None,
        options: RequestOptions | None = None,
    ) -> AsyncHistoryPage[HistoryPart]:
        """Read a chat's parts. Each page holds parts oldest first; with no cursor it is the
        newest page. `include_client_data=True` adds the `client_data` parts were sent with.

        Iterating walks backwards from there, yielding parts newest first, which is what a
        transcript view loading upwards wants. Passing `after_ordinal` pages forwards instead
        and yields parts oldest first."""
        query = compact(
            before_ordinal=before_ordinal,
            after_ordinal=after_ordinal,
            limit=limit,
            include=include,
            include_client_data=include_client_data,
        )
        return await self._history_at(chat_id, query, options)

    async def _history_at(
        self, chat: ChatRef, query: dict[str, Any], options: RequestOptions | None
    ) -> AsyncHistoryPage[HistoryPart]:
        forward = query.get("after_ordinal") is not None
        path = f"{chat_path(chat)}/history"

        async def load(query: dict[str, Any]) -> AsyncHistoryPage[HistoryPart]:
            page = _parse(HistoryPageResponse, await self._get(path, query, options))
            cursor = page.last_ordinal if forward else page.first_ordinal
            step = (
                None
                if cursor is None
                else (
                    lambda: load(
                        {**query, ("after_ordinal" if forward else "before_ordinal"): cursor}
                    )
                )
            )
            return AsyncHistoryPage(
                page.data, page.has_more, step, reverse=not forward, response=page
            )

        return await load(query)


class AsyncRuns(AsyncResource):
    async def get(self, run_id: Id, *, options: RequestOptions | None = None) -> RunInspection:
        """A run's status, usage, cost once settled, and the configuration it used."""
        data = await self._get(f"/api/v1/runs/{segment(run_id)}", options=options)
        return _parse(RunInspection, data)

    async def wait_for_settlement(
        self, run_id: Id, *, wait: float = 600, options: RequestOptions | None = None
    ) -> RunInspection:
        """Wait until the run's charge has landed, polling with backoff, and return it with
        `cost` set. A turn's result has no cost while settlement is pending, which can lag by
        seconds or, rarely, hours. Raises APITimeoutError after `wait` seconds (default 10
        minutes)."""
        deadline = time.monotonic() + wait
        delay = 1.0
        while True:
            run = await self.get(run_id, options=options)
            if run.settled_at is not None or (is_finished(run) and run.cost is not None):
                return run
            if time.monotonic() + delay > deadline:
                raise APITimeoutError(
                    f"Run {run_id} had not settled after {wait:g}s", code="settlement_timeout"
                )
            await self._transport.sleep(delay)
            delay = min(delay * 2, 30.0)


class AsyncModels(AsyncResource):
    async def list(self, *, options: RequestOptions | None = None) -> builtins.list[CatalogueModel]:
        """Models available to this organisation, priced for it. Use `name` as `model`."""
        return _list_of(CatalogueModel, await self._get("/api/v1/models", options=options))


class AsyncNamespaces(AsyncResource):
    async def list(self, *, options: RequestOptions | None = None) -> AsyncPage[str]:
        """Every namespace chats use, ascending. Returned as a page, like every other listing,
        so code keeps working if the endpoint starts paginating."""
        page = _parse(NamespacePage, await self._get("/api/v1/namespaces", options=options))
        return AsyncPage(list(page.data), False, None, response=page)


class AsyncUsageResource(AsyncResource):
    async def query(
        self,
        *,
        range: Literal["24h", "7d", "30d", "90d"],
        bin: Literal["hour", "day"] | None = None,
        group_by: UsageDimension | None = None,
        namespace: str | None = None,
        options: RequestOptions | None = None,
    ) -> UsageReport:
        """Usage and cost over a window, optionally binned and grouped. A `namespace` includes
        everything beneath it."""
        query = compact(range=range, bin=bin, group_by=group_by, namespace=namespace)
        return _parse(UsageReport, await self._get("/api/v1/usage", query, options))


class AsyncCatalogueResource(AsyncResource):
    """The public model catalogue. No API key needed; with one, prices reflect the
    organisation's own rate."""

    async def list(self, *, options: RequestOptions | None = None) -> Catalogue:
        data = await self._get("/v1/catalogue", options=options, auth="optional")
        return _parse(Catalogue, data)

    async def get(
        self, name: str, *, options: RequestOptions | None = None
    ) -> CatalogueModelResponse:
        """One model by catalogue name. Names may contain slashes."""
        path = "/v1/catalogue/" + "/".join(segment(part) for part in name.split("/"))
        return _parse(
            CatalogueModelResponse, await self._get(path, options=options, auth="optional")
        )

    async def markdown(self, *, options: RequestOptions | None = None) -> str:
        """The catalogue as a Markdown table, for prompts and docs."""
        return await self._transport.text(
            ApiRequest("GET", "/v1/catalogue/models.md", auth="optional", accept="text/plain"),
            options,
        )


class AsyncMeta(AsyncResource):
    """Discovery, version and platform updates. No API key needed."""

    async def discovery(self, *, options: RequestOptions | None = None) -> Discovery:
        """Links to the docs, OpenAPI document and llms.txt."""
        return _parse(Discovery, await self._get("/", options=options, auth="optional"))

    async def version(self, *, options: RequestOptions | None = None) -> ApiVersion:
        data = await self._get("/api/v1/version", options=options, auth="optional")
        return _parse(ApiVersion, data)

    async def updates(self, *, options: RequestOptions | None = None) -> list[PublicPlatformUpdate]:
        """Published platform updates: releases, notices and maintenance."""
        data = await self._get("/api/v1/updates", options=options, auth="optional")
        return _list_of(PublicPlatformUpdate, data)


class AsyncConfigSurface(AsyncResource):
    """What the four configuration surfaces share. Each is versioned per scope: publishing
    creates a version and activates it, restoring re-activates an older one, and withdrawing
    removes the scope's override so it inherits from its parent."""

    _base = ""

    async def _publish(self, body: dict[str, Any], options: RequestOptions | None) -> Any:
        # Not retried on failure: a second publish would be a second version.
        return await self._post(self._base, body, options)

    async def _restore(self, version_id: Id, options: RequestOptions | None) -> Any:
        # Activating the version that is already active changes nothing, so this may retry.
        path = f"{self._base}/{segment(version_id)}/activate"
        return await self._post(path, None, options, idempotent=True)

    async def withdraw(
        self, *, namespace: str | None = None, options: RequestOptions | None = None
    ) -> DeactivateResponse:
        """Remove this scope's override so it inherits from its parent."""
        data = await self._delete(f"{self._base}/active", compact(namespace=namespace), options)
        return _parse(DeactivateResponse, data)


class AsyncInstructions(AsyncConfigSurface):
    """System instructions. `append` adds to the parent scope's; `replace` cuts the chain."""

    _base = "/api/v1/config/instructions"

    async def publish(
        self,
        *,
        body: str,
        mode: Literal["append", "replace"] = "append",
        namespace: str | None = None,
        options: RequestOptions | None = None,
    ) -> ConfigVersionResponse:
        data = await self._publish(compact(body=body, mode=mode, namespace=namespace), options)
        return _parse(ConfigVersionResponse, data)

    async def versions(
        self, *, namespace: str | None = None, options: RequestOptions | None = None
    ) -> list[ConfigVersionResponse]:
        """Every version in exactly this scope (not its children), without bodies."""
        data = await self._get(self._base, compact(namespace=namespace), options)
        return _list_of(ConfigVersionResponse, data)

    async def get(
        self, version_id: Id, *, options: RequestOptions | None = None
    ) -> InstructionResponse:
        """One version with its body."""
        data = await self._get(f"{self._base}/{segment(version_id)}", options=options)
        return _parse(InstructionResponse, data)

    async def restore(
        self, version_id: Id, *, options: RequestOptions | None = None
    ) -> ConfigVersionResponse:
        return _parse(ConfigVersionResponse, await self._restore(version_id, options))


class AsyncTools(AsyncConfigSurface):
    """Saved tool bundles, offered to every run in the scope."""

    _base = "/api/v1/config/tools"

    async def publish(
        self,
        *,
        definitions: Sequence[Any],
        mode: Literal["append", "replace"] = "append",
        namespace: str | None = None,
        options: RequestOptions | None = None,
    ) -> ConfigVersionResponse:
        """Publish a bundle. `definitions` are tool definitions or `@tool` objects."""
        body = compact(definitions=list(definitions), mode=mode, namespace=namespace)
        return _parse(ConfigVersionResponse, await self._publish(body, options))

    async def versions(
        self, *, namespace: str | None = None, options: RequestOptions | None = None
    ) -> list[ConfigVersionResponse]:
        """Every version in exactly this scope (not its children), without definitions."""
        data = await self._get(self._base, compact(namespace=namespace), options)
        return _list_of(ConfigVersionResponse, data)

    async def get(
        self, version_id: Id, *, options: RequestOptions | None = None
    ) -> ToolSchemaResponse:
        """One version with its definitions."""
        data = await self._get(f"{self._base}/{segment(version_id)}", options=options)
        return _parse(ToolSchemaResponse, data)

    async def restore(
        self, version_id: Id, *, options: RequestOptions | None = None
    ) -> ConfigVersionResponse:
        return _parse(ConfigVersionResponse, await self._restore(version_id, options))


class AsyncBudgets(AsyncConfigSurface):
    """Context budgets. Each scope has a default budget plus optional per-model ones; budgets do
    not combine across scopes, the nearest one wins."""

    _base = "/api/v1/config/budgets"

    async def publish(
        self,
        *,
        budget: Mapping[str, Any],
        model_ids: Sequence[Id] | None = None,
        namespace: str | None = None,
        options: RequestOptions | None = None,
    ) -> list[ContextBudgetResponse]:
        """Publish one budget document for each of `model_ids`, or the scope default when there
        are none. Returns one new version per model."""
        ids = None if model_ids is None else [str(m) for m in model_ids]
        body = compact(budget=budget, model_ids=ids, namespace=namespace)
        return _list_of(ContextBudgetResponse, await self._publish(body, options))

    async def active(
        self, *, namespace: str | None = None, options: RequestOptions | None = None
    ) -> list[ContextBudgetResponse]:
        """The active budgets in exactly this scope, with their documents."""
        data = await self._get(self._base, compact(namespace=namespace), options)
        return _list_of(ContextBudgetResponse, data)

    async def versions(
        self,
        *,
        namespace: str | None = None,
        model: Id | None = None,
        options: RequestOptions | None = None,
    ) -> list[ContextBudgetResponse]:
        """Every version in exactly this scope, optionally for one model."""
        query = compact(namespace=namespace, model=None if model is None else str(model))
        return _list_of(
            ContextBudgetResponse, await self._get(f"{self._base}/versions", query, options)
        )

    async def restore(
        self, version_id: Id, *, options: RequestOptions | None = None
    ) -> ContextBudgetResponse:
        return _parse(ContextBudgetResponse, await self._restore(version_id, options))

    async def withdraw(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        *,
        namespace: str | None = None,
        model: Id | None = None,
        options: RequestOptions | None = None,
    ) -> DeactivateResponse:
        """Remove this scope's budget for `model`, or its default budget."""
        query = compact(namespace=namespace, model=None if model is None else str(model))
        return _parse(
            DeactivateResponse, await self._delete(f"{self._base}/active", query, options)
        )


class AsyncRetention(AsyncConfigSurface):
    """Retention policies: what of a chat's history is replayed, and how it is cut down."""

    _base = "/api/v1/config/retention"

    async def publish(
        self,
        *,
        rules: Mapping[str, Any],
        namespace: str | None = None,
        options: RequestOptions | None = None,
    ) -> RetentionPolicyResponse:
        data = await self._publish(compact(rules=rules, namespace=namespace), options)
        return _parse(RetentionPolicyResponse, data)

    async def versions(
        self, *, namespace: str | None = None, options: RequestOptions | None = None
    ) -> list[RetentionPolicyResponse]:
        """Every version in exactly this scope, with its rules."""
        data = await self._get(self._base, compact(namespace=namespace), options)
        return _list_of(RetentionPolicyResponse, data)

    async def restore(
        self, version_id: Id, *, options: RequestOptions | None = None
    ) -> RetentionPolicyResponse:
        return _parse(RetentionPolicyResponse, await self._restore(version_id, options))


class AsyncConfig(AsyncResource):
    def __init__(self, transport: AsyncTransport) -> None:
        super().__init__(transport)
        self.instructions = AsyncInstructions(transport)
        self.tools = AsyncTools(transport)
        self.budgets = AsyncBudgets(transport)
        self.retention = AsyncRetention(transport)

    async def resolve(
        self, *, namespace: str | None = None, options: RequestOptions | None = None
    ) -> ResolvedConfig:
        """The effective instructions, tools and retention for a scope, after inheritance."""
        data = await self._get("/api/v1/config/resolved", compact(namespace=namespace), options)
        return _parse(ResolvedConfig, data)

    async def resolve_budget(
        self,
        *,
        namespace: str | None = None,
        model: Id | None = None,
        options: RequestOptions | None = None,
    ) -> ResolvedBudget:
        """The budget a model would run under in a scope, and where it came from."""
        query = compact(namespace=namespace, model=None if model is None else str(model))
        return _parse(
            ResolvedBudget, await self._get("/api/v1/config/resolved-budget", query, options)
        )

    async def defaults(self, *, options: RequestOptions | None = None) -> DefaultPoliciesResponse:
        """The platform defaults used when no scope has published a budget or policy."""
        data = await self._get("/api/v1/config/defaults", options=options)
        return _parse(DefaultPoliciesResponse, data)

    async def namespaces(self, *, options: RequestOptions | None = None) -> list[str]:
        """Every namespace with configuration or chats."""
        return list(await self._get("/api/v1/config/namespaces", options=options))

    async def delete(
        self, namespace_prefix: str, *, options: RequestOptions | None = None
    ) -> ConfigDeletion:
        """Permanently delete every instruction, tool, retention and budget version, active or
        not, in `namespace_prefix` and every namespace beneath it, by path segment.
        Organisation-wide configuration is never touched, and chats there keep working under
        what their ancestors still configure. Unlike `withdraw` this cannot be undone: the
        deleted version ids answer 404 afterwards, including from runs that used them. Returns
        how many versions were deleted."""
        query = {"namespace_prefix": namespace_prefix}
        return _parse(ConfigDeletion, await self._delete("/api/v1/config", query, options))


class AsyncAborts(AsyncResource):
    """The abort call, shared by the responses resource and streams."""

    async def abort(
        self, chat: ChatRef, *, run_id: Id | None = None, options: RequestOptions | None = None
    ) -> AbortAccepted:
        query = compact(run_id=None if run_id is None else str(run_id))
        data = await self._post(f"{chat_path(chat)}/abort", None, options, query=query)
        return _parse(AbortAccepted, data)
