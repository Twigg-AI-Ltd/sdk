import { describe, expect, it } from "vitest";
import { z } from "zod";
import { ToolResult, tool } from "../src/index.js";
import { doneEvent, ids, json, runEvent, setup, sseResponse, sseText } from "./helpers.js";

const readFile = tool({
  name: "read_file",
  description: "Read a file",
  input: z.object({ path: z.string() }),
  run: ({ path }) => `contents of ${path}`,
});

function callTurn(calls: { id: string; name: string; args: string }[]) {
  return sseResponse(
    sseText([
      runEvent,
      ...calls.flatMap((c): [string, unknown][] => [
        ["block_start", { kind: "tool_call", tool_use_id: c.id, tool_name: c.name }],
        ["delta", { kind: "tool_input", text: c.args }],
        ["block_stop", {}],
      ]),
      doneEvent({
        stop_reason: "tool_use",
        pending_tool_calls: calls.map((c) => ({ tool_use_id: c.id, tool_name: c.name })),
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

const ask = { model: "claude-opus-5", input: [{ type: "prompt" as const, text: "go" }] };

describe("tool()", () => {
  it("derives the definition from a Zod schema, without the meta-schema URI", () => {
    expect(readFile.definition).toEqual({
      name: "read_file",
      description: "Read a file",
      input_schema: {
        type: "object",
        properties: { path: { type: "string" } },
        required: ["path"],
      },
    });
  });

  it("validates input with the schema", async () => {
    expect(await readFile.parse({ path: "a" })).toEqual({ ok: true, value: { path: "a" } });
    const bad = await readFile.parse({ path: 3 });
    expect(bad).toMatchObject({ ok: false });
    expect(bad.ok === false && bad.message).toMatch(/^path: /);
  });

  it("accepts a plain JSON Schema", () => {
    const t = tool<{ q: string }>({
      name: "search",
      inputSchema: { type: "object", properties: { q: { type: "string" } } },
      run: ({ q }) => q,
    });
    expect(t.definition.input_schema).toEqual({
      type: "object",
      properties: { q: { type: "string" } },
    });
  });
});

describe("runTools", () => {
  it("runs requested tools, submits results and stops when the model answers", async () => {
    const { twigg, api } = setup();
    api.reply(
      callTurn([{ id: "t1", name: "read_file", args: '{"path":"a.txt"}' }]),
      answerTurn("Done"),
    );
    const outcome = await twigg.responses
      .runTools(ids.chat, { ...ask, tools: [readFile], idempotencyKey: "job-7" })
      .final();
    expect(outcome.stopReason).toBe("end_turn");
    expect(outcome.result.text).toBe("Done");
    expect(outcome.turns).toHaveLength(2);
    expect(api.requests[0]?.body).toMatchObject({
      idempotency_key: "job-7-0",
      tools: [readFile.definition],
    });
    expect(api.requests[1]?.body).toMatchObject({
      idempotency_key: "job-7-1",
      input: [
        {
          type: "tool_result",
          tool_use_id: "t1",
          tool_name: "read_file",
          text: "contents of a.txt",
          is_error: false,
        },
      ],
    });
  });

  it("returns invalid arguments and thrown errors to the model as errors", async () => {
    const boom = tool({
      name: "boom",
      inputSchema: { type: "object" },
      run: () => {
        throw new Error("disk full");
      },
    });
    const { twigg, api } = setup();
    api.reply(
      callTurn([
        { id: "t1", name: "read_file", args: '{"path":7}' },
        { id: "t2", name: "boom", args: "{}" },
        { id: "t3", name: "read_file", args: "{not json" },
      ]),
      answerTurn("ok"),
    );
    await twigg.responses.runTools(ids.chat, { ...ask, tools: [readFile, boom] }).final();
    const input =
      (api.requests[1]?.body as { input: { text: string; is_error: boolean }[] } | undefined)
        ?.input ?? [];
    expect(input.map((p) => p.is_error)).toEqual([true, true, true]);
    expect(input[0]?.text).toMatch(/^Invalid arguments for read_file: path:/);
    expect(input[1]?.text).toBe("Error: disk full");
    expect(input[2]?.text).toMatch(/^The arguments were not valid JSON/);
  });

  it("rethrows a tool error when asked to", async () => {
    const boom = tool({
      name: "boom",
      inputSchema: { type: "object" },
      run: () => Promise.reject(new Error("x")),
    });
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "boom", args: "{}" }]));
    await expect(
      twigg.responses.runTools(ids.chat, { ...ask, tools: [boom], onToolError: "throw" }).final(),
    ).rejects.toThrow("x");
  });

  it("runs handlers for published tools without sending definitions", async () => {
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "lookup", args: '{"id":1}' }]), answerTurn("ok"));
    await twigg.responses
      .runTools(ids.chat, { ...ask, handlers: { lookup: (input) => ({ found: input }) } })
      .final();
    expect(api.requests[0]?.body).not.toHaveProperty("tools");
    expect(api.requests[1]?.body).toMatchObject({ input: [{ text: '{"found":{"id":1}}' }] });
  });

  it("stops with the calls pending when a tool has no handler", async () => {
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "mystery", args: "{}" }]));
    const outcome = await twigg.responses.runTools(ids.chat, { ...ask, tools: [readFile] }).final();
    expect(outcome.stopReason).toBe("unhandled_tool_calls");
    expect(outcome.result.pendingToolCalls.map((c) => c.name)).toEqual(["mystery"]);
    expect(api.requests).toHaveLength(1);
  });

  it("does not treat Object.prototype members as handlers", async () => {
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "constructor", args: '{"a":1}' }]));
    const outcome = await twigg.responses
      .runTools(ids.chat, { ...ask, handlers: { lookup: () => "ok" } })
      .final();
    expect(outcome.stopReason).toBe("unhandled_tool_calls");
    expect(api.requests).toHaveLength(1);
  });

  it("stops at maxIterations", async () => {
    const { twigg, api } = setup();
    api.reply(
      callTurn([{ id: "t1", name: "read_file", args: '{"path":"a"}' }]),
      callTurn([{ id: "t2", name: "read_file", args: '{"path":"b"}' }]),
    );
    const outcome = await twigg.responses
      .runTools(ids.chat, { ...ask, tools: [readFile], maxIterations: 2 })
      .final();
    expect(outcome.stopReason).toBe("max_iterations");
    expect(api.requests).toHaveLength(2);
  });

  it("sends media and error flags from a ToolResult", async () => {
    const shot = tool({
      name: "screenshot",
      inputSchema: { type: "object" },
      run: () =>
        new ToolResult({
          text: "see image",
          media: [{ mime: "image/png", data_base64: "AAAA" }],
          trust: "untrusted",
        }),
    });
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "screenshot", args: "" }]), answerTurn("nice"));
    await twigg.responses.runTools(ids.chat, { ...ask, tools: [shot] }).final();
    expect(api.requests[1]?.body).toMatchObject({
      input: [
        {
          text: "see image",
          is_error: false,
          trust: "untrusted",
          media: [{ mime: "image/png", data_base64: "AAAA" }],
        },
      ],
    });
  });

  it("yields each turn's events and the results it submitted", async () => {
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "read_file", args: '{"path":"a"}' }]), answerTurn("ok"));
    const kinds: string[] = [];
    for await (const event of twigg.responses.runTools(ids.chat, { ...ask, tools: [readFile] }))
      kinds.push(event.type === "event" ? `${event.iteration}:${event.event.event}` : event.type);
    expect(kinds).toContain("tool_result");
    expect(kinds.filter((k) => k.endsWith(":done"))).toEqual(["0:done", "1:done"]);
  });
});

