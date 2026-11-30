from __future__ import annotations

from typing import Any

from twigg import tool

from .helpers import CHAT, answer_turn, call_turn, history_page, json_response, part, setup

PERSON: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "person",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
}


@tool
def lookup(q: str) -> str:
    """Look something up."""
    return f"found {q}"


def test_tool_choice_and_response_format_are_sent_as_given() -> None:
    twigg, api, _ = setup()
    api.reply(answer_turn('{"name":"Ada"}'))
    chat = twigg.chat(CHAT, model="m")
    result = chat.send(
        "Who?", tool_choice={"type": "tool", "name": "lookup"}, response_format=PERSON
    )
    assert result.text == '{"name":"Ada"}'
    assert api.body(0)["tool_choice"] == {"type": "tool", "name": "lookup"}
    assert api.body(0)["response_format"] == PERSON


def test_a_tool_loop_forces_tools_on_the_first_turn_only_and_keeps_the_format() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "lookup", '{"q":"x"}')]), answer_turn('{"name":"Ada"}'))
    outcome = twigg.responses.run_tools(
        CHAT,
        model="m",
        input=[{"type": "prompt", "text": "go"}],
        tools=[lookup],
        tool_choice="required",
        response_format=PERSON,
    ).final()
    assert outcome.result.text == '{"name":"Ada"}'
    assert api.body(0)["tool_choice"] == "required"
    assert api.body(0)["response_format"] == PERSON
    assert "tool_choice" not in api.body(1)
    assert api.body(1)["response_format"] == PERSON


def test_regenerate_and_edit_send_the_trigger_and_message_id() -> None:
    twigg, api, _ = setup()
    api.reply(answer_turn("again"), answer_turn("edited"))
    chat = twigg.chat(CHAT, model="m")
    chat.regenerate("part-1").final()
    assert api.body(0)["input"] == []
    assert api.body(0)["trigger"] == "regenerate"
    assert api.body(0)["message_id"] == "part-1"
    chat.edit("part-2", "New question").final()
    assert api.body(1)["input"] == [{"type": "prompt", "text": "New question"}]
    assert api.body(1)["trigger"] == "edit"
    assert api.body(1)["message_id"] == "part-2"


def test_a_rewinding_tool_loop_rewinds_once() -> None:
    twigg, api, _ = setup()
    api.reply(call_turn([("t1", "lookup", '{"q":"x"}')]), answer_turn("done"))
    chat = twigg.chat(CHAT, model="m")
    chat.run_tools("Again", tools=[lookup], trigger="edit", message_id="part-3").final()
    assert api.body(0)["trigger"] == "edit"
    assert api.body(0)["message_id"] == "part-3"
    assert "trigger" not in api.body(1)
    assert "message_id" not in api.body(1)


def test_last_prompt_walks_back_to_the_newest_prompt() -> None:
    twigg, api, _ = setup()
    parts = [
        part(0, "user", {"type": "prompt", "text": "first"}),
        part(1, "assistant", {"type": "message", "text": "a"}),
        part(2, "user", {"type": "prompt", "text": "second"}),
        part(3, "assistant", {"type": "message", "text": "b"}),
    ]
    api.reply(json_response(history_page(parts)))
    prompt = twigg.chat(CHAT).last_prompt()
    assert prompt is not None
    assert prompt.ordinal == 2
    assert api.last.url.params["limit"] == "50"


def test_last_prompt_is_none_for_a_chat_never_prompted() -> None:
    twigg, api, _ = setup()
    api.reply(json_response(history_page([])))
    assert twigg.chat(CHAT).last_prompt() is None
