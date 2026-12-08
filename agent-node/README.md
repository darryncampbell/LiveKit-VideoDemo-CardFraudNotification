# Fraud alert agent: Node.js

A port of the Python agent in [`../agent`](../agent) to the LiveKit Agents Node.js SDK (`@livekit/agents` 1.11). It behaves the same way: the same five stages, prompts, guardrail, backend calls, answering machine detection, warm transfer and simulation grading. It registers as **`fraud-alert-agent-node`**, so it can run in the same LiveKit Cloud project as the Python agent (`fraud-alert-agent`).

| Python (`agent/`) | Node.js (`agent-node/src/`) |
| --- | --- |
| `agent.py` | `agent.ts` (stages, dialling, simulation grading) and `main.ts` (worker entry point) |
| `prompts.py` | `prompts.ts` |
| `guardrail.py` | `guardrail.ts` |
| `backend_client.py` | `backend_client.ts` |
| `tests/test_*.py` (pytest) | `tests/*.test.ts` (Vitest) |
| `simulations/*.yaml` | the same files, shared |

## Setup

Node 24 or later and pnpm 10. Node runs the TypeScript directly (type stripping), so there's no build step.

```bash
cd agent-node
pnpm install
cp .env.example .env.local   # the same values as agent/.env
```

## Run

```bash
pnpm dev                     # lk agent dev
pnpm typecheck
pnpm test                    # unit and guardrail tests
TEST_BACKEND_URL=http://localhost:8000 pnpm test   # also the conversation tests (needs the backend)
```

Simulations use the same scenario files as the Python agent. Run them with the backend running, from `agent-node/`:

```bash
lk agent simulate text src/main.ts --scenarios ../agent/simulations/flows.yaml --concurrency 1
lk agent simulate text src/main.ts --scenarios ../agent/simulations/conversation.yaml --concurrency 1
```

`--concurrency 1` is required, and the runs reset the demo database: press **Reset demo** afterwards.

To have the dashboard dispatch this agent instead of the Python one, set `FRAUD_AGENT_NAME=fraud-alert-agent-node` in `backend/.env` and restart the backend.

## Differences from the Python agent

The SDKs differ in a few places. Behaviour is the same unless noted.

- **Tools** are passed to each stage's constructor as `llm.tool({ description, parameters: zod, execute })`, not decorated methods. A handoff is returned as `llm.handoff({ agent })`.
- **Answering machine detection.** Both agents use the same multi-turn AMD API (Python livekit-agents 1.9.1, Node 1.11) in classify-only mode (`gate_replies=False` / `gateReplies: false`), so the agent's own code decides what happens: talk, leave the voicemail or hang up. The only difference is units: Node reports `speechDuration` in milliseconds, Python in seconds.
- **The SIP call** is placed with `SipClient` from `livekit-server-sdk`, using the worker's LiveKit credentials, because Node's JobContext has no `api` client.
- **The reply after a tool call.** Python's SDK refreshes the context for this reply: it adds what was said while the tool ran and puts back the stage's own instructions, dropping the extra `generate_reply` instructions that triggered the tool. Node 1.11 reuses the snapshot from the start of the turn. `toolReplyContext()`, called from `Stage.llmNode`, does what Python does. Without it, the reply after `send_app_confirmation` still saw "Send the confirmation now".
- **Small things that change what the LLM sees**, aligned so both agents send the same:
  - `strictToolSchema: true`: Python's `inference.LLM` always uses it, and Node defaults to false.
  - Tools listed in name order, the order Python lists them in.
  - `get_flagged_purchases` returns an object. Node's SDK JSON-encodes tool results itself, so returning a string would double-encode it.
  - The app reminders pass `toolChoice: 'auto'`, because a loop started inside a tool would otherwise inherit `'none'`.
  - `onEnter` waits for the mandatory script to finish playing (`waitForPlayout()`), as Python's `await session.say()` does.
- **Simulation grading** keeps the scenario's alert in `proc.userData`, as the Python agent does, and the checks are in `gradeFinalState()` so they can be unit tested.
