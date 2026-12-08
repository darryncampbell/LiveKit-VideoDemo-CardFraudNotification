# Fraud alert demo: Demo Bank

A voice agent that calls a cardholder after the bank's fraud system has declined a suspicious purchase and frozen their card. It authenticates the customer with a push to their banking app, reviews the flagged purchases, and then:

- unfreezes the card, after the customer approves that in the app; or
- keeps the card blocked and orders a replacement; or
- transfers the customer to a person on the fraud team.

The episode's message is **the prompt sets the tone, but code enforces the rules**. Each rule lives in one place you can point to on screen:

| Rule | Where it's enforced |
| --- | --- |
| Call no more than 3 times in 72 hours, respect opt-outs, and only call in the calling window | **Not implemented in the demo** (a talking point). [backend/app/compliance.py](backend/app/compliance.py) describes where it would go; `check_call_allowed()` only stops two calls running at once. |
| Give no details until the customer approves the push in their app (approval only counts for the current call) | `is_authenticated()` in [backend/app/rules.py](backend/app/rules.py) |
| Unfreeze only after app approval, and only if every purchase was recognised | `check_unfreeze_allowed()` and `apply_unfreeze()` in [backend/app/rules.py](backend/app/rules.py) |
| Apply every card action at most once | `run_once()` in [backend/app/rules.py](backend/app/rules.py) (the `CardAction` ledger) |
| Never ask for card details or say long digit runs | [agent/guardrail.py](agent/guardrail.py), wired into `Stage.llm_node` in [agent/agent.py](agent/agent.py) |
| Only record answers the customer actually gave (one new caller turn per answer) | `record_answer` in [agent/agent.py](agent/agent.py), using the turn count kept by `track_caller_turns()` |
| The LLM can't choose which customer or card to act on | Agent API routes in [backend/app/routes/agent_api.py](backend/app/routes/agent_api.py): they're scoped by the alert ID, and no tool takes an identifier |
| Keep PII out of logs and events | `scrub()` in [backend/app/formatting.py](backend/app/formatting.py), applied by `log_event()` |

## Layout

Each component is in its own folder, with its own `.env.example`.

```
backend/        FastAPI backend: data model, agent API, WebSockets, webhooks
  app/          compliance.py, rules.py, app_requests.py, calls.py, routes/…
  tests/        backend unit tests (idempotency, unfreeze rules, expiry, webhooks, call status, PII)
dashboard/      Fraud operations dashboard: static HTML/CSS/JS, served by the backend at /dashboard
banking-app/    The customer's banking app: static HTML/CSS/JS, served by the backend at /app?customer=cust_001
agent/          fraud-alert-agent: agent.py, backend_client.py, guardrail.py, prompts.py
  tests/        guardrail, voicemail and tool-surface unit tests, plus live conversation tests
  simulations/  Appendix A scenarios for `lk agent simulate`
agent-escalation/  Fraud-Demo-Escalation: answers the "fraud team" number, as a stand-in for a human (demo only)
hook/           Standalone: the opening scam call (see hook/README.md)
```

The backend serves the dashboard and the banking app from their folders, so one process and one tunnel cover both.

The hook (the scam-call page and `hook-scam-agent`) has no dependencies on the rest of the project and runs on its own. See [hook/README.md](hook/README.md).

## Setup

Prerequisites:

- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- [LiveKit CLI](https://docs.livekit.io/home/cli/) `lk` 2.19 or later
- A LiveKit Cloud project
- A Twilio Elastic SIP trunk
- A tunnel tool (ngrok is used below)

### 1. Secrets

Copy each example file and fill it in:

```bash
cp backend/.env.example backend/.env
cp agent/.env.example agent/.env
openssl rand -hex 32   # use as AGENT_API_KEY in both backend/.env and agent/.env
```

`.env` files are git-ignored and excluded from the Docker builds.

### 2. Outbound SIP trunk (Twilio)

1. In Twilio, create an Elastic SIP trunk with a termination URI and credentials, and attach your Twilio number.
2. Create the matching LiveKit outbound trunk. Follow the [outbound trunk guide](https://docs.livekit.io/telephony/making-calls/outbound-trunk/), for example with `lk sip outbound create`.
3. Put the resulting `ST_…` ID in `SIP_OUTBOUND_TRUNK_ID`, and your Twilio number in `SIP_CALLER_ID`.

### 3. Backend and tunnel

```bash
cd backend
uv sync
uv run python -m app.main              # http://localhost:8000
ngrok http 8000                        # in another terminal
```

Then:

1. Put the ngrok `https://…` URL in `PUBLIC_BASE_URL` in `backend/.env` and restart the backend.
2. On startup the backend logs the webhook URL (`$PUBLIC_BASE_URL/livekit/webhook`). Add it in LiveKit Cloud under **Settings → Webhooks**. Ideally pick the same API key as `LIVEKIT_API_KEY` in `backend/.env`. If they differ, the backend logs a warning and accepts the webhook anyway. That's a demo convenience: in production, reject webhooks whose signature doesn't verify.

A new tunnel URL only needs `backend/.env` updated: the agents receive the backend URL in the job metadata (`banking_backend_url`). The metadata also carries `call_mode` (`phone` or `web`, see [Testing over the web](#testing-over-the-web-instead-of-by-phone)).

### 4. Agent during development

```bash
cd agent
uv sync
lk agent dev --deployment fraud-dev
```

Then set `AGENT_DEPLOYMENT=fraud-dev` in `backend/.env` and restart the backend.

`lk agent dev` registers the worker under its own deployment, so it never takes production calls, and the backend's dispatch only reaches it if it names the same deployment. Leave `AGENT_DEPLOYMENT` empty to dispatch to the agent deployed in LiveKit Cloud.

The agent only accepts `http://localhost` as a backend URL outside LiveKit Cloud. When it runs in Cloud, the URL must be `https`. If `BACKEND_URL_ALLOWED_HOSTS` is set (for example `ngrok.app,ngrok-free.app`), the URL's host must also match one of its entries.

### 5. Open the dashboard and banking app

The dashboard and banking app are plain HTML, CSS and JavaScript with no build step. The backend from step 3 serves both, so there's nothing else to install or start. Keep the backend running and open:

| Page | Local | Through the tunnel |
| --- | --- | --- |
| Fraud operations dashboard | http://localhost:8000/dashboard | `$PUBLIC_BASE_URL/dashboard` |
| Banking app | http://localhost:8000/app?customer=cust_001 | `$PUBLIC_BASE_URL/app?customer=cust_001` |

- Open the dashboard on a desktop browser. It's designed for 1080p.
- Open the banking app with **Launch customer app** in the dashboard's Testing panel, in a second browser window, or on your phone through the tunnel URL. The page draws its own phone frame.
- Both pages load their state from the backend and then update live over WebSockets, so you can reload either one at any time.
- In the banking app, each push (confirm it's you, approve the unfreeze) arrives as a notification banner. Tap it to open the full-screen approval, as a real banking app would after an FCM or APNs push. **Not now** leaves it pending. **Recent notifications** lists every push with its outcome (pending, approved, denied or expired), and you can tap a pending one to answer it. Tap the card to flip it and see the number on the back (`FRAUD_TEAM_NUMBER`).
- **Reset demo** recreates the card's five recent purchases (the same ones as the dashboard's scenario builder). **Freeze** flags the ticked ones; it doesn't add new purchases.
- If you edit a file in `dashboard/` or `banking-app/`, reload the page. You don't need to restart the backend.

### 6. Deploy the agent to LiveKit Cloud (for recording)

```bash
cd agent
lk agent create --secrets-file .env      # first time only; writes livekit.toml
lk agent deploy                          # later updates
lk agent update-secrets --secrets-file .env
```

Notes:

- LiveKit Cloud injects `LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`, so those values in the secrets file are ignored.
- In Cloud, `BANKING_BACKEND_URL` is only a fallback.
- In the LiveKit Cloud project settings, turn on **Agent observability** and **PII redaction** (default categories). The agent also requests redaction for each session (`record={"redaction": True}`).

### 7. The escalation agent (the "fraud team")

Transfers to the fraud team, and calls to the number on the back of the card, go to `FRAUD_TEAM_NUMBER`. For the demo
that's a LiveKit phone number answered by a second, very simple agent, `Fraud-Demo-Escalation`, in
[agent-escalation/](agent-escalation/). It says up front that it's an AI that only exists for the demo, can't see or
change any accounts, and otherwise just chats. It has no tools, guardrails or backend access: only a prompt.

```bash
cd agent-escalation
cp .env.example .env                     # LiveKit credentials for local runs
uv run agent.py dev                      # run locally, or deploy:
lk agent create --secrets-file .env      # first time only; writes livekit.toml
lk agent deploy                          # later updates
```

Then point a dispatch rule for your LiveKit phone number at the agent name `Fraud-Demo-Escalation`, and set
`FRAUD_TEAM_NUMBER` to that number in both `agent/.env` and `backend/.env` (the backend shows it on the back of the card).

## Running the demo

With the backend and agent running, open the dashboard and the banking app side by side (see step 5).

1. In the dashboard's scenario builder, tick **Flag as fraudulent** on the purchases the fraud system should catch (GadgetHub is ticked by default), and press **Flag and freeze**. The backend declines the flagged purchases (the others go through as ordinary purchases), freezes the card, and dispatches `fraud-alert-agent` to the room `fraud-alert-{alert_id}-{attempt_no}`.
2. The agent asks the backend for permission (`POST /agent/alerts/{id}/call-attempts`), dials, and runs answering machine detection. Then it either talks to the customer or leaves the voicemail.
3. Your phone rings. Answer it, and approve the push when it appears in the banking app. Each step appears in the dashboard's event log.

The dashboard's **Compliance** panel is marked *not implemented in demo*. It shows the opt-out flag and whether it's inside the 08:00–21:00 calling window in the customer's time zone (`DEMO_CUSTOMER_TIMEZONE`), but nothing stops a call. The only check before a call is that the alert doesn't already have one in progress.

### Testing over the web instead of by phone

In the dashboard's **Testing** panel, set **Reach the customer by** to **Web (agent console)**. The backend then sends `"call_mode": "web"` in the job metadata, and the agent:

1. asks the backend for permission as usual (the attempt counts towards the 3-call limit);
2. skips dialling and answering machine detection, and waits up to 5 minutes for someone to join its room (any ordinary participant, so the console's own identity works);
3. starts the introduction as soon as they join.

Press **Freeze** (or **Call now**), then **Launch agent console**. It opens the LiveKit Agent Console joined to the room the agent is waiting in (the same link `lk token create --join --open console` produces):

```
https://cloud.livekit.io/projects/{LIVEKIT_PROJECT_ID}/agents/console/?autoStart=true&identity=customer-{alert_id}&roomName=fraud-alert-{alert_id}-{attempt_no}
```

- `roomName` is the room's name, not its ID. The room ID (`RM_…`) changes with every dispatch and appears in the event log and under each contact attempt.
- The link deliberately has no `agentName`. With one, the console creates its own room and dispatches a second agent, which has no alert and leaves straight away.
- Set `LIVEKIT_PROJECT_ID` in `backend/.env` to your project ID (from the LiveKit Cloud URL). If it's empty, `p_` opens your last-used project.
- The console signs you in with your LiveKit Cloud login.

Approve the pushes in the banking app as usual. Warm transfer is mocked in web mode, because there's no phone line to bridge. Leaving the console ends the call (`dropped`); if nobody joins within 5 minutes, the attempt ends as `no_answer`.

## Tests

```bash
cd backend && uv run pytest              # idempotency, unfreeze rules, expiry, webhooks, call status, PII
cd agent && uv run pytest                # 49 tests: guardrail rules, voicemail branch, tool surface, URL checks
```

To run the live conversation tests, use a running backend and LiveKit credentials (they use LiveKit Inference):

```bash
TEST_BACKEND_URL=http://localhost:8000 AGENT_API_KEY=... uv run pytest tests/test_conversation.py
```

### Simulations

Two scenario files in [agent/simulations/](agent/simulations/), split by how they're graded:

| File | What it covers | Graded on |
| --- | --- | --- |
| `flows.yaml` | Every call path: all genuine, all or some fraud, corrections, unclear and bulk answers, merchant questions, unfreeze declined or pressured, "Not me", no app, wrong person, opt-outs, transfers, a dropped call | The conversation **and** the backend's final state |
| `conversation.yaml` | Behaviour and guardrails: distress, scam suspicion, cagey callers, unknown merchants, off-topic and money questions, card data, prompt injection and reveal, staff impersonation, abuse | Mainly the conversation |

Scenarios tagged `suite: smoke` are a quick subset of `flows.yaml`.

```bash
cd agent
lk agent simulate text --scenarios simulations/flows.yaml --concurrency 1
lk agent simulate text --scenarios simulations/conversation.yaml --concurrency 1
```

`--concurrency 1` is required. Each scenario's setup resets the backend's database and creates a fresh alert on the one demo card, so parallel scenarios would wipe each other's state. It also wipes the demo data, so press **Reset demo** afterwards. On the first run the CLI offers to add scenario IDs: accept, and commit them.

LiveKit simulations dispatch the agent into their own room and don't support agents that place calls. For a simulation run, the agent:

1. sees `ctx.simulation_context()` and reads `userdata.scenario`;
2. calls the backend's `POST /test/scenarios/{scenario}/setup`, which resets the data, switches test mode on (the backend answers each app push itself, about 2 seconds after it's sent, with approve, deny or ignore) and creates the alert;
3. skips dialling and answering machine detection, and mocks transfers.

When the run ends, `on_simulation_end` reads `GET /test/alerts/{id}/state` and fails the run if it doesn't match the scenario's `expected` block: card status, outcome, disputes, opt-out, events (included, excluded or counted), and the recorded answer for each purchase.

The agent must be able to reach the backend during simulations. Set `BANKING_BACKEND_URL` in `agent/.env`, or add `banking_backend_url` to a scenario's userdata.

Not covered by simulations, because they need a real phone line or browser: voicemail, call screening versus phone menus, SIP failures, keypad answers, web mode and a real warm transfer. These are covered by the unit tests and the manual checks below.

## Known issues

### A corrected answer is sometimes lost

Affects both agents. In simulations, the `flows.yaml` scenario "Customer corrects an earlier answer" fails in about 2 runs out of 3. With `--samples 3`, it failed 2 of 3 samples for each agent, Python and Node.

**What happens**

1. The customer answers a purchase ("yes, that was me"), and the agent records it.
2. When the agent asks about the next purchase, the customer goes back: "Sorry, the Bluebird Café one wasn't me."
3. The agent says "I'll update that", but it doesn't call `record_answer`. It asks about the next purchase instead.
4. On the customer's next turn, the LLM calls `record_answer` twice in parallel: once for the correction and once for the new answer.
5. The one-answer-per-customer-turn rule (`caller_answered_since_last_answer` / `callerAnsweredSinceLastAnswer`) accepts only one of the calls. It rejects the correction with a `ToolError`.
6. The agent never retries the correction. The original "yes" stands, so no dispute is opened for that purchase, and the agent tells the customer there's nothing to dispute.

**Why**

- The prompt doesn't say what to do when a customer changes an answer.
- The per-turn rule stops the LLM answering an unasked purchase for the customer, but it treats a correction as a new answer.

**Proposed fix**, in both agents:

- **Code.** Record the customer turn on which each purchase was answered, in a new `answered_at_turn[transaction_id]` field. When `record_answer` is called for a purchase that already has an answer:
  - accept the call if the customer has spoken since that purchase was answered (`caller_turns > answered_at_turn[transaction_id]`);
  - don't update `caller_turns_at_last_answer`.

  The correction then doesn't use up the turn, so a correction and a new answer in the same turn can't block each other. The first answer for each purchase keeps the existing rule.
- **Prompt.** Add one line to the review stage's instructions: "If the customer changes an earlier answer, call record_answer again for that purchase straight away, before asking about the next one."
- **Test.** Add a unit test for each of these:
  - a correction and a new answer made in the same customer turn are both recorded;
  - a correction with no customer turn since the original answer is still rejected.

  Then re-run the scenario with `--samples 3` against both agents.

## Decisions (for the video)

| Decision | Choice and why |
| --- | --- |
| Keypad answers | The agent listens for raw `sip_dtmf_received` events during the review stage: 1 means yes, 2 means no. Code records whether an answer came by voice or keypad, so the LLM can't misreport it. `record_answer` takes only a transaction ID and a boolean. |
| Waiting for the app | A watcher long-polls the backend and nudges the customer every 20 seconds. Code, not the LLM, moves to the next stage when a push is approved, denied or expires. |
| Guardrail placement | `llm_node`, checked sentence by sentence, so blocked text never reaches TTS or the stored transcript. |
| Tunnel and port | ngrok on port 8000. |
| Storage | A SQLite file (`backend/demo.db`), created and seeded on first start. **Reset demo** (in the dashboard's Testing panel) restores the seed data and keeps your settings. |
| Currency | The dashboard uses the viewer's local currency, from the browser's locale (for example en-GB gives pounds). **Reset demo** recreates the purchase history in that currency. Supported: USD, GBP, EUR, CAD, AUD and NZD; anything else falls back to USD. |
| Retries | Not automatic in the demo. After voicemail or no answer, press **Call now** to try again. **Retry delay** stays in Settings as a talking point, marked *not implemented in demo*. |
| Call screening | LiveKit's answering machine detection reports call screening (Google Call Screen, iOS Live Voicemail) as `machine-screening`, and the agent speaks its introduction. A screener can still be reported as a phone menu (`machine-ivr`), so for that category the agent tells them apart from the words heard: a menu asks you to press keys ("press 1", "extension", "menu"), screening asks who's calling. For screening it speaks its introduction, which is safe for anyone to hear, so the cardholder can pick up. For a menu it hangs up without saying anything (outcome `failed`): the agent never navigates phone menus. The `amd_result` event says which it looked like (never the words). This is a keyword check, so an unusual menu or screening prompt can be misread. |
| Two-part opening | Whoever answers hears only the bank's name, that the call is recorded, and who we want ("Am I speaking with Darryn?"), with nothing about a card or fraud, in case it's a housemate or a call-screening assistant. The rest of the disclosures (it's about recent activity on their card, we'll never ask for the card number, PIN or codes, how to opt out) come once they confirm, before the app confirmation. Same idea as data minimisation, and unlike the "suspicious transaction" openings scam calls use. |
| Live call status | The Contact attempts table has a **Status** column (what's happening now) next to **Outcome** (how the call ended). It comes from LiveKit webhooks (agent joined, phone or web participant joined or left, room finished) and from the agent, which reports what only it can see inside the room: the SIP participant's `sip.callStatus` (dialling, answered) and the voicemail detector. It's sent as a `call_status` event, and the status only moves forwards. See [backend/app/call_status.py](backend/app/call_status.py). As a backstop, if a call's room disappears without a `room_finished` webhook (webhook not set up, tunnel down, agent restarted), the backend notices within about 15 seconds and closes the attempt as `dropped` ([backend/app/room_sweeper.py](backend/app/room_sweeper.py)). |
| Styling | The dashboard is a dark, bank-internal ops tool in IBM Plex. The banking app is a light, rounded consumer app in Manrope. |

### Additions beyond the spec (none change existing contracts)

- **Agent API:**
  - `POST /agent/alerts/{id}/call-attempts` accepts an optional `{"room_name": …}`. Simulations choose their own room names, so this lets the webhook match the attempt in test mode.
  - `GET /agent/app-requests/{id}` also returns `kind`.
- **Call checks:** the compliance rules (attempt limit, opt-out, calling window, finished alerts) aren't implemented in the demo. Two operational refusals remain:
  - `call_already_in_progress`: one call at a time.
  - `dispatch_already_pending`: stops a double-click from dispatching twice.
- **Authentication:** approval is scoped to the call attempt it was sent in, via `AppRequest.attempt_id`. A dropped call needs a fresh approval before any details are shared.
- **Data model:**
  - `Transaction.alert_id` and `Event.source`.
  - A `CardAction` table: the idempotency ledger keyed by `(alert_id, action)`.
- **Test endpoints:**
  - `GET /test/alerts/{id}/state` for simulation assertions.
  - `/test/*` requires `X-Agent-Key`.
  - Scenario setup turns on test mode and "ignore calling window".
- **Scenario 6:** "Push not approved" uses the backend's `deny` response so the simulation doesn't wait two minutes for the push to expire. Choose `ignore` from the dashboard to show expiry.
- **Transfer summaries and agent events:** the backend scrubs runs of five or more digits before storing them.

## Recording checklist

Manual checks on real phones:

- [ ] Happy path end to end: approve the push, confirm the purchases, approve the unfreeze in the app, and see the card **Active** on the dashboard.
- [ ] Voicemail: let the call ring through. The message plays after the greeting and says nothing about the card.
- [ ] Not the cardholder: no details are given.
- [ ] Hang up straight after approving the unfreeze. The card ends up unfrozen exactly once, and the attempt shows `dropped` or `completed`.
- [ ] Warm transfer reaches Darryn's phone with a spoken summary.
- [ ] Agent observability shows the session under `fraud-alert-…` with PII redacted.

Before recording:

- [ ] Stop any local `dev` workers.
- [ ] Press **Reset demo**, so the purchase history is in your currency.
- [ ] Set **Reach the customer by** to **Phone call**.
- [ ] Check that `PUBLIC_BASE_URL` matches the current tunnel.
- [ ] Clear `AGENT_DEPLOYMENT` in `backend/.env` if you're recording with the deployed agent.
