// The tool loop: stream a turn, run the tools it asks for, submit their results, repeat until the
// model answers without asking for more.
import { ConflictError, TwiggError } from "../errors.js";
import type { ChatRef } from "../resources/chats.js";
import type { ResponseRequest, Responses } from "../resources/responses.js";
import type { ResponseStream, StreamEvent, StreamOptions } from "../streaming/response-stream.js";
import type { ResponseResult, ToolCall } from "../streaming/result.js";
import type { ChatId, OpenChatRequest, RunId, SubmittedPart, ToolUseId } from "../types.js";
import { type AnyTool, type ToolContext, type ToolOutput, ToolResult } from "./tool.js";

type ToolResultPart = Extract<SubmittedPart, { type: "tool_result" }>;

/** A handler for a tool already published to the namespace, matched by name. */
export type ToolHandler = (
  input: unknown,
  context: ToolContext,
) => ToolOutput | Promise<ToolOutput>;

export interface RunToolsRequest extends Omit<ResponseRequest, "tools" | "idempotency_key"> {
  /** Tools sent with every turn and run locally. */
  tools?: AnyTool[];
  /** Handlers for tools published to the namespace, by name. Not sent with the request. */
  handlers?: Record<string, ToolHandler>;
  /** Model turns before stopping. Default 20. */
  maxIterations?: number;
  /** Tool calls run at once within a turn. Default 8. */
  toolConcurrency?: number;
  /**
   * What a tool that throws does. `send` (default) returns the error to the model as an
   * `is_error` result so it can correct itself; `throw` stops the loop and rethrows.
   */
  onToolError?: "send" | "throw";
  /**
   * Turn `n` is submitted with `${idempotencyKey}-${n}`, so a loop restarted with the same key
   * recovers turns that already ran instead of repeating them. Generated per turn when absent.
   */
  idempotencyKey?: string;
  /**
   * Resume a loop that stopped with `awaiting_approval`, with a decision for each call awaiting
   * one. Before the first turn the loop reads the chat's pending calls and answers each: an
   * approved call runs with the arguments the model sent, a denied one gets an error result
   * carrying the reason, one that needs no approval runs as usual, and one already answered in
   * `input` is left to that answer. Then the loop carries on. A decision for a call the chat is
   * not waiting on throws, and so does a pending call left without an answer.
   */
  approvals?: ToolApproval[];
}

/** A decision on a tool call awaiting approval. */
export interface ToolApproval {
  /** The call's id, from `approvalRequests` or `pendingToolCalls()`. */
  toolUseId: ToolUseId;
  approved: boolean;
  /** Why it was denied; sent to the model with the denial. */
  reason?: string;
}

/**
 * What the loop did, in order. `tool_result` and `approval_request` carry the iteration of the
 * turn that made the calls; calls answered when a loop resumes carry `-1`.
 */
export type ToolRunEvent =
  | { type: "turn"; iteration: number; stream: ResponseStream }
  | { type: "event"; iteration: number; event: StreamEvent }
  | {
      type: "tool_result";
      iteration: number;
      call: ToolCall;
      result: ToolResultPart;
      /** True for a call denied by `approvals`: it did not run, and `result` says why. */
      denied?: boolean;
    }
  | { type: "approval_request"; iteration: number; calls: ToolCall[] };

export interface ToolRunResult {
  /** The last turn's text: `result.text`, here so a loop reads like a single turn. */
  text: string;
  /** The last turn's result. */
  result: ResponseResult;
  /** Every turn, in order. */
  turns: ResponseResult[];
  /**
   * `end_turn` and friends when the model stopped; `max_iterations` when the loop hit its limit;
   * `unhandled_tool_calls` when the model called a tool with no `run`, local tool or handler
   * (a client-side tool), whose calls are then on `result.pendingToolCalls` for the caller to
   * answer; `awaiting_approval` when a call needs approval, which `approvalRequests` lists.
   */
  stopReason:
    | ResponseResult["stopReason"]
    | "max_iterations"
    | "unhandled_tool_calls"
    | "awaiting_approval";
  /**
   * With `awaiting_approval`, the calls waiting for a decision; otherwise empty. None of the
   * step's calls ran: resume with `runTools({ approvals })`.
   */
  approvalRequests: ToolCall[];
}

/** The chat and run a tool call belongs to, for its context. */
type CallOrigin = { chatId: ChatId; runId: RunId };

