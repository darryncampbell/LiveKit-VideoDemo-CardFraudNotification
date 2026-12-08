/** Unit tests for the parts of the agent that don't need a phone line or an LLM. */
import { initializeLogger, llm, voice } from '@livekit/agents';
import { readFileSync, readdirSync } from 'node:fs';
import { ReadableStream } from 'node:stream/web';
import { fileURLToPath } from 'node:url';
import { parse } from 'yaml';
import { afterEach, describe, expect, it } from 'vitest';
import {
  ActStage,
  AGENT_NAME,
  AuthenticateStage,
  CallState,
  GOODBYE,
  IntroduceStage,
  ReviewStage,
  Stage,
  WrapUpStage,
  actionForAmd,
  amdOutcome,
  alreadySaid,
  buildSession,
  guardStream,
  hangUpAfterAStrayGoodbye,
  leaveVoicemail,
  outcomeForSipStatus,
  purchaseForAgent,
  toolReplyContext,
  watchers,
} from '../src/agent.ts';
import { BackendClient, BackendUnreachable, InvalidBackendURL, validateBackendUrl } from '../src/backend_client.ts';
import {
  AUTH_FAILED_SCRIPT,
  SYSTEMS_UNAVAILABLE_SCRIPT,
  cardholderDisclosures,
  introScript,
  voicemailScript,
} from '../src/prompts.ts';

initializeLogger({ pretty: false, level: 'warn' });

const empty = () => llm.ChatContext.empty();

// ------------------------------------------------------------------ fakes

class FakeBackend {
  outcomes: string[] = [];
  answers: [string, boolean, string][] = [];
  transfers = 0;
  async recordOutcome(_attemptId: string, outcome: string) {
    this.outcomes.push(outcome);
    return {};
  }
  async recordAnswer(_alertId: string, transactionId: string, recognised: boolean, via: string) {
    this.answers.push([transactionId, recognised, via]);
    return {};
  }
  async recordTransfer() {
    this.transfers += 1;
    return {};
  }
  async postEvent() {}
  async aclose() {}
}

function newState(overrides: Partial<ConstructorParameters<typeof CallState>[0]> = {}, backend = new FakeBackend()) {
  return new CallState({ alertId: 'alt_1', attemptNo: 1, testMode: false, backend: backend as any, ...overrides });
}

/** Like the SDK's SpeechHandle: playout already finished, done callbacks run at once. */
const handle = () => ({ addDoneCallback: (cb: (h: unknown) => void) => cb(undefined), waitForPlayout: async () => {} });

function fakeSession() {
  const s = {
    said: [] as string[],
    replies: [] as Record<string, any>[],
    shutDown: false,
    interrupted: false,
    say(text: string) {
      s.said.push(text);
      return handle();
    },
    generateReply(opts: Record<string, any>) {
      s.replies.push(opts);
    },
    shutdown() {
      s.shutDown = true;
    },
    interrupt() {
      s.interrupted = true;
    },
  };
  return s;
}

/** Run a stage without an AgentSession: its `state` and `session` getters return these instead. */
function offline<T extends object>(stage: T, state: CallState | null, session: object = fakeSession()): T {
  Object.defineProperty(stage, 'state', { value: state });
  Object.defineProperty(stage, 'session', { value: session });
  return stage;
}

const toolsOf = (stage: Stage) => stage.toolCtx.functionTools;

// ------------------------------------------------------------------ voicemail

