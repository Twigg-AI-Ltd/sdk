# A client-side tool: one with no function, answered by the caller (a browser action, a question
# to the user). The loop stops with `unhandled_tool_calls`; answer each pending call with a
# `tool_result` part and run the loop again.
from twigg import Tool, Twigg

ask_user = Tool(
    "ask_user",
    description="Ask the user a question and wait for the answer",
    input_schema={
        "type": "object",
        "properties": {"question": {"type": "string"}},
        "required": ["question"],
    },
)

twigg = Twigg(model="gpt-6-luna")
chat = twigg.chats.open(namespace="examples", title="Client tools example")


def answer(question: str) -> str:
    """Stands in for asking the person in front of the app."""
    print(f"  model asks: {question}")
    return "Four people, Friday 4 December at 8pm, somewhere Italian in central London. Name: Sam."


outcome = chat.run_tools(
    "Book me a table for dinner. Ask me anything you need first.", tools=[ask_user]
).final()
# The model may ask more than once; answer until it stops asking.
for _ in range(3):
    if outcome.stop_reason != "unhandled_tool_calls":
        break
    # The same calls are on chat.pending_tool_calls(), for a server that kept nothing in memory.
    answers = [
        {
            "type": "tool_result",
            "tool_use_id": call.id,
            "tool_name": call.name,
            "text": answer(call.input["question"]),
        }
        for call in chat.pending_tool_calls()
    ]
    outcome = chat.run_tools(answers, tools=[ask_user]).final()

print(outcome.result.text)
