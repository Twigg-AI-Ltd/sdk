// A client-side tool: one with no `run`, answered by the caller (a browser action, a question to
// the user). The loop stops with `unhandled_tool_calls`; answer each pending call with a
// `tool_result` part and run the loop again.
import { Twigg, tool } from "@twigg/sdk";

const askUser = tool({
  name: "ask_user",
  description: "Ask the user a question and wait for the answer",
  inputSchema: {
    type: "object",
    properties: { question: { type: "string" } },
    required: ["question"],
  },
});

const twigg = new Twigg({ model: "gpt-6-luna" });
const chat = await twigg.chats.open({ namespace: "examples", title: "Client tools example" });

// Stands in for asking the person in front of the app.
const answer = (question) => {
  console.log(`  model asks: ${question}`);
  return "Four people, Friday 4 December at 8pm, somewhere Italian in central London. Name: Sam.";
};

let outcome = await chat
  .runTools("Book me a table for dinner. Ask me anything you need first.", { tools: [askUser] })
  .final();
// The model may ask more than once; answer until it stops asking.
for (let rounds = 0; outcome.stopReason === "unhandled_tool_calls" && rounds < 3; rounds++) {
  // The same calls are on chat.pendingToolCalls(), for a server that kept nothing in memory.
  const answers = (await chat.pendingToolCalls()).map((call) => ({
    type: "tool_result",
    tool_use_id: call.id,
    tool_name: call.name,
    text: answer(call.input.question),
  }));
  outcome = await chat.runTools(answers, { tools: [askUser] }).final();
}
console.log(outcome.result.text);