describe('voicemail', () => {
  it('maps AMD categories', () => {
    expect(actionForAmd('human')).toBe('converse');
    expect(actionForAmd('machine-vm')).toBe('voicemail');
    expect(actionForAmd('machine-unavailable')).toBe('no_answer');
    expect(actionForAmd('machine-ivr')).toBe('converse'); // no transcript: assume call screening
    expect(actionForAmd('machine-screening')).toBe('converse'); // call screening: introduce ourselves
    expect(actionForAmd('uncertain')).toBe('failed');
  });

  it('says nothing about the card', () => {
    const text = voicemailScript('Darryn');
    expect(text).toContain('Demo Bank');
    expect(text).toContain('number on the back of your card');
    for (const word of ['fraud', 'purchase', 'frozen', 'freeze', 'transaction', '4471', 'suspicious', '$']) {
      expect(text.toLowerCase()).not.toContain(word);
    }
    expect(text.split(/\s+/).length).toBeLessThan(45); // comfortably under 20 seconds of speech
    expect(text).not.toMatch(/\d/);
  });

  it('leaves the script once and hangs up', async () => {
    const session = fakeSession();
    const backend = new FakeBackend();
    const state = newState({ attemptId: 'att_1', firstName: 'Darryn' }, backend);
    await leaveVoicemail(session as any, state);
    expect(session.said).toEqual([voicemailScript('Darryn')]);
    expect(backend.outcomes).toEqual(['voicemail']);
    expect(session.shutDown).toBe(true);
  });

  it.each([
    ['human', false, 'Hello?', 840, 'converse', { category: 'human', speech_seconds: 0.8 }],
    ['machine-screening', false, 'Say your name', 2000, 'converse', { category: 'machine-screening', speech_seconds: 2, looks_like: 'call_screening' }],
    ['machine-ivr', false, 'For sales, press 1.', 3000, 'failed', { category: 'machine-ivr', speech_seconds: 3, looks_like: 'phone_menu' }],
    ['machine-vm', false, 'Leave a message', 4260, 'voicemail', { category: 'machine-vm', speech_seconds: 4.3 }],
    ['machine-unavailable', false, 'The mailbox is full', 1000, 'no_answer', { category: 'machine-unavailable', speech_seconds: 1 }],
    ['human', true, '', 0, 'failed', { category: 'uncertain', speech_seconds: 0 }],
  ])('AMD result %s (error: %s) decides the action and never sends the transcript', (category, isError, transcript, speechMs, action, event) => {
    const result = {
      category,
      isError,
      lastPrediction: { speechDuration: speechMs, transcript },
    } as unknown as Parameters<typeof amdOutcome>[0];
    expect(amdOutcome(result)).toEqual({ action, event });
  });

  it('maps SIP failures to outcomes', () => {
    expect(outcomeForSipStatus(486)).toBe('busy');
    expect(outcomeForSipStatus(603)).toBe('busy');
    expect(outcomeForSipStatus(480)).toBe('no_answer');
    expect(outcomeForSipStatus(408)).toBe('no_answer');
    expect(outcomeForSipStatus(503)).toBe('failed');
    expect(outcomeForSipStatus(undefined)).toBe('failed');
  });

  it.each([
    // Call screening: introduce ourselves so the cardholder can decide to pick up.
    [
      "Hi, the person you're calling is using a screening service from Google and will get a copy of this " +
        "conversation. Go ahead and say your name and why you're calling.",
      'converse',
    ],
    ["Please state your name and why you're calling, and I will check if the person is available", 'converse'],
    ["If you record your name and reason for calling, I'll see if this person is available.", 'converse'],
    // Phone menus: the agent never navigates them, so it hangs up without saying anything.
    ['Thank you for calling. For sales, press 1. For support, press 2.', 'failed'],
    ["If you know your party's extension, you may dial it at any time.", 'failed'],
    ['Please listen carefully as our menu options have changed.', 'failed'],
    ['Press the star key to return to the main menu.', 'failed'],
  ])('splits machine-ivr into call screening and phone menus: %j', (heard, action) => {
    expect(actionForAmd('machine-ivr', heard)).toBe(action);
  });
});

// ------------------------------------------------------------------ tools

const IDENTIFIER_ARGS = /card|account|customer|phone|alert|number|pan|cvv|pin/i;
const ALL_STAGES: [string, () => Stage][] = [
  ['IntroduceStage', () => new IntroduceStage('Darryn')],
  ['AuthenticateStage', () => new AuthenticateStage(empty())],
  ['ReviewStage', () => new ReviewStage(empty())],
  ['ActStage', () => new ActStage(true, empty())],
  ['WrapUpStage', () => new WrapUpStage('done', empty())],
];