export class ToolRunner implements AsyncIterable<ToolRunEvent> {
  private readonly events: ToolRunEvent[] = [];
  private wake: (() => void) | undefined;
  private ended = false;
  private failure: unknown;
  private started: Promise<ToolRunResult> | undefined;

  constructor(
    private readonly responses: Responses,
    private readonly chat: ChatRef,
    private readonly request: RunToolsRequest & { chat?: OpenChatRequest | null },
    private readonly options: StreamOptions = {},
  ) {}

  /** Run the loop to the end. */
  final(): Promise<ToolRunResult> {
    this.started ??= this.loop().then(
      (result) => {
        this.finish(undefined);
        return result;
      },
      (error: unknown) => {
        this.finish(error);
        throw error;
      },
    );
    return this.started;
  }

  async *[Symbol.asyncIterator](): AsyncGenerator<ToolRunEvent> {
    void this.final().catch(() => {});
    for (let i = 0; ; ) {
      if (i < this.events.length) {
        // biome-ignore lint/style/noNonNullAssertion: bounds checked above.
        yield this.events[i++]!;
        continue;
      }
      if (this.ended) {
        if (this.failure !== undefined) throw this.failure;
        return;
      }
      await new Promise<void>((resolve) => {
        const previous = this.wake;
        this.wake = () => {
          previous?.();
          resolve();
        };
      });
    }
  }

  private async loop(): Promise<ToolRunResult> {
    const {
      tools = [],
      handlers = {},
      maxIterations = 20,
      toolConcurrency = 8,
      onToolError = "send",
      idempotencyKey,
      ...request
    } = this.request;
    const local = new Map<string, AnyTool>(tools.map((t) => [t.name, t]));
    // A Map, so a model-chosen name like "constructor" cannot reach Object.prototype.
    const handled = new Map<string, ToolHandler>(Object.entries(handlers));
    const definitions = tools.map((t) => t.definition);
    const turns: ResponseResult[] = [];
    let input = request.input;
    // Fields that act on the turn they arrive with, not on the loop: a rewind or retry must
    // happen once, and a forced tool_choice on every step would call tools forever. Later
    // steps leave them out; response_format, system and the rest apply to every step.
    const { retry_of, trigger, message_id, tool_choice, approvals, ...everyTurn } = request;
    const firstTurn = { retry_of, trigger, message_id, tool_choice };
    const run = (call: ToolCall, origin: CallOrigin) =>
      this.execute(call, origin, local.get(call.name), handled.get(call.name), onToolError);
    if (approvals)
      input = [...input, ...(await this.resume(input, approvals, local, handled, run))];

    for (let iteration = 0; ; iteration++) {
      const stream = this.responses.createAt(
        this.chat,
        {
          ...everyTurn,
          ...(iteration === 0 ? stripUndefined(firstTurn) : {}),
          input,
          ...(definitions.length > 0 ? { tools: definitions } : {}),
          ...(idempotencyKey ? { idempotency_key: `${idempotencyKey}-${iteration}` } : {}),
        },
        this.options,
      );
      this.publish({ type: "turn", iteration, stream });
      stream.on("event", (event) => this.publish({ type: "event", iteration, event }));
      const result = await stream.final();
      turns.push(result);

      const pending = result.pendingToolCalls;
      // A restarted loop recovered a turn whose calls a later submission already answered.
      // Resubmitting those same results under the next key reaches the turn that followed
      // (the key is used, so the API answers 409 naming it) without running any tool again.
      if (result.answeredToolResults && pending.length === 0 && iteration + 1 < maxIterations) {
        input = result.answeredToolResults;
        continue;
      }
      const end = (stopReason: ToolRunResult["stopReason"], approvalRequests: ToolCall[] = []) => ({
        text: result.text,
        result,
        turns,
        stopReason,
        approvalRequests,
      });
      if (result.stopReason !== "tool_use" || pending.length === 0) return end(result.stopReason);
      const origin = { chatId: result.chatId, runId: result.runId };
      // A step with any call needing approval runs none of them: running the rest and sending
      // their results would start the next turn before anyone decided.
      const approvalRequests = await this.needingApproval(pending, local, origin);
      if (approvalRequests.length > 0) {
        this.publish({ type: "approval_request", iteration, calls: approvalRequests });
        return end("awaiting_approval", approvalRequests);
      }
      if (pending.some((call) => !local.get(call.name)?.run && !handled.has(call.name)))
        return end("unhandled_tool_calls");
      if (iteration + 1 >= maxIterations) return end("max_iterations");

      input = await pool(pending, toolConcurrency, async (call) => {
        const part = await run(call, origin);
        this.publish({ type: "tool_result", iteration, call, result: part });
        return part;
      });
    }
  }

