// Ask for JSON matching a schema, then force the model to call a specific tool.
import { Twigg, tool } from "@twigg/sdk";

const twigg = new Twigg({ model: "gpt-6-luna" });
const chat = await twigg.chats.open({ namespace: "examples" });

const result = await chat.send("Invent a fictional programmer.", {
  max_tokens: 4096, // reasoning models think before answering; leave room for both
  response_format: {
    type: "json_schema",
    json_schema: {
      name: "person",
      strict: true,
      schema: {
        type: "object",
        properties: {
          name: { type: "string" },
          age: { type: "integer" },
          languages: { type: "array", items: { type: "string" } },
        },
        required: ["name", "age", "languages"],
        additionalProperties: false,
      },
    },
  },
});
if (result.warnings.some((w) => w.code === "structured_output_unsupported")) console.log(result.text);
else console.log(JSON.parse(result.text));

const weather = tool({
  name: "weather",
  description: "Current weather for a city",
  inputSchema: {
    type: "object",
    properties: { city: { type: "string" } },
    required: ["city"],
    additionalProperties: false,
  },
  run: ({ city }) => `Sunny in ${city}`,
});
// Forced on the first turn only; the model then answers with the result.
const outcome = await chat
  .runTools("Tell me a joke.", { tools: [weather], tool_choice: { type: "tool", name: "weather" } })
  .final();
console.log(outcome.result.text, outcome.result.warnings.map((w) => w.code));
await chat.delete();