function paramNames(tool: { parameters?: unknown }): string[] {
  const shape = (tool.parameters as { shape?: Record<string, unknown> } | undefined)?.shape;
  return shape ? Object.keys(shape) : [];
}

describe('tools', () => {
  it.each(ALL_STAGES)('%s: no tool accepts a customer, card or phone identifier', (_name, make) => {
    for (const [name, tool] of Object.entries(toolsOf(make()))) {
      for (const param of paramNames(tool)) {
        expect(IDENTIFIER_ARGS.test(param), `${name} takes ${param}`).toBe(false);
      }
    }
  });

  it('record_answer takes only a transaction id and a boolean', () => {
    const tool = toolsOf(new ReviewStage(empty())).record_answer!;
    expect(paramNames(tool)).toEqual(['transaction_id', 'recognised']);
    const shape = (tool.parameters as any).shape;
    expect(shape.recognised.safeParse(true).success).toBe(true);
    expect(shape.recognised.safeParse('yes').success).toBe(false);
  });

  it('each stage has only its own tools plus the shared ones', () => {
    const shared = new Set(['opt_out', 'transfer_to_fraud_team', 'end_call']);
    const names = (stage: Stage) => new Set(Object.keys(toolsOf(stage)).filter((n) => !shared.has(n)));
    expect(names(new IntroduceStage('Darryn'))).toEqual(new Set(['confirm_speaking_to_cardholder', 'not_the_cardholder']));
    expect(names(new AuthenticateStage(empty()))).toEqual(new Set(['send_app_confirmation', 'check_app_confirmation']));
    expect(names(new ReviewStage(empty()))).toEqual(new Set(['get_flagged_purchases', 'record_answer']));
    expect(names(new ActStage(true, empty()))).toEqual(new Set(['request_unfreeze', 'check_unfreeze', 'resolve_fraud']));
    expect(names(new WrapUpStage('done', empty()))).toEqual(new Set());
  });
});

// ------------------------------------------------------------------ staying on track

