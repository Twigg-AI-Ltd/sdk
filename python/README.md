# twigg

Python client for the [Twigg API](https://twigg.ai/docs). Sync and async, fully typed, built on
`httpx` and `pydantic`. Python 3.10+.

<!-- docs:install -->
```bash
pip install twigg
```
<!-- /docs:install -->

<!-- docs:quickstart -->
```python
from twigg import Twigg

twigg = Twigg(model="claude-opus-5")  # reads TWIGG_API_KEY

chat = twigg.chats.open(namespace="acme/user-99", title="Billing")
reply = chat.send("What changed in billing?")
print(reply.text)
```
<!-- /docs:quickstart -->

`model` on the client is the default for every turn; a chat's defaults or a single call can
override it. `system` adds a system prompt to one request, after the instructions configured for
the namespace; it is not stored, so pass it with every turn it should apply to (or in the chat's
defaults).

The chat and its history live on Twigg, so there is nothing to store. To carry on a
conversation later, list the namespace and pick one up:

```python
for summary in twigg.chats.list(namespace="acme/user-99"):  # newest first, every page
    print(summary.title, summary.updated_at)

latest = twigg.chats.list(namespace="acme/user-99", limit=1).data[0]
chat = twigg.chat(latest)  # or twigg.chat(chat_id); the record stays on chat.data
chat.send("Where were we?")
```

Every method has an async twin on `AsyncTwigg`:

```python
from twigg import AsyncTwigg

async with AsyncTwigg() as twigg:
    page = await twigg.chats.list(namespace="acme")
    async for chat in page:
        print(chat.id)
```

## Quick reference

<!-- docs:reference -->
```python
from twigg import Twigg, tool

twigg = Twigg(model="gpt-6-luna")  # key from TWIGG_API_KEY
models = twigg.models.list()  # names to pass as `model`

chat = twigg.chats.open(namespace="acme/user-99")  # new chat
again = twigg.chat(chat_id)  # existing chat, no request
by_phone = twigg.chat_by_external_id("+447700900123")  # your own id; made on first send

reply = chat.send("Hi")  # .text .cost .usage .tool_calls .stop_reason
with chat.stream("Hi") as stream:
    for text in stream.text_stream:
        print(text, end="")
outcome = chat.run_tools("Hi", tools=[my_tool]).final()  # the tool loop

chats = list(twigg.chats.list(namespace="acme"))  # every chat, newest first
transcript = list(chat.history(after_ordinal=-1))  # oldest first

acme = twigg.namespace("acme")  # pins the namespace
acme.config.instructions.publish(mode="append", body="Answer briefly.")
run = twigg.runs.wait_for_settlement(reply.run_id)  # the final cost
```
<!-- /docs:reference -->

`AsyncTwigg` has the same methods, awaited. Every failure is a `TwiggError`. Runnable versions of
all of this are in [examples/](https://github.com/Twigg-AI-Ltd/sdk/tree/main/examples).

## Chats by your own id

Give a chat your own identifier, such as the sender's phone number or another system's
conversation id, and address it by that instead of Twigg's chat id. There is then no mapping to
store: the first message creates the chat, and every later one lands in the same chat.

```python
chat = twigg.chat_by_external_id(f"whatsapp:{sender}", chat={"namespace": "support"})
reply = chat.send(text)  # one request, whether or not the chat existed
```

Every call on the handle (`send`, `stream`, `run_tools`, `retry`, `history`, `get`, `update`,
`runs`, `delete`, `abort`) goes to the external-id routes, recovery after a dropped connection included. `chat`
describes the chat to create; on an existing chat it is ignored, except that a different
`namespace` is refused with 409 `external_id_namespace_mismatch`. External ids are unique per
organisation, so prefix them (`whatsapp:`, `sms:`) to keep separate channels apart.

`twigg.chats.open_by_external_id(id)` creates or fetches the chat and returns an ordinary `Chat`
with its Twigg id. `get_by_external_id`, `update_by_external_id`, `runs_by_external_id`,
`delete_by_external_id` and `history_by_external_id` are on `twigg.chats`; `stream_by_external_id`, `run_tools_by_external_id` and `abort_by_external_id`
are on `twigg.responses`. `chats.create(external_id=...)` sets one on a new chat, and is refused
with 409 `external_id_taken` when another chat holds it.

An external id travels in URL paths, so it appears in request logs. If it identifies a person and
that matters to you, use a hash or another opaque value instead.

When tools run somewhere else, as in an automation workflow, a second message can arrive while a
tool is still running. Pass `wait_for_pending_tool_calls=60` and that message is refused with 409
`tool_calls_pending` and a `Retry-After` header, instead of closing the open tool calls.

### Bringing a conversation over

To move a conversation that started elsewhere, import it as the chat's history before its first
message. No model is called; the chat's first turn compacts the history if it needs to.

```python
chat = twigg.chat_by_external_id(f"whatsapp:{sender}", chat={"namespace": "support"})
imported = chat.import_history(
    [
        {"type": "prompt", "text": "Where is my order?"},
        {"type": "tool_call", "tool_use_id": "c1", "name": "track", "arguments": {"order": 7}},
        {"type": "tool_result", "tool_use_id": "c1", "tool_name": "track", "text": "Shipped"},
        {"type": "message", "text": "It shipped this morning."},
    ]
)
if isinstance(imported, ImportSkippedResponse):  # from twigg.types
    print(f"already had {imported.existing_parts} parts")
else:
    for warning in imported.warnings:
        print(warning.code, warning.message)
```

Only an empty chat is written to: a chat with history answers `skipped=True` and nothing is
stored or charged, so retrying is safe. The API repairs the parts into a valid conversation
(results that answer no call are dropped, calls with no result are closed, tool names are made
provider-safe) and lists every change in `warnings`. `arguments` may also be a string holding a
JSON object. At most 500 parts per import, charged per million estimated tokens stored;
`twigg.chats.import_by_external_id(id, parts, chat=...)` does the same without a handle. A turn
running on the chat makes it 409 `chat_busy`.

## Managing a chat

```python
chat.update(title="Refund", user_metadata={"tier": "gold", "trial": None})

usage = chat.get(include="usage").usage  # cost and token totals, all runs
for run in chat.runs():
    print(run.model, run.status, run.cost)
```

`update` changes only the fields you pass. A `title` or `description` of `None` or `""` removes
it, and `user_metadata` merges one key at a time: keys you pass replace the stored ones, and a key
passed as `None` is removed. The namespace and external id cannot change.

`usage` is computed only when asked for, on `get` and on `chats.list(include="usage")`. Its
`cost` counts settled runs only; `unsettled_runs` says how many may still add to it. `runs` lists
the chat's turns and the compaction runs Twigg made for it, newest first; `twigg.runs.get(id)`
adds the context manifest.

To keep your own data beside a message, such as your UI's message id, send a part with
`client_data`. It is stored encrypted, never sent to a model, and read back from history:

```python
chat.send({"type": "prompt", "text": text, "client_data": {"message_id": "m-7"}})
page = chat.history(include_client_data=True)  # part.client_data
```

## Regenerating and editing

```python
prompt = chat.last_prompt()
again = chat.regenerate(prompt.id).final()  # answer the last prompt again
edited = chat.edit(prompt.id, "Make it shorter").final()  # replace it
```

Both rewind the chat's latest turn and are destructive: `regenerate` deletes everything after the
last prompt, and `edit` deletes the prompt as well, before the new answer is written. Only the
latest turn can be rewound. The id is a part from that turn as `history()` returns it, which
`last_prompt()` finds; an id from an older turn is refused with 422 `rewind_not_latest`, which
also catches a client whose view of the chat is out of date. `run_tools` takes `trigger` and
`message_id` too, and rewinds once before its first turn.

## Streaming

```python
with twigg.responses.stream(
    chat.id, model="claude-opus-5", input=[{"type": "prompt", "text": "Hi"}]
) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
    result = stream.final()
```

Iterating a stream yields typed events (`RunEvent`, `DeltaEvent`, `BlockStopEvent`,
`DoneEvent`, ...); `stream.tool_calls` yields each tool call once its arguments have arrived;
`stream.run_id` names the run as soon as the stream does.

Each submission carries an idempotency key, generated when absent. If the connection drops, the
turn carries on server-side and `final()` rebuilds its result from the run and chat history
(`result.recovered` is then true). `stream.abort()` stops the turn on the server.

`stream.close()` closes the connection without stopping the turn, and is safe to call from
another thread or task while the stream is being read, as a cancel button would. Leaving a
`for` loop early keeps the connection open so `final()` still works; use the stream (or a tool
runner) as a context manager to close it when the block ends.

## Tools

<!-- docs:tools -->
```python
from twigg import tool


@tool
def read_file(path: str) -> str:
    """Read a file from the repo."""
    return open(path).read()


outcome = chat.run_tools("Summarise the billing module", tools=[read_file]).final()
print(outcome.stop_reason, outcome.text)
```
<!-- /docs:tools -->

The input schema comes from the type hints, or from a single pydantic model parameter. Input is
validated before the function runs; invalid input and raised exceptions go back to the model as
error results so it can correct itself (`on_tool_error="throw"` raises instead). Return a string,
any JSON value, or `ToolResult` for media, an error flag or a trust level. Declare a parameter
annotated `ToolContext` to see the call. `handlers={"name": fn}` answers tools already published
to the namespace. `idempotency_key="job-7"` makes a restarted loop recover turns that already
ran; turns are submitted as `job-7-0`, `job-7-1`, ..., and keys may use letters, digits and
`-._~`. On `AsyncTwigg` a turn's tools run concurrently: `async def` tools on the event
loop, plain `def` tools in worker threads so they never block it. With `on_tool_error="throw"`,
the first failure cancels the tools still running beside it. `tool_choice` applies to the
loop's first turn only; later turns are the model's choice, or a forced call would never end.
`stop_reason` is the model's, or `max_iterations`, `unhandled_tool_calls` (calls on
`result.pending_tool_calls`) or `awaiting_approval`.

### Approvals

```python
from twigg import ToolApproval, tool


@tool(needs_approval=True)  # or a function of the validated input and context
def delete_file(path: str) -> None:
    """Delete a file."""
    os.remove(path)


first = chat.run_tools("Clean up the build folder", tools=[delete_file]).final()
if first.stop_reason == "awaiting_approval":
    # Ask a person, as long as it takes. Nothing needs to stay in memory meanwhile.
    approvals = [ToolApproval(call.id, approved=True) for call in first.approval_requests]
    chat.run_tools([], tools=[delete_file], approvals=approvals).final()
```

A step with any call needing approval runs none of its calls: the loop stops with
`awaiting_approval`, lists the calls on `approval_requests` and emits an `ApprovalRequested`
event. Running the rest first would send their results and start the next turn before anyone
decided.

Resuming with `approvals` reads the chat's pending calls and answers each one before the first
turn: an approved call runs with the arguments the model sent, a denied one goes back to the model
as an error with your `reason`, and a call that needs no approval runs as usual. A decision for a
call the chat is not waiting on raises `TypeError`, as does a pending call left without one.
When the request names `chat={"namespace": ...}`, the chat must be in that namespace before
anything runs (a chat id from someone else's namespace raises `ConflictError`,
`external_id_namespace_mismatch`), so pass it whenever the chat id comes from a browser.
Arguments that fail validation are not asked about; they go back to the model as an error.

### Client-side tools

A `Tool` without a function is one the caller answers itself: a browser action, or a question to
the user. The model sees the definition; when it calls the tool the loop stops with
`unhandled_tool_calls`. Answer each call with a `tool_result` part and run the loop again:

```python
schema = {"type": "object", "properties": {"question": {"type": "string"}}}
ask_user = Tool("ask_user", input_schema=schema)

answers = [
    {"type": "tool_result", "tool_use_id": c.id, "tool_name": c.name, "text": "Friday at 8pm"}
    for c in chat.pending_tool_calls()  # also on result.pending_tool_calls
]
chat.run_tools(answers, tools=[ask_user]).final()
```

`chat.pending_tool_calls()` reads the open calls from history (calls since the last prompt with
no result yet), so a server that keeps nothing between requests can still answer them.

### Forcing tools and structured output

```python
chat.send(
    "What's the weather in Leeds?", tools=[weather], tool_choice={"type": "tool", "name": "weather"}
)

result = chat.send(
    "Invent a person",
    response_format={
        "type": "json_schema",
        "json_schema": {
            "name": "person",
            "schema": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
                "required": ["name", "age"],
                "additionalProperties": False,
            },
        },
    },
)
person = json.loads(result.text)
```

`tool_choice` is `"auto"`, `"none"`, `"required"` or `{"type": "tool", "name": ...}`.
`response_format` uses each provider's native structured outputs, and the JSON is the turn's
ordinary text, streamed as text deltas. Reasoning models think before they answer, so leave
`max_tokens` room for both. Neither field is stored: send them with each turn they apply to. In a
tool loop, `response_format` goes with every turn, so the final answer follows it.

A model that cannot honour one says so in `result.warnings` instead of failing:
`tool_choice_downgraded` (Claude models cannot be forced; the turn ran as `auto`) or
`structured_output_unsupported` (the answer is free text).

## Listing

Pages iterate over every item, fetching more as needed, in the paging direction:

```python
for chat in twigg.chats.list(namespace="acme"):
    ...  # newest first, everything in acme and beneath it

page = twigg.chats.history(chat_id)
older = page.next_page()
```

History iterates newest first from the latest page. Pass `after_ordinal` to page forwards
instead, oldest first; `after_ordinal=-1` reads a whole transcript from the start.

## Namespaces and configuration

```python
acme = twigg.namespace("acme")
acme.config.instructions.publish(body="Answer as Acme's billing assistant.")
support = acme.child("support")
effective = support.config.resolve()
```

`instructions`, `tools`, `budgets` and `retention` each support `publish`, `versions`,
`restore` and `withdraw`.

To clear out a namespace and everything beneath it, such as a finished batch job's, delete its
chats and then its configuration. Both cannot be undone:

```python
job = twigg.namespace("swarm").child("run-abc")
deleted = job.chats.delete_all().deleted  # twigg.chats.delete_by_namespace("swarm/run-abc")
job.config.delete()  # twigg.config.delete("swarm/run-abc")
```

Prefixes match whole path segments: `swarm/run-abc` covers `swarm/run-abc/agent-1` but not
`swarm/run-abcd`. Organisation-wide configuration is never deleted.

## Errors

Every failure is a `TwiggError` carrying the API's `status`, `code`, `message`, `hint` and
`details`. Subclasses let you catch by kind (`NotFoundError`, `InsufficientBalanceError`,
`ValidationError`, `IdempotencyConflictError`, `StreamError`, ...). `APIConnectionError` and
`APITimeoutError` cover failures with no response; `APITimeoutError` is also a built-in
`TimeoutError`. A response the SDK cannot read raises `TwiggError` with
`code="invalid_response"`.

A chat already running a turn answers 409 `chat_busy` with `Retry-After`. The client waits and
sends again within `max_retries`, and raises `ConflictError` with that code only if the chat is
still busy after that.

A turn that fails after it started saved its input in the chat, so do not send the input again.
The error's `retry_of` names the failed run; retry it with an empty input:

```python
try:
    chat.send("Summarise the report")
except TwiggError as error:
    if not error.retry_of:
        raise
    chat.retry(error.retry_of).final()
```

## Forward compatibility

Values the API adds after this release do not break calls that work today. An enum field accepts
strings it does not list; a history part of a new type arrives as `UnknownHistoryBody` with all
its fields; a stream block of a new kind becomes an `UnknownBlock`, kept out of `result.text`.

## Retries and timeouts

Reads, deletes and restores retry up to twice on network errors, timeouts, 429 and 5xx,
honouring `Retry-After`. Publishes and chat creation retry only on 429. Each attempt times out
after 60 seconds.

```python
from twigg import RequestOptions, Twigg

twigg = Twigg(max_retries=4, timeout=20)
twigg.models.list(options=RequestOptions(timeout=5))
```

## Media

```python
from twigg import media

chat.send(["What is wrong with this chart?", media.from_file("chart.png")])
upload = media.from_data_url(browser_data_url, "photo.png")  # a browser upload
model = next(m for m in twigg.models.list() if m.name == "claude-opus-5")
problems = media.check(model, [media.from_file("scan.pdf")])
```

## Developing

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run pyright
./scripts/generate_models.sh       # after node ../scripts/sync-spec.mjs
uv run python scripts/unasync.py   # after editing src/twigg/_async
```

The sync client in `src/twigg/_sync` is generated from the async source in `src/twigg/_async`;
edit the async code and regenerate. `_support.py` is hand-written in both.