  /** The calls among `pending` whose tool asks for approval of these arguments. */
  private async needingApproval(
    pending: ToolCall[],
    local: Map<string, AnyTool>,
    origin: CallOrigin,
  ): Promise<ToolCall[]> {
    const needs = await Promise.all(
      pending.map(async (call) => {
        const tool = local.get(call.name);
        if (!tool?.needsApproval || call.inputError) return false;
        // Arguments that fail validation go back to the model as an error without running.
        const parsed = await tool.parse(call.input);
        if (!parsed.ok) return false;
        try {
          return await tool.needsApproval(parsed.value, this.context(call, origin));
        } catch {
          return true; // When the check itself fails, ask rather than run.
        }
      }),
    );
    return pending.filter((_, i) => needs[i]);
  }

  /**
   * Answer the calls a previous loop left pending, as `approvals` decide, before the first turn.
   * Returns the results to submit alongside `input`.
   */
  private async resume(
    input: SubmittedPart[],
    approvals: ToolApproval[],
    local: Map<string, AnyTool>,
    handled: Map<string, ToolHandler>,
    run: (call: ToolCall, origin: CallOrigin) => Promise<ToolResultPart>,
  ): Promise<ToolResultPart[]> {
    const chats = this.responses.chats;
    // Resuming runs tools before anything reaches the API, whose namespace check guards writes.
    // So when the request names a namespace, the chat must be in it before a tool can run:
    // otherwise a chat id from someone else's namespace would run their pending calls here.
    const namespace = this.request.chat?.namespace;
    if (namespace !== undefined && namespace !== null) {
      const held = await chats.getAt(this.chat, {}, this.options).catch((error: unknown) => {
        if (error instanceof TwiggError && error.status === 404) return undefined;
        throw error;
      });
      if (held && (held.namespace ?? null) !== namespace)
        throw new ConflictError(
          "This chat belongs to another namespace, so its tool calls cannot be resumed here.",
          { status: 409, code: "external_id_namespace_mismatch" },
        );
    }
    const pending = await chats.pendingToolCallsAt(this.chat, this.options);
    const byId = new Map(pending.map((call) => [call.id, call]));
    const decisions = new Map<string, ToolApproval>();
    for (const approval of approvals) {
      if (!byId.has(approval.toolUseId))
        throw new TypeError(
          `Tool call ${approval.toolUseId} is not waiting for approval in this chat. Reload the chat: it may already be answered.`,
        );
      decisions.set(approval.toolUseId, approval);
    }
    const answered = new Set(
      input.flatMap((part) => (part.type === "tool_result" ? [part.tool_use_id] : [])),
    );

    // Which calls to run, which to deny, and whether anything is still undecided.
    const toRun: ToolCall[] = [];
    const results: ToolResultPart[] = [];
    let origin: CallOrigin | undefined;
    const findOrigin = async () =>
      (origin ??= {
        chatId: typeof this.chat === "string" ? this.chat : (await chats.getAt(this.chat)).id,
        runId: await this.lastRunId(),
      });
    const undecided: ToolCall[] = [];
    for (const call of pending) {
      if (answered.has(call.id)) continue;
      const decision = decisions.get(call.id);
      const tool = local.get(call.name);
      const runnable = Boolean(tool?.run) || handled.has(call.name);
      if (decision && !decision.approved) {
        const part = denied(call, decision.reason);
        results.push(part);
        this.publish({ type: "tool_result", iteration: -1, call, result: part, denied: true });
      } else if (decision && !runnable) {
        throw new TypeError(
          `${call.name} (${call.id}) was approved, but no tool or handler named ${call.name} was passed. Pass the same tools when resuming.`,
        );
      } else if (decision && runnable) {
        toRun.push(call);
      } else if (
        !decision &&
        runnable &&
        (!tool?.needsApproval ||
          (await this.needingApproval([call], local, await findOrigin())).length === 0)
      ) {
        toRun.push(call);
      } else {
        undecided.push(call);
      }
    }
    if (undecided.length > 0)
      throw new TypeError(
        `These tool calls still need an answer: ${undecided.map((c) => `${c.name} (${c.id})`).join(", ")}. ` +
          "Approve or deny each one, or send a tool_result for a client-side tool.",
      );
    if (toRun.length === 0) return results;
    const from = await findOrigin();
    const ran = await pool(toRun, this.request.toolConcurrency ?? 8, async (call) => {
      const part = await run(call, from);
      this.publish({ type: "tool_result", iteration: -1, call, result: part });
      return part;
    });
    // Submit in the order the model made the calls.
    const all = new Map([...results, ...ran].map((part) => [part.tool_use_id, part]));
    return pending.flatMap((call) => all.get(call.id) ?? []);
  }