describe('staying on track', () => {
  it('record_answer needs a new caller turn for each answer', async () => {
    const backend = new FakeBackend();
    const state = newState({ testMode: true, flaggedIds: ['txn_a', 'txn_b'] }, backend);
    const stage = offline(new ReviewStage(empty()), state);

    // The LLM tries to answer before the customer has said anything since the review started.
    await expect(stage.recordAnswer('txn_a', true)).rejects.toBeInstanceOf(llm.ToolError);

    state.callerTurns += 1; // the customer answers
    expect(await stage.recordAnswer('txn_a', true)).toBe('Recorded. Next, ask about purchase txn_b.');

    // Same turn: the LLM tries to answer the next purchase for them.
    await expect(stage.recordAnswer('txn_b', true)).rejects.toBeInstanceOf(llm.ToolError);
    expect(backend.answers).toEqual([['txn_a', true, 'voice']]);
  });

  it('a transfer starts only once', async () => {
    const backend = new FakeBackend();
    const stage = offline(new IntroduceStage('Darryn'), newState({ transferStarted: true }, backend));
    const reply = await stage.transferToFraudTeam(null as any, 'Customer asked for a person.');
    expect(reply).toContain('already in progress');
    expect(backend.transfers).toBe(0);
  });

  it('tool steps are capped', () => {
    const session = buildSession(newState({ testMode: true }));
    expect(session.sessionOptions.maxToolSteps).toBe(3);
  });

  it('the next stage gets only the spoken conversation', () => {
    const source = Stage.prototype.carriedContext.toString();
    for (const flag of ['excludeInstructions: true', 'excludeFunctionCall: true', 'excludeHandoff: true']) {
      expect(source).toContain(flag);
    }
  });

  it.each([
    [{ type: 'function', function: { name: 'check_unfreeze' } } as llm.ToolChoice, false],
    ['auto' as llm.ToolChoice, true],
  ])('a forced tool call says nothing (toolChoice %j)', async (toolChoice, spoken) => {
    // The simulations caught the LLM speaking alongside a forced check_unfreeze, as if it were the customer.
    const upstream = new ReadableStream<string>({
      start(c) {
        c.enqueue("I've approved the unfreeze in my app. ");
        c.close();
      },
    });
    const out: unknown[] = [];
    for await (const chunk of guardStream(upstream, typeof toolChoice === 'object', () => {})) out.push(chunk);
    const text = out.filter((c) => typeof c === 'string').join('');
    expect(Boolean(text.trim())).toBe(spoken);
  });

  it.each([
    ['Thank you for your time, goodbye.', false],
    ['', true],
  ])('end_call does not ask for a second goodbye (%j)', async (spoken, expectReply) => {
    const items = spoken ? [llm.ChatMessage.create({ role: 'assistant', content: spoken })] : [];
    const ctx = { waitForPlayout: async () => {}, speechHandle: { chatItems: items } };
    expect(!(await alreadySaid(ctx as any, GOODBYE))).toBe(expectReply);
  });

  it.each([false, true])('a goodbye without end_call still ends the call (customer carries on: %s)', async (carriesOn) => {
    const handlers: Record<string, (ev: any) => void> = {};
    const session = {
      shutDown: false,
      currentAgent: undefined,
      on(name: string, fn: (ev: any) => void) {
        handlers[name] = fn;
      },
      shutdown() {
        session.shutDown = true;
      },
    };
    const backend = new FakeBackend();
    const state = newState({ attemptId: 'att_1' }, backend);
    hangUpAfterAStrayGoodbye(session as any, state, 50);

    const say = (role: 'user' | 'assistant', text: string) =>
      handlers.conversation_item_added!({ item: llm.ChatMessage.create({ role, content: text }) });
    say('assistant', "I've asked you to keep this respectful. Goodbye.");
    if (carriesOn) say('user', "Wait, sorry, I'm still here.");
    await new Promise((r) => setTimeout(r, 150));
    expect(session.shutDown).toBe(!carriesOn);
    expect(backend.outcomes).toEqual(carriesOn ? [] : ['completed']);
  });

  it.each([
    ['review', () => new ReviewStage(empty()), false],
    ['act, unfinished', () => new ActStage(true, empty()), false],
    [
      'act, finished',
      () => {
        const s = new ActStage(true, empty());
        s.finished = true;
        return s;
      },
      true,
    ],
  ])('the call cannot end before the card action (%s)', (_name, make, canEnd) => {
    expect(make().reasonNotToEndCall() === null).toBe(canEnd);
  });
});

// ------------------------------------------------------------------ backend client

function clientWith(handler: (url: URL) => Response) {
  const calls: string[] = [];
  const fake = (async (input: URL | RequestInfo) => {
    const url = new URL(String(input));
    calls.push(url.pathname);
    return handler(url);
  }) as typeof fetch;
  return { client: new BackendClient('https://example.ngrok-free.dev', { agentKey: 'k', fetch: fake }), calls };
}
const ngrokError = (code: string) => new Response('bad gateway', { status: 502, headers: { 'ngrok-error-code': code } });

