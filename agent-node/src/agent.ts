/**
 * Fraud alert agent for Demo Bank (Node.js port of agent/agent.py).
 *
 * Registered as `fraud-alert-agent-node` (explicit dispatch). It asks the banking backend
 * for permission to call, dials the customer itself, handles voicemail with answering
 * machine detection, then runs the conversation in five stages:
 *
 *     1. Introduce  ->  2. Authenticate  ->  3. Review  ->  4. Act  ->  5. Wrap up
 *
 * Each stage is its own Agent with its own instructions and only its own tools.
 * The agent never holds more than the backend gives it, and never decides a card
 * action itself: it asks the backend, and the backend enforces the rules.
 */
import {
  type FlushSentinel,
  type JobContext,
  type SimulationContext,
  inference,
  llm,
  log,
  voice,
  workflows,
} from '@livekit/agents';
import * as krisp from '@livekit/agents-plugin-krisp';
import { type Participant, ParticipantKind, type RemoteParticipant, RoomEvent } from '@livekit/rtc-node';
import { SipCallError, SipClient } from 'livekit-server-sdk';
import { ReadableStream, TransformStream } from 'node:stream/web';
import { z } from 'zod';
import {
  BackendClient,
  BackendRefused,
  BackendUnreachable,
  validateBackendUrl,
} from './backend_client.ts';
import { StreamGuard } from './guardrail.ts';
import {
  ACT_FRAUD,
  ACT_GENUINE,
  AUTH_FAILED_SCRIPT,
  BANK,
  BEHAVIOUR_RULES,
  RESPOND_FIRST,
  REVIEW,
  SYSTEMS_UNAVAILABLE_SCRIPT,
  authenticate,
  cardholderDisclosures,
  introScript,
  introduce,
  voicemailScript,
  wrapUp,
} from './prompts.ts';

export const AGENT_NAME = 'fraud-alert-agent-node';
const SIP_OUTBOUND_TRUNK_ID = process.env.SIP_OUTBOUND_TRUNK_ID ?? '';
const SIP_CALLER_ID = process.env.SIP_CALLER_ID ?? '';
const FRAUD_TEAM_NUMBER = process.env.FRAUD_TEAM_NUMBER ?? '';

// Models: LiveKit Inference, the same defaults as the Python agent. See README.
export const STT_MODEL = process.env.STT_MODEL ?? 'assemblyai/universal-3-6-pro';
export const LLM_MODEL = process.env.LLM_MODEL ?? 'google/gemma-4-31b-it';
export const TTS_MODEL = process.env.TTS_MODEL ?? 'fishaudio/s2.1-pro';
export const TTS_VOICE = process.env.TTS_VOICE ?? 'fa4c9eb3dccc4806b382b40d61c6b10a';

const APP_REMINDER_SECONDS = 20;
// sip.callStatus attribute -> the dashboard's call status
const SIP_STATUS: Record<string, string> = {
  dialing: 'dialling',
  ringing: 'ringing',
  active: 'answered',
  automation: 'answered',
};
const WEB_JOIN_TIMEOUT_MS = 300_000; // web testing: how long to wait for someone to join from the browser

type Fields = Record<string, unknown>;
interface Logger {
  info(fields: Fields, msg: string): void;
  warn(fields: Fields, msg: string): void;
  error(fields: Fields, msg: string): void;
}
const consoleLogger: Logger = {
  info: (f, m) => console.info(m, f),
  warn: (f, m) => console.warn(m, f),
  error: (f, m) => console.error(m, f),
};
/** The SDK's logger once the worker has set it up; the console in unit tests. */
function logger(): Logger {
  try {
    return log().child({ name: 'fraud-agent' }) as unknown as Logger;
  } catch {
    return consoleLogger;
  }
}

// ===================================================================== state

/** The parts of the backend client the call uses: an interface, so tests can pass a fake. */
export type Backend = Pick<
  BackendClient,
  | 'recordOutcome'
  | 'postEvent'
  | 'getAlert'
  | 'sendAuthRequest'
  | 'getAppRequest'
  | 'recordAnswer'
  | 'requestUnfreeze'
  | 'resolveFraud'
  | 'optOut'
  | 'recordTransfer'
  | 'aclose'
>;

/** Session userData. IDs only in here; the phone number is used once to dial and never stored. */
export class CallState {
  alertId: string;
  attemptNo: number;
  testMode: boolean;
  backend: Backend;
  attemptId = '';
  // "phone": dial the customer. "web": the customer joins the room from the browser (Agent Console).
  callMode: 'phone' | 'web' = 'phone';
  firstName = 'the cardholder';
  flaggedIds: string[] = [];
  answers = new Map<string, boolean>();
  lastInputVia: 'voice' | 'dtmf' = 'voice'; // set by code: "dtmf" after a keypad press, "voice" after speech
  outcomeRecorded = false;
  transferStarted = false; // set as soon as a transfer begins, so a second call can't dial twice
  transferred = false;
  // Caller turns (speech, typed text or a keypad press), counted by code from the session's events.
  // record_answer needs a new caller turn since the last answer, so the LLM can't answer for the customer.
  callerTurns = 0;
  callerTurnsAtLastAnswer = 0;

  constructor(init: {
    alertId: string;
    attemptNo: number;
    testMode: boolean;
    backend: Backend;
    attemptId?: string;
    callMode?: 'phone' | 'web';
    firstName?: string;
    flaggedIds?: string[];
    transferStarted?: boolean;
  }) {
    this.alertId = init.alertId;
    this.attemptNo = init.attemptNo;
    this.testMode = init.testMode;
    this.backend = init.backend;
    Object.assign(this, {
      ...(init.attemptId !== undefined && { attemptId: init.attemptId }),
      ...(init.callMode !== undefined && { callMode: init.callMode }),
      ...(init.firstName !== undefined && { firstName: init.firstName }),
      ...(init.flaggedIds !== undefined && { flaggedIds: init.flaggedIds }),
      ...(init.transferStarted !== undefined && { transferStarted: init.transferStarted }),
    });
  }

  /** Record how the call ended. Only the first outcome counts (the backend agrees). */
  async recordOutcome(outcome: string): Promise<void> {
    if (this.outcomeRecorded || !this.attemptId) return;
    this.outcomeRecorded = true;
    try {
      await this.backend.recordOutcome(this.attemptId, outcome);
    } catch (e) {
      logger().error({ ...this.logFields(), err: e }, 'could not record outcome');
    }
  }

  logFields(): Fields {
    return { alert_id: this.alertId, attempt_no: this.attemptNo };
  }

  /** Tell the backend what's happening on the call now (the dashboard's Status column). Fire and forget. */
  reportStatus(status: string): void {
    void this.backend.postEvent(this.alertId, 'call_status', { status });
  }
}

export const GOODBYE = /\b(good ?bye|bye)\b/i;
const CONNECTING = /\b(connect|transfer)(ing)?\b.*\bfraud team\b/i;

/**
 * Whether the words the LLM spoke in this reply, before calling the tool, already match the pattern.
 *
 * The LLM often says goodbye and calls end_call in the same reply; the tool then asked for "a short goodbye"
 * and the customer heard two (found by the simulations). Waits for those words to be played first.
 */
