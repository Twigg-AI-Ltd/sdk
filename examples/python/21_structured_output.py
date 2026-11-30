# Ask for JSON matching a schema, then force the model to call a specific tool.
import json

from twigg import Twigg, tool

twigg = Twigg(model="gpt-6-luna")
chat = twigg.chats.open(namespace="examples")

result = chat.send(
    "Invent a fictional programmer.",
    max_tokens=4096,  # reasoning models think before answering; leave room for both
    response_format={
        "type": "json_schema",
        "json_schema": {
            "name": "person",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "age": {"type": "integer"},
                    "languages": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["name", "age", "languages"],
                "additionalProperties": False,
            },
        },
    },
)
if any(w.code == "structured_output_unsupported" for w in result.warnings):
    print(result.text)
else:
    print(json.loads(result.text))


@tool
def weather(city: str) -> str:
    """Current weather for a city."""
    return f"Sunny in {city}"


# Forced on the first turn only; the model then answers with the result.
outcome = chat.run_tools(
    "Tell me a joke.", tools=[weather], tool_choice={"type": "tool", "name": "weather"}
).final()
print(outcome.result.text, [w.code for w in outcome.result.warnings])
chat.delete()