describe('backend client', () => {
  it('validates the backend URL', () => {
    expect(validateBackendUrl('https://abc.ngrok.app/', { runningInCloud: true })).toBe('https://abc.ngrok.app');
    expect(validateBackendUrl('http://localhost:8000', { runningInCloud: false })).toBe('http://localhost:8000');
    const bad = (url: string, runningInCloud: boolean, allowedHosts?: string) =>
      expect(() =>
        validateBackendUrl(url, { runningInCloud, ...(allowedHosts !== undefined && { allowedHosts }) }),
      ).toThrow(InvalidBackendURL);
    bad('http://localhost:8000', true);
    bad('http://abc.ngrok.app', false);
    bad('', false);
    bad('https://user:pw@abc.ngrok.app', true);
    const allowed = 'ngrok.app,trycloudflare.com';
    expect(validateBackendUrl('https://abc.ngrok.app', { runningInCloud: true, allowedHosts: allowed })).toBeTruthy();
    bad('https://evil.example.com', true, allowed);
    bad('https://ngrok.app.evil.com', true, allowed);
  });

  it('has its own agent name, separate from the Python agent', () => {
    expect(AGENT_NAME).toBe('fraud-alert-agent-node');
  });

  it('reports an offline ngrok tunnel as unreachable', async () => {
    const { client } = clientWith(() => ngrokError('ERR_NGROK_3200'));
    await expect(client.startCallAttempt('alt_1', 'fraud-alert-alt_1-1')).rejects.toThrow(/ERR_NGROK_3200/);
  });

  it('retries a transient ngrok error once', async () => {
    let n = 0;
    const { client, calls } = clientWith(() => (++n === 1 ? ngrokError('ERR_NGROK_3004') : Response.json({ request_id: 'req_1' })));
    expect((await client.sendAuthRequest('alt_1')).request_id).toBe('req_1');
    expect(calls.length).toBe(2);
  });

  it('reports a persistent ngrok error as unreachable after one retry', async () => {
    const { client, calls } = clientWith(() => ngrokError('ERR_NGROK_3004'));
    await expect(client.recordOutcome('att_1', 'completed')).rejects.toThrow(/ERR_NGROK_3004/);
    await expect(client.recordOutcome('att_1', 'completed')).rejects.toBeInstanceOf(BackendUnreachable);
    expect(calls.length).toBe(4);
  });

  it('never retries opening a call attempt', async () => {
    // If the first request reached the backend, a repeat would be refused as call_already_in_progress.
    const { client, calls } = clientWith(() => ngrokError('ERR_NGROK_3004'));
    await expect(client.startCallAttempt('alt_1', 'fraud-alert-alt_1-1')).rejects.toBeInstanceOf(BackendUnreachable);
    expect(calls.length).toBe(1);
  });
});

// ------------------------------------------------------------------ scripts and stages

