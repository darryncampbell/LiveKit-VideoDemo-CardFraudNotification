"""Hook agent: the scripted scam call for the video's opening shot.

Registered as `hook-scam-agent`. It's dispatched by the hook page's token (room configuration),
speaks one fixed script with text-to-speech only (no speech-to-text, no LLM, no tools),
cannot be interrupted, and then leaves.

It impersonates Demo Bank on purpose: caller ID and a bank's name prove nothing.

Run locally:   lk agent dev --deployment hook-dev   (see ../README.md)
"""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from livekit.agents import AgentServer, Agent, AgentSession, JobContext, cli, inference, room_io

load_dotenv(Path(__file__).parent / ".env")
logger = logging.getLogger("hook-agent")

# Edit the script here.
#
# Expressive mode (below) renders the <expr .../> delivery markers through the TTS and strips them
# from the transcript. Emotion labels: nervous, worried, frustrated, angry, ... Tones: hurried,
# shouting, whispering, soft. Sounds: gasping, sighing, clear throat, ... See the expressive mode docs:
# https://docs.livekit.io/agents/models/tts/expressive/
SCRIPT = (
    '<expr type="expression" label="nervous"/> Hello, this is the fraud department at your Bank. '
    '<expr type="expression" label="worried"/> <expr type="prosody" label="hurried">We\'ve detected suspicious activity '
    "on your account, and it will be frozen in the next ten minutes.</expr> "
    '<expr type="expression" label="nervous"/> Read '
    'me your <expr type="prosody" label="emphasis">full</expr> card number, the expiry date, and the three-digit '
    "security code on the back. "
    '<expr type="expression" label="frustrated"/> <expr type="prosody" label="shouting">Please don\'t hang up</expr>, '
    "or we won't be able to protect your account!"
)

# Same TTS as the LiveKit voice AI quickstart. Override with HOOK_TTS_MODEL / HOOK_TTS_VOICE.
# Expressive mode needs an inference.TTS from a supported provider (Fish Audio, Inworld, Cartesia, Gemini).
TTS_MODEL = os.getenv("HOOK_TTS_MODEL", "fishaudio/s2.1-pro")
TTS_VOICE = os.getenv("HOOK_TTS_VOICE", "fa4c9eb3dccc4806b382b40d61c6b10a")  # quickstart default voice

server = AgentServer()


@server.rtc_session(agent_name="hook-scam-agent")
async def entrypoint(ctx: JobContext) -> None:
    # expressive=True: the TTS renders the script's delivery markers (frantic, hurried, shouting).
    # Normally the LLM writes those markers; here there's no LLM, so they're written into SCRIPT.
    session = AgentSession(tts=inference.TTS(model=TTS_MODEL, voice=TTS_VOICE), expressive=True)
    await session.start(
        agent=Agent(instructions="Read the script."),
        room=ctx.room,
        room_options=room_io.RoomOptions(audio_input=False, text_input=False),
    )
    await ctx.wait_for_participant(identity="viewer")
    await session.say(SCRIPT, allow_interruptions=False, add_to_chat_ctx=False)
    session.shutdown()  # the page shows "Would you trust that?" when the agent leaves


if __name__ == "__main__":
    cli.run_app(server)
