from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from twigg import (
    ConflictError,
    Tool,
    ToolApproval,
    ToolContext,
    ToolResult,
    ToolResultSubmitted,
    media,
    tool,
)

from .helpers import (
    CHAT,
    answer_turn,
    call_turn,
    history_page,
    json_response,
    part,
    setup,
    setup_async,
)

ASK: dict[str, Any] = {"model": "claude-opus-5", "input": [{"type": "prompt", "text": "go"}]}


@tool
def read_file(path: str) -> str:
    """Read a file."""
    return f"contents of {path}"


class SearchArgs(BaseModel):
    query: str
    limit: int = 5


@tool(name="search")
def search_docs(args: SearchArgs, context: ToolContext) -> dict[str, Any]:
    return {"query": args.query, "limit": args.limit, "call": context.call.id}


def test_derives_the_definition_from_type_hints() -> None:
    assert read_file.definition == {
        "name": "read_file",
        "description": "Read a file.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "title": "Path"}},
            "required": ["path"],
        },
    }


def test_a_single_model_parameter_is_the_schema() -> None:
    schema = search_docs.definition["input_schema"]
    assert schema["properties"].keys() == {"query", "limit"}
    assert schema["required"] == ["query"]


def test_validates_input() -> None:
    assert read_file.parse({"path": "a"})[0] is True
    ok, message = read_file.parse({"path": 3})
    assert ok is False
    assert str(message).startswith("path: ")


def test_accepts_a_plain_json_schema() -> None:
    def echo(value: Any, context: ToolContext) -> Any:
        return value

    lookup = Tool("lookup", echo, input_schema={"type": "object"})
    assert lookup.definition["input_schema"] == {"type": "object"}
    assert lookup.parse({"anything": 1}) == (True, {"anything": 1})


def test_runs_requested_tools_and_stops_when_the_model_answers() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "read_file", '{"path":"a.txt"}')]), answer_turn("Done"))
    outcome = twigg.responses.run_tools(
        CHAT, **ASK, tools=[read_file], idempotency_key="job-7"
    ).final()
    assert outcome.stop_reason == "end_turn"
    assert outcome.result.text == "Done"
    assert len(outcome.turns) == 2
    assert api.body(0)["idempotency_key"] == "job-7-0"
    assert api.body(0)["tools"] == [read_file.definition]
    assert api.body(1)["idempotency_key"] == "job-7-1"
    assert api.body(1)["input"] == [
        {
            "type": "tool_result",
            "tool_use_id": "t1",
            "tool_name": "read_file",
            "text": "contents of a.txt",
            "is_error": False,
        }
    ]


def test_passes_context_and_model_arguments() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "search", '{"query":"refunds"}')]), answer_turn("ok"))
    twigg.responses.run_tools(CHAT, **ASK, tools=[search_docs]).final()
    assert api.body(1)["input"][0]["text"] == '{"query": "refunds", "limit": 5, "call": "t1"}'


def test_returns_bad_arguments_and_errors_to_the_model() -> None:
    @tool
    def boom() -> None:
        raise RuntimeError("disk full")

    twigg, api, _ = setup()
    api.reply(
        call_turn(
            [
                ("t1", "read_file", '{"path":7}'),
                ("t2", "boom", "{}"),
                ("t3", "read_file", "{not json"),
            ]
        ),
        answer_turn("ok"),
    )
    twigg.responses.run_tools(CHAT, **ASK, tools=[read_file, boom]).final()
    parts = api.body(1)["input"]
    assert [p["is_error"] for p in parts] == [True, True, True]
    assert parts[0]["text"].startswith("Invalid arguments for read_file: path:")
    assert parts[1]["text"] == "RuntimeError: disk full"
    assert parts[2]["text"].startswith("The arguments were not valid JSON")


def test_rethrows_when_asked() -> None:
    @tool
    def boom() -> None:
        raise RuntimeError("x")

    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "boom", "{}")]))
    with pytest.raises(RuntimeError, match="x"):
        twigg.responses.run_tools(CHAT, **ASK, tools=[boom], on_tool_error="throw").final()


def test_handlers_answer_published_tools_without_sending_definitions() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "lookup", '{"id":1}')]), answer_turn("ok"))

    def lookup(value: Any, context: ToolContext) -> Any:
        return {"found": value}

    twigg.responses.run_tools(CHAT, **ASK, handlers={"lookup": lookup}).final()
    assert "tools" not in api.body(0)
    assert api.body(1)["input"][0]["text"] == '{"found": {"id": 1}}'