describe('scripts and stages', () => {
  it("'Not me' in the app speaks the fixed script, then hangs up", async () => {
    const backend = new FakeBackend();
    const session = fakeSession();
    const stage = offline(new AuthenticateStage(empty()), newState({ attemptId: 'att_1', firstName: 'Darryn' }, backend), session);
    await stage.authFailed(false);
    expect(session.said).toEqual([AUTH_FAILED_SCRIPT]);
    expect(backend.outcomes).toEqual(['auth_failed']);
    expect(session.shutDown && !session.interrupted).toBe(true);
    expect(AUTH_FAILED_SCRIPT).toContain('verify your identity');
    for (const word of ['4471', 'purchase', 'gadgethub', 'fraud', '$', '£']) {
      expect(AUTH_FAILED_SCRIPT.toLowerCase()).not.toContain(word);
    }
  });

  it('the opening tells whoever answers nothing about a card', () => {
    const part1 = introScript('Darryn').toLowerCase();
    for (const w of ['demo bank', 'recorded', 'darryn']) expect(part1).toContain(w);
    for (const w of ['card', 'fraud', 'purchase', 'activity', 'transaction', 'suspicious', 'pin']) {
      expect(part1).not.toContain(w);
    }
    const part2 = cardholderDisclosures('Darryn').toLowerCase();
    for (const d of ['recent activity on your card', 'never ask for your full card number, pin', 'stop calling']) {
      expect(part2).toContain(d);
    }
  });

  it('Authenticate speaks part 2, then forces the push as a real tool call', async () => {
    const session = fakeSession();
    const stage = offline(new AuthenticateStage(empty()), newState({ firstName: 'Darryn' }), session);
    await stage.onEnter();
    expect(session.said).toEqual([cardholderDisclosures('Darryn')]);
    expect(session.replies[0]!.toolChoice).toEqual({ type: 'function', function: { name: 'send_app_confirmation' } });
  });

  it('sending the push ends the call politely if the backend is down', async () => {
    const backend = Object.assign(new FakeBackend(), {
      sendAuthRequest: async () => {
        throw new BackendUnreachable('ngrok ERR_NGROK_3004');
      },
    });
    const session = fakeSession();
    const stage = offline(new AuthenticateStage(empty()), newState({ attemptId: 'att_1' }, backend), session);
    expect(await stage.sendConfirmation()).toBeUndefined(); // no LLM reply
    expect(session.said).toEqual([SYSTEMS_UNAVAILABLE_SCRIPT]);
    expect(backend.outcomes).toEqual(['failed']);
    expect(session.shutDown).toBe(true);
  });

  it.each([
    [true, 'request_unfreeze'],
    [false, 'resolve_fraud'],
  ])('Act forces the card action as a real tool call (all recognised: %s)', async (allRecognised, tool) => {
    const session = fakeSession();
    const stage = offline(new ActStage(allRecognised, empty()), null, session);
    await stage.onEnter();
    expect(session.replies.length).toBe(1);
    expect(session.replies[0]!.toolChoice).toEqual({ type: 'function', function: { name: tool } });
  });

  describe('the card action tools call the backend', () => {
    const realCreate = watchers.create;
    afterEach(() => {
      watchers.create = realCreate;
    });

    it.each([true, false])('all recognised: %s', async (allRecognised) => {
      const calls: string[] = [];
      const backend = Object.assign(new FakeBackend(), {
        requestUnfreeze: async () => (calls.push('request_unfreeze'), { request_id: 'req_1' }),
        resolveFraud: async () => (calls.push('resolve_fraud'), { disputes_opened: 2 }),
      });
      watchers.create = () => ({ cancel: () => {} });
      const stage = offline(new ActStage(allRecognised, empty()), newState({ testMode: true, attemptId: 'att_1' }, backend));
      Object.defineProperty(stage, 'carriedContext', { value: empty });
      if (allRecognised) {
        const out = await stage.unfreezeStep();
        expect(calls).toEqual(['request_unfreeze']);
        expect(stage.requestId).toBe('req_1');
        expect(out).toContain("Don't ask about any purchase");
        expect(out).toContain('NOT unfrozen');
      } else {
        const out = await stage.fraudStep();
        expect(calls).toEqual(['resolve_fraud']);
        expect((out as llm.AgentHandoff).agent).toBeInstanceOf(WrapUpStage);
        expect(stage.finished).toBe(true);
        expect(await stage.fraudStep()).toBeUndefined(); // repeated: no second hand-over
      }
    });
  });

  it('a second check hands off again, and the watcher does not interrupt a running check', async () => {
    // The simulations caught the customer saying "I've approved it" just as the watcher saw the approval: the
    // watcher's interrupt cancelled the first check's handoff, the second check returned nothing, and the call stalled.
    const backend = Object.assign(new FakeBackend(), { getAppRequest: async () => 'approved' });
    const session = fakeSession();
    const stage = offline(new AuthenticateStage(empty()), newState({ testMode: true }, backend), session);
    stage.requestId = 'req_1';

    stage.checking = 1; // a check is running
    await stage.onAnswered('approved');
    expect(session.interrupted || session.replies.length > 0).toBe(false);
    stage.checking = 0;

    const first = (await stage.checkAppConfirmation()) as llm.AgentHandoff;
    const second = (await stage.checkAppConfirmation()) as llm.AgentHandoff;
    expect(first.agent).toBeInstanceOf(ReviewStage);
    expect(second.agent).toBe(first.agent);
  });

  it('Wrap up opens with a clear speaker', async () => {
    const session = fakeSession();
    const stage = offline(new WrapUpStage('done', empty()), null, session);
    await stage.onEnter();
    expect(session.replies[0]!.instructions).toContain("Demo Bank's assistant, speaking to the customer");
  });
});

// ------------------------------------------------------------------ purchases

const txn = (overrides: Record<string, unknown> = {}) => ({
  id: 'txn_1',
  display_merchant: 'Best Buy',
  amount_display: '$1,899.99',
  occurred_at_display: 'today at 1:52 PM',
  channel: 'in_person',
  city: 'Miami',
  where: 'the Best Buy store at 1500 Biscayne Boulevard, Miami, Florida',
  status: 'declined',
  descriptor: 'BESTBUY 00012345',
  answer: null,
  ...overrides,
});