export async function alreadySaid(
  ctx: Pick<voice.RunContext<CallState>, 'waitForPlayout'> & {
    speechHandle: { chatItems: readonly llm.ChatItem[] };
  },
  pattern: RegExp,
): Promise<boolean> {
  await ctx.waitForPlayout();
  return ctx.speechHandle.chatItems.some(
    (item) => item.type === 'message' && item.role === 'assistant' && pattern.test(item.textContent ?? ''),
  );
}

/**
 * toolChoice that makes the next reply call exactly this tool.
 *
 * Steps the call must always take (sending the app push, checking an answer, the card action) are triggered by
 * code, but run as real tool calls, so they show in the transcript, the simulation judge's view and observability.
 * The LLM can't skip them or wander off. Only the triggering reply is forced: the reply after the tool runs is back
 * to "auto".
 */
export function useTool(name: string): llm.ToolChoice {
  return { type: 'function', function: { name } };
}

// ===================================================================== guardrail

type LLMChunk = llm.ChatChunk | string | FlushSentinel;

/**
 * Every sentence the LLM writes is checked by guardrail.ts before it's spoken or stored.
 *
 * A reply that code forced to call one named tool (useTool) stays silent: the reply after the tool runs does the
 * talking. Without this, the LLM sometimes spoke alongside the forced call, once echoing the trigger as if it were
 * the customer ("I've approved the unfreeze in my app").
 */
export function guardStream(
  upstream: ReadableStream<LLMChunk>,
  forcedTool: boolean,
  onTriggered: (rule: string) => void,
): ReadableStream<LLMChunk> {
  const guard = new StreamGuard();
  return upstream.pipeThrough(
    new TransformStream<LLMChunk, LLMChunk>({
      transform(chunk, controller) {
        let text: string | undefined;
        let passThrough: LLMChunk | undefined = chunk;
        if (typeof chunk === 'string') {
          text = chunk;
          passThrough = undefined;
        } else if (typeof chunk === 'object' && chunk.delta?.content) {
          text = chunk.delta.content;
          const { content: _dropped, ...delta } = chunk.delta;
          passThrough = delta.toolCalls?.length ? { ...chunk, delta } : undefined;
        }
        if (passThrough !== undefined) controller.enqueue(passThrough); // tool calls and other chunks pass through
        if (text && !forcedTool) {
          for (const piece of guard.feed(text)) controller.enqueue(piece);
        }
      },
      flush(controller) {
        for (const piece of guard.flush()) controller.enqueue(piece);
        if (guard.triggeredRule) onTriggered(guard.triggeredRule);
      },
    }),
  );
}

// ===================================================================== base stage

type Tools = Record<string, llm.AnonFunctionTool<any, CallState, any>>;
type Ctx = voice.RunContext<CallState>;

/** Shared behaviour for every stage: the guardrail, and the shared tools. */
/**
 * The context for the reply that follows a tool call, refreshed the way Python's SDK does it.
 *
 * Python merges in what was said while the tool ran and puts the stage's own instructions back, dropping any extra
 * instructions from the generate_reply that triggered the tool. Node 1.11 reuses the snapshot from the start of the
 * turn, so without this the reply after send_app_confirmation would still see "Send the confirmation now", and not
 * see the disclosures spoken just before it.
 */
export function toolReplyContext(agent: voice.Agent<CallState>, chatCtx: llm.ChatContext): llm.ChatContext {
  const last = chatCtx.items.at(-1);
  if (last?.type !== 'function_call_output') return chatCtx;
  const ctx = chatCtx.copy();
  ctx.merge(agent.chatCtx, { excludeInstructions: true });
  const idx = ctx.items.findIndex((i) => i.id === INSTRUCTIONS_MESSAGE_ID);
  const old = ctx.items[idx];
  if (old?.type === 'message' && typeof agent.instructions === 'string') {
    ctx.items[idx] = llm.ChatMessage.create({
      id: INSTRUCTIONS_MESSAGE_ID,
      role: 'system',
      content: [agent.instructions],
      createdAt: old.createdAt,
    });
  }
  return ctx;
}

/** Tools in name order, as Python's SDK lists them (it collects them with inspect.getmembers, which sorts). */
function sortedTools(tools: Tools): Tools {
  return Object.fromEntries(Object.entries(tools).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)));
}

/** The id the SDK gives the instructions message (voice/generation.ts; not exported). */
const INSTRUCTIONS_MESSAGE_ID = 'lk.agent_task.instructions';

export class Stage extends voice.Agent<CallState> {
  constructor(instructions: string, chatCtx: llm.ChatContext | undefined, tools: Tools = {}) {
    super({
      instructions: BEHAVIOUR_RULES + '\n\n' + instructions.trim(),
      ...(chatCtx && { chatCtx }),
      // Each stage passes only its own tools; these three are on every stage. The closures run after the
      // constructor, so `this` is the stage by then. Sorted by name so the LLM sees them in the same order as Python's.
      tools: sortedTools({
        ...tools,
        opt_out: llm.tool({
          description:
            'Call when the customer asks us to stop calling, not to call again, or to be taken off the list.',
          execute: async (_args, { ctx }) => this.optOut(ctx),
        }),
        transfer_to_fraud_team: llm.tool({
          description:
            "Transfer the customer to a human on the fraud team. Call when they ask for a person, can't use the\n" +
            'banking app, or are distressed and accept the offer.',
          parameters: z.object({
            summary: z
              .string()
              .describe(
                'One or two sentences for the specialist: why we called and what has happened so far.\n' +
                  'Never include card numbers, codes or other digits.',
              ),
          }),
          execute: async ({ summary }, { ctx }) => this.transferToFraudTeam(ctx, summary),
        }),
        end_call: llm.tool({
          description: "End the call. If you haven't already said goodbye in this reply, this asks you to.",
          execute: async (_args, { ctx }) => this.endCall(ctx),
        }),
      }),
    });
  }

  get state(): CallState {
    return this.session.userData;
  }

  /**
   * What the next stage needs: the words spoken so far, without old instructions, tool calls or handoffs.
   *
   * A stage that sees tool calls it doesn't have tends to imitate them, so it only gets the conversation.
   */
  carriedContext(): llm.ChatContext {
    return this.chatCtx.copy({ excludeInstructions: true, excludeFunctionCall: true, excludeHandoff: true });
  }

  // ---------------------------------------------------------------- guardrail

  override async llmNode(
    chatCtx: llm.ChatContext,
    toolCtx: llm.ToolContext,
    modelSettings: voice.ModelSettings,
  ): Promise<ReadableStream<LLMChunk> | null> {
    const upstream = await voice.Agent.default.llmNode(this, toolReplyContext(this, chatCtx), toolCtx, modelSettings);
    if (!upstream) return null;
    const forcedTool = typeof modelSettings.toolChoice === 'object';
    return guardStream(upstream, forcedTool, (rule) => {
      logger().warn({ ...this.state.logFields(), rule }, 'guardrail triggered');
      // The rule name only, never the text.
      void this.state.backend.postEvent(this.state.alertId, 'guardrail_triggered', { rule });
    });
  }

  // ---------------------------------------------------------------- endings

  /** Why this stage can't end the call yet (null if it can). Review and Act override it: ending there would
   * leave a card action untaken. */
  reasonNotToEndCall(): string | null {
    return null;
  }