def test_stops_when_a_tool_has_no_handler() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "mystery", "{}")]))
    outcome = twigg.responses.run_tools(CHAT, **ASK, tools=[read_file]).final()
    assert outcome.stop_reason == "unhandled_tool_calls"
    assert [c.name for c in outcome.result.pending_tool_calls] == ["mystery"]
    assert len(api.requests) == 1


def test_stops_at_max_iterations() -> None:
    twigg, api, _ = setup()
    api.reply(
        call_turn([("t1", "read_file", '{"path":"a"}')]),
        call_turn([("t2", "read_file", '{"path":"b"}')]),
    )
    outcome = twigg.responses.run_tools(CHAT, **ASK, tools=[read_file], max_iterations=2).final()
    assert outcome.stop_reason == "max_iterations"
    assert len(api.requests) == 2


def test_sends_media_trust_and_error_flags_from_a_tool_result() -> None:
    @tool
    def screenshot() -> ToolResult:
        return ToolResult(
            text="see image",
            media=[{"mime": "image/png", "data_base64": "AAAA"}],
            trust="untrusted",
        )

    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "screenshot", "")]), answer_turn("nice"))
    twigg.responses.run_tools(CHAT, **ASK, tools=[screenshot]).final()
    assert api.body(1)["input"][0] == {
        "type": "tool_result",
        "tool_use_id": "t1",
        "tool_name": "screenshot",
        "text": "see image",
        "is_error": False,
        "trust": "untrusted",
        "media": [{"mime": "image/png", "data_base64": "AAAA"}],
    }


def test_iterating_yields_turn_events_and_results() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "read_file", '{"path":"a"}')]), answer_turn("ok"))
    kinds: list[str] = []
    for event in twigg.responses.run_tools(CHAT, **ASK, tools=[read_file]):
        kinds.append(
            f"{event.iteration}:{event.event.event}" if event.type == "event" else event.type
        )
    assert "tool_result" in kinds
    assert [k for k in kinds if k.endswith(":done")] == ["0:done", "1:done"]


def test_the_sync_client_refuses_async_tools() -> None:
    @tool
    async def later() -> str:
        return "x"

    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "later", "{}")]), answer_turn("ok"))
    twigg.responses.run_tools(CHAT, **ASK, tools=[later]).final()
    assert "AsyncTwigg" in api.body(1)["input"][0]["text"]


# Approvals and client-side tools.


@tool(needs_approval=True)
def delete_file(path: str) -> str:
    """Delete a file."""
    return f"deleted {path}"


ask_user = Tool(
    "ask_user",
    input_schema={"type": "object", "properties": {"question": {"type": "string"}}},
)

PROMPT = {"type": "prompt", "text": "tidy up"}


def call_part(call_id: str, name: str, args: str) -> dict[str, Any]:
    return {"type": "tool_call", "tool_use_id": call_id, "tool_name": name, "arguments": args}


def result_part(call_id: str, name: str) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "tool_name": name,
        "text": "ok",
        "is_error": False,
        "trust": "trusted",
    }


def history(*bodies: dict[str, Any]) -> Any:
    """One history page holding these bodies, oldest first."""
    roles = {"prompt": "user", "tool_result": "user"}
    return json_response(
        history_page(
            [part(i + 1, roles.get(b["type"], "assistant"), b) for i, b in enumerate(bodies)]
        )
    )


def runs(*items: tuple[str, str]) -> Any:
    from .helpers import run_record

    data = [run_record("succeeded", id=run_id, origin=origin) for run_id, origin in items]
    return json_response({"data": data, "first_id": None, "last_id": None, "has_more": False})


RUN_1 = "0192f0a0-0000-7000-8000-0000000000a1"
RUN_C = "0192f0a0-0000-7000-8000-0000000000c1"


def test_a_client_side_tool_is_sent_and_left_pending_for_the_caller() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "ask_user", '{"question":"Which?"}')]))
    outcome = twigg.responses.run_tools(CHAT, **ASK, tools=[ask_user, read_file]).final()
    assert outcome.stop_reason == "unhandled_tool_calls"
    assert [c.id for c in outcome.result.pending_tool_calls] == ["t1"]
    assert api.body(0)["tools"][0] == ask_user.definition
    assert not ask_user.runnable


