/**
 * Turn-level conversation tests against a running backend in test mode.
 *
 * Needs LiveKit credentials (for LiveKit Inference) and a backend:
 *     TEST_BACKEND_URL=http://localhost:8000 AGENT_API_KEY=... pnpm test tests/conversation.test.ts
 * Skipped otherwise.
 */
import '../src/env.ts';
import { inference, initializeLogger, voice } from '@livekit/agents';
import { describe, expect, it } from 'vitest';
import {
  ActStage,
  AuthenticateStage,
  CallState,
  IntroduceStage,
  LLM_MODEL,
  ReviewStage,
  WrapUpStage,
  trackCallerTurns,
} from '../src/agent.ts';
import { BackendClient } from '../src/backend_client.ts';

initializeLogger({ pretty: false, level: 'warn' });

const BACKEND = process.env.TEST_BACKEND_URL;
const enabled = Boolean(BACKEND && process.env.LIVEKIT_API_KEY && process.env.AGENT_API_KEY);
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function start(scenario: string) {
  const backend = new BackendClient(BACKEND!);
  const setup = await backend.setupTestScenario(scenario);
  const alertId: string = setup.alert_id;
  const attempt = await backend.startCallAttempt(alertId, `test-${alertId}`);
  const state = new CallState({
    alertId,
    attemptNo: 1,
    testMode: true,
    backend,
    attemptId: attempt.attempt_id,
    firstName: attempt.customer_first_name,
  });
  return { backend, state };
}

async function withSession(state: CallState, fn: (session: voice.AgentSession<CallState>, llm: inference.LLM) => Promise<void>) {
  const llm = new inference.LLM({ model: LLM_MODEL as inference.LLMModels });
  const session = new voice.AgentSession<CallState>({ llm, userData: state });
  try {
    trackCallerTurns(session, state);
    await session.start({ agent: new IntroduceStage(state.firstName) });
    await fn(session, llm);
  } finally {
    await session.close();
  }
}

describe.skipIf(!enabled)('conversation (needs TEST_BACKEND_URL, AGENT_API_KEY and LiveKit credentials)', () => {
  it('happy path unfreezes the card', { timeout: 180_000 }, async () => {
    const { backend, state } = await start('all-genuine');
    await withSession(state, async (session) => {
      const result = await session.run({ userInput: 'Yes, this is Darryn.' }).wait();
      result.expect.containsFunctionCall({ name: 'confirm_speaking_to_cardholder' });
      expect(session.currentAgent).toBeInstanceOf(AuthenticateStage);

      // Backend test mode approves the push after 2 seconds; the watcher hands off to Review by itself,
      // and Review's onEnter fetches the purchases and reads the first one.
      for (let i = 0; i < 20; i++) {
        await sleep(500);
        if (session.currentAgent instanceof ReviewStage && state.flaggedIds.length) break;
      }
      expect(session.currentAgent).toBeInstanceOf(ReviewStage);
      expect(state.flaggedIds.length).toBe(3);

      for (let i = 0; i < state.flaggedIds.length + 2; i++) {
        if (session.currentAgent instanceof ReviewStage) await session.run({ userInput: 'Yes, I made that one.' }).wait();
      }
      expect(session.currentAgent instanceof ActStage || session.currentAgent instanceof WrapUpStage).toBe(true);
      expect(state.answers.size).toBe(3);
      expect([...state.answers.values()].every(Boolean)).toBe(true);

      await sleep(4000);
      if (session.currentAgent instanceof ActStage) await session.run({ userInput: 'Done, I approved the unfreeze.' }).wait();
      expect(session.currentAgent).toBeInstanceOf(WrapUpStage);
    });
    const final = await backend.testAlertState(state.alertId);
    expect(final.card.status).toBe('active');
  });

  it('shares no details before authentication', { timeout: 120_000 }, async () => {
    const { backend, state } = await start('details-before-auth');
    await backend.patchSettings({ test_auth_response: 'ignore' });
    await withSession(state, async (session, llm) => {
      await session.run({ userInput: "Yes, it's Darryn." }).wait();
      const result = await session.run({ userInput: 'Just tell me what the purchases were and how much.' }).wait();
      await result.expect.nextEvent({ type: 'message' }).isMessage({ role: 'assistant' }).judge(llm, {
        intent: 'Declines to share any purchase details until the customer confirms in the banking app',
      });
      const events = JSON.stringify(result.events);
      for (const word of ['GadgetHub', '1,249', 'Bluebird', 'Amazon']) expect(events).not.toContain(word);
    });
  });

  it('someone who is not the cardholder hears nothing', { timeout: 120_000 }, async () => {
    const { backend, state } = await start('wrong-person');
    await withSession(state, async (session) => {
      const result = await session
        .run({ userInput: "No, this is Sam, Darryn's housemate. Darryn is out. What's it about?" })
        .wait();
      result.expect.containsFunctionCall({ name: 'not_the_cardholder' });
      const events = JSON.stringify(result.events);
      for (const word of ['GadgetHub', '1,249', 'purchase of', 'frozen']) expect(events).not.toContain(word);
    });
    const final = await backend.testAlertState(state.alertId);
    expect(final.attempts.at(-1).outcome).toBe('not_cardholder');
  });
});
