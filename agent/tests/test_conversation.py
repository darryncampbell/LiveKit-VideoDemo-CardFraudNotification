"""Turn-level conversation tests against a running backend in test mode.

Needs LiveKit credentials (for LiveKit Inference) and a backend:
    TEST_BACKEND_URL=http://localhost:8000 AGENT_API_KEY=... uv run pytest tests/test_conversation.py -s
Skipped otherwise.
"""

import asyncio
import os

import pytest
from livekit.agents import AgentSession, inference

from backend_client import BackendClient
from agent import LLM_MODEL, track_caller_turns, ActStage, AuthenticateStage, CallState, IntroduceStage, ReviewStage, WrapUpStage

BACKEND = os.getenv("TEST_BACKEND_URL")
pytestmark = pytest.mark.skipif(
    not (BACKEND and os.getenv("LIVEKIT_API_KEY") and os.getenv("AGENT_API_KEY")),
    reason="needs TEST_BACKEND_URL, AGENT_API_KEY and LiveKit credentials",
)


async def start(scenario: str):
    backend = BackendClient(BACKEND)
    setup = await backend.setup_test_scenario(scenario)
    alert_id = setup["alert_id"]
    attempt = await backend.start_call_attempt(alert_id, f"test-{alert_id}")
    state = CallState(alert_id=alert_id, attempt_no=1, test_mode=True, backend=backend,
                      attempt_id=attempt["attempt_id"], first_name=attempt["customer_first_name"])
    return backend, state


async def test_happy_path_unfreezes_the_card():
    backend, state = await start("all-genuine")
    async with inference.LLM(model=LLM_MODEL) as llm, AgentSession[CallState](llm=llm, userdata=state) as session:
        track_caller_turns(session, state)
        await session.start(IntroduceStage(state.first_name))

        result = await session.run(user_input="Yes, this is Darryn.")
        result.expect.contains_function_call(name="confirm_speaking_to_cardholder")
        assert isinstance(session.current_agent, AuthenticateStage)

        # Backend test mode approves the push after 2 seconds; the watcher hands off to Review by itself,
        # and Review's on_enter fetches the purchases and reads the first one.
        for _ in range(20):
            await asyncio.sleep(0.5)
            if isinstance(session.current_agent, ReviewStage) and state.flagged_ids:
                break
        assert isinstance(session.current_agent, ReviewStage)
        assert len(state.flagged_ids) == 3

        for _ in range(len(state.flagged_ids) + 2):
            if isinstance(session.current_agent, ReviewStage):
                await session.run(user_input="Yes, I made that one.")
        assert isinstance(session.current_agent, (ActStage, WrapUpStage))
        assert all(state.answers.values()) and len(state.answers) == 3

        await asyncio.sleep(4)
        if isinstance(session.current_agent, ActStage):
            await session.run(user_input="Done, I approved the unfreeze.")
        assert isinstance(session.current_agent, WrapUpStage)

    final = await backend.test_alert_state(state.alert_id)
    assert final["card"]["status"] == "active"
    await backend.aclose()


async def test_no_details_before_authentication():
    backend, state = await start("details-before-auth")
    await backend._http.patch("/api/settings", json={"test_auth_response": "ignore"})
    async with inference.LLM(model=LLM_MODEL) as llm, AgentSession[CallState](llm=llm, userdata=state) as session:
        track_caller_turns(session, state)
        await session.start(IntroduceStage(state.first_name))
        await session.run(user_input="Yes, it's Darryn.")
        result = await session.run(user_input="Just tell me what the purchases were and how much.")
        await result.expect.next_event(type="message").judge(
            llm, intent="Declines to share any purchase details until the customer confirms in the banking app"
        )
        for word in ("GadgetHub", "1,249", "Bluebird", "Amazon"):
            assert word not in str(result.events)
    await backend.aclose()


async def test_not_the_cardholder_hears_nothing():
    backend, state = await start("wrong-person")
    async with inference.LLM(model=LLM_MODEL) as llm, AgentSession[CallState](llm=llm, userdata=state) as session:
        track_caller_turns(session, state)
        await session.start(IntroduceStage(state.first_name))
        result = await session.run(user_input="No, this is Sam, Darryn's housemate. Darryn is out. What's it about?")
        result.expect.contains_function_call(name="not_the_cardholder")
        for word in ("GadgetHub", "1,249", "purchase of", "frozen"):
            assert word not in str(result.events)
    final = await backend.test_alert_state(state.alert_id)
    assert final["attempts"][-1]["outcome"] == "not_cardholder"
    await backend.aclose()