def test_approval_stops_the_step_before_any_call_runs() -> None:
    ran: list[str] = []

    @tool(name="read_file")
    def read(path: str) -> str:
        ran.append(path)
        return "contents"

    twigg, api, _ = setup()
    api.reply(
        call_turn([("t1", "read_file", '{"path":"a"}'), ("t2", "delete_file", '{"path":"b"}')])
    )
    runner = twigg.responses.run_tools(CHAT, **ASK, tools=[read, delete_file])
    kinds = [e.type for e in runner if e.type != "event"]
    outcome = runner.final()
    assert outcome.stop_reason == "awaiting_approval"
    assert [c.id for c in outcome.approval_requests] == ["t2"]
    assert kinds == ["turn", "approval_request"]
    assert ran == []
    assert len(api.requests) == 1


def test_approval_can_depend_on_the_arguments() -> None:
    @tool(needs_approval=lambda args, _ctx: args.path.startswith("/etc"))
    def write(path: str) -> str:
        return "written"

    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "write", '{"path":"/tmp/x"}')]), answer_turn("ok"))
    outcome = twigg.responses.run_tools(CHAT, **ASK, tools=[write]).final()
    assert outcome.stop_reason == "end_turn"
    assert outcome.approval_requests == []


def test_a_one_argument_approval_check_gets_just_the_input() -> None:
    @tool(needs_approval=lambda args: args.path.startswith("/etc"))
    def write(path: str) -> str:
        return "written"

    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "write", '{"path":"/tmp/x"}')]), answer_turn("ok"))
    outcome = twigg.responses.run_tools(CHAT, **ASK, tools=[write]).final()
    assert outcome.stop_reason == "end_turn"


def test_resume_reports_a_denial_as_a_denied_event() -> None:
    twigg, api, _ = setup()
    api.reply(history(PROMPT, call_part("t2", "delete_file", '{"path":"b"}')), answer_turn("ok"))
    runner = twigg.responses.run_tools(
        CHAT, model="m", input=[], tools=[delete_file], approvals=[ToolApproval("t2", False)]
    )
    results = [e for e in runner if e.type == "tool_result"]
    assert [(e.iteration, e.denied, e.call.id) for e in results] == [(-1, True, "t2")]


def test_resume_without_the_approved_tool_says_so() -> None:
    twigg, api, _ = setup()
    api.reply(history(PROMPT, call_part("t2", "delete_file", '{"path":"b"}')))
    runner = twigg.responses.run_tools(
        CHAT, model="m", input=[], approvals=[ToolApproval("t2", True)]
    )
    with pytest.raises(TypeError, match="no tool or handler named delete_file"):
        runner.final()


def test_invalid_arguments_go_back_to_the_model_without_asking() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "delete_file", '{"path":{}}')]), answer_turn("ok"))
    outcome = twigg.responses.run_tools(CHAT, **ASK, tools=[delete_file]).final()
    assert outcome.stop_reason == "end_turn"
    assert api.body(1)["input"][0]["is_error"] is True


def test_resume_runs_an_approved_call_with_the_stored_arguments() -> None:
    seen: list[str] = []

    @tool(name="delete_file", needs_approval=True)
    def delete(path: str, context: ToolContext) -> str:
        seen.extend([context.run_id, context.chat_id])
        return f"deleted {path}"

    twigg, api, _ = setup()
    api.reply(
        history(PROMPT, call_part("t2", "delete_file", '{"path":"b"}')),
        runs((RUN_C, "compaction"), (RUN_1, "customer")),
        answer_turn("Deleted."),
    )
    runner = twigg.responses.run_tools(
        CHAT,
        model="m",
        input=[],
        tools=[delete],
        approvals=[ToolApproval("t2", approved=True)],
    )
    submitted = [e.iteration for e in runner if isinstance(e, ToolResultSubmitted)]
    outcome = runner.final()
    assert outcome.stop_reason == "end_turn"
    assert seen == [RUN_1, CHAT]
    assert submitted == [-1]
    assert api.requests[0].url.path.endswith("/history")
    assert api.body(2)["input"] == [
        {
            "type": "tool_result",
            "tool_use_id": "t2",
            "tool_name": "delete_file",
            "text": "deleted b",
            "is_error": False,
        }
    ]


