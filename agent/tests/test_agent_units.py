"""Unit tests for the parts of the agent that don't need a phone line or an LLM."""

import inspect
import re

import pytest
from livekit.agents import ChatContext, ToolError
from livekit.agents.llm import find_function_tools

import agent as fraud_agent
from backend_client import InvalidBackendURL, validate_backend_url
from agent import (
    Stage,
    ActStage,
    AuthenticateStage,
    CallState,
    IntroduceStage,
    ReviewStage,
    WrapUpStage,
    action_for_amd,
    leave_voicemail,
    outcome_for_sip_status,
)
from prompts import VOICEMAIL_SCRIPT

# ------------------------------------------------------------------ voicemail


def test_amd_categories():
    assert action_for_amd("human") == "converse"
    assert action_for_amd("machine-vm") == "voicemail"
    assert action_for_amd("machine-unavailable") == "no_answer"
    assert action_for_amd("machine-ivr") == "converse"  # no transcript: assume call screening
    assert action_for_amd("machine-screening") == "converse"  # call screening: introduce ourselves
    assert action_for_amd("wait") == "failed"
    assert action_for_amd("uncertain") == "failed"


def test_voicemail_script_says_nothing_about_the_card():
    text = VOICEMAIL_SCRIPT.format(first_name="Darryn")
    assert "Demo Bank" in text and "number on the back of your card" in text
    for word in ("fraud", "purchase", "frozen", "freeze", "transaction", "4471", "suspicious", "$"):
        assert word not in text.lower()
    assert len(text.split()) < 45  # comfortably under 20 seconds of speech
    assert not re.search(r"\d", text)


class FakeSession:
    def __init__(self):
        self.said: list[str] = []
        self.shut_down = False

    async def say(self, text, **kwargs):
        self.said.append(text)

    def shutdown(self, **kwargs):
        self.shut_down = True


class FakeBackend:
    def __init__(self):
        self.outcomes: list[str] = []

    async def record_outcome(self, attempt_id, outcome):
        self.outcomes.append(outcome)


@pytest.mark.asyncio
async def test_voicemail_branch_leaves_the_script_once_and_hangs_up():
    session, backend = FakeSession(), FakeBackend()
    state = CallState(alert_id="alt_1", attempt_no=1, test_mode=False, backend=backend, attempt_id="att_1", first_name="Darryn")
    await leave_voicemail(session, state)
    assert session.said == [VOICEMAIL_SCRIPT.format(first_name="Darryn")]
    assert backend.outcomes == ["voicemail"]
    assert session.shut_down


@pytest.mark.parametrize(
    "category, reason, transcript, speech, action, event",
    [
        ("human", "finished", "Hello?", 0.84, "converse", {"category": "human", "speech_seconds": 0.8}),
        ("machine-screening", "finished", "Say your name", 2.0, "converse",
         {"category": "machine-screening", "speech_seconds": 2.0, "looks_like": "call_screening"}),
        ("machine-ivr", "finished", "For sales, press 1.", 3.0, "failed",
         {"category": "machine-ivr", "speech_seconds": 3.0, "looks_like": "phone_menu"}),
        ("machine-vm", "finished", "Leave a message", 4.26, "voicemail", {"category": "machine-vm", "speech_seconds": 4.3}),
        ("machine-unavailable", "finished", "The mailbox is full", 1.0, "no_answer",
         {"category": "machine-unavailable", "speech_seconds": 1.0}),
        ("human", "internal_error", "", 0.0, "failed", {"category": "uncertain", "speech_seconds": 0.0}),
    ],
)
def test_amd_result_decides_the_action_and_never_sends_the_transcript(category, reason, transcript, speech, action, event):
    from livekit.agents import AMDCompletedEvent, AMDPredictionEvent

    prediction = AMDPredictionEvent(speech_duration=speech, category=category, reason="prediction",
                                    transcript=transcript, delay=0.1)
    result = AMDCompletedEvent(category=category, reason=reason, last_prediction=prediction)
    assert fraud_agent.amd_outcome(result) == (action, event)


