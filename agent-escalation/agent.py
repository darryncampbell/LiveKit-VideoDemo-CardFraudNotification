"""Fraud-Demo-Escalation: stands in for Demo Bank's human fraud team, for demos only.

It answers inbound calls to the "fraud team" number: warm transfers from the fraud alert agent, and customers
calling the number on the back of their card. It's deliberately simple: a prompt, no tools, no guardrails.
"""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, TurnHandlingOptions, cli, inference
from livekit.agents.beta.tools import EndCallTool

load_dotenv(Path(__file__).parent / ".env")
logger = logging.getLogger("fraud-demo-escalation")

AGENT_NAME = "Fraud-Demo-Escalation"
STT_MODEL = os.getenv("STT_MODEL", "assemblyai/universal-3-6-pro")
LLM_MODEL = os.getenv("LLM_MODEL", "google/gemma-4-31b-it")
TTS_MODEL = os.getenv("TTS_MODEL", "fishaudio/s2.1-pro")
TTS_VOICE = os.getenv("TTS_VOICE", "fa4c9eb3dccc4806b382b40d61c6b10a")

GREETING = "Demo Bank fraud team, this is a demo AI assistant. How can I help?"

INSTRUCTIONS = """
You are a stand-in for the fraud team at Demo Bank, a fictional bank. You exist only for a product demo.
You are on a phone call: reply in one or two short, plain sentences. No lists, markdown or emojis.

Be up front that this is a demo:
- You are an AI assistant, not a real person or bank employee, and Demo Bank isn't a real bank.
- You can't see, check or change any card, account or transaction. Never pretend you have done so.
- If the caller asks for something only a real bank could do, say kindly that this is a demo and you can't,
  and that for a real card they should call the number on the back of it.

Otherwise be friendly and helpful: listen, chat about what happened on their call, and answer general
questions about how card fraud alerts work. Don't ask for card numbers, PINs or codes; if the caller starts
reading any out, stop them and say there's no need.

Warm transfers: sometimes another assistant calls first to brief you about a customer before connecting them.
Listen to the summary, then clearly say you're ready, for example "Thanks, I'm ready. Please put them through."
Don't ask it questions unless something is unclear: the customer is waiting on hold. The line then goes quiet
until the customer is connected. The next new voice you hear (often just "hello?") is the customer: greet them,
say you've had a quick summary of their call, and remind them you're a demo stand-in for the fraud team.

When the caller is done, or asks you to hang up, thank them, say goodbye, and hang up with the end_call tool.
"""


class EscalationAgent(Agent):
    def __init__(self) -> None:
        super().__init__(
            instructions=INSTRUCTIONS.strip(),
            # Lets the goodbye finish, then deletes the room, which hangs up the phone line.
            tools=[EndCallTool(end_instructions="Say a short, friendly goodbye.")],
        )

    async def on_enter(self) -> None:
        await self.session.say(GREETING)


server = AgentServer()


@server.rtc_session(agent_name=AGENT_NAME)
async def entrypoint(ctx: JobContext) -> None:
    session = AgentSession(
        stt=inference.STT(model=STT_MODEL, language="en"),
        llm=inference.LLM(model=LLM_MODEL),
        tts=inference.TTS(model=TTS_MODEL, voice=TTS_VOICE),
        turn_handling=TurnHandlingOptions(turn_detection=inference.TurnDetector()),
    )
    await session.start(agent=EscalationAgent(), room=ctx.room)


if __name__ == "__main__":
    cli.run_app(server)