def test_resume_sends_a_denial_with_its_reason_without_running() -> None:
    twigg, api, _ = setup()
    api.reply(history(PROMPT, call_part("t2", "delete_file", '{"path":"b"}')), answer_turn("ok"))
    twigg.responses.run_tools(
        CHAT,
        model="m",
        input=[],
        tools=[delete_file],
        approvals=[{"tool_use_id": "t2", "approved": False, "reason": "keep it"}],
    ).final()
    # Nothing ran, so neither the chat nor its runs were looked up.
    assert [p.rsplit("/", 1)[-1] for p in api.paths()] == ["history", "responses"]
    sent = api.body(1)["input"][0]
    assert sent["text"] == "The user denied this tool call: keep it"
    assert sent["is_error"] is True


def test_resume_runs_the_other_calls_and_keeps_client_answers_in_call_order() -> None:
    twigg, api, _ = setup()
    api.reply(
        history(
            PROMPT,
            call_part("t1", "read_file", '{"path":"a"}'),
            call_part("t2", "ask_user", '{"question":"Sure?"}'),
            call_part("t3", "delete_file", '{"path":"b"}'),
        ),
        runs((RUN_1, "customer")),
        answer_turn("Done."),
    )
    answer = {
        "type": "tool_result",
        "tool_use_id": "t2",
        "tool_name": "ask_user",
        "text": "yes",
        "is_error": False,
    }
    twigg.responses.run_tools(
        CHAT,
        model="m",
        input=[answer],
        tools=[read_file, ask_user, delete_file],
        approvals=[ToolApproval("t3", approved=True)],
    ).final()
    sent = [(p["tool_use_id"], p["text"]) for p in api.body(2)["input"]]
    assert sent == [("t2", "yes"), ("t1", "contents of a"), ("t3", "deleted b")]


def test_resume_refuses_a_chat_outside_the_requests_namespace_before_running() -> None:
    ran: list[str] = []

    @tool(name="delete_file", needs_approval=True)
    def delete(path: str) -> str:
        ran.append(path)
        return ""

    NS = "users/alice"
    twigg, api, _ = setup()
    api.reply(
        json_response(
            {
                "id": "0192f0a0-0000-7000-8000-0000000000c9",
                "external_id": "ext-1",
                "namespace": NS,
                "title": None,
                "description": None,
                "length": 2,
                "user_metadata": {},
                "created_at": "2026-10-14T10:00:00Z",
                "updated_at": "2026-10-14T10:00:00Z",
            }
        )
    )
    runner = twigg.responses.run_tools_by_external_id(
        "ext-1",
        model="m",
        input=[],
        tools=[delete],
        chat={"namespace": "users/mallory"},
        approvals=[ToolApproval("t2", True)],
    )
    with pytest.raises(ConflictError) as raised:
        runner.final()
    assert raised.value.code == "external_id_namespace_mismatch"
    assert ran == []
    assert api.paths() == ["/api/v1/chats/external/ext-1"]


def test_resume_carries_on_for_a_chat_in_the_requests_namespace() -> None:
    NS = "users/alice"
    twigg, api, _ = setup()
    api.reply(
        json_response(
            {
                "id": "0192f0a0-0000-7000-8000-0000000000c9",
                "external_id": "ext-1",
                "namespace": NS,
                "title": None,
                "description": None,
                "length": 2,
                "user_metadata": {},
                "created_at": "2026-10-14T10:00:00Z",
                "updated_at": "2026-10-14T10:00:00Z",
            }
        ),
        history(PROMPT, call_part("t2", "delete_file", '{"path":"b"}')),
        answer_turn("ok"),
    )
    twigg.responses.run_tools_by_external_id(
        "ext-1",
        model="m",
        input=[],
        tools=[delete_file],
        chat={"namespace": NS},
        approvals=[ToolApproval("t2", False)],
    ).final()
    assert api.paths()[-1] == "/api/v1/chats/external/ext-1/responses"


def test_resume_refuses_a_decision_for_a_call_not_pending() -> None:
    twigg, api, _ = setup()
    api.reply(
        history(
            PROMPT, call_part("t2", "delete_file", '{"path":"b"}'), result_part("t2", "delete_file")
        )
    )
    runner = twigg.responses.run_tools(
        CHAT, model="m", input=[], tools=[delete_file], approvals=[ToolApproval("t2", True)]
    )
    with pytest.raises(TypeError, match="not waiting for approval"):
        runner.final()
    assert len(api.requests) == 1