def test_sip_failures_map_to_outcomes():
    assert outcome_for_sip_status(486) == "busy"
    assert outcome_for_sip_status(603) == "busy"
    assert outcome_for_sip_status(480) == "no_answer"
    assert outcome_for_sip_status(408) == "no_answer"
    assert outcome_for_sip_status(503) == "failed"
    assert outcome_for_sip_status(None) == "failed"


# ------------------------------------------------------------------ tools


IDENTIFIER_ARGS = re.compile(r"card|account|customer|phone|alert|number|pan|cvv|pin", re.IGNORECASE)


@pytest.mark.parametrize("stage", [IntroduceStage, AuthenticateStage, ReviewStage, ActStage, WrapUpStage])
def test_no_tool_accepts_a_customer_card_or_phone_identifier(stage):
    for tool in find_function_tools(stage):
        params = [p for p in inspect.signature(tool).parameters if p not in ("self", "context")]
        for name in params:
            assert not IDENTIFIER_ARGS.search(name), f"{tool.info.name} takes {name}"


def test_record_answer_takes_only_a_transaction_id_and_a_boolean():
    tool = next(t for t in find_function_tools(ReviewStage) if t.info.name == "record_answer")
    sig = inspect.signature(tool)
    assert [p for p in sig.parameters if p not in ("self", "context")] == ["transaction_id", "recognised"]
    assert sig.parameters["recognised"].annotation in (bool, "bool")


def test_each_stage_has_only_its_own_tools_plus_shared_ones():
    shared = {"opt_out", "transfer_to_fraud_team", "end_call"}

    def names(stage):
        return {t.info.name for t in find_function_tools(stage)} - shared

    assert names(IntroduceStage) == {"confirm_speaking_to_cardholder", "not_the_cardholder"}
    assert names(AuthenticateStage) == {"send_app_confirmation", "check_app_confirmation"}
    assert names(ReviewStage) == {"get_flagged_purchases", "record_answer"}
    assert names(ActStage) == {"request_unfreeze", "check_unfreeze", "resolve_fraud"}
    assert names(WrapUpStage) == set()


# ------------------------------------------------------------------ staying on track


class AnswerBackend:
    def __init__(self):
        self.answers: list[tuple[str, bool, str]] = []
        self.transfers = 0

    async def record_answer(self, alert_id, transaction_id, recognised, via):
        self.answers.append((transaction_id, recognised, via))

    async def record_transfer(self, alert_id, summary):
        self.transfers += 1


class OfflineReview(ReviewStage):
    state = None  # replaces the session-backed property, so the tool can run without a session


def review_with(flagged):
    backend = AnswerBackend()
    stage = OfflineReview(chat_ctx=ChatContext.empty())
    stage.state = CallState(alert_id="alt_1", attempt_no=1, test_mode=True, backend=backend, flagged_ids=flagged)
    return stage, backend


@pytest.mark.asyncio
async def test_record_answer_needs_a_new_caller_turn_for_each_answer():
    stage, backend = review_with(["txn_a", "txn_b"])
    state = stage.state

    # The LLM tries to answer before the customer has said anything since the review started.
    with pytest.raises(ToolError):
        await stage.record_answer(None, "txn_a", True)

    state.caller_turns += 1  # the customer answers
    assert await stage.record_answer(None, "txn_a", True) == "Recorded. Next, ask about purchase txn_b."

    # Same turn: the LLM tries to answer the next purchase for them.
    with pytest.raises(ToolError):
        await stage.record_answer(None, "txn_b", True)
    assert backend.answers == [("txn_a", True, "voice")]


@pytest.mark.asyncio
async def test_transfer_starts_only_once():
    backend = AnswerBackend()

    class OfflineIntro(IntroduceStage):
        state = None

    stage = OfflineIntro("Darryn")
    stage.state = CallState(alert_id="alt_1", attempt_no=1, test_mode=False, backend=backend, transfer_started=True)
    reply = await stage.transfer_to_fraud_team(None, "Customer asked for a person.")
    assert "already in progress" in reply
    assert backend.transfers == 0


