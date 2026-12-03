# @twigg/sdk

TypeScript client for the [Twigg API](https://twigg.ai/docs). No runtime dependencies; runs on
Node 22+, Deno, Bun and edge runtimes.

<!-- docs:install -->
```bash
npm install @twigg/sdk
```
<!-- /docs:install -->

You do not need an SDK to use Twigg: the API is plain HTTP and there is no client-side state to
keep in sync. This package removes the fiddly parts: parsing the stream, assembling tool calls,
running the tool loop, and recovering a turn when the connection drops.

<!-- docs:quickstart -->
```ts
import { Twigg } from "@twigg/sdk";

const twigg = new Twigg({ model: "claude-opus-5" }); // reads TWIGG_API_KEY

const chat = await twigg.chats.open({ namespace: "acme/user-99", title: "Billing" });
const reply = await chat.send("What changed in billing?");
console.log(reply.text, reply.cost);
```
<!-- /docs:quickstart -->

`model` on the client is the default for every turn; a chat's defaults or a single call can
override it. `system` adds a system prompt to one request, after the instructions configured for
the namespace; it is not stored, so pass it with every turn it should apply to (or in the chat's
defaults).

The chat and its history live on Twigg, so there is nothing to store. To carry on a
conversation later, list the namespace and pick one up:

```ts
for await (const summary of twigg.chats.list({ namespace: "acme/user-99" })) {
  console.log(summary.title, summary.updated_at);
}

const chat = twigg.chat(summary); // or twigg.chat(id); the record stays on chat.data
await chat.send("Where were we?");
```

## Quick reference

<!-- docs:reference -->
```ts
import { Twigg, tool } from "@twigg/sdk";

const twigg = new Twigg({ model: "gpt-6-luna" });                  // key from TWIGG_API_KEY
const models = await twigg.models.list();                          // names to pass as `model`

const chat = await twigg.chats.open({ namespace: "acme/user-99" }); // new chat
const again = twigg.chat(chatId);                                   // existing chat, no request
const byPhone = twigg.chatByExternalId("+447700900123");            // your own id; made on first send

const reply = await chat.send("Hi");             // .text .cost .usage .toolCalls .stopReason
const streamed = await chat.stream("Hi").on("text", (d) => process.stdout.write(d)).final();
const outcome = await chat.runTools("Hi", { tools: [myTool] }).final(); // the tool loop

for await (const c of twigg.chats.list({ namespace: "acme" })) {}  // every chat, newest first
for await (const p of chat.history({ after_ordinal: -1 })) {}      // transcript, oldest first

const acme = twigg.namespace("acme");                               // pins the namespace
await acme.config.instructions.publish({ mode: "append", body: "Answer briefly." });
const run = await twigg.runs.waitForSettlement(reply.runId);        // the final cost
```
<!-- /docs:reference -->

Every failure is a `TwiggError`; `@twigg/sdk/testing` has `MockTwigg` for tests without a network.
Runnable versions of all of this are in [examples/](https://github.com/Twigg-AI-Ltd/sdk/tree/main/examples).

## Chats by your own id

Give a chat your own identifier, such as the sender's phone number or another system's
conversation id, and address it by that instead of Twigg's chat id. There is then no mapping to
store: the first message creates the chat, and every later one lands in the same chat.

```ts
const chat = twigg.chatByExternalId(`whatsapp:${from}`, { chat: { namespace: "support" } });
const reply = await chat.send(text); // one request, whether or not the chat existed
```

Every call on the handle (`send`, `stream`, `runTools`, `retry`, `history`, `get`, `update`,
`runs`, `delete`, `abort`) goes to the external-id routes, recovery after a dropped connection included. `chat`
describes the chat to create; on an existing chat it is ignored, except that a different
`namespace` is refused with 409 `external_id_namespace_mismatch`. External ids are unique per
organisation, so prefix them (`whatsapp:`, `sms:`) to keep separate channels apart.

`twigg.chats.openByExternalId(id)` creates or fetches the chat and returns an ordinary `Chat` with
its Twigg id. `getByExternalId`, `updateByExternalId`, `runsByExternalId`, `deleteByExternalId`
and `historyByExternalId` are on `twigg.chats`; `createByExternalId`, `runToolsByExternalId` and `abortByExternalId` are on
`twigg.responses`. `chats.create({ external_id })` sets one on a new chat, and is refused with 409
`external_id_taken` when another chat holds it.

An external id travels in URL paths, so it appears in request logs. If it identifies a person and
that matters to you, use a hash or another opaque value instead.

When tools run somewhere else, as in an automation workflow, a second message can arrive while a
tool is still running. Pass `wait_for_pending_tool_calls: 60` and that message is refused with 409
`tool_calls_pending` and a `Retry-After` header, instead of closing the open tool calls.

### Bringing a conversation over

To move a conversation that started elsewhere, import it as the chat's history before its first
message. No model is called; the chat's first turn compacts the history if it needs to.

```ts
const chat = twigg.chatByExternalId(`whatsapp:${from}`, { chat: { namespace: "support" } });
const imported = await chat.importHistory([
  { type: "prompt", text: "Where is my order?" },
  { type: "tool_call", tool_use_id: "c1", name: "track", arguments: { order: 7 } },
  { type: "tool_result", tool_use_id: "c1", tool_name: "track", text: "Shipped" },
  { type: "message", text: "It shipped this morning." },
]);
if ("skipped" in imported) console.log(`already had ${imported.existing_parts} parts`);
else for (const w of imported.warnings) console.warn(w.code, w.message);
```

Only an empty chat is written to: a chat with history answers `skipped: true` and nothing is
stored or charged, so retrying is safe. The API repairs the parts into a valid conversation
(results that answer no call are dropped, calls with no result are closed, tool names are made
provider-safe) and lists every change in `warnings`. `arguments` may also be a string holding a
JSON object. At most 500 parts per import, charged per million estimated tokens stored;
`twigg.chats.importByExternalId(id, { parts, chat })` does the same without a handle. A turn
running on the chat makes it 409 `chat_busy`.

## Managing a chat

```ts
await chat.update({ title: "Refund", user_metadata: { tier: "gold", trial: null } });

const { usage } = await chat.get({ include: "usage" }); // cost and token totals, all runs
for await (const run of chat.runs()) console.log(run.model, run.status, run.cost);
```

`update` changes only the fields you pass. A `title` or `description` of `null` or `""` removes
it, and `user_metadata` merges one key at a time: keys you send replace the stored ones, and a
key sent as `null` is removed. The namespace and external id cannot change.

`usage` is computed only when asked for, on `get` and on `chats.list({ include: "usage" })`. Its
`cost` counts settled runs only; `unsettled_runs` says how many may still add to it. `runs` lists
the chat's turns and the compaction runs Twigg made for it, newest first; `twigg.runs.get(id)`
adds the context manifest.

To keep your own data beside a message, such as your UI's message id, send a part with
`client_data`. It is stored encrypted, never sent to a model, and read back from history:

```ts
await chat.send({ type: "prompt", text, client_data: { messageId: "m-7" } });
const page = await chat.history({ include_client_data: true }); // part.client_data
```

## Regenerating and editing

```ts
const prompt = await chat.lastPrompt();
const again = await chat.regenerate(prompt.id).final(); // answer the last prompt again
const edited = await chat.edit(prompt.id, "Make it shorter").final(); // replace it
```

Both rewind the chat's latest turn and are destructive: `regenerate` deletes everything after the
last prompt, and `edit` deletes the prompt as well, before the new answer is written. Only the
latest turn can be rewound. The id is a part from that turn as `history()` returns it, which
`lastPrompt()` finds; an id from an older turn is refused with 422 `rewind_not_latest`, which
also catches a client whose view of the chat is out of date. `runTools` takes `trigger` and
`message_id` too, and rewinds once before its first turn.

## Streaming

```ts
const stream = chat.stream("Summarise the refunds module");

for await (const event of stream) {
  if (event.event === "delta" && event.data.kind === "text") process.stdout.write(event.data.text);
}

const result = await stream.final();
```

Or with listeners:

```ts
const result = await chat
  .stream("Summarise the refunds module")
  .on("text", (delta) => process.stdout.write(delta))
  .on("toolCall", (call) => console.log("called", call.name, call.input))
  .final();
```

`result` has the joined `text` and `reasoning`, every block in order, tool calls with parsed
`input`, `pendingToolCalls`, `stopReason`, `usage` and `cost` (a decimal string; `null` until
settled).

The lower-level call is `twigg.responses.create(chatId, { model, input })`, which takes the API's
request body as is.

### Dropped connections

Dropping a connection never cancels a turn on Twigg. If the stream drops after the run started,
`final()` waits for the run to finish and rebuilds the result from the chat's history, marked
`recovered: true`. If it drops before the run was named, the SDK submits again with the same
idempotency key, which either starts the turn or names the run to recover. Turn this off with
`{ recover: false }`.

### Stopping a turn

```ts
const stream = chat.stream("Write a long essay");
setTimeout(() => stream.abort(), 5_000); // stops it on Twigg; the stream ends with stop_reason "aborted"
await stream.final();
```

`abort()` is safe to fire and forget: it does nothing if the stream never started, has
finished, or failed.

To stop reading without stopping the turn, call `stream.close()`; the turn carries on and lands in
history. Breaking out of a `for await` loop closes the stream the same way, unless `final()` is
also waiting for it. Passing a `signal` only detaches this client too; add `abortRun: true` to
stop the turn as well.

## Tools

<!-- docs:tools -->
```ts
import { tool } from "@twigg/sdk";
import { z } from "zod";

const readFile = tool({
  name: "read_file",
  description: "Read a file from the repository",
  input: z.object({ path: z.string() }),
  run: ({ path }) => fs.readFile(path, "utf8"),
});

const outcome = await chat.runTools("Summarise the billing module", { tools: [readFile] }).final();
console.log(outcome.text, outcome.turns.length);
```
<!-- /docs:tools -->

The loop streams a turn, runs the tools it calls (up to 8 at once), submits their results, and
repeats until the model answers without calling more.

- `input` is any [Standard Schema](https://standardschema.dev) that can describe itself as JSON
  Schema (Zod 4.2+ does). Or pass a plain JSON Schema as `inputSchema`.
- Arguments are validated before `run`. Invalid arguments and thrown errors go back to the model
  as `is_error` results so it can correct itself; `onToolError: "throw"` stops instead.
- Return a string, any JSON value, or a `ToolResult` for media, error flags and trust levels.
- Tools already published to the namespace run through `handlers: { name: fn }`.
- `stopReason` is the model's, or `max_iterations`, or `unhandled_tool_calls` when the model
  called a tool you have no handler for (the calls are on `result.pendingToolCalls`), or
  `awaiting_approval` (see below).
- `idempotencyKey: "job-7"` makes a restarted loop recover turns that already ran. Turns are
  submitted as `job-7-0`, `job-7-1`, ...; keys may use letters, digits and `-._~`.
- `tool_choice` (`"auto"`, `"none"`, `"required"` or `{ type: "tool", name }`) applies to the
  loop's first turn only; later turns are the model's choice, or a forced call would never end.

### Approvals

```ts
const deleteFile = tool({
  name: "delete_file",
  input: z.object({ path: z.string() }),
  needsApproval: true, // or ({ path }, context) => path.startsWith("/etc")
  run: ({ path }) => fs.rm(path),
});

const first = await chat.runTools("Clean up the build folder", { tools: [deleteFile] }).final();
if (first.stopReason === "awaiting_approval") {
  // Ask a person, as long as it takes. Nothing needs to stay in memory meanwhile.
  const approvals = first.approvalRequests.map((call) => ({ toolUseId: call.id, approved: true }));
  await chat.runTools([], { tools: [deleteFile], approvals }).final();
}
```

A step with any call needing approval runs none of its calls: the loop stops with
`awaiting_approval`, lists the calls on `approvalRequests` and emits an `approval_request` event.
Running the rest first would send their results and start the next turn before anyone decided.

Resuming with `approvals` reads the chat's pending calls and answers each one before the first
turn: an approved call runs with the arguments the model sent, a denied one goes back to the model
as an error with your `reason`, and a call that needs no approval runs as usual. A decision for a
call the chat is not waiting on throws, as does a pending call left without one. When the
request names `chat: { namespace }`, the chat must be in that namespace before anything runs (a
chat id from someone else's namespace is refused with 409 `external_id_namespace_mismatch`), so pass it
whenever the chat id comes from a browser. Arguments that
fail validation are not asked about; they go back to the model as an error.

### Client-side tools

Leave out `run` for a tool the caller answers itself: a browser action, or a question to the user.
The model sees the definition; when it calls the tool the loop stops with `unhandled_tool_calls`.
Answer each call with a `tool_result` part and run the loop again:

```ts
const askUser = tool({ name: "ask_user", input: z.object({ question: z.string() }) });

const pending = await chat.pendingToolCalls(); // also on result.pendingToolCalls
const answers = pending.map((call) => ({
  type: "tool_result",
  tool_use_id: call.id,
  tool_name: call.name,
  text: "Friday at 8pm",
}));
await chat.runTools(answers, { tools: [askUser] }).final();
```

`chat.pendingToolCalls()` reads the open calls from history (calls since the last prompt with no
result yet), so a server that keeps nothing between requests can still answer them.

### Forcing tools and structured output

```ts
await chat.send("What's the weather in Leeds?", {
  tools: [weather],
  tool_choice: { type: "tool", name: "weather" }, // or "required", "none"
});

const result = await chat.send("Invent a person", {
  response_format: {
    type: "json_schema",
    json_schema: {
      name: "person",
      schema: {
        type: "object",
        properties: { name: { type: "string" }, age: { type: "integer" } },
        required: ["name", "age"],
        additionalProperties: false,
      },
    },
  },
});
const person = JSON.parse(result.text);
```

`response_format` uses each provider's native structured outputs, and the JSON is the turn's
ordinary text, streamed as text deltas. Reasoning models think before they answer, so leave
`max_tokens` room for both. Neither field is stored: send them with each turn they apply to. In a
tool loop, `response_format` goes with every turn, so the final answer follows it.

A model that cannot honour one says so in `result.warnings` instead of failing:
`tool_choice_downgraded` (Claude models cannot be forced; the turn ran as `auto`) or
`structured_output_unsupported` (the answer is free text).

## Attachments

```ts
import { media } from "@twigg/sdk";

await chat.send(["What is wrong with this chart?", await media.fromFile("chart.png")]);
```

`media.fromBytes`, `fromBase64`, `fromDataUrl` (a browser upload) and `fromUrl` cover the other
sources. `media.check(model, items)`
lists what a model would reject, using the limits from `twigg.models.list()`.

## Namespaces

```ts
const tenant = twigg.namespace("acme").child("user-99"); // acme/user-99

await tenant.chats.open({}, { model: "claude-opus-5" });
for await (const chat of tenant.chats.list()) console.log(chat.id);
await tenant.config.instructions.publish({ mode: "append", body: "Answer briefly." });
```

To clear out a namespace and everything beneath it, such as a finished batch job's, delete its
chats and then its configuration. Both cannot be undone:

```ts
const job = twigg.namespace("swarm").child("run-abc");
const { deleted } = await job.chats.deleteAll(); // twigg.chats.deleteByNamespace("swarm/run-abc")
await job.config.delete(); // twigg.config.delete("swarm/run-abc")
```

Prefixes match whole path segments: `swarm/run-abc` covers `swarm/run-abc/agent-1` but not
`swarm/run-abcd`. Organisation-wide configuration is never deleted.

## Listing

List calls can be awaited for one page or iterated for every item:

```ts
const page = await twigg.chats.list({ namespace: "acme" });
const older = await page.nextPage();

for await (const chat of twigg.chats.list({ namespace: "acme" })) {
  // every chat in acme and beneath it, newest first
}
```

History iterates newest first from the latest page. Pass `after_ordinal` to page forwards instead,
oldest first.

## Configuration

```ts
await twigg.config.tools.publish({
  namespace: "acme",
  mode: "append",
  definitions: [readFile.definition],
});
const effective = await twigg.config.resolve({ namespace: "acme/support" });
```

`instructions`, `tools`, `budgets` and `retention` each support `publish`, `versions`, `restore`
and `withdraw`. To manage configuration as files, see [`@twigg/cli`](../cli).

## Forwarding a stream to a browser

On the server:

```ts
export async function POST(request: Request) {
  const { chatId, text } = await request.json();
  return twigg.chat(chatId, { model: "claude-opus-5" }).stream(text).toResponse();
}
```

In the browser, with no API key:

```ts
import { readForwardedStream } from "@twigg/sdk/browser";

const turn = readForwardedStream(await fetch("/api/chat", { method: "POST", body }));
turn.on("text", (_, all) => render(all));
const result = await turn.final();
```

`toReadableStream()` gives the bare stream for Hono, Express (`Readable.fromWeb`) and friends.
If the browser disconnects, the SDK stops reading; the turn still finishes on Twigg.

Only what a chat UI renders is forwarded: text, reasoning and tool-call blocks, and `done`
without its cost. Configuration warnings (which can name other namespaces and provider keys)
stay on the server, and errors carry their code with a generic message. Pass
`toResponse({}, { events: "all" })` to forward everything as received.

## Errors

Every failure is a `TwiggError` carrying the API's `status`, `code`, `message`, `hint` and
`details`. Subclasses let you catch by kind: `AuthenticationError`, `InsufficientBalanceError`,
`NotFoundError`, `ConflictError`, `IdempotencyConflictError`, `ValidationError`,
`RateLimitError`, `UpstreamError`, `ServiceUnavailableError`, `StreamError` (a failure after the
stream opened), and `ConnectionError` / `TimeoutError` for failures with no response.

A chat already running a turn answers 409 `chat_busy` with `Retry-After`. The client waits and
sends again within `maxRetries`, and raises `ConflictError` with that code only if the chat is
still busy after that.

A turn that fails after it started saved its input in the chat, so do not send the input again.
The error's `retryOf` names the failed run; retry it with an empty input:

```ts
try {
  await chat.send("Summarise the report");
} catch (error) {
  if (error instanceof TwiggError && error.retryOf) await chat.retry(error.retryOf).final();
  else throw error;
}
```

## Retries and timeouts

Reads, deletes and restores retry up to twice on network errors, timeouts, 429 and 5xx, honouring
`Retry-After`. Publishes and chat creation retry only on 429, since a second attempt after a
partial failure could create a second version or chat. Turn submissions retry safely because
their idempotency key makes a duplicate harmless. Each attempt times out after 60 seconds;
streams count as dropped after 5 minutes of silence (`idleTimeout`).

```ts
const twigg = new Twigg({ maxRetries: 4, timeout: 20_000 });
await twigg.models.list({ timeout: 5_000, signal: controller.signal });
```

## Testing your code

`@twigg/sdk/testing` has a client backed by an in-memory Twigg, so tests run through the real SDK
without a network or credits:

```ts
import { MockTwigg, streamBuilder } from "@twigg/sdk/testing";

const twigg = new MockTwigg().respond(
  streamBuilder().text("Let me check.").toolCall("read_file", { path: "a.txt" }).done(),
  ({ history }) => streamBuilder().text(`Read ${history.length} parts`).done(),
);
```

Chats (including chats by external id and imports, stored as sent without the API's repairs), history and runs behave like the real API, `disconnectAfter(n)` exercises recovery, and
`twigg.server.calls` records every request. `recordingFetch` and `replayFetch` capture real
traffic once and replay it; recordings never include headers, so keys stay out of fixtures.

## Public calls

`twigg.catalogue` and `twigg.meta` work without an API key.
