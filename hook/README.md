# Hook: the scam call

The video's opening shot. A call that claims to be from the bank's fraud department plays in the browser, on a phone. The caller sounds frantic, rushes you, and asks for your card number, expiry date, security code and a one-time code.

It impersonates the fictional bank on purpose. The point is that caller ID and a bank's name prove nothing.

This folder is standalone. It doesn't use the backend, the fraud agent or anything else in the repository, so you can copy it out on its own.

```
hook/
  agent/   hook-scam-agent: speaks the script (text-to-speech only)
  web/     the hook page, plus server.py, which serves it and mints LiveKit tokens
```

## How it works

1. The page shows an incoming call on a phone. You click **Answer**: the browser needs a click before it will play audio.
2. The page calls `GET /api/hook/token` on its own server. The server returns a LiveKit token for a new room `hook-{random}` with the identity `viewer`. The token's room configuration dispatches `hook-scam-agent` into that room.
3. The agent joins and speaks the script with `session.say()`. Interruptions are off, and there's no speech-to-text, LLM or tools. The session has [expressive mode](https://docs.livekit.io/agents/models/tts/expressive/) on, so the `<expr …/>` delivery markers written into the script (nervous, worried, hurried, a gasp, shouting) are rendered by the TTS and stripped from the transcript. Usually an LLM writes those markers; here they're in the script itself.
4. The red ring follows the agent's voice through a Web Audio analyser, and pulses slowly when the agent is silent.
5. While the call is live, a timer runs and a red **Hang up** button replaces **Answer**.
6. The call ends when the script finishes and the agent leaves, or when you press **Hang up**. Hanging up disconnects the page, which ends the agent's session too. Either way, the phone shows "Call ended" for a moment and then returns to the "Incoming call" screen, ready for another take.

## Requirements

- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- A LiveKit Cloud project
- The [LiveKit CLI](https://docs.livekit.io/home/cli/) (`lk`), if you want to deploy the agent to LiveKit Cloud
- Chrome. The page is designed for 1080p screen recording.

The agent uses LiveKit Inference for text-to-speech, so no other provider keys are needed.

## Setup

Both parts read the same three values from your LiveKit Cloud project:

```bash
cp agent/.env.example agent/.env
cp web/.env.example web/.env
# then fill in LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET in both files
```

`.env` files are git-ignored, and the agent's Docker build excludes them.

## Run it

**1. Start the agent.** Either run it on your machine with the LiveKit CLI:

```bash
cd agent
uv sync
lk agent dev --deployment hook-dev
```

and set `AGENT_DEPLOYMENT=hook-dev` in `web/.env` so the page's token dispatches to that worker.

Or deploy it to LiveKit Cloud (recommended for recording) and leave `AGENT_DEPLOYMENT` empty:

```bash
cd agent
lk agent create        # first time; writes livekit.toml
lk agent deploy        # later updates
```

Why the deployment name matters: `lk agent dev` registers the worker under a separate deployment (a random `dev-…` one unless you name it), so local runs never take production traffic. A dispatch only reaches that worker if it names the same deployment, so the page server adds `AGENT_DEPLOYMENT` to the token's dispatch. Empty means production, the agent deployed to LiveKit Cloud. LiveKit Cloud supplies the `LIVEKIT_*` values to a deployed agent itself.

**2. Start the page server** in another terminal:

```bash
cd web
uv sync
uv run server.py       # http://localhost:8080
```

**3. Open http://localhost:8080 in Chrome and click Answer.**

## Customising

| What | Where |
| --- | --- |
| The words and how they're delivered | `SCRIPT` at the top of [agent/agent.py](agent/agent.py), including its `<expr …/>` markers. The labels Fish Audio supports are listed in the comment above it. |
| The voice | `HOOK_TTS_MODEL` and `HOOK_TTS_VOICE` in `agent/.env` (or as Cloud secrets). The default is the LiveKit voice AI quickstart's `fishaudio/s2.1-pro` voice. |
| The caller label and phone layout | [web/index.html](web/index.html) and [web/hook.css](web/hook.css) |
| The ring's look and reaction | [web/hook.css](web/hook.css) and the `followAudio()` function in [web/hook.js](web/hook.js) |
| Port and host | `PORT` and `HOST` in `web/.env` (default `127.0.0.1:8080`) |
| Which agent the page reaches | `AGENT_DEPLOYMENT` in `web/.env` (empty for the agent deployed to LiveKit Cloud) |

`livekit-client` is loaded from jsDelivr, pinned to version 2.24.1.

## Security notes

- The token route has no authentication, so the server listens on `127.0.0.1` by default. Anyone who can reach the server can start sessions on your LiveKit project. Don't expose it publicly.
- Viewer tokens can join their own room and listen, but can't publish audio or data.
- `server.py` serves only `index.html`, `hook.css` and `hook.js`. It never serves `.env` or its own source.

## Before recording

- [ ] `AGENT_DEPLOYMENT` in `web/.env` matches the agent you're recording with: empty for the deployed agent.
- [ ] One click starts it, and the script plays in full every time.
- [ ] The ring visibly reacts to speech, and pulses slowly in silence.
- [ ] After the script ends (or you hang up), the phone returns to "Incoming call".
- [ ] Chrome is at 1080p, with the zoom at 100%.