// Approvals and client-side tools.

const deleteFile = tool({
  name: "delete_file",
  input: z.object({ path: z.string() }),
  needsApproval: true,
  run: ({ path }) => `deleted ${path}`,
});

const askUser = tool({ name: "ask_user", input: z.object({ question: z.string() }) });

/** One history page holding `parts` (oldest first), as GET .../history answers. */
function historyPage(parts: { type: string; [key: string]: unknown }[], from = 1) {
  return json({
    data: parts.map((part, i) => ({
      id: `p${from + i}`,
      ordinal: from + i,
      role: part.type === "prompt" || part.type === "tool_result" ? "user" : "assistant",
      part,
      created_at: "2026-12-01T00:00:00Z",
      user_metadata: {},
    })),
    first_ordinal: parts.length ? from : null,
    last_ordinal: parts.length ? from + parts.length - 1 : null,
    has_more: false,
  });
}

const promptPart = { type: "prompt", text: "tidy up" };
const callPart = (id: string, name: string, args: string) => ({
  type: "tool_call",
  tool_use_id: id,
  tool_name: name,
  arguments: args,
});
const resultPart = (id: string, name: string) => ({
  type: "tool_result",
  tool_use_id: id,
  tool_name: name,
  text: "ok",
  is_error: false,
  trust: "trusted",
});
const runsPage = (...runs: { id: string; origin: string }[]) =>
  json({ data: runs, first_id: runs[0]?.id ?? null, last_id: null, has_more: false });