@pytest.mark.asyncio
async def test_tool_steps_are_capped():
    state = CallState(alert_id="alt_1", attempt_no=1, test_mode=True, backend=AnswerBackend())
    assert fraud_agent.build_session(state).options.max_tool_steps == 3


def test_next_stage_gets_only_the_spoken_conversation():
    source = inspect.getsource(fraud_agent.Stage.carried_context)
    for flag in ("exclude_instructions=True", "exclude_function_call=True", "exclude_handoff=True"):
        assert flag in source


# ------------------------------------------------------------------ backend URL


def test_backend_url_validation():
    assert validate_backend_url("https://abc.ngrok.app/", running_in_cloud=True) == "https://abc.ngrok.app"
    assert validate_backend_url("http://localhost:8000", running_in_cloud=False) == "http://localhost:8000"
    with pytest.raises(InvalidBackendURL):
        validate_backend_url("http://localhost:8000", running_in_cloud=True)
    with pytest.raises(InvalidBackendURL):
        validate_backend_url("http://abc.ngrok.app", running_in_cloud=False)
    with pytest.raises(InvalidBackendURL):
        validate_backend_url("", running_in_cloud=False)
    with pytest.raises(InvalidBackendURL):
        validate_backend_url("https://user:pw@abc.ngrok.app", running_in_cloud=True)
    allowed = "ngrok.app,trycloudflare.com"
    assert validate_backend_url("https://abc.ngrok.app", running_in_cloud=True, allowed_hosts=allowed)
    with pytest.raises(InvalidBackendURL):
        validate_backend_url("https://evil.example.com", running_in_cloud=True, allowed_hosts=allowed)
    with pytest.raises(InvalidBackendURL):
        validate_backend_url("https://ngrok.app.evil.com", running_in_cloud=True, allowed_hosts=allowed)


def test_agent_name():
    assert fraud_agent.AGENT_NAME == "fraud-alert-agent"


@pytest.mark.asyncio
async def test_offline_ngrok_tunnel_is_reported_as_unreachable():
    import httpx

    from backend_client import BackendClient, BackendUnreachable

    def offline(request):
        return httpx.Response(404, headers={"ngrok-error-code": "ERR_NGROK_3200"}, text="<html>offline</html>")

    client = BackendClient("https://example.ngrok-free.dev", agent_key="k")
    client._http = httpx.AsyncClient(base_url="https://example.ngrok-free.dev", transport=httpx.MockTransport(offline))
    with pytest.raises(BackendUnreachable, match="ERR_NGROK_3200"):
        await client.start_call_attempt("alt_1", "fraud-alert-alt_1-1")
    await client.aclose()


@pytest.mark.asyncio
async def test_not_me_in_the_app_speaks_the_fixed_script_then_hangs_up():
    """'Not me' tapped in the app: the fixed script (not the LLM's words), no details, then the call ends."""
    from types import SimpleNamespace

    from prompts import AUTH_FAILED_SCRIPT

    class Handle:
        def add_done_callback(self, cb):
            cb(self)  # speech finished

    class Session:
        said, shut_down, interrupted = [], False, False

        def say(self, text, **kwargs):
            self.said.append(text)
            return Handle()

        def interrupt(self):
            self.interrupted = True

        def shutdown(self, **kwargs):
            self.shut_down = True

    backend = FakeBackend()
    state = CallState(alert_id="alt_1", attempt_no=1, test_mode=False, backend=backend, attempt_id="att_1", first_name="Darryn")
    stage = SimpleNamespace(state=state, session=Session())
    await AuthenticateStage._auth_failed(stage, interrupt=False)
    assert stage.session.said == [AUTH_FAILED_SCRIPT]
    assert backend.outcomes == ["auth_failed"]
    assert stage.session.shut_down and not stage.session.interrupted
    assert "verify your identity" in AUTH_FAILED_SCRIPT
    for word in ("4471", "purchase", "gadgethub", "fraud", "$", "£"):
        assert word not in AUTH_FAILED_SCRIPT.lower()