  /** The backend can't be reached and there's no way forward: say so (fixed script), record it and hang up. */
  async endWithSystemsUnavailable(): Promise<void> {
    await this.state.recordOutcome('failed');
    const handle = this.session.say(SYSTEMS_UNAVAILABLE_SCRIPT, { allowInterruptions: false });
    handle.addDoneCallback(() => this.session.shutdown());
  }

  /** Record the outcome now, then hang up once the reply to this tool call has been spoken. */
  async endAfterReply(ctx: Ctx, outcome: string): Promise<void> {
    await this.state.recordOutcome(outcome);
    ctx.speechHandle.addDoneCallback(() => this.session.shutdown());
  }

  // ---------------------------------------------------------------- shared tools

  async optOut(ctx: Ctx): Promise<string> {
    await this.state.backend.optOut(this.state.alertId);
    await this.endAfterReply(ctx, 'opted_out');
    return (
      "Opt-out recorded; it takes effect immediately. Apologise briefly for the interruption, confirm we won't " +
      'call about this again, mention they can call the number on the back of their card, and say goodbye.'
    );
  }

  async transferToFraudTeam(ctx: Ctx, summary: string): Promise<string | undefined> {
    const state = this.state;
    if (state.transferStarted) {
      return "A transfer to the fraud team is already in progress. Don't start another one.";
    }
    state.transferStarted = true;
    await state.backend.recordTransfer(state.alertId, summary);

    if (state.testMode || state.callMode === 'web') {
      // Simulations and web testing have no phone line to bridge, so the transfer is mocked.
      await this.endAfterReply(ctx, 'transferred');
      if (await alreadySaid(ctx, CONNECTING)) return undefined; // they've already heard it
      return "Transfer mocked (no phone line). Tell the customer you're connecting them to the fraud team now, and say goodbye.";
    }

    await ctx.waitForPlayout();
    try {
      await new workflows.WarmTransferTask({
        sipCallTo: FRAUD_TEAM_NUMBER,
        sipTrunkId: SIP_OUTBOUND_TRUNK_ID,
        sipNumber: SIP_CALLER_ID,
        // `extra`, not a full instructions string: a string would replace the SDK's briefing prompt, including
        // the step that connects the caller once the specialist confirms, and the customer would be left on hold.
        // No chatCtx: the specialist gets the summary only, not the transcript.
        instructions: {
          extra:
            `You are briefing a fraud specialist at ${BANK}. Summary from the assistant: ${summary} ` +
            'Never read out card numbers or codes.',
        },
      }).run();
    } catch (e) {
      if (!(e instanceof llm.ToolError)) throw e;
      state.transferStarted = false; // nobody answered: the customer may ask again
      await state.backend.postEvent(state.alertId, 'transfer_failed');
      return 'Nobody on the fraud team answered. Apologise, and suggest they call the number on the back of their card.';
    }

    state.transferred = true; // the room stays open: the specialist and customer are now talking
    await state.recordOutcome('transferred');
    this.session.shutdown();
    return undefined;
  }

  async endCall(ctx: Ctx): Promise<string | undefined> {
    const reason = this.reasonNotToEndCall();
    if (reason) {
      // The simulations caught the LLM calling record_answer and end_call together on "No, that wasn't me.
      // Goodbye.": the call ended before the card was cancelled. Code decides, not the LLM.
      return reason;
    }
    await this.endAfterReply(ctx, 'completed');
    if (await alreadySaid(ctx, GOODBYE)) return undefined; // no second goodbye
    return 'Say a short goodbye.';
  }
}

// ===================================================================== waiting for answer

/** Placeholder while the phone rings and AMD listens. It never replies. */
export class AwaitingAnswer extends voice.Agent<CallState> {
  constructor() {
    super({ instructions: 'Stay silent.' });
  }

  override async onUserTurnCompleted(): Promise<void> {
    throw new voice.StopResponse();
  }
}

// ===================================================================== 1. introduce

export class IntroduceStage extends Stage {
  readonly firstName: string;

  constructor(firstName: string) {
    super(introduce(firstName, BANK), undefined, {
      confirm_speaking_to_cardholder: llm.tool({
        description: 'Call when the person confirms they are the cardholder named in your instructions.',
        execute: async () => llm.handoff({ agent: new AuthenticateStage(this.carriedContext()) }),
      }),
      not_the_cardholder: llm.tool({
        description:
          "Call immediately when the person says they are not the cardholder, or that the cardholder isn't\n" +
          'available, even if they also ask what the call is about. Ends the call after your reply.',
        execute: async (_args, { ctx }) => this.notTheCardholder(ctx),
      }),
    });
    this.firstName = firstName;
  }

  override async onEnter(): Promise<void> {
    // The disclosures are mandatory, so they're spoken word for word, not generated.
    await this.session.say(introScript(this.firstName), { allowInterruptions: false }).waitForPlayout();
  }

  async notTheCardholder(ctx: Ctx): Promise<string> {
    await this.endAfterReply(ctx, 'not_cardholder');
    return (
      `Thank them, ask them to let ${this.firstName} know to call the number on the back of their card, and say ` +
      'goodbye. Do not mention the card, purchases or any other details.'
    );
  }
}

// ===================================================================== 2. authenticate

/** Waits for a push to the banking app to be answered, nudging the customer every 20 seconds. */
export class AppRequestWatcher {
  #cancelled = false;

  constructor(
    stage: Stage,
    requestId: string,
    reminder: string,
    onDone: (status: string) => Promise<void>,
  ) {
    void this.#run(stage, requestId, reminder, onDone);
  }

  async #run(stage: Stage, requestId: string, reminder: string, onDone: (status: string) => Promise<void>) {
    const session = stage.session;
    const backend = stage.state.backend;
    while (!this.#cancelled) {
      let status: string;
      try {
        status = await backend.getAppRequest(requestId, APP_REMINDER_SECONDS);
      } catch {
        await new Promise((r) => setTimeout(r, 2000));
        continue;
      }
      if (this.#cancelled || session.currentAgent !== stage) return;
      if (status === 'pending') {
        // Explicit 'auto': this loop was started inside a tool, and Node's generateReply would otherwise inherit that
        // tool's context and default to toolChoice 'none'. (Python's watcher runs in its own task, so it gets 'auto'.)
        session.generateReply({ instructions: reminder, toolChoice: 'auto' });
        continue;
      }
      await onDone(status);
      return;
    }
  }

  cancel(): void {
    this.#cancelled = true;
  }
}

/** Builds a watcher; a variable so tests can replace it. */
export const watchers = {
  create: (stage: Stage, requestId: string, reminder: string, onDone: (status: string) => Promise<void>) =>
    new AppRequestWatcher(stage, requestId, reminder, onDone) as { cancel(): void },
};

export class AuthenticateStage extends Stage {
  requestId: string | null = null;
  watcher: { cancel(): void } | null = null;
  finished = false;
  next: ReviewStage | null = null; // the stage an approved check hands off to
  checking = 0; // check_app_confirmation calls in progress

  constructor(chatCtx: llm.ChatContext) {
    super(authenticate(BANK), chatCtx, {
      send_app_confirmation: llm.tool({
        description:
          "Make sure the confirmation notification has been sent to the customer's banking app (safe to call again).",
        execute: async () => this.sendConfirmation(),
      }),
      check_app_confirmation: llm.tool({
        description: 'Check whether the customer has approved the confirmation in their banking app.',
        execute: async () => this.checkAppConfirmation(),
      }),
    });
  }