type Sent = { input: { type: string; tool_use_id?: string; text?: string; is_error?: boolean }[] };
/** The `input` of request `i`, as the fake API recorded it. */
const sentInput = (api: ReturnType<typeof setup>["api"], i: number) =>
  (api.requests[i]?.body as Sent | undefined)?.input ?? [];

describe("client-side tools", () => {
  it("sends the definition and stops with the call pending for the caller", async () => {
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "ask_user", args: '{"question":"Which?"}' }]));
    const outcome = await twigg.responses
      .runTools(ids.chat, { ...ask, tools: [askUser, readFile] })
      .final();
    expect(outcome.stopReason).toBe("unhandled_tool_calls");
    expect(outcome.result.pendingToolCalls.map((c) => c.id)).toEqual(["t1"]);
    expect(api.requests[0]?.body).toMatchObject({
      tools: [askUser.definition, readFile.definition],
    });
    expect(askUser.run).toBeUndefined();
  });
});

describe("approvals", () => {
  it("stop the step before any of its calls run, and say which need a decision", async () => {
    const ran: string[] = [];
    const read = tool({
      name: "read_file",
      input: z.object({ path: z.string() }),
      run: ({ path }) => {
        ran.push(path);
        return "contents";
      },
    });
    const { twigg, api } = setup();
    api.reply(
      callTurn([
        { id: "t1", name: "read_file", args: '{"path":"a"}' },
        { id: "t2", name: "delete_file", args: '{"path":"b"}' },
      ]),
    );
    const runner = twigg.responses.runTools(ids.chat, { ...ask, tools: [read, deleteFile] });
    const events: string[] = [];
    for await (const e of runner) if (e.type !== "event") events.push(e.type);
    const outcome = await runner.final();
    expect(outcome.stopReason).toBe("awaiting_approval");
    expect(outcome.approvalRequests.map((c) => c.id)).toEqual(["t2"]);
    expect(events).toEqual(["turn", "approval_request"]);
    expect(ran).toEqual([]);
    expect(api.requests).toHaveLength(1);
  });

  it("can depend on the arguments", async () => {
    const write = tool({
      name: "write",
      input: z.object({ path: z.string() }),
      needsApproval: ({ path }) => path.startsWith("/etc"),
      run: () => "written",
    });
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "write", args: '{"path":"/tmp/x"}' }]), answerTurn("ok"));
    const outcome = await twigg.responses.runTools(ids.chat, { ...ask, tools: [write] }).final();
    expect(outcome.stopReason).toBe("end_turn");
    expect(outcome.approvalRequests).toEqual([]);
  });

  it("are not asked for arguments that fail validation; the model gets the error", async () => {
    const { twigg, api } = setup();
    api.reply(callTurn([{ id: "t1", name: "delete_file", args: '{"path":3}' }]), answerTurn("ok"));
    const outcome = await twigg.responses
      .runTools(ids.chat, { ...ask, tools: [deleteFile] })
      .final();
    expect(outcome.stopReason).toBe("end_turn");
    expect(sentInput(api, 1)[0]?.is_error).toBe(true);
  });

  it("resume: an approved call runs with the stored arguments, then the loop carries on", async () => {
    const seen: unknown[] = [];
    const del = tool({
      name: "delete_file",
      input: z.object({ path: z.string() }),
      needsApproval: true,
      run: ({ path }, context) => {
        seen.push(context.runId, context.chatId);
        return `deleted ${path}`;
      },
    });
    const { twigg, api } = setup();
    api.reply(
      historyPage([promptPart, callPart("t2", "delete_file", '{"path":"b"}')]),
      runsPage({ id: "run_c", origin: "compaction" }, { id: "run_1", origin: "customer" }),
      answerTurn("Deleted."),
    );
    const runner = twigg.responses.runTools(ids.chat, {
      model: "claude-opus-5",
      input: [],
      tools: [del],
      approvals: [{ toolUseId: "t2", approved: true }],
    });
    const results: number[] = [];
    for await (const e of runner) if (e.type === "tool_result") results.push(e.iteration);
    const outcome = await runner.final();
    expect(outcome.stopReason).toBe("end_turn");
    expect(seen).toEqual(["run_1", ids.chat]);
    expect(results).toEqual([-1]);
    expect(api.requests[0]?.url.pathname).toMatch(/\/history$/);
    expect(api.requests[2]?.body).toMatchObject({
      input: [{ type: "tool_result", tool_use_id: "t2", text: "deleted b", is_error: false }],
    });
  });

  it("resume: a denied call sends the reason without running", async () => {
    let ran = false;
    const del = tool({
      name: "delete_file",
      input: z.object({ path: z.string() }),
      needsApproval: true,
      run: () => {
        ran = true;
        return "";
      },
    });
    const { twigg, api } = setup();
    api.reply(
      historyPage([promptPart, callPart("t2", "delete_file", '{"path":"b"}')]),
      answerTurn("Fine, I won't."),
    );
    await twigg.responses
      .runTools(ids.chat, {
        model: "m",
        input: [],
        tools: [del],
        approvals: [{ toolUseId: "t2", approved: false, reason: "keep it" }],
      })
      .final();
    expect(ran).toBe(false);
    // No tool ran, so neither the chat nor its runs were looked up.
    expect(api.requests.map((r) => r.url.pathname.split("/").at(-1))).toEqual([
      "history",
      "responses",
    ]);
    expect(api.requests[1]?.body).toMatchObject({
      input: [
        {
          tool_use_id: "t2",
          text: "The user denied this tool call: keep it",
          is_error: true,
        },
      ],
    });
  });

  it("resume: runs the step's other calls, keeps the caller's client-tool answers, in call order", async () => {
    const { twigg, api } = setup();
    api.reply(
      historyPage([
        promptPart,
        callPart("t1", "read_file", '{"path":"a"}'),
        callPart("t2", "ask_user", '{"question":"Sure?"}'),
        callPart("t3", "delete_file", '{"path":"b"}'),
      ]),
      runsPage({ id: "run_1", origin: "customer" }),
      answerTurn("Done."),
    );
    const answer = {
      type: "tool_result" as const,
      tool_use_id: "t2",
      tool_name: "ask_user",
      text: "yes",
      is_error: false,
    };
    await twigg.responses
      .runTools(ids.chat, {
        model: "m",
        input: [answer],
        tools: [readFile, askUser, deleteFile],
        approvals: [{ toolUseId: "t3", approved: true }],
      })
      .final();
    const input = sentInput(api, 2);
    expect(input.map((p) => [p.tool_use_id, p.text])).toEqual([
      ["t2", "yes"],
      ["t1", "contents of a"],
      ["t3", "deleted b"],
    ]);
  });

  it("resume: reports a denial as a tool_result event marked denied", async () => {
    const { twigg, api } = setup();
    api.reply(
      historyPage([promptPart, callPart("t2", "delete_file", '{"path":"b"}')]),
      answerTurn("ok"),
    );
    const runner = twigg.responses.runTools(ids.chat, {
      model: "m",
      input: [],
      tools: [deleteFile],
      approvals: [{ toolUseId: "t2", approved: false }],
    });
    const results = [];
    for await (const e of runner) if (e.type === "tool_result") results.push(e);
    expect(results).toMatchObject([{ iteration: -1, denied: true, call: { id: "t2" } }]);
  });

  it("resume: an approved call with no tool passed says so", async () => {
    const { twigg, api } = setup();
    api.reply(historyPage([promptPart, callPart("t2", "delete_file", '{"path":"b"}')]));
    const run = twigg.responses
      .runTools(ids.chat, {
        model: "m",
        input: [],
        approvals: [{ toolUseId: "t2", approved: true }],
      })
      .final();
    await expect(run).rejects.toThrow(/no tool or handler named delete_file/);
  });

  it("resume: refuses a chat outside the request's namespace before any tool runs", async () => {
    let ran = false;
    const del = tool({
      name: "delete_file",
      inputSchema: { type: "object" },
      needsApproval: true,
      run: () => {
        ran = true;
        return "";
      },
    });
    const { twigg, api } = setup();
    api.reply(json({ id: "chat_9", external_id: "ext-1", namespace: "users/alice" }));
    const run = twigg.responses
      .runToolsByExternalId("ext-1", {
        model: "m",
        input: [],
        tools: [del],
        chat: { namespace: "users/mallory" },
        approvals: [{ toolUseId: "t2", approved: true }],
      })
      .final();
    await expect(run).rejects.toMatchObject({
      status: 409,
      code: "external_id_namespace_mismatch",
    });
    expect(ran).toBe(false);
    expect(api.requests.map((r) => r.url.pathname)).toEqual(["/api/v1/chats/external/ext-1"]);
  });

  it("resume: carries on for a chat in the request's namespace", async () => {
    const { twigg, api } = setup();
    api.reply(
      json({ id: "chat_9", external_id: "ext-1", namespace: "users/alice" }),
      historyPage([promptPart, callPart("t2", "delete_file", '{"path":"b"}')]),
      answerTurn("ok"),
    );
    await twigg.responses
      .runToolsByExternalId("ext-1", {
        model: "m",
        input: [],
        tools: [deleteFile],
        chat: { namespace: "users/alice" },
        approvals: [{ toolUseId: "t2", approved: false }],
      })
      .final();
    expect(api.requests.at(-1)?.url.pathname).toBe("/api/v1/chats/external/ext-1/responses");
  });

  it("resume: refuses a decision for a call the chat is not waiting on", async () => {
    const { twigg, api } = setup();
    api.reply(
      historyPage([
        promptPart,
        callPart("t2", "delete_file", '{"path":"b"}'),
        resultPart("t2", "delete_file"),
      ]),
    );
    const run = twigg.responses
      .runTools(ids.chat, {
        model: "m",
        input: [],
        tools: [deleteFile],
        approvals: [{ toolUseId: "t2", approved: true }],
      })
      .final();
    await expect(run).rejects.toThrow(/not waiting for approval/);
    expect(api.requests).toHaveLength(1);
  });

  it("resume: refuses to continue while a call still needs a decision", async () => {
    const { twigg, api } = setup();
    api.reply(
      historyPage([
        promptPart,
        callPart("t2", "delete_file", '{"path":"b"}'),
        callPart("t3", "delete_file", '{"path":"c"}'),
      ]),
      runsPage({ id: "run_1", origin: "customer" }),
    );
    const run = twigg.responses
      .runTools(ids.chat, {
        model: "m",
        input: [],
        tools: [deleteFile],
        approvals: [{ toolUseId: "t2", approved: true }],
      })
      .final();
    await expect(run).rejects.toThrow(/delete_file \(t3\)/);
  });

  it("resume by external id looks the chat up for the tool's context", async () => {
    let chatId: unknown;
    const del = tool({
      name: "delete_file",
      inputSchema: { type: "object" },
      needsApproval: true,
      run: (_, context) => {
        chatId = context.chatId;
        return "";
      },
    });
    const { twigg, api } = setup();
    api.reply(
      historyPage([promptPart, callPart("t2", "delete_file", "{}")]),
      json({ id: "chat_9", external_id: "ext-1" }),
      runsPage({ id: "run_1", origin: "customer" }),
      answerTurn("ok"),
    );
    await twigg.responses
      .runToolsByExternalId("ext-1", {
        model: "m",
        input: [],
        tools: [del],
        approvals: [{ toolUseId: "t2", approved: true }],
      })
      .final();
    expect(chatId).toBe("chat_9");
    expect(api.requests[0]?.url.pathname).toBe("/api/v1/chats/external/ext-1/history");
  });
});

describe("pendingToolCalls and lastPrompt", () => {
  it("pendingToolCalls lists calls since the last prompt without a result, oldest first", async () => {
    const { twigg, api } = setup();
    api.reply(
      historyPage([
        callPart("t0", "read_file", "{}"), // before the last prompt: closed by it
        promptPart,
        callPart("t1", "read_file", '{"path":"a"}'),
        resultPart("t1", "read_file"),
        callPart("t2", "ask_user", '{"question":"?"}'),
        callPart("t3", "delete_file", "{bad"),
      ]),
    );
    const pending = await twigg.chat(ids.chat).pendingToolCalls();
    expect(pending.map((c) => c.id)).toEqual(["t2", "t3"]);
    expect(pending[0]?.input).toEqual({ question: "?" });
    expect(pending[1]?.inputError).toBeTruthy();
  });

  it("lastPrompt asks for client_data", async () => {
    const { twigg, api } = setup();
    api.reply(historyPage([promptPart]));
    await twigg.chatByExternalId("ext-1").lastPrompt();
    expect(api.last.url.searchParams.get("include_client_data")).toBe("true");
  });
});