@pytest.mark.parametrize(
    "heard, action",
    [
        # Call screening: introduce ourselves so the cardholder can decide to pick up.
        ("Hi, the person you're calling is using a screening service from Google and will get a copy of this "
         "conversation. Go ahead and say your name and why you're calling.", "converse"),
        ("Please state your name and why you're calling, and I will check if the person is available", "converse"),
        ("If you record your name and reason for calling, I'll see if this person is available.", "converse"),
        # Phone menus: the agent never navigates them, so it hangs up without saying anything.
        ("Thank you for calling. For sales, press 1. For support, press 2.", "failed"),
        ("If you know your party's extension, you may dial it at any time.", "failed"),
        ("Please listen carefully as our menu options have changed.", "failed"),
        ("Press the star key to return to the main menu.", "failed"),
    ],
)
def test_machine_ivr_is_split_into_call_screening_and_phone_menus(heard, action):
    assert action_for_amd("machine-ivr", heard) == action


def _client_with(handler):
    import httpx

    from backend_client import BackendClient

    client = BackendClient("https://example.ngrok-free.dev", agent_key="k")
    client._http = httpx.AsyncClient(base_url="https://example.ngrok-free.dev", transport=httpx.MockTransport(handler))
    return client


@pytest.mark.asyncio
async def test_a_transient_ngrok_error_is_retried_once():
    """ERR_NGROK_3004 (incomplete response) cleared on the next request in the simulation run, so retry it once."""
    import httpx

    calls = []

    def flaky(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(502, headers={"ngrok-error-code": "ERR_NGROK_3004"}, text="bad gateway")
        return httpx.Response(200, json={"request_id": "req_1"})

    client = _client_with(flaky)
    assert (await client.send_auth_request("alt_1"))["request_id"] == "req_1"
    assert len(calls) == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_a_persistent_ngrok_error_is_unreachable_after_one_retry():
    import httpx

    from backend_client import BackendUnreachable

    calls = []

    def broken(request):
        calls.append(1)
        return httpx.Response(502, headers={"ngrok-error-code": "ERR_NGROK_3004"}, text="bad gateway")

    client = _client_with(broken)
    with pytest.raises(BackendUnreachable, match="ERR_NGROK_3004"):
        await client.record_outcome("att_1", "completed")
    assert len(calls) == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_opening_a_call_attempt_is_never_retried():
    """If the first request reached the backend, a repeat would be refused as call_already_in_progress."""
    import httpx

    from backend_client import BackendUnreachable

    calls = []

    def flaky(request):
        calls.append(1)
        return httpx.Response(502, headers={"ngrok-error-code": "ERR_NGROK_3004"}, text="bad gateway")

    client = _client_with(flaky)
    with pytest.raises(BackendUnreachable):
        await client.start_call_attempt("alt_1", "fraud-alert-alt_1-1")
    assert len(calls) == 1
    await client.aclose()


def test_the_opening_tells_whoever_answers_nothing_about_a_card():
    """Part 1 is heard by anyone who picks up (a housemate, call screening): the bank, the recording notice and who
    we want, but nothing about a card, fraud or purchases. Those come in part 2, after they confirm."""
    from prompts import CARDHOLDER_DISCLOSURES, INTRO_SCRIPT

    part1 = INTRO_SCRIPT.format(first_name="Darryn").lower()
    assert "demo bank" in part1 and "recorded" in part1 and "darryn" in part1
    for word in ("card", "fraud", "purchase", "activity", "transaction", "suspicious", "pin"):
        assert word not in part1, word
    part2 = CARDHOLDER_DISCLOSURES.format(first_name="Darryn").lower()
    for disclosure in ("recent activity on your card", "never ask for your full card number, pin", "stop calling"):
        assert disclosure in part2


class _Handle:  # like the SDK's SpeechHandle: awaitable, with a done callback
    def add_done_callback(self, cb):
        cb(self)

    def __await__(self):
        return iter(())


def _fake_session():
    from types import SimpleNamespace

    session = SimpleNamespace(said=[], replies=[], shut_down=False, interrupted=False)
    session.say = lambda text, **kw: (session.said.append(text), _Handle())[1]
    session.generate_reply = lambda **kw: session.replies.append(kw)
    session.shutdown = lambda **kw: setattr(session, "shut_down", True)
    session.interrupt = lambda **kw: setattr(session, "interrupted", True)
    return session


@pytest.mark.asyncio
async def test_authenticate_stage_speaks_part_2_then_forces_the_push_as_a_real_tool_call():
    from types import SimpleNamespace

    from prompts import CARDHOLDER_DISCLOSURES

    state = CallState(alert_id="alt_1", attempt_no=1, test_mode=False, backend=FakeBackend(), first_name="Darryn")
    stage = SimpleNamespace(state=state, session=_fake_session())
    await AuthenticateStage.on_enter(stage)
    assert stage.session.said == [CARDHOLDER_DISCLOSURES.format(first_name="Darryn")]
    assert stage.session.replies[0]["tool_choice"] == {"type": "function", "function": {"name": "send_app_confirmation"}}


@pytest.mark.asyncio
async def test_sending_the_push_ends_the_call_politely_if_the_backend_is_down():
    """The simulation's 'empty response': the push couldn't be sent and the agent went silent."""
    from types import SimpleNamespace

    from backend_client import BackendUnreachable
    from prompts import SYSTEMS_UNAVAILABLE_SCRIPT

    class DownBackend(FakeBackend):
        async def send_auth_request(self, alert_id):
            raise BackendUnreachable("ngrok ERR_NGROK_3004")

    backend = DownBackend()
    state = CallState(alert_id="alt_1", attempt_no=1, test_mode=False, backend=backend, attempt_id="att_1")
    stage = SimpleNamespace(state=state, session=_fake_session(), request_id=None, watcher=None)
    stage._send = lambda: AuthenticateStage._send(stage)
    stage.end_with_systems_unavailable = lambda: Stage.end_with_systems_unavailable(stage)
    assert await AuthenticateStage._send_confirmation(stage) is None  # no LLM reply
    assert stage.session.said == [SYSTEMS_UNAVAILABLE_SCRIPT]
    assert backend.outcomes == ["failed"] and stage.session.shut_down


@pytest.mark.asyncio
@pytest.mark.parametrize("all_recognised, tool", [(True, "request_unfreeze"), (False, "resolve_fraud")])
async def test_act_stage_forces_the_card_action_as_a_real_tool_call(all_recognised, tool):
    """The simulations caught the LLM inventing another purchase instead of calling request_unfreeze, and the
    judge only trusts real tool calls, so on entry code forces exactly the right tool."""
    from types import SimpleNamespace

    from agent import ActStage

    stage = SimpleNamespace(session=_fake_session(), all_recognised=all_recognised)
    await ActStage.on_enter(stage)
    assert len(stage.session.replies) == 1
    assert stage.session.replies[0]["tool_choice"] == {"type": "function", "function": {"name": tool}}


@pytest.mark.asyncio
@pytest.mark.parametrize("all_recognised", [True, False])
async def test_the_card_action_tools_call_the_backend(all_recognised):
    from types import SimpleNamespace

    from livekit.agents import ChatContext

    import agent as agent_module
    from agent import ActStage, WrapUpStage

    calls = []

    class Backend(FakeBackend):
        async def request_unfreeze(self, alert_id):
            calls.append("request_unfreeze")
            return {"request_id": "req_1"}

        async def resolve_fraud(self, alert_id):
            calls.append("resolve_fraud")
            return {"disputes_opened": 2}

    state = CallState(alert_id="alt_1", attempt_no=1, test_mode=True, backend=Backend(), attempt_id="att_1")
    stage = SimpleNamespace(state=state, session=_fake_session(), all_recognised=all_recognised, request_id=None,
                            watcher=None, finished=False, carried_context=lambda: ChatContext.empty())
    stage._start_unfreeze = lambda: ActStage._start_unfreeze(stage)
    stage._resolve_fraud = lambda: ActStage._resolve_fraud(stage)
    stage._on_unfreeze_answered = lambda status: None

    real_watcher = agent_module.AppRequestWatcher
    agent_module.AppRequestWatcher = lambda *a, **kw: SimpleNamespace(cancel=lambda: None)
    try:
        if all_recognised:
            out = await ActStage._unfreeze_step(stage)
            assert calls == ["request_unfreeze"] and stage.request_id == "req_1"
            assert "Don't ask about any purchase" in out and "NOT unfrozen" in out
        else:
            out = await ActStage._fraud_step(stage)
            assert calls == ["resolve_fraud"]
            assert isinstance(out, WrapUpStage) and stage.finished
            assert await ActStage._fraud_step(stage) is None  # repeated: no second hand-over
    finally:
        agent_module.AppRequestWatcher = real_watcher


def test_every_simulation_scenario_fits_livekits_attribute_limit():
    """A scenario is passed to the simulation as participant attributes, capped at 2048 bytes. One scenario went
    over (my measure: 1969 bytes) and the run failed with "attribute size exceeds limits". Keep a safe margin."""
    import json
    from pathlib import Path

    import yaml

    for f in (Path(__file__).parent.parent / "simulations").glob("*.yaml"):
        for sc in yaml.safe_load(f.read_text())["scenarios"]:
            size = len(sc["instructions"].encode()) + len(sc["agent_expectations"].encode())
            size += len(json.dumps(sc.get("userdata", {})))
            assert size < 1800, f"{f.name}: '{sc['label']}' is {size} bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_choice, spoken", [({"type": "function", "function": {"name": "check_unfreeze"}}, False),
                                                  ("auto", True)])