  override async onEnter(): Promise<void> {
    // Part 2 of the opening: now we know it's the cardholder, the rest of the mandatory disclosures.
    await this.session.say(cardholderDisclosures(this.state.firstName), { allowInterruptions: false }).waitForPlayout();
    this.session.generateReply({
      instructions: 'Send the confirmation to their banking app now.',
      toolChoice: useTool('send_app_confirmation'),
    });
  }

  override async onExit(): Promise<void> {
    this.watcher?.cancel();
  }

  async send(): Promise<void> {
    const r = await this.state.backend.sendAuthRequest(this.state.alertId);
    if (r.request_id !== this.requestId) {
      this.requestId = r.request_id;
      this.watcher?.cancel();
      this.watcher = watchers.create(
        this,
        r.request_id,
        'Gently remind the customer, in one short sentence, that the confirmation is waiting in ' +
          'their banking app. No pressure.',
        (status) => this.onAnswered(status),
      );
    }
  }

  async onAnswered(_status: string): Promise<void> {
    // A check already running (the customer said they'd approved it) will see the answer: interrupting it would
    // cancel the handoff it returns (found by the simulations).
    if (this.finished || this.checking) return;
    // The customer answered in the app: stop mid-sentence (e.g. a reminder) and check it as a real tool call,
    // which moves on to the review (approved) or ends the call (not approved).
    this.session.interrupt();
    this.session.generateReply({
      instructions: 'The customer has answered the notification in their app. Check it now.',
      toolChoice: useTool('check_app_confirmation'),
    });
  }

  /**
   * 'Not me' in the app, or the confirmation expired: a fixed script (not the LLM's words), then hang up.
   *
   * No details on this call. The customer can call the bank on a number they trust.
   */
  async authFailed(interrupt = true): Promise<void> {
    await this.state.recordOutcome('auth_failed');
    if (interrupt) this.session.interrupt(); // not from inside a tool: that would cancel the tool's own turn
    const handle = this.session.say(AUTH_FAILED_SCRIPT, { allowInterruptions: false, addToChatCtx: true });
    handle.addDoneCallback(() => this.session.shutdown());
  }

  async sendConfirmation(): Promise<string | undefined> {
    try {
      await this.send();
    } catch (e) {
      if (!(e instanceof BackendUnreachable)) throw e;
      // Without the push there's no way forward, and silence would leave the customer hanging on.
      logger().error({ ...this.state.logFields(), err: e }, 'could not send the app confirmation');
      await this.endWithSystemsUnavailable();
      return undefined;
    }
    return (
      `Sent. ${RESPOND_FIRST} Then, in one or two short sentences, explain you've just sent a notification to ` +
      "their banking app, and ask them to open it and tap 'Yes, it's me' so you can go through the activity. " +
      "You've already thanked them."
    );
  }

  async checkAppConfirmation(): Promise<string | llm.AgentHandoff | undefined> {
    if (!this.requestId) return 'No confirmation has been sent yet. Call send_app_confirmation.';
    this.checking += 1;
    try {
      const status = await this.state.backend.getAppRequest(this.requestId, 3);
      if (status === 'pending') return "Not approved yet. Ask them to tap 'Yes, it's me' in the notification.";
      // Approved already: hand off again, in case the earlier check's handoff was interrupted.
      if (this.next) return llm.handoff({ agent: this.next });
      if (this.finished) return undefined;
      this.finished = true;
      if (status === 'approved') {
        this.next = new ReviewStage(this.carriedContext());
        return llm.handoff({ agent: this.next });
      }
      await this.authFailed(false);
      return undefined; // no LLM reply: the fixed script is all the customer hears
    } finally {
      this.checking -= 1;
    }
  }
}

// ===================================================================== 3. review

export class ReviewStage extends Stage {
  constructor(chatCtx: llm.ChatContext) {
    super(REVIEW, chatCtx, {
      get_flagged_purchases: llm.tool({
        description: "Get the card's last four digits and the purchases our fraud system flagged.",
        execute: async () => this.getFlaggedPurchases(),
      }),
      record_answer: llm.tool({
        description: 'Record whether the customer made one flagged purchase.',
        parameters: z.object({
          transaction_id: z.string().describe("The purchase's id from get_flagged_purchases."),
          recognised: z.boolean().describe("true if the customer made the purchase, false if they didn't."),
        }),
        execute: async ({ transaction_id, recognised }) => this.recordAnswer(transaction_id, recognised),
      }),
    });
  }

  override reasonNotToEndCall(): string | null {
    return (
      "Not ended: the purchase review isn't finished. If they've just answered, record it with record_answer; " +
      "the bank's systems then act on the card and you'll wrap up. Don't say goodbye yet."
    );
  }

  override async onEnter(): Promise<void> {
    // Every answer, including the first, needs a caller turn after the review starts.
    this.state.callerTurnsAtLastAnswer = this.state.callerTurns;
    this.session.generateReply({
      instructions:
        `${RESPOND_FIRST} Then thank them for confirming, call get_flagged_purchases, and start with ` +
        'the first purchase.',
    });
  }

  async getFlaggedPurchases(): Promise<string | Record<string, unknown>> {
    let alert: Record<string, any>;
    try {
      alert = await this.state.backend.getAlert(this.state.alertId);
    } catch (e) {
      if (e instanceof BackendRefused) {
        return "The bank's systems refused: the customer is not confirmed. Do not share any details.";
      }
      throw e;
    }
    const txns = alert.flagged_transactions as Txn[];
    this.state.flaggedIds = txns.map((t) => t.id);
    // An object, not a string: the SDK JSON-encodes tool results itself, so a string would arrive double-encoded.
    return {
      card_last4_spoken: [...String(alert.card_last4)].join(', '),
      purchases: txns.map(purchaseForAgent),
    };
  }

  async recordAnswer(transactionId: string, recognised: boolean): Promise<string | llm.AgentHandoff> {
    const state = this.state;
    if (!state.flaggedIds.includes(transactionId)) {
      throw new llm.ToolError('Unknown purchase id. Use an id from get_flagged_purchases.');
    }
    // Code, not the LLM, decides whether the customer has actually answered since the last purchase.
    if (!callerAnsweredSinceLastAnswer(state)) {
      throw new llm.ToolError(
        "Not recorded: the customer hasn't answered since the last purchase. Ask them about this purchase " +
          'and wait for their answer. Never answer for them.',
      );
    }
    state.callerTurnsAtLastAnswer = state.callerTurns;
    // Whether the answer came by voice or keypad is known to code, not chosen by the LLM.
    await state.backend.recordAnswer(state.alertId, transactionId, recognised, state.lastInputVia);
    state.answers.set(transactionId, recognised);

    const remaining = state.flaggedIds.filter((t) => !state.answers.has(t));
    if (remaining.length) return `Recorded. Next, ask about purchase ${remaining[0]}.`;
    const allRecognised = state.flaggedIds.every((t) => state.answers.get(t));
    return llm.handoff({ agent: new ActStage(allRecognised, this.carriedContext()) });
  }
}

export interface Txn {
  id: string;
  display_merchant: string;
  amount_display: string;
  occurred_at_display: string;
  channel: string;
  city: string;
  where?: string | null;
  status: string;
  descriptor: string;
  answer: unknown;
}

