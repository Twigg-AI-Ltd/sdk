import { describe, expect, it } from "vitest";
import { z } from "zod";
import { tool } from "../src/index.js";
import { MockTwigg, streamBuilder } from "../src/testing/index.js";
import { doneEvent, runEvent, setup, sseResponse, sseText } from "./helpers.js";

const lookup = tool({
  name: "lookup",
  input: z.object({ q: z.string() }),
  run: ({ q }) => `found ${q}`,
});

const PERSON = {
  type: "json_schema" as const,
  json_schema: {
    name: "person",
    strict: true,
    schema: {
      type: "object",
      properties: { name: { type: "string" } },
      required: ["name"],
      additionalProperties: false,
    },
  },
};

function callTurn() {
  return sseResponse(
    sseText([
      runEvent,
      ["block_start", { kind: "tool_call", tool_use_id: "t1", tool_name: "lookup" }],
      ["delta", { kind: "tool_input", text: '{"q":"x"}' }],
      ["block_stop", {}],
      doneEvent({
        stop_reason: "tool_use",
        pending_tool_calls: [{ tool_use_id: "t1", tool_name: "lookup" }],
      }),
    ]),
  );
}

function answerTurn(text: string) {
  return sseResponse(
    sseText([
      runEvent,
      ["block_start", { kind: "text" }],
      ["delta", { kind: "text", text }],
      doneEvent(),
    ]),
  );
}

describe("tool_choice and response_format", () => {
  it("are sent as given", async () => {
    const { twigg, api } = setup();
    api.reply(answerTurn('{"name":"Ada"}'));
    const chat = twigg.chat("00000000-0000-7000-8000-000000000001", { model: "m" });
    const result = await chat.send("Who?", {
      tool_choice: { type: "tool", name: "lookup" },
      response_format: PERSON,
    });
    expect(JSON.parse(result.text)).toEqual({ name: "Ada" });
    expect(api.requests[0]?.body).toMatchObject({
      tool_choice: { type: "tool", name: "lookup" },
      response_format: PERSON,
    });
  });

  it("in a tool loop, force tools on the first turn only and keep the format on every turn", async () => {
    const { twigg, api } = setup();
    api.reply(callTurn(), answerTurn('{"name":"Ada"}'));
    const outcome = await twigg.responses
      .runTools("00000000-0000-7000-8000-000000000001", {
        model: "m",
        input: [{ type: "prompt", text: "go" }],
        tools: [lookup],
        tool_choice: "required",
        response_format: PERSON,
      })
      .final();
    expect(outcome.result.text).toBe('{"name":"Ada"}');
    expect(api.requests[0]?.body).toMatchObject({
      tool_choice: "required",
      response_format: PERSON,
    });
    expect(api.requests[1]?.body).not.toHaveProperty("tool_choice");
    expect(api.requests[1]?.body).toMatchObject({ response_format: PERSON });
  });
});

describe("regenerate and edit", () => {
  it("send the trigger and message id, and only on the first turn of a tool loop", async () => {
    const { twigg, api } = setup();
    api.reply(answerTurn("again"), answerTurn("edited"), callTurn(), answerTurn("done"));
    const chat = twigg.chat("00000000-0000-7000-8000-000000000001", { model: "m" });
    await chat.regenerate("part-1").final();
    expect(api.requests[0]?.body).toMatchObject({
      input: [],
      trigger: "regenerate",
      message_id: "part-1",
    });
    await chat.edit("part-2", "New question").final();
    expect(api.requests[1]?.body).toMatchObject({
      input: [{ type: "prompt", text: "New question" }],
      trigger: "edit",
      message_id: "part-2",
    });
    await chat
      .runTools("Again, with tools", { tools: [lookup], trigger: "edit", message_id: "part-3" })
      .final();
    expect(api.requests[2]?.body).toMatchObject({ trigger: "edit", message_id: "part-3" });
    expect(api.requests[3]?.body).not.toHaveProperty("trigger");
    expect(api.requests[3]?.body).not.toHaveProperty("message_id");
  });

  it("rewind MockTwigg history like the API, and lastPrompt finds the target", async () => {
    const twigg = new MockTwigg();
    twigg.respond(
      streamBuilder().text("Cats.").done(),
      streamBuilder().text("Felines.").done(),
      streamBuilder().text("Dogs.").done(),
    );
    const chat = await twigg.chats.open({}, { model: "m" });
    await chat.send("One word about cats");
    const prompt = await chat.lastPrompt();
    expect(prompt?.part).toMatchObject({ type: "prompt", text: "One word about cats" });
    const promptId = prompt?.id ?? "";
    await chat.regenerate(promptId).final();
    const texts = async () => {
      const out: string[] = [];
      for await (const part of chat.history({ after_ordinal: -1 }))
        out.push(`${part.part.type}:${"text" in part.part ? part.part.text : ""}`);
      return out;
    };
    expect(await texts()).toEqual(["prompt:One word about cats", "message:Felines."]);
    await chat.edit(promptId, "One word about dogs").final();
    expect(await texts()).toEqual(["prompt:One word about dogs", "message:Dogs."]);

    await expect(chat.regenerate(promptId).final()).rejects.toMatchObject({
      status: 422,
      code: "rewind_not_latest",
    });
  });

  it("lastPrompt is undefined for a chat never prompted", async () => {
    const twigg = new MockTwigg();
    const chat = await twigg.chats.open();
    expect(await chat.lastPrompt()).toBeUndefined();
  });
});