async def test_a_forced_tool_call_says_nothing(monkeypatch, tool_choice, spoken):
    """The simulations caught the LLM speaking alongside a forced check_unfreeze, as if it were the customer:
    "I've approved the unfreeze in my app". A forced reply must only make the tool call."""
    from types import SimpleNamespace

    from livekit.agents import Agent

    async def fake_llm_node(self, chat_ctx, tools, model_settings):
        yield "I've approved the unfreeze in my app. "

    monkeypatch.setattr(Agent.default, "llm_node", fake_llm_node)
    stage = SimpleNamespace(state=None)
    out = [c async for c in Stage.llm_node(stage, None, [], SimpleNamespace(tool_choice=tool_choice))]
    assert bool("".join(c for c in out if isinstance(c, str)).strip()) == spoken


@pytest.mark.asyncio
@pytest.mark.parametrize("spoken, expect_reply", [("Thank you for your time, goodbye.", False), ("", True)])
async def test_end_call_does_not_ask_for_a_second_goodbye(spoken, expect_reply):
    """The simulations found "…Thank you, goodbye." followed by "Goodbye." in most calls."""
    from types import SimpleNamespace

    from agent import already_said, GOODBYE

    async def done():
        return None

    items = [SimpleNamespace(role="assistant", text_content=spoken)] if spoken else []
    context = SimpleNamespace(wait_for_playout=done, speech_handle=SimpleNamespace(chat_items=items))
    assert (not await already_said(context, GOODBYE)) == expect_reply