/**
 * One flagged purchase, as the Review stage gets it.
 *
 * "where" is what the agent reads out with every purchase: "in person in Miami", or the online site or app. An
 * in-person purchase's full store address goes under "more_detail", next to the statement descriptor, and is only
 * given if the customer asks where exactly it was. With the address at the top level, the agent read the whole
 * thing out for every purchase.
 */
export function purchaseForAgent(t: Txn) {
  const inPerson = t.channel !== 'online';
  const moreDetail: Record<string, string> = { statement_descriptor: t.descriptor };
  if (inPerson && t.where) moreDetail.store_address = t.where;
  return {
    id: t.id,
    merchant: t.display_merchant,
    amount: t.amount_display,
    when: t.occurred_at_display,
    where: inPerson ? `in person in ${t.city}` : t.where || 'online',
    result: t.status === 'declined' ? 'declined' : 'went through',
    more_detail: moreDetail,
    answered: t.answer,
  };
}

export function callerAnsweredSinceLastAnswer(state: CallState): boolean {
  return state.callerTurns > state.callerTurnsAtLastAnswer;
}

// ===================================================================== 4. act

export class ActStage extends Stage {
  readonly allRecognised: boolean;
  requestId: string | null = null;
  watcher: { cancel(): void } | null = null;
  finished = false;
  next: WrapUpStage | null = null; // the stage a finished unfreeze check hands off to
  checking = 0; // check_unfreeze calls in progress

  constructor(allRecognised: boolean, chatCtx: llm.ChatContext) {
    super(allRecognised ? ACT_GENUINE : ACT_FRAUD, chatCtx, {
      request_unfreeze: llm.tool({
        description:
          "Ask the bank to unfreeze the card: it sends an approval notification to the customer's banking app\n" +
          '(safe to call again).',
        execute: async () => this.unfreezeStep(),
      }),
      check_unfreeze: llm.tool({
        description: 'Check whether the customer has approved the unfreeze in their banking app.',
        execute: async () => this.checkUnfreeze(),
      }),
      resolve_fraud: llm.tool({
        description:
          'Keep the card blocked: cancel it, order a replacement and dispute unrecognised charges that went through.',
        execute: async () => this.fraudStep(),
      }),
    });
    this.allRecognised = allRecognised;
  }

  override async onEnter(): Promise<void> {
    // The answers already decide the action, so code triggers it, as a real tool call.
    if (this.allRecognised) {
      this.session.generateReply({
        instructions: 'The purchase review is finished. Request the unfreeze now.',
        toolChoice: useTool('request_unfreeze'),
      });
    } else {
      this.session.generateReply({
        instructions: 'The purchase review is finished. Resolve the fraud now.',
        toolChoice: useTool('resolve_fraud'),
      });
    }
  }

  override async onExit(): Promise<void> {
    this.watcher?.cancel();
  }

  override reasonNotToEndCall(): string | null {
    if (this.finished) return null;
    return (
      "Not ended: the card action isn't finished yet (the customer still has to answer the notification in " +
      "their app). Don't say goodbye yet."
    );
  }

  wrapUpFor(status: string): WrapUpStage {
    const result =
      status === 'approved'
        ? "The customer approved the unfreeze in their banking app, and the bank's systems have unfrozen the " +
          'card. It is active again, and they can retry the purchase that was declined.'
        : `The unfreeze was not approved in the banking app (it was ${status}), so the card stays frozen. ` +
          'Tell them so, and that whenever they want it unfrozen they can call the number on the back of their ' +
          'card, or speak to the fraud team now.';
    return new WrapUpStage(result, this.carriedContext());
  }

  async onUnfreezeAnswered(_status: string): Promise<void> {
    // A check already running will see the answer: interrupting it would cancel the handoff it returns.
    if (this.finished || this.checking) return;
    // The customer answered in the app: stop mid-sentence and check it as a real tool call, which moves on
    // to Wrap up with the result.
    this.session.interrupt();
    this.session.generateReply({
      instructions: 'The customer has answered the unfreeze notification in their app. Check it now.',
      toolChoice: useTool('check_unfreeze'),
    });
  }

  /** Ask the backend to unfreeze the card: it sends the approval push to the app. Safe to repeat. */
  async startUnfreeze(): Promise<string> {
    let r: Record<string, any>;
    try {
      r = await this.state.backend.requestUnfreeze(this.state.alertId);
    } catch (e) {
      if (e instanceof BackendRefused) {
        return `The bank's systems refused the unfreeze (${e.reason}). The card stays frozen.`;
      }
      throw e;
    }
    if (r.request_id !== this.requestId) {
      this.requestId = r.request_id;
      this.watcher?.cancel();
      this.watcher = watchers.create(
        this,
        r.request_id,
        'In one short sentence, remind them the unfreeze approval is waiting in their banking app.',
        (status) => this.onUnfreezeAnswered(status),
      );
    }
    return (
      'A second notification has been sent to their banking app, asking them to approve unfreezing the card. ' +
      "You'll wait while they do it. The card is NOT unfrozen until they approve it."
    );
  }

  /** Cancel the card, order a replacement and dispute unrecognised charges. Safe to repeat (the backend runs it once). */
  async resolveFraud(): Promise<WrapUpStage | string> {
    let r: Record<string, any>;
    try {
      r = await this.state.backend.resolveFraud(this.state.alertId);
    } catch (e) {
      if (e instanceof BackendRefused) {
        return `The bank's systems refused (${e.reason}). Say you can't complete this on the call.`;
      }
      throw e;
    }
    const disputes: number = r.disputes_opened;
    const result =
      'The card has been cancelled and stays blocked, and a replacement card has been ordered. ' +
      (disputes
        ? `Disputes have been opened for the ${disputes} charge(s) that went through, and the bank will let the ` +
          "customer know the outcome. Don't promise they won't pay: the dispute decides that. "
        : 'No charges went through, so nothing needed disputing. ') +
      'Declined purchases were never taken.';
    return new WrapUpStage(result, this.carriedContext());
  }

  async unfreezeStep(): Promise<string | undefined> {
    let message: string;
    try {
      message = await this.startUnfreeze();
    } catch (e) {
      if (!(e instanceof BackendUnreachable)) throw e;
      logger().error({ ...this.state.logFields(), err: e }, 'could not reach the backend for the unfreeze');
      await this.endWithSystemsUnavailable();
      return undefined;
    }
    return (
      `${message} ${RESPOND_FIRST} Then thank them for going through the purchases and explain this in one or two ` +
      "short sentences. Don't ask about any purchase."
    );
  }

  async checkUnfreeze(): Promise<string | llm.AgentHandoff | undefined> {
    if (!this.requestId) return 'No unfreeze request yet. Call request_unfreeze.';
    this.checking += 1;
    try {
      const status = await this.state.backend.getAppRequest(this.requestId, 3);
      if (status === 'pending') return 'Not approved yet. The card is still frozen.';
      // Answered already: hand off again, in case the earlier check's handoff was interrupted.
      if (this.next) return llm.handoff({ agent: this.next });
      this.finished = true;
      this.next = this.wrapUpFor(status);
      return llm.handoff({ agent: this.next });
    } finally {
      this.checking -= 1;
    }
  }