  /** The chat's latest turn: the run whose calls are pending. */
  private async lastRunId(): Promise<RunId> {
    for await (const run of this.responses.chats.runsAt(this.chat, { limit: 10 }, this.options)) {
      if (run.origin === "customer") return run.id;
    }
    throw new TypeError("This chat has no runs, so it has no tool calls to resume.");
  }

  private context(call: ToolCall, origin: CallOrigin): ToolContext {
    return { call, chatId: origin.chatId, runId: origin.runId, signal: this.options.signal };
  }

  private async execute(
    call: ToolCall,
    origin: CallOrigin,
    local: AnyTool | undefined,
    handler: ToolHandler | undefined,
    onToolError: "send" | "throw",
  ): Promise<ToolResultPart> {
    const base = { type: "tool_result" as const, tool_use_id: call.id, tool_name: call.name };
    if (call.inputError)
      return {
        ...base,
        text: `The arguments were not valid JSON: ${call.inputError}`,
        is_error: true,
      };
    const context = this.context(call, origin);
    try {
      let output: ToolOutput;
      if (local?.run) {
        const parsed = await local.parse(call.input);
        if (!parsed.ok)
          return {
            ...base,
            text: `Invalid arguments for ${call.name}: ${parsed.message}`,
            is_error: true,
          };
        output = await local.run(parsed.value, context);
      } else {
        // biome-ignore lint/style/noNonNullAssertion: only runnable calls are executed.
        output = await handler!(call.input, context);
      }
      return { ...base, ...toResultFields(output) };
    } catch (error) {
      if (onToolError === "throw") throw error;
      return {
        ...base,
        text: error instanceof Error ? `${error.name}: ${error.message}` : String(error),
        is_error: true,
      };
    }
  }

  private publish(event: ToolRunEvent): void {
    this.events.push(event);
    this.notify();
  }

  private finish(failure: unknown): void {
    this.ended = true;
    this.failure = failure;
    this.notify();
  }

  private notify(): void {
    const wake = this.wake;
    this.wake = undefined;
    wake?.();
  }
}

/** The result a denied call sends the model. */
function denied(call: ToolCall, reason: string | undefined): ToolResultPart {
  return {
    type: "tool_result",
    tool_use_id: call.id,
    tool_name: call.name,
    text: `The user denied this tool call${reason ? `: ${reason}` : "."}`,
    is_error: true,
  };
}

function toResultFields(
  output: ToolOutput,
): Omit<ToolResultPart, "type" | "tool_use_id" | "tool_name"> {
  if (output instanceof ToolResult)
    return {
      text: output.text,
      is_error: output.isError,
      ...(output.media.length > 0 ? { media: output.media } : {}),
      ...(output.trust ? { trust: output.trust } : {}),
    };
  if (typeof output === "string") return { text: output, is_error: false };
  if (output === undefined || output === null) return { text: "", is_error: false };
  return { text: JSON.stringify(output), is_error: false };
}

/** Map with at most `limit` calls in flight, keeping input order. */
async function pool<T, R>(items: T[], limit: number, fn: (item: T) => Promise<R>): Promise<R[]> {
  const results = new Array<R>(items.length);
  let next = 0;
  const width = Math.max(1, Math.min(Math.floor(limit) || 1, items.length));
  const workers = Array.from({ length: width }, async () => {
    while (next < items.length) {
      const index = next++;
      // biome-ignore lint/style/noNonNullAssertion: index is within bounds.
      results[index] = await fn(items[index]!);
    }
  });
  await Promise.all(workers);
  return results;
}

function stripUndefined<T extends Record<string, unknown>>(fields: T): Partial<T> {
  return Object.fromEntries(
    Object.entries(fields).filter(([, value]) => value !== undefined),
  ) as Partial<T>;
}