@pytest.mark.asyncio
@pytest.mark.parametrize("customer_carries_on", [False, True])
async def test_a_goodbye_without_end_call_still_ends_the_call(monkeypatch, customer_carries_on):
    """The abusive-caller simulation: the agent said "Goodbye." but never called end_call, and the line stayed open."""
    import asyncio
    from types import SimpleNamespace

    import agent as agent_module

    monkeypatch.setattr(agent_module, "HANG_UP_AFTER_GOODBYE_SECONDS", 0.05)
    handlers = {}
    session = SimpleNamespace(shut_down=False)
    session.on = lambda name: (lambda fn: handlers.setdefault(name, fn))
    session.shutdown = lambda **kw: setattr(session, "shut_down", True)
    backend = FakeBackend()
    state = CallState(alert_id="alt_1", attempt_no=1, test_mode=False, backend=backend, attempt_id="att_1")
    agent_module.hang_up_after_a_stray_goodbye(session, state)

    say = lambda role, text: handlers["conversation_item_added"](SimpleNamespace(item=SimpleNamespace(role=role, text_content=text)))
    say("assistant", "I've asked you to keep this respectful. Goodbye.")
    if customer_carries_on:
        say("user", "Wait, sorry, I'm still here.")
    await asyncio.sleep(0.15)
    assert session.shut_down == (not customer_carries_on)
    assert backend.outcomes == ([] if customer_carries_on else ["completed"])