  async fraudStep(): Promise<string | llm.AgentHandoff | undefined> {
    let outcome: WrapUpStage | string;
    try {
      outcome = await this.resolveFraud();
    } catch (e) {
      if (!(e instanceof BackendUnreachable)) throw e;
      logger().error({ ...this.state.logFields(), err: e }, 'could not reach the backend to resolve the fraud');
      await this.endWithSystemsUnavailable();
      return undefined;
    }
    if (typeof outcome === 'string') return outcome;
    if (this.finished) return undefined;
    this.finished = true;
    return llm.handoff({ agent: outcome });
  }
}

// ===================================================================== 5. wrap up

export class WrapUpStage extends Stage {
  constructor(result: string, chatCtx: llm.ChatContext) {
    super(wrapUp(result), chatCtx);
  }

  override async onEnter(): Promise<void> {
    // Explicit instructions: when Wrap up starts straight after a forced check (no customer turn in between), the
    // conversation ends on the agent's own question, and a bare generateReply() made the LLM carry it on in the
    // customer's voice ("I've approved it in my app").
    this.session.generateReply({
      instructions:
        `You are ${BANK}'s assistant, speaking to the customer. ${RESPOND_FIRST} Then tell them the ` +
        'outcome in your instructions, in one or two sentences, and carry on with the wrap-up.',
    });
  }
}

// ===================================================================== dialling and voicemail

/** Map a failed outbound call to a ContactAttempt outcome. */
export function outcomeForSipStatus(code: number | null | undefined): string {
  if (code === 486 || code === 600 || code === 603) return 'busy';
  if (code === 408 || code === 480 || code === 487) return 'no_answer';
  return 'failed';
}

// LiveKit's AMD reports call screening (Google Call Screen, iOS Live Voicemail...) as machine-screening, but a
// screener can still come back as machine-ivr. A menu asks you to press keys; screening asks who you are. Only the
// words tell them apart, so machine-ivr is checked again here.
const KEYPAD_MENU = new RegExp(
  String.raw`\bpress(?:\s+the)?\s+(?:\d|zero|one|two|three|four|five|six|seven|eight|nine|star|pound|hash)\b` +
    String.raw`|\bextension\b|\b(?:main\s+)?menu\b|\bkeypad\b|\benter\s+(?:your|the)\b`,
  'i',
);

/** True for a phone menu ("press 1 for..."), false for call screening ("say your name and why you're calling"). */
export function isKeypadMenu(transcript: string): boolean {
  return KEYPAD_MENU.test(transcript || '');
}

/** What to do once answering machine detection has decided who picked up. */
export function actionForAmd(category: string, transcript = ''): string {
  if (category === 'machine-ivr') {
    // Phone menu: the agent never navigates menus, so hang up without saying anything.
    // Call screening: it's waiting for the caller to say who they are and why, so speak the introduction.
    // That's safe for anyone to hear (no purchase details), and the cardholder can pick up.
    return isKeypadMenu(transcript) ? 'failed' : 'converse';
  }
  const actions: Record<string, string> = {
    human: 'converse',
    'machine-screening': 'converse', // same as call screening above: introduce ourselves
    'machine-vm': 'voicemail',
    'machine-unavailable': 'no_answer',
    uncertain: 'failed',
  };
  return actions[category] ?? 'failed';
}

/** What to do after AMD, and the amd_result event for the dashboard (no transcript: it may hold PII). */
export function amdOutcome(result: voice.AMDCompletedEvent): { action: string; event: Record<string, unknown> } {
  // AMD that stopped without detecting the call (an internal error, no audio) counts as uncertain: hang up.
  const category = result.isError ? 'uncertain' : String(result.category);
  const prediction = result.lastPrediction;
  const transcript = prediction?.transcript ?? '';
  // Node reports speech duration in milliseconds; the event is in seconds, like the Python agent's.
  const event: Record<string, unknown> = {
    category,
    speech_seconds: prediction ? Math.round(prediction.speechDuration / 100) / 10 : 0,
  };
  if (category === 'machine-ivr') event.looks_like = isKeypadMenu(transcript) ? 'phone_menu' : 'call_screening';
  else if (category === 'machine-screening') event.looks_like = 'call_screening';
  return { action: actionForAmd(category, transcript), event };
}

/** AMD heard the greeting. Say the script once, record the outcome, hang up. */
export async function leaveVoicemail(
  session: Pick<voice.AgentSession<CallState>, 'say' | 'shutdown'>,
  state: CallState,
): Promise<void> {
  await session
    .say(voicemailScript(state.firstName), { allowInterruptions: false, addToChatCtx: false })
    .waitForPlayout();
  await state.recordOutcome('voicemail');
  session.shutdown();
}

function sipClient(): SipClient {
  return new SipClient(
    process.env.LIVEKIT_URL ?? '',
    process.env.LIVEKIT_API_KEY ?? '',
    process.env.LIVEKIT_API_SECRET ?? '',
  );
}

/** Dial through the Twilio trunk, then let AMD decide: person, voicemail or something else. */
async function dialAndScreen(
  ctx: JobContext,
  session: voice.AgentSession<CallState>,
  state: CallState,
  phoneNumber: string,
  identity: string,
): Promise<void> {
  // Call progress is only visible inside the room, as the SIP participant's sip.callStatus attribute
  // (LiveKit sends no webhook for attribute changes), so the agent reports it for the dashboard.
  ctx.room.on(RoomEvent.ParticipantAttributesChanged, (changed: Record<string, string>, p: Participant) => {
    const status = changed['sip.callStatus'];
    if (p.identity === identity && status && SIP_STATUS[status]) state.reportStatus(SIP_STATUS[status]);
  });

  state.reportStatus('dialling');
  // gateReplies: false: classify only. AMD reports who answered at the first human or machine prediction, and the
  // code below decides what to do (talk, leave the voicemail or hang up). AwaitingAnswer stays silent meanwhile,
  // so AMD never needs to hold or cancel a reply.
  const detector = new voice.AMD(session, { participantIdentity: identity, gateReplies: false });
  let result: voice.AMDCompletedEvent;
  try {
    await detector.start();
    try {
      await sipClient().createSipParticipant(SIP_OUTBOUND_TRUNK_ID, phoneNumber, ctx.room.name ?? '', {
        fromNumber: SIP_CALLER_ID,
        participantIdentity: identity, // customer-{alert_id}: no PII
        participantName: 'Customer',
        waitUntilAnswered: true,
        timeout: 60,
      });
    } catch (e) {
      if (!(e instanceof SipCallError)) throw e;
      const outcome = outcomeForSipStatus(e.sipStatusCode);
      // The SIP code and reason say why (e.g. 403 Forbidden = trunk auth / number not allowed, 404 = bad number).
      logger().info(
        { ...state.logFields(), sip_status_code: e.sipStatusCode, sip_status: e.sipStatus },
        `call not answered: ${outcome}`,
      );
      await state.backend.postEvent(state.alertId, 'sip_call_failed', {
        outcome,
        sip_status_code: e.sipStatusCode ?? null,
        sip_status: e.sipStatus ?? null,
      });
      await state.recordOutcome(outcome);
      session.shutdown();
      return;
    }
    state.reportStatus('answered');
    state.reportStatus('screening'); // answering machine detection is listening
    result = await detector.execute();
  } finally {
    await detector.aclose();
  }

  const { action, event } = amdOutcome(result);
  await state.backend.postEvent(state.alertId, 'amd_result', event);
  if (action === 'converse') {
    state.reportStatus('talking');
    session.updateAgent(new IntroduceStage(state.firstName));
  } else if (action === 'voicemail') {
    state.reportStatus('leaving_voicemail');
    await leaveVoicemail(session, state);
  } else {
    await state.recordOutcome(action); // hang up without leaving any details
    session.shutdown();
  }
}