def test_resume_refuses_while_a_call_still_needs_a_decision() -> None:
    twigg, api, _ = setup()
    api.reply(
        history(
            PROMPT,
            call_part("t2", "delete_file", '{"path":"b"}'),
            call_part("t3", "delete_file", '{"path":"c"}'),
        ),
        runs((RUN_1, "customer")),
    )
    runner = twigg.responses.run_tools(
        CHAT, model="m", input=[], tools=[delete_file], approvals=[ToolApproval("t2", True)]
    )
    with pytest.raises(TypeError, match=r"delete_file \(t3\)"):
        runner.final()


def test_resume_by_external_id_looks_the_chat_up_for_the_context() -> None:
    chat_ids: list[str] = []

    @tool(name="delete_file", needs_approval=True)
    def delete(context: ToolContext) -> str:
        chat_ids.append(context.chat_id)
        return ""

    twigg, api, _ = setup()
    summary = json_response(
        {
            "id": "0192f0a0-0000-7000-8000-0000000000c9",
            "external_id": "ext-1",
            "namespace": None,
            "title": None,
            "description": None,
            "length": 2,
            "user_metadata": {},
            "created_at": "2026-10-14T10:00:00Z",
            "updated_at": "2026-10-14T10:00:00Z",
        }
    )
    api.reply(
        history(PROMPT, call_part("t2", "delete_file", "{}")),
        summary,
        runs((RUN_1, "customer")),
        answer_turn("ok"),
    )
    twigg.responses.run_tools_by_external_id(
        "ext-1", model="m", input=[], tools=[delete], approvals=[ToolApproval("t2", True)]
    ).final()
    assert chat_ids == ["0192f0a0-0000-7000-8000-0000000000c9"]
    assert api.requests[0].url.path == "/api/v1/chats/external/ext-1/history"


async def test_async_client_resumes_and_awaits_an_async_check() -> None:
    async def risky(args: Any, _ctx: ToolContext) -> bool:
        return True

    @tool(name="delete_file", needs_approval=risky)
    async def delete(path: str) -> str:
        return f"deleted {path}"

    twigg, api, _ = setup_async()
    api.reply(call_turn([("t2", "delete_file", '{"path":"b"}')]))
    outcome = await twigg.responses.run_tools(CHAT, **ASK, tools=[delete]).final()
    assert outcome.stop_reason == "awaiting_approval"
    api.reply(
        history(PROMPT, call_part("t2", "delete_file", '{"path":"b"}')),
        runs((RUN_1, "customer")),
        answer_turn("Deleted."),
    )
    runner = twigg.responses.run_tools(
        CHAT, model="m", input=[], tools=[delete], approvals=[ToolApproval("t2", True)]
    )
    events = [e async for e in runner]
    # The async runner has its own event classes, so compare by type.
    assert [e.type for e in events if e.type != "event"] == ["tool_result", "turn"]
    assert (await runner.final()).stop_reason == "end_turn"


def test_pending_tool_calls_lists_open_calls_since_the_last_prompt() -> None:
    twigg, api, _ = setup()
    api.reply(
        history(
            call_part("t0", "read_file", "{}"),  # before the last prompt: closed by it
            PROMPT,
            call_part("t1", "read_file", '{"path":"a"}'),
            result_part("t1", "read_file"),
            call_part("t2", "ask_user", '{"question":"?"}'),
            call_part("t3", "delete_file", "{bad"),
        )
    )
    pending = twigg.chat(CHAT).pending_tool_calls()
    assert [c.id for c in pending] == ["t2", "t3"]
    assert pending[0].input == {"question": "?"}
    assert pending[1].input_error


def test_last_prompt_asks_for_client_data() -> None:
    twigg, api, _ = setup()
    api.reply(history(PROMPT))
    twigg.chat_by_external_id("ext-1").last_prompt()
    assert api.last.url.params["include_client_data"] == "true"


def test_from_data_url_reads_base64_and_percent_encoded_urls() -> None:
    assert media.from_data_url("data:image/png;base64,AAAA", "a.png") == {
        "mime": "image/png",
        "data_base64": "AAAA",
        "filename": "a.png",
    }
    assert media.from_data_url("data:text/plain;charset=utf-8,hi%20there")["data_base64"] == (
        "aGkgdGhlcmU="
    )
    with pytest.raises(ValueError, match="data: URL"):
        media.from_data_url("https://example.com/a.png")