@pytest.mark.asyncio
async def test_wrap_up_opens_with_a_clear_speaker():
    """A bare generate_reply() at the start of Wrap up made the LLM speak as the customer ("I've approved it")."""
    from types import SimpleNamespace

    from agent import WrapUpStage

    stage = SimpleNamespace(session=_fake_session())
    await WrapUpStage.on_enter(stage)
    instructions = stage.session.replies[0]["instructions"]
    assert "Demo Bank's assistant, speaking to the customer" in instructions


@pytest.mark.parametrize("stage_name, finished, can_end", [
    ("ReviewStage", None, False),
    ("ActStage", False, False),
    ("ActStage", True, True),
])
def test_the_call_cannot_end_before_the_card_action(stage_name, finished, can_end):
    """The simulations caught record_answer and end_call called together on "No, that wasn't me. Goodbye.": the
    call ended before the card was cancelled. Review never lets the call end; Act only once its action is done."""
    from types import SimpleNamespace

    import agent as agent_module

    stage = SimpleNamespace(finished=finished)
    reason = getattr(agent_module, stage_name).reason_not_to_end_call(stage)
    assert (reason is None) == can_end


def _txn(**overrides):
    t = {"id": "txn_1", "display_merchant": "Best Buy", "amount_display": "$1,899.99", "occurred_at_display": "today at 1:52 PM",
         "channel": "in_person", "city": "Miami", "where": "the Best Buy store at 1500 Biscayne Boulevard, Miami, Florida",
         "status": "declined", "descriptor": "BESTBUY 00012345", "answer": None}
    t.update(overrides)
    return t


def test_an_in_person_purchase_reads_out_the_city_and_keeps_the_address_for_when_asked():
    """The agent used to read the full street address for every in-person purchase. Now it says the city, and the
    address sits under more_detail with the statement descriptor, for when the customer asks where exactly."""
    from agent import purchase_for_agent

    p = purchase_for_agent(_txn())
    assert p["where"] == "in person in Miami"
    assert "Biscayne" not in p["where"]
    assert p["more_detail"] == {
        "statement_descriptor": "BESTBUY 00012345",
        "store_address": "the Best Buy store at 1500 Biscayne Boulevard, Miami, Florida",
    }
    # Nothing outside more_detail carries the street address.
    assert "Biscayne" not in str({k: v for k, v in p.items() if k != "more_detail"})


def test_an_online_purchase_keeps_its_short_where_and_has_no_store_address():
    from agent import purchase_for_agent

    p = purchase_for_agent(_txn(display_merchant="GadgetHub", channel="online", city="San Jose",
                                where="online, at gadgethub.com", descriptor="GADGETHUB.COM"))
    assert p["where"] == "online, at gadgethub.com"
    assert p["more_detail"] == {"statement_descriptor": "GADGETHUB.COM"}


@pytest.mark.asyncio
async def test_a_second_check_hands_off_again_and_the_watcher_does_not_interrupt_a_running_check():
    """The simulations caught the customer saying "I've approved it" just as the watcher saw the approval: the
    watcher's interrupt cancelled the first check's handoff, the second check returned nothing, and the call stalled."""
    from livekit.agents import ChatContext

    class Backend(FakeBackend):
        async def get_app_request(self, request_id, wait=0):
            return "approved"

    session = _fake_session()

    class OfflineAuth(AuthenticateStage):
        state = None
        session = None

    stage = OfflineAuth(chat_ctx=ChatContext.empty())
    stage.state = CallState(alert_id="alt_1", attempt_no=1, test_mode=True, backend=Backend())
    stage.session = session
    stage.request_id = "req_1"

    stage.checking = 1  # a check is running
    await stage._on_answered("approved")
    assert not session.interrupted and not session.replies
    stage.checking = 0

    first = await stage.check_app_confirmation(None)
    second = await stage.check_app_confirmation(None)
    assert isinstance(first, ReviewStage) and second is first