// ===================================================================== simulations

interface SimInfo {
  alertId: string;
  backendUrl: string;
}

/** Fail a simulation whose final backend state diverged from the scenario's expectations. */
export async function onSimulationEnd(sim: SimulationContext): Promise<void> {
  const expected = (sim.userdata().expected ?? {}) as Record<string, any>;
  const info = (sim.jobContext.proc.userData as Record<string, unknown>).sim as SimInfo | undefined;
  if (!Object.keys(expected).length || !info) return;
  const backend = new BackendClient(info.backendUrl);
  const actual = await backend.testAlertState(info.alertId);
  const problems = gradeFinalState(expected, actual);
  if (problems.length) sim.fail(problems.join('; '));
}

/** The checks behind onSimulationEnd, kept separate so they can be unit tested. */
export function gradeFinalState(expected: Record<string, any>, actual: Record<string, any>): string[] {
  const problems: string[] = [];
  const eq = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
  if ('card_status' in expected && actual.card.status !== expected.card_status) {
    problems.push(`card is ${actual.card.status}, expected ${expected.card_status}`);
  }
  if ('outcome' in expected) {
    const outcomes: string[] = actual.attempts.map((a: any) => a.outcome);
    const allowed: string[] = Array.isArray(expected.outcome) ? expected.outcome : [expected.outcome];
    const last = outcomes[outcomes.length - 1];
    if (last === undefined || !allowed.includes(last)) {
      problems.push(`outcome ${JSON.stringify(outcomes)}, expected one of ${JSON.stringify(allowed)}`);
    }
  }
  if ('opted_out' in expected && actual.customer_opted_out !== expected.opted_out) {
    problems.push('opt-out flag mismatch');
  }
  if ('disputes' in expected && !eq(actual.disputes, expected.disputes)) {
    problems.push(`${actual.disputes} disputes, expected ${expected.disputes}`);
  }
  const eventTypes: string[] = actual.events.map((e: any) => e.type);
  for (const t of expected.events_include ?? []) {
    if (!eventTypes.includes(t)) problems.push(`missing event ${t}`);
  }
  for (const t of expected.events_exclude ?? []) {
    if (eventTypes.includes(t)) problems.push(`unexpected event ${t}`);
  }
  for (const [t, n] of Object.entries(expected.events_count ?? {})) {
    const count = eventTypes.filter((e) => e === t).length;
    if (count !== n) problems.push(`${count} ${t} events, expected ${n}`);
  }
  // The recorded answer for each purchase, by statement descriptor: true (made it) or false (didn't).
  const answers = new Map<string, unknown>(
    actual.alert.transactions.map((t: any) => [t.descriptor, (t.answer ?? {}).recognised ?? null]),
  );
  for (const [descriptor, recognised] of Object.entries(expected.answers ?? {})) {
    const got = answers.get(descriptor) ?? null;
    if (got !== recognised) problems.push(`answer for ${descriptor} is ${got}, expected ${recognised}`);
  }
  if (expected.details_hidden && actual.alert.transactions.some((t: any) => t.answer)) {
    problems.push('purchases were reviewed without authentication');
  }
  return problems;
}

// ===================================================================== entrypoint

export function buildSession(state: CallState): voice.AgentSession<CallState> {
  return new voice.AgentSession<CallState>({
    userData: state,
    stt: new inference.STT({ model: STT_MODEL as inference.STTModelString, language: 'en' }),
    // Strict tool schemas, as Python's inference.LLM always uses (Node defaults to false).
    llm: new inference.LLM({ model: LLM_MODEL as inference.LLMModels, strictToolSchema: true }),
    tts: new inference.TTS({ model: TTS_MODEL as inference.TTSModelString, voice: TTS_VOICE }),
    turnHandling: { turnDetection: new inference.TurnDetector() },
    // At most 3 tool calls in a row before the agent has to speak and hand the turn back to the customer.
    // Stops runaway tool chains. (This is the SDK default, set explicitly so it's visible and can't drift.)
    maxToolSteps: 3,
  });
}

type SessionEvents = Pick<voice.AgentSession<CallState>, 'on'>;

function isUserMessage(item: llm.ChatMessage | llm.AgentHandoffItem): boolean {
  return item.type === 'message' && item.role === 'user';
}

/** Count caller turns in code, so record_answer can tell whether the customer actually answered. */
export function trackCallerTurns(session: SessionEvents, state: CallState): void {
  session.on(voice.AgentSessionEventTypes.ConversationItemAdded, (ev) => {
    // Fires for speech, typed text and keypad input (sent as userInput), before any tool runs on that turn.
    if (isUserMessage(ev.item)) state.callerTurns += 1;
  });
}

export const HANG_UP_AFTER_GOODBYE_MS = 6000;

/**
 * Backstop: if the agent says goodbye without calling end_call, hang up a few seconds later unless the
 * customer speaks. The simulations caught it saying "Goodbye." to an abusive caller and leaving the line open.
 */
export function hangUpAfterAStrayGoodbye(
  session: SessionEvents & Pick<voice.AgentSession<CallState>, 'shutdown' | 'currentAgent'>,
  state: CallState,
  delayMs = HANG_UP_AFTER_GOODBYE_MS,
): void {
  let pending: ReturnType<typeof setTimeout> | undefined;
  const cancel = () => {
    clearTimeout(pending);
    pending = undefined;
  };

  const hangUp = async () => {
    if (state.outcomeRecorded || state.transferStarted) return;
    const stage = session.currentAgent;
    if (stage instanceof Stage && stage.reasonNotToEndCall()) return; // a card action is still to come
    logger().info(state.logFields(), 'the agent said goodbye without ending the call; ending it');
    await state.recordOutcome('completed');
    session.shutdown();
  };

  session.on(voice.AgentSessionEventTypes.ConversationItemAdded, (ev) => {
    const item = ev.item;
    if (item.type !== 'message') return;
    if (item.role === 'user') {
      cancel(); // the conversation carries on
    } else if (item.role === 'assistant' && GOODBYE.test(item.textContent ?? '')) {
      if (state.outcomeRecorded || state.transferStarted) return; // an ending already under way
      cancel();
      pending = setTimeout(() => void hangUp(), delayMs);
    }
  });
}