describe('purchases', () => {
  it('an in-person purchase reads out the city and keeps the address for when asked', () => {
    const p = purchaseForAgent(txn());
    expect(p.where).toBe('in person in Miami');
    expect(p.more_detail).toEqual({
      statement_descriptor: 'BESTBUY 00012345',
      store_address: 'the Best Buy store at 1500 Biscayne Boulevard, Miami, Florida',
    });
    const { more_detail: _detail, ...rest } = p;
    expect(JSON.stringify(rest)).not.toContain('Biscayne');
  });

  it('an online purchase keeps its short where and has no store address', () => {
    const p = purchaseForAgent(
      txn({ display_merchant: 'GadgetHub', channel: 'online', city: 'San Jose', where: 'online, at gadgethub.com', descriptor: 'GADGETHUB.COM' }),
    );
    expect(p.where).toBe('online, at gadgethub.com');
    expect(p.more_detail).toEqual({ statement_descriptor: 'GADGETHUB.COM' });
  });
});

// ------------------------------------------------------------------ scenarios

it("every simulation scenario fits LiveKit's attribute limit", () => {
  // A scenario is passed to the simulation as participant attributes, capped at 2048 bytes. Keep a safe margin.
  // The Node agent runs the same scenario files as the Python agent.
  const dir = fileURLToPath(new URL('../../agent/simulations/', import.meta.url));
  const files = readdirSync(dir).filter((f) => f.endsWith('.yaml'));
  expect(files.length).toBeGreaterThan(0);
  for (const f of files) {
    for (const sc of parse(readFileSync(dir + f, 'utf8')).scenarios) {
      const size =
        Buffer.byteLength(sc.instructions) + Buffer.byteLength(sc.agent_expectations) + JSON.stringify(sc.userdata ?? {}).length;
      expect(size, `${f}: '${sc.label}' is ${size} bytes`).toBeLessThan(1800);
    }
  }
});

describe('the reply after a tool call', () => {
  // Node 1.11 reuses the turn's snapshot for it; Python refreshes it. toolReplyContext does what Python does.
  const instructions = (ctx: llm.ChatContext) =>
    ctx.items.find((i) => i.id === 'lk.agent_task.instructions') as llm.ChatMessage | undefined;

  function turn(extra: string) {
    const snapshot = llm.ChatContext.empty();
    snapshot.items.push(
      llm.ChatMessage.create({ id: 'lk.agent_task.instructions', role: 'system', content: [`stage\n${extra}`] }),
    );
    snapshot.addMessage({ role: 'user', content: 'yes, speaking' });
    return snapshot;
  }

  it('puts the stage instructions back and adds what was said while the tool ran', () => {
    const agentCtx = llm.ChatContext.empty();
    agentCtx.addMessage({ role: 'user', content: 'yes, speaking' });
    const spoken = agentCtx.addMessage({ role: 'assistant', content: 'Thanks, Alex. I am calling about...' });
    const agent = new voice.Agent({ instructions: 'stage', chatCtx: agentCtx });

    const snapshot = turn('Send the confirmation to their banking app now.');
    snapshot.insert([
      llm.FunctionCall.create({ callId: 'c1', name: 'send_app_confirmation', args: '{}' }),
      llm.FunctionCallOutput.create({ callId: 'c1', name: 'send_app_confirmation', output: '"sent"', isError: false }),
    ]);

    const ctx = toolReplyContext(agent, snapshot);
    expect(instructions(ctx)?.textContent).toBe('stage');
    expect(ctx.items.some((i) => i.id === spoken.id)).toBe(true);
    expect(instructions(snapshot)?.textContent).toContain('Send the confirmation'); // the snapshot is untouched
  });

  it('leaves an ordinary turn alone', () => {
    const agent = new voice.Agent({ instructions: 'stage' });
    const snapshot = turn('Check it now.');
    expect(toolReplyContext(agent, snapshot)).toBe(snapshot);
  });
});