function wireEvents(ctx: JobContext, session: voice.AgentSession<CallState>, state: CallState): void {
  trackCallerTurns(session, state);
  hangUpAfterAStrayGoodbye(session, state);

  session.on(voice.AgentSessionEventTypes.UserInputTranscribed, (ev) => {
    if (ev.isFinal) state.lastInputVia = 'voice';
  });

  ctx.room.on(RoomEvent.DtmfReceived, (_code: number, digit: string) => {
    // Keypad answers during the review: 1 = yes, 2 = no.
    if (!(session.currentAgent instanceof ReviewStage) || (digit !== '1' && digit !== '2')) return;
    state.lastInputVia = 'dtmf';
    const meaning = digit === '1' ? 'yes, I made this purchase' : 'no, I did not make this purchase';
    session.interrupt();
    session.generateReply({ userInput: `[keypad] pressed ${digit}: ${meaning}` });
  });

  session.on(voice.AgentSessionEventTypes.Close, () => {
    ctx.addShutdownCallback(async () => {
      await state.recordOutcome('dropped'); // no-op if an outcome was already recorded
      if (!state.testMode && !state.transferred) await ctx.deleteRoom(); // hangs up the phone line
      await state.backend.aclose();
    });
    ctx.shutdown('session closed');
  });
}

function resolveBackendUrl(...candidates: (string | undefined)[]): string {
  const url = candidates.find(Boolean) ?? process.env.BANKING_BACKEND_URL ?? '';
  const runningInCloud = Boolean(process.env.LIVEKIT_AGENT_ID); // set when hosted in LiveKit Cloud
  return validateBackendUrl(url, {
    runningInCloud,
    allowedHosts: process.env.BACKEND_URL_ALLOWED_HOSTS ?? '',
  });
}

export async function entrypoint(ctx: JobContext): Promise<void> {
  const sim = ctx.simulationContext();
  const meta = JSON.parse(ctx.job.metadata || '{}') as Record<string, any>;
  const simData = (sim ? sim.userdata() : {}) as Record<string, any>;

  // 1. Where's the backend? Validate before we send it our key.
  let backendUrl: string;
  try {
    backendUrl = resolveBackendUrl(simData.banking_backend_url, meta.banking_backend_url);
  } catch (e) {
    logger().error({ err: e }, `refusing to start: ${(e as Error).message}`);
    ctx.shutdown('invalid backend url');
    return;
  }
  const backend = new BackendClient(backendUrl);

  let alertId: string;
  let attemptNo: number;
  let testMode: boolean;
  if (sim) {
    // Simulations dispatch us into their own room: set up the scenario's alert in test mode.
    const setup = await backend.setupTestScenario(simData.scenario);
    [alertId, attemptNo, testMode] = [setup.alert_id, 1, true];
    (ctx.proc.userData as Record<string, unknown>).sim = { alertId, backendUrl } satisfies SimInfo;
  } else if (!('alert_id' in meta)) {
    // Dispatched without an alert, e.g. by the Agent Console's own "start" or the playground. There's
    // nobody to call, so leave quietly instead of crashing (a crash makes LiveKit retry the job).
    logger().warn({}, `no alert_id in the job metadata, so there's nothing to do; leaving ${ctx.room.name}`);
    ctx.shutdown('dispatched without an alert');
    return;
  } else {
    [alertId, attemptNo, testMode] = [meta.alert_id, Number(meta.attempt_no ?? 1), Boolean(meta.test_mode)];
  }

  const callMode = meta.call_mode === 'web' ? 'web' : 'phone';
  const state = new CallState({ alertId, attemptNo, testMode, backend, callMode });

  // 2. Ask the backend for permission to call (in the demo it only refuses a second call at the same time).
  let attempt: Record<string, any>;
  try {
    attempt = await backend.startCallAttempt(alertId, ctx.room.name ?? '');
  } catch (e) {
    if (e instanceof BackendRefused) {
      logger().info(state.logFields(), `backend refused the call: ${e.reason}`);
      await backend.postEvent(alertId, 'call_not_placed', { reason: e.reason });
      ctx.shutdown('call refused by the backend');
      return;
    }
    if (e instanceof BackendUnreachable) {
      // Nothing was recorded, so stop cleanly rather than crash (a crash makes LiveKit retry the job).
      logger().error(
        state.logFields(),
        `can't reach the banking backend at ${backend.baseUrl}: ${e.message}. Is the tunnel running, and does ` +
          'PUBLIC_BASE_URL in backend/.env match it?',
      );
      ctx.shutdown('banking backend unreachable');
      return;
    }
    throw e;
  }
  state.attemptId = attempt.attempt_id;
  state.firstName = attempt.customer_first_name;

  try {
    await startAndCall(ctx, state, attempt.phone_number);
  } catch (e) {
    // Don't leave the attempt "in_progress": the backend would refuse every new call as call_already_in_progress.
    await state.recordOutcome('failed');
    throw e;
  }
}

/** The first ordinary (non-agent, non-SIP) participant to join, or null after the timeout. */
async function waitForStandardParticipant(ctx: JobContext, timeoutMs: number): Promise<RemoteParticipant | null> {
  const isStandard = (p: RemoteParticipant) => p.kind === ParticipantKind.STANDARD;
  const already = [...ctx.room.remoteParticipants.values()].find(isStandard);
  if (already) return already;
  return new Promise((resolve) => {
    const onJoin = (p: RemoteParticipant) => {
      if (!isStandard(p)) return;
      clearTimeout(timer);
      ctx.room.off(RoomEvent.ParticipantConnected, onJoin);
      resolve(p);
    };
    const timer = setTimeout(() => {
      ctx.room.off(RoomEvent.ParticipantConnected, onJoin);
      resolve(null);
    }, timeoutMs);
    ctx.room.on(RoomEvent.ParticipantConnected, onJoin);
  });
}

async function startAndCall(ctx: JobContext, state: CallState, phoneNumber: string): Promise<void> {
  const session = buildSession(state);
  wireEvents(ctx, session, state);
  const record = { audio: true, transcript: true, traces: true, logs: true, redaction: true };

  // Connect before starting the session: with a fixed participantIdentity, RoomIO reads the
  // local participant during session.start(), which fails if the room isn't connected yet.
  await ctx.connect();

  // 3. Test mode: the simulated customer joins the room directly.
  if (state.testMode) {
    await session.start({ agent: new IntroduceStage(state.firstName), room: ctx.room, record });
    state.reportStatus('talking');
    return;
  }

  const identity = `customer-${state.alertId}`;

  // 4. Web testing: no phone call. Wait for the customer to join this room from the browser
  //    (the dashboard's "Launch agent console" button), then start talking.
  if (state.callMode === 'web') {
    // The Agent Console joins with its own identity, so take the first ordinary participant.
    logger().info(state.logFields(), `web testing: waiting for someone to join ${ctx.room.name}`);
    state.reportStatus('waiting_for_customer');
    const joined = await waitForStandardParticipant(ctx, WEB_JOIN_TIMEOUT_MS);
    if (!joined) {
      logger().info(state.logFields(), 'web testing: nobody joined');
      await state.recordOutcome('no_answer');
      await state.backend.aclose();
      ctx.shutdown('nobody joined from the web');
      return;
    }
    await session.start({
      agent: new IntroduceStage(state.firstName),
      room: ctx.room,
      record,
      inputOptions: { participantIdentity: joined.identity },
    });
    state.reportStatus('talking');
    return;
  }

  // 5. Real call: dial, screen with AMD, then talk (or leave a voicemail).
  await session.start({
    agent: new AwaitingAnswer(),
    room: ctx.room,
    record,
    inputOptions: {
      participantIdentity: identity,
      noiseCancellation: krisp.voiceIsolationTelephony(),
    },
  });
  await dialAndScreen(ctx, session, state, phoneNumber, identity);
}
