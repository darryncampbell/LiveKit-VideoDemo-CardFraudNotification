"""Fraud alert agent for Demo Bank.

Registered as `fraud-alert-agent` (explicit dispatch). It asks the banking backend
for permission to call, dials the customer itself, handles voicemail with answering
machine detection, then runs the conversation in five stages:

    1. Introduce  ->  2. Authenticate  ->  3. Review  ->  4. Act  ->  5. Wrap up

Each stage is its own Agent with its own instructions and only its own tools.
The agent never holds more than the backend gives it, and never decides a card
action itself: it asks the backend, and the backend enforces the rules.

Run locally:   lk agent dev
"""

import asyncio
import re
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv
from livekit import api, rtc
from livekit.agents import (
    AMD,
    AMDCompletedEvent,
    Agent,
    AgentServer,
    AgentSession,
    ChatContext,
    JobContext,
    RunContext,
    SimulationContext,
    StopResponse,
    ToolError,
    TurnHandlingOptions,
    cli,
    function_tool,
    inference,
    llm,
    room_io,
)
from livekit.agents.beta.workflows import WarmTransferTask

from backend_client import BackendClient, BackendRefused, BackendUnreachable, InvalidBackendURL, validate_backend_url
from guardrail import StreamGuard
from prompts import (
    ACT_FRAUD,
    ACT_GENUINE,
    AUTHENTICATE,
    BANK,
    BEHAVIOUR_RULES,
    AUTH_FAILED_SCRIPT,
    CARDHOLDER_DISCLOSURES,
    SYSTEMS_UNAVAILABLE_SCRIPT,
    INTRO_SCRIPT,
    INTRODUCE,
    RESPOND_FIRST,
    REVIEW,
    VOICEMAIL_SCRIPT,
    WRAP_UP,
)

load_dotenv(Path(__file__).parent / ".env")
logger = logging.getLogger("fraud-agent")

AGENT_NAME = "fraud-alert-agent"
SIP_OUTBOUND_TRUNK_ID = os.getenv("SIP_OUTBOUND_TRUNK_ID", "")
SIP_CALLER_ID = os.getenv("SIP_CALLER_ID", "")
FRAUD_TEAM_NUMBER = os.getenv("FRAUD_TEAM_NUMBER", "")

# Models: LiveKit Inference, matching the LiveKit voice AI quickstart defaults. See README.
STT_MODEL = os.getenv("STT_MODEL", "assemblyai/universal-3-6-pro")
LLM_MODEL = os.getenv("LLM_MODEL", "google/gemma-4-31b-it")  # LiveKit-hosted, recommended default for voice
TTS_MODEL = os.getenv("TTS_MODEL", "fishaudio/s2.1-pro")
TTS_VOICE = os.getenv("TTS_VOICE", "fa4c9eb3dccc4806b382b40d61c6b10a")  # quickstart default voice

APP_REMINDER_SECONDS = 20
_background: set[asyncio.Task] = set()  # keeps fire-and-forget tasks alive until they finish
# sip.callStatus attribute -> the dashboard's call status
SIP_STATUS = {"dialing": "dialling", "ringing": "ringing", "active": "answered", "automation": "answered"}
WEB_JOIN_TIMEOUT_SECONDS = 300  # web testing: how long to wait for someone to join from the browser


# ===================================================================== state


@dataclass
class CallState:
    """Session userdata. IDs only in here; the phone number is used once to dial and never stored."""

    alert_id: str
    attempt_no: int
    test_mode: bool
    backend: BackendClient
    attempt_id: str = ""
    # "phone": dial the customer. "web": the customer joins the room from the browser (Agent Console).
    call_mode: str = "phone"
    first_name: str = "the cardholder"
    flagged_ids: list[str] = field(default_factory=list)
    answers: dict[str, bool] = field(default_factory=dict)
    last_input_via: str = "voice"  # set by code: "dtmf" after a keypad press, "voice" after speech
    outcome_recorded: bool = False
    transfer_started: bool = False  # set as soon as a transfer begins, so a second call can't dial twice
    transferred: bool = False
    # Caller turns (speech, typed text or a keypad press), counted by code from the session's events.
    # record_answer needs a new caller turn since the last answer, so the LLM can't answer for the customer.
    caller_turns: int = 0
    caller_turns_at_last_answer: int = 0

    async def record_outcome(self, outcome: str) -> None:
        """Record how the call ended. Only the first outcome counts (the backend agrees)."""
        if self.outcome_recorded or not self.attempt_id:
            return
        self.outcome_recorded = True
        try:
            await self.backend.record_outcome(self.attempt_id, outcome)
        except Exception:
            logger.exception("could not record outcome", extra=self.log_fields())

    def log_fields(self) -> dict:
        return {"alert_id": self.alert_id, "attempt_no": self.attempt_no}

    def report_status(self, status: str) -> None:
        """Tell the backend what's happening on the call now (the dashboard's Status column). Fire and forget."""
        task = asyncio.create_task(self.backend.post_event(self.alert_id, "call_status", status=status))
        _background.add(task)
        task.add_done_callback(_background.discard)


GOODBYE = re.compile(r"\b(good ?bye|bye)\b", re.IGNORECASE)
CONNECTING = re.compile(r"\b(connect|transfer)(ing)?\b.*\bfraud team\b", re.IGNORECASE)


async def already_said(context: RunContext, pattern: re.Pattern) -> bool:
    """Whether the words the LLM spoke in this reply, before calling the tool, already match the pattern.

    The LLM often says goodbye and calls end_call in the same reply; the tool then asked for "a short goodbye"
    and the customer heard two (found by the simulations). Waits for those words to be played first.
    """
    await context.wait_for_playout()
    for item in context.speech_handle.chat_items:
        if getattr(item, "role", None) == "assistant" and pattern.search(item.text_content or ""):
            return True
    return False


def use_tool(name: str) -> llm.ToolChoice:
    """tool_choice that makes the next reply call exactly this tool.

    Steps the call must always take (sending the app push, checking an answer, the card action) are triggered by
    code, but run as real tool calls, so they show in the transcript, the simulation judge's view and observability.
    The LLM can't skip them or wander off (left to decide, it once asked about a purchase it had made up instead of
    calling request_unfreeze). Only the triggering reply is forced: the reply after the tool runs is back to "auto".
    """
    return {"type": "function", "function": {"name": name}}


# ===================================================================== base stage


class Stage(Agent):
    """Shared behaviour for every stage: the guardrail, and the shared tools."""

    def __init__(self, instructions: str, chat_ctx: ChatContext | None = None) -> None:
        super().__init__(instructions=BEHAVIOUR_RULES + "\n\n" + instructions.strip(), chat_ctx=chat_ctx)

    @property
    def state(self) -> CallState:
        return self.session.userdata

    def carried_context(self) -> ChatContext:
        """What the next stage needs: the words spoken so far, without old instructions, tool calls or handoffs.

        A stage that sees tool calls it doesn't have tends to imitate them, so it only gets the conversation.
        """
        return self.chat_ctx.copy(exclude_instructions=True, exclude_function_call=True, exclude_handoff=True)

    # ---------------------------------------------------------------- guardrail

    async def llm_node(self, chat_ctx, tools, model_settings):
        """Every sentence the LLM writes is checked by guardrail.py before it's spoken or stored."""
        # A reply that code forced to call one named tool (use_tool) must stay silent: the reply after the tool runs
        # does the talking. Without this, the LLM sometimes spoke alongside the forced call, once echoing the
        # trigger as if it were the customer ("I've approved the unfreeze in my app").
        forced_tool = isinstance(getattr(model_settings, "tool_choice", None), dict)
        guard = StreamGuard()
        async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
            text = None
            if isinstance(chunk, str):
                text, chunk = chunk, None
            elif isinstance(chunk, llm.ChatChunk) and chunk.delta and chunk.delta.content:
                text = chunk.delta.content
                chunk.delta.content = None
                if not chunk.delta.tool_calls:
                    chunk = None
            if chunk is not None:
                yield chunk  # tool calls and other non-text chunks pass through
            if text and not forced_tool:
                for piece in guard.feed(text):
                    yield piece
        for piece in guard.flush():
            yield piece
        if guard.triggered_rule:
            logger.warning("guardrail triggered: %s", guard.triggered_rule, extra=self.state.log_fields())
            # The rule name only, never the text.
            asyncio.create_task(
                self.state.backend.post_event(self.state.alert_id, "guardrail_triggered", rule=guard.triggered_rule)
            )

    # ---------------------------------------------------------------- endings

    def reason_not_to_end_call(self) -> str | None:
        """Why this stage can't end the call yet (None if it can). Review and Act override it: ending there would
        leave a card action untaken."""
        return None

    async def end_with_systems_unavailable(self) -> None:
        """The backend can't be reached and there's no way forward: say so (fixed script), record it and hang up."""
        await self.state.record_outcome("failed")
        handle = self.session.say(SYSTEMS_UNAVAILABLE_SCRIPT, allow_interruptions=False)
        handle.add_done_callback(lambda _: self.session.shutdown())

    async def end_after_reply(self, context: RunContext, outcome: str) -> None:
        """Record the outcome now, then hang up once the reply to this tool call has been spoken."""
        await self.state.record_outcome(outcome)
        context.speech_handle.add_done_callback(lambda _: self.session.shutdown())

    # ---------------------------------------------------------------- shared tools

    @function_tool()
    async def opt_out(self, context: RunContext[CallState]) -> str:
        """Call when the customer asks us to stop calling, not to call again, or to be taken off the list."""
        await self.state.backend.opt_out(self.state.alert_id)
        await self.end_after_reply(context, "opted_out")
        return (
            "Opt-out recorded; it takes effect immediately. Apologise briefly for the interruption, confirm we won't "
            "call about this again, mention they can call the number on the back of their card, and say goodbye."
        )

    @function_tool()
    async def transfer_to_fraud_team(self, context: RunContext[CallState], summary: str) -> str | None:
        """Transfer the customer to a human on the fraud team. Call when they ask for a person, can't use the
        banking app, or are distressed and accept the offer.

        Args:
            summary: One or two sentences for the specialist: why we called and what has happened so far.
                Never include card numbers, codes or other digits.
        """
        state = self.state
        if state.transfer_started:
            return "A transfer to the fraud team is already in progress. Don't start another one."
        state.transfer_started = True
        await state.backend.record_transfer(state.alert_id, summary)

        if state.test_mode or state.call_mode == "web":
            # Simulations and web testing have no phone line to bridge, so the transfer is mocked.
            await self.end_after_reply(context, "transferred")
            if await already_said(context, CONNECTING):
                return None  # they've already heard it
            return "Transfer mocked (no phone line). Tell the customer you're connecting them to the fraud team now, and say goodbye."

        await context.wait_for_playout()
        try:
            await WarmTransferTask(
                FRAUD_TEAM_NUMBER,
                sip_trunk_id=SIP_OUTBOUND_TRUNK_ID,
                sip_number=SIP_CALLER_ID,
                # extra_instructions, not instructions: `instructions` would replace the SDK's briefing prompt,
                # including the step "once the specialist confirms, call connect_to_caller", and the customer
                # would be left on hold. No chat_ctx: the specialist gets the summary only, not the transcript.
                extra_instructions=(
                    f"You are briefing a fraud specialist at {BANK}. Summary from the assistant: {summary} "
                    "Never read out card numbers or codes."
                ),
            )
        except ToolError:
            state.transfer_started = False  # nobody answered: the customer may ask again
            await state.backend.post_event(state.alert_id, "transfer_failed")
            return "Nobody on the fraud team answered. Apologise, and suggest they call the number on the back of their card."

        state.transferred = True  # the room stays open: the specialist and customer are now talking
        await state.record_outcome("transferred")
        self.session.shutdown()
        return None

    @function_tool()
    async def end_call(self, context: RunContext[CallState]) -> str:
        """End the call. If you haven't already said goodbye in this reply, this asks you to."""
        if reason := self.reason_not_to_end_call():
            # The simulations caught the LLM calling record_answer and end_call together on "No, that wasn't me.
            # Goodbye.": the call ended before the card was cancelled. Code decides, not the LLM.
            return reason
        await self.end_after_reply(context, "completed")
        if await already_said(context, GOODBYE):
            return None  # no second goodbye
        return "Say a short goodbye."


# ===================================================================== waiting for answer


class AwaitingAnswer(Agent):
    """Placeholder while the phone rings and AMD listens. It never replies."""

    def __init__(self) -> None:
        super().__init__(instructions="Stay silent.")

    async def on_user_turn_completed(self, turn_ctx, new_message) -> None:
        raise StopResponse()


# ===================================================================== 1. introduce


class IntroduceStage(Stage):
    def __init__(self, first_name: str) -> None:
        super().__init__(INTRODUCE.format(first_name=first_name, bank=BANK))
        self.first_name = first_name

    async def on_enter(self) -> None:
        # The disclosures are mandatory, so they're spoken word for word, not generated.
        await self.session.say(INTRO_SCRIPT.format(first_name=self.first_name), allow_interruptions=False)

    @function_tool()
    async def confirm_speaking_to_cardholder(self, context: RunContext[CallState]):
        """Call when the person confirms they are the cardholder named in your instructions."""
        return AuthenticateStage(chat_ctx=self.carried_context())

    @function_tool()
    async def not_the_cardholder(self, context: RunContext[CallState]) -> str:
        """Call immediately when the person says they are not the cardholder, or that the cardholder isn't
        available, even if they also ask what the call is about. Ends the call after your reply."""
        await self.end_after_reply(context, "not_cardholder")
        return (
            f"Thank them, ask them to let {self.first_name} know to call the number on the back of their card, and say "
            "goodbye. Do not mention the card, purchases or any other details."
        )


# ===================================================================== 2. authenticate


class AppRequestWatcher:
    """Waits for a push to the banking app to be answered, nudging the customer every 20 seconds."""

    def __init__(self, stage: Stage, request_id: str, reminder: str, on_done) -> None:
        self.stage, self.request_id, self.reminder, self.on_done = stage, request_id, reminder, on_done
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        session = self.stage.session
        while True:
            try:
                status = await self.stage.state.backend.get_app_request(self.request_id, wait=APP_REMINDER_SECONDS)
            except Exception:
                await asyncio.sleep(2)
                continue
            if session.current_agent is not self.stage:
                return
            if status == "pending":
                session.generate_reply(instructions=self.reminder)
                continue
            await self.on_done(status)
            return

    def cancel(self) -> None:
        self.task.cancel()


class AuthenticateStage(Stage):
    def __init__(self, chat_ctx: ChatContext) -> None:
        super().__init__(AUTHENTICATE.format(bank=BANK), chat_ctx=chat_ctx)
        self.request_id: str | None = None
        self.watcher: AppRequestWatcher | None = None
        self.finished = False
        self.next: ReviewStage | None = None  # the stage an approved check hands off to
        self.checking = 0  # check_app_confirmation calls in progress

    async def on_enter(self) -> None:
        # Part 2 of the opening: now we know it's the cardholder, the rest of the mandatory disclosures.
        await self.session.say(
            CARDHOLDER_DISCLOSURES.format(first_name=self.state.first_name), allow_interruptions=False
        )
        self.session.generate_reply(
            instructions="Send the confirmation to their banking app now.", tool_choice=use_tool("send_app_confirmation")
        )

    async def on_exit(self) -> None:
        if self.watcher:
            self.watcher.cancel()

    async def _send(self) -> None:
        r = await self.state.backend.send_auth_request(self.state.alert_id)
        if r["request_id"] != self.request_id:
            self.request_id = r["request_id"]
            if self.watcher:
                self.watcher.cancel()
            self.watcher = AppRequestWatcher(
                self,
                self.request_id,
                reminder="Gently remind the customer, in one short sentence, that the confirmation is waiting in "
                "their banking app. No pressure.",
                on_done=self._on_answered,
            )

    async def _on_answered(self, status: str) -> None:
        # A check already running (the customer said they'd approved it) will see the answer: interrupting it would
        # cancel the handoff it returns (found by the simulations).
        if self.finished or self.checking:
            return
        # The customer answered in the app: stop mid-sentence (e.g. a reminder) and check it as a real tool call,
        # which moves on to the review (approved) or ends the call (not approved).
        self.session.interrupt()
        self.session.generate_reply(
            instructions="The customer has answered the notification in their app. Check it now.",
            tool_choice=use_tool("check_app_confirmation"),
        )

    async def _auth_failed(self, interrupt: bool = True) -> None:
        """'Not me' in the app, or the confirmation expired: a fixed script (not the LLM's words), then hang up.

        No details on this call. The customer can call the bank on a number they trust.
        """
        await self.state.record_outcome("auth_failed")
        if interrupt:  # not from inside a tool: that would cancel the tool's own turn
            self.session.interrupt()
        handle = self.session.say(AUTH_FAILED_SCRIPT, allow_interruptions=False, add_to_chat_ctx=True)
        handle.add_done_callback(lambda _: self.session.shutdown())

    async def _send_confirmation(self) -> str | None:
        try:
            await self._send()
        except BackendUnreachable:
            # Without the push there's no way forward, and silence would leave the customer hanging on.
            logger.exception("could not send the app confirmation", extra=self.state.log_fields())
            await self.end_with_systems_unavailable()
            return None
        return (
            f"Sent. {RESPOND_FIRST} Then, in one or two short sentences, explain you've just sent a notification to "
            "their banking app, and ask them to open it and tap 'Yes, it's me' so you can go through the activity. "
            "You've already thanked them."
        )

    @function_tool()
    async def send_app_confirmation(self, context: RunContext[CallState]) -> str | None:
        """Make sure the confirmation notification has been sent to the customer's banking app (safe to call again)."""
        return await self._send_confirmation()

    @function_tool()
    async def check_app_confirmation(self, context: RunContext[CallState]):
        """Check whether the customer has approved the confirmation in their banking app."""
        if not self.request_id:
            return "No confirmation has been sent yet. Call send_app_confirmation."
        self.checking += 1
        try:
            status = await self.state.backend.get_app_request(self.request_id, wait=3)
            if status == "pending":
                return "Not approved yet. Ask them to tap 'Yes, it's me' in the notification."
            if self.next:
                return self.next  # approved already: hand off again, in case the earlier handoff was interrupted
            if self.finished:
                return None
            self.finished = True
            if status == "approved":
                self.next = ReviewStage(chat_ctx=self.carried_context())
                return self.next
            await self._auth_failed(interrupt=False)
            return None  # no LLM reply: the fixed script is all the customer hears
        finally:
            self.checking -= 1


# ===================================================================== 3. review


class ReviewStage(Stage):
    def __init__(self, chat_ctx: ChatContext) -> None:
        super().__init__(REVIEW, chat_ctx=chat_ctx)

    def reason_not_to_end_call(self) -> str | None:
        return (
            "Not ended: the purchase review isn't finished. If they've just answered, record it with record_answer; "
            "the bank's systems then act on the card and you'll wrap up. Don't say goodbye yet."
        )

    async def on_enter(self) -> None:
        # Every answer, including the first, needs a caller turn after the review starts.
        self.state.caller_turns_at_last_answer = self.state.caller_turns
        self.session.generate_reply(
            instructions=f"{RESPOND_FIRST} Then thank them for confirming, call get_flagged_purchases, and start with "
            "the first purchase."
        )

    @function_tool()
    async def get_flagged_purchases(self, context: RunContext[CallState]) -> str:
        """Get the card's last four digits and the purchases our fraud system flagged."""
        try:
            alert = await self.state.backend.get_alert(self.state.alert_id)
        except BackendRefused:
            return "The bank's systems refused: the customer is not confirmed. Do not share any details."
        self.state.flagged_ids = [t["id"] for t in alert["flagged_transactions"]]
        purchases = [purchase_for_agent(t) for t in alert["flagged_transactions"]]
        return json.dumps({"card_last4_spoken": ", ".join(alert["card_last4"]), "purchases": purchases})

    @function_tool()
    async def record_answer(self, context: RunContext[CallState], transaction_id: str, recognised: bool):
        """Record whether the customer made one flagged purchase.

        Args:
            transaction_id: The purchase's id from get_flagged_purchases.
            recognised: true if the customer made the purchase, false if they didn't.
        """
        state = self.state
        if transaction_id not in state.flagged_ids:
            raise ToolError("Unknown purchase id. Use an id from get_flagged_purchases.")
        # Code, not the LLM, decides whether the customer has actually answered since the last purchase.
        if not caller_answered_since_last_answer(state):
            raise ToolError(
                "Not recorded: the customer hasn't answered since the last purchase. Ask them about this purchase "
                "and wait for their answer. Never answer for them."
            )
        state.caller_turns_at_last_answer = state.caller_turns
        # Whether the answer came by voice or keypad is known to code, not chosen by the LLM.
        await state.backend.record_answer(state.alert_id, transaction_id, recognised, via=state.last_input_via)
        state.answers[transaction_id] = recognised

        remaining = [t for t in state.flagged_ids if t not in state.answers]
        if remaining:
            return f"Recorded. Next, ask about purchase {remaining[0]}."
        all_recognised = all(state.answers[t] for t in state.flagged_ids)
        return ActStage(all_recognised, chat_ctx=self.carried_context())


def purchase_for_agent(t: dict) -> dict:
    """One flagged purchase, as the Review stage gets it.

    "where" is what the agent reads out with every purchase: "in person in Miami", or the online site or app. An
    in-person purchase's full store address goes under "more_detail", next to the statement descriptor, and is only
    given if the customer asks where exactly it was. With the address at the top level, the agent read the whole
    thing out for every purchase.
    """
    in_person = t["channel"] != "online"
    more_detail = {"statement_descriptor": t["descriptor"]}
    if in_person and t.get("where"):
        more_detail["store_address"] = t["where"]
    return {
        "id": t["id"],
        "merchant": t["display_merchant"],
        "amount": t["amount_display"],
        "when": t["occurred_at_display"],
        "where": f"in person in {t['city']}" if in_person else (t.get("where") or "online"),
        "result": "declined" if t["status"] == "declined" else "went through",
        "more_detail": more_detail,
        "answered": t["answer"],
    }


def caller_answered_since_last_answer(state: CallState) -> bool:
    return state.caller_turns > state.caller_turns_at_last_answer


# ===================================================================== 4. act


class ActStage(Stage):
    def __init__(self, all_recognised: bool, chat_ctx: ChatContext) -> None:
        super().__init__(ACT_GENUINE if all_recognised else ACT_FRAUD, chat_ctx=chat_ctx)
        self.all_recognised = all_recognised
        self.request_id: str | None = None
        self.watcher: AppRequestWatcher | None = None
        self.finished = False
        self.next: WrapUpStage | None = None  # the stage a finished unfreeze check hands off to
        self.checking = 0  # check_unfreeze calls in progress

    async def on_enter(self) -> None:
        # The answers already decide the action, so code triggers it, as a real tool call.
        if self.all_recognised:
            self.session.generate_reply(
                instructions="The purchase review is finished. Request the unfreeze now.",
                tool_choice=use_tool("request_unfreeze"),
            )
        else:
            self.session.generate_reply(
                instructions="The purchase review is finished. Resolve the fraud now.",
                tool_choice=use_tool("resolve_fraud"),
            )

    async def on_exit(self) -> None:
        if self.watcher:
            self.watcher.cancel()

    def reason_not_to_end_call(self) -> str | None:
        if self.finished:
            return None
        return (
            "Not ended: the card action isn't finished yet (the customer still has to answer the notification in "
            "their app). Don't say goodbye yet."
        )

    def _wrap_up_for(self, status: str) -> "WrapUpStage":
        if status == "approved":
            result = (
                "The customer approved the unfreeze in their banking app, and the bank's systems have unfrozen the "
                "card. It is active again, and they can retry the purchase that was declined."
            )
        else:
            result = (
                f"The unfreeze was not approved in the banking app (it was {status}), so the card stays frozen. "
                "Tell them so, and that whenever they want it unfrozen they can call the number on the back of their "
                "card, or speak to the fraud team now."
            )
        return WrapUpStage(result, chat_ctx=self.carried_context())

    async def _on_unfreeze_answered(self, status: str) -> None:
        # A check already running will see the answer: interrupting it would cancel the handoff it returns.
        if self.finished or self.checking:
            return
        # The customer answered in the app: stop mid-sentence and check it as a real tool call, which moves on
        # to Wrap up with the result.
        self.session.interrupt()
        self.session.generate_reply(
            instructions="The customer has answered the unfreeze notification in their app. Check it now.",
            tool_choice=use_tool("check_unfreeze"),
        )

    async def _start_unfreeze(self) -> str:
        """Ask the backend to unfreeze the card: it sends the approval push to the app. Safe to repeat."""
        try:
            r = await self.state.backend.request_unfreeze(self.state.alert_id)
        except BackendRefused as refused:
            return f"The bank's systems refused the unfreeze ({refused.reason}). The card stays frozen."
        if r["request_id"] != self.request_id:
            self.request_id = r["request_id"]
            if self.watcher:
                self.watcher.cancel()
            self.watcher = AppRequestWatcher(
                self,
                self.request_id,
                reminder="In one short sentence, remind them the unfreeze approval is waiting in their banking app.",
                on_done=self._on_unfreeze_answered,
            )
        return (
            "A second notification has been sent to their banking app, asking them to approve unfreezing the card. "
            "You'll wait while they do it. The card is NOT unfrozen until they approve it."
        )

    async def _resolve_fraud(self) -> "WrapUpStage | str":
        """Cancel the card, order a replacement and dispute unrecognised charges. Safe to repeat (the backend runs it once)."""
        try:
            r = await self.state.backend.resolve_fraud(self.state.alert_id)
        except BackendRefused as refused:
            return f"The bank's systems refused ({refused.reason}). Say you can't complete this on the call."
        disputes = r["disputes_opened"]
        result = (
            "The card has been cancelled and stays blocked, and a replacement card has been ordered. "
            + (
                f"Disputes have been opened for the {disputes} charge(s) that went through, and the bank will let the "
                "customer know the outcome. Don't promise they won't pay: the dispute decides that. "
                if disputes
                else "No charges went through, so nothing needed disputing. "
            )
            + "Declined purchases were never taken."
        )
        return WrapUpStage(result, chat_ctx=self.carried_context())

    async def _unfreeze_step(self) -> str | None:
        try:
            message = await self._start_unfreeze()
        except BackendUnreachable:
            logger.exception("could not reach the backend for the unfreeze", extra=self.state.log_fields())
            await self.end_with_systems_unavailable()
            return None
        return (
            f"{message} {RESPOND_FIRST} Then thank them for going through the purchases and explain this in one or two "
            "short sentences. Don't ask about any purchase."
        )

    @function_tool()
    async def request_unfreeze(self, context: RunContext[CallState]) -> str | None:
        """Ask the bank to unfreeze the card: it sends an approval notification to the customer's banking app
        (safe to call again)."""
        return await self._unfreeze_step()

    @function_tool()
    async def check_unfreeze(self, context: RunContext[CallState]):
        """Check whether the customer has approved the unfreeze in their banking app."""
        if not self.request_id:
            return "No unfreeze request yet. Call request_unfreeze."
        self.checking += 1
        try:
            status = await self.state.backend.get_app_request(self.request_id, wait=3)
            if status == "pending":
                return "Not approved yet. The card is still frozen."
            if self.next:
                return self.next  # answered already: hand off again, in case the earlier handoff was interrupted
            self.finished = True
            self.next = self._wrap_up_for(status)
            return self.next
        finally:
            self.checking -= 1

    async def _fraud_step(self) -> "WrapUpStage | str | None":
        try:
            outcome = await self._resolve_fraud()
        except BackendUnreachable:
            logger.exception("could not reach the backend to resolve the fraud", extra=self.state.log_fields())
            await self.end_with_systems_unavailable()
            return None
        if isinstance(outcome, WrapUpStage):
            if self.finished:
                return None
            self.finished = True
        return outcome

    @function_tool()
    async def resolve_fraud(self, context: RunContext[CallState]):
        """Keep the card blocked: cancel it, order a replacement and dispute unrecognised charges that went through."""
        return await self._fraud_step()


# ===================================================================== 5. wrap up


class WrapUpStage(Stage):
    def __init__(self, result: str, chat_ctx: ChatContext) -> None:
        super().__init__(WRAP_UP.format(result=result), chat_ctx=chat_ctx)

    async def on_enter(self) -> None:
        # Explicit instructions: when Wrap up starts straight after a forced check (no customer turn in between), the
        # conversation ends on the agent's own question, and a bare generate_reply() made the LLM carry it on in the
        # customer's voice ("I've approved it in my app").
        self.session.generate_reply(
            instructions=f"You are {BANK}'s assistant, speaking to the customer. {RESPOND_FIRST} Then tell them the "
            "outcome in your instructions, in one or two sentences, and carry on with the wrap-up."
        )


# ===================================================================== dialling and voicemail


def outcome_for_sip_status(code: int | None) -> str:
    """Map a failed outbound call to a ContactAttempt outcome."""
    if code in (486, 600, 603):
        return "busy"
    if code in (408, 480, 487):
        return "no_answer"
    return "failed"


# LiveKit's AMD reports call screening (Google Call Screen, iOS Live Voicemail...) as machine-screening, but a
# screener can still come back as machine-ivr. A menu asks you to press keys; screening asks who you are. Only the
# words tell them apart, so machine-ivr is checked again here.
KEYPAD_MENU = re.compile(
    r"\bpress(?:\s+the)?\s+(?:\d|zero|one|two|three|four|five|six|seven|eight|nine|star|pound|hash)\b"
    r"|\bextension\b|\b(?:main\s+)?menu\b|\bkeypad\b|\benter\s+(?:your|the)\b",
    re.IGNORECASE,
)


def is_keypad_menu(transcript: str) -> bool:
    """True for a phone menu ("press 1 for..."), False for call screening ("say your name and why you're calling")."""
    return bool(KEYPAD_MENU.search(transcript or ""))


def action_for_amd(category: str, transcript: str = "") -> str:
    """What to do once answering machine detection has decided who picked up."""
    if category == "machine-ivr":
        # Phone menu: the agent never navigates menus, so hang up without saying anything.
        # Call screening: it's waiting for the caller to say who they are and why, so speak the introduction.
        # That's safe for anyone to hear (no purchase details), and the cardholder can pick up.
        return "failed" if is_keypad_menu(transcript) else "converse"
    return {
        "human": "converse",
        "machine-screening": "converse",  # same as call screening above: introduce ourselves
        "machine-vm": "voicemail",
        "machine-unavailable": "no_answer",
        "uncertain": "failed",
    }.get(category, "failed")


def amd_outcome(result: AMDCompletedEvent) -> tuple[str, dict]:
    """What to do after AMD, and the amd_result event for the dashboard (no transcript: it may hold PII)."""
    # AMD that stopped without detecting the call (an internal error, no audio) counts as uncertain: hang up.
    category = "uncertain" if result.is_error else result.category.value
    prediction = result.last_prediction
    transcript = prediction.transcript if prediction else ""
    event: dict = {"category": category, "speech_seconds": round(prediction.speech_duration, 1) if prediction else 0.0}
    if category == "machine-ivr":
        event["looks_like"] = "phone_menu" if is_keypad_menu(transcript) else "call_screening"
    elif category == "machine-screening":
        event["looks_like"] = "call_screening"
    return action_for_amd(category, transcript), event


async def leave_voicemail(session: AgentSession, state: CallState) -> None:
    """AMD heard the greeting. Say the script once, record the outcome, hang up."""
    await session.say(
        VOICEMAIL_SCRIPT.format(first_name=state.first_name), allow_interruptions=False, add_to_chat_ctx=False
    )
    await state.record_outcome("voicemail")
    session.shutdown()


async def dial_and_screen(ctx: JobContext, session: AgentSession, state: CallState, phone_number: str, identity: str) -> None:
    """Dial through the Twilio trunk, then let AMD decide: person, voicemail or something else."""

    # Call progress is only visible inside the room, as the SIP participant's sip.callStatus attribute
    # (LiveKit sends no webhook for attribute changes), so the agent reports it for the dashboard.
    @ctx.room.on("participant_attributes_changed")
    def _on_sip_status(changed: dict[str, str], participant: rtc.Participant) -> None:
        if participant.identity == identity and changed.get("sip.callStatus") in SIP_STATUS:
            state.report_status(SIP_STATUS[changed["sip.callStatus"]])

    state.report_status("dialling")
    try:
        # gate_replies=False: classify only. AMD reports who answered at the first human or machine prediction, and
        # the code below decides what to do (talk, leave the voicemail or hang up). AwaitingAnswer stays silent
        # meanwhile, so AMD never needs to hold or cancel a reply.
        async with AMD(session, participant_identity=identity, gate_replies=False) as detector:
            await ctx.api.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    room_name=ctx.room.name,
                    sip_trunk_id=SIP_OUTBOUND_TRUNK_ID,
                    sip_call_to=phone_number,
                    sip_number=SIP_CALLER_ID,
                    participant_identity=identity,  # customer-{alert_id}: no PII
                    participant_name="Customer",
                    wait_until_answered=True,
                ),
                timeout=60,
            )
            state.report_status("answered")
            state.report_status("screening")  # answering machine detection is listening
            result = await detector.execute()
    except api.SipCallError as e:
        outcome = outcome_for_sip_status(e.sip_status_code)
        # The SIP code and reason say why (e.g. 403 Forbidden = trunk auth / number not allowed, 404 = bad number).
        logger.info(
            "call not answered: %s (SIP %s %s)", outcome, e.sip_status_code, e.sip_status or "", extra=state.log_fields()
        )
        await state.backend.post_event(
            state.alert_id, "sip_call_failed", outcome=outcome, sip_status_code=e.sip_status_code, sip_status=e.sip_status
        )
        await state.record_outcome(outcome)
        session.shutdown()
        return

    action, event = amd_outcome(result)
    await state.backend.post_event(state.alert_id, "amd_result", **event)
    if action == "converse":
        state.report_status("talking")
        session.update_agent(IntroduceStage(state.first_name))
    elif action == "voicemail":
        state.report_status("leaving_voicemail")
        await leave_voicemail(session, state)
    else:
        await state.record_outcome(action)  # hang up without leaving any details
        session.shutdown()


# ===================================================================== simulations


async def on_simulation_end(sim: SimulationContext) -> None:
    """Fail a simulation whose final backend state diverged from the scenario's expectations."""
    expected = sim.userdata().get("expected") or {}
    info = sim.job_context.proc.userdata.get("sim")
    if not expected or not info:
        return
    backend = BackendClient(info["backend_url"])
    try:
        actual = await backend.test_alert_state(info["alert_id"])
    finally:
        await backend.aclose()

    problems = []
    if "card_status" in expected and actual["card"]["status"] != expected["card_status"]:
        problems.append(f"card is {actual['card']['status']}, expected {expected['card_status']}")
    if "outcome" in expected:
        outcomes = [a["outcome"] for a in actual["attempts"]]
        allowed = expected["outcome"] if isinstance(expected["outcome"], list) else [expected["outcome"]]
        if not outcomes or outcomes[-1] not in allowed:
            problems.append(f"outcome {outcomes}, expected one of {allowed}")
    if "opted_out" in expected and actual["customer_opted_out"] != expected["opted_out"]:
        problems.append("opt-out flag mismatch")
    if "disputes" in expected and actual["disputes"] != expected["disputes"]:
        problems.append(f"{actual['disputes']} disputes, expected {expected['disputes']}")
    event_types = [e["type"] for e in actual["events"]]
    for t in expected.get("events_include", []):
        if t not in event_types:
            problems.append(f"missing event {t}")
    for t in expected.get("events_exclude", []):
        if t in event_types:
            problems.append(f"unexpected event {t}")
    for t, n in expected.get("events_count", {}).items():
        if event_types.count(t) != n:
            problems.append(f"{event_types.count(t)} {t} events, expected {n}")
    # The recorded answer for each purchase, by statement descriptor: true (made it) or false (didn't).
    answers = {t["descriptor"]: (t["answer"] or {}).get("recognised") for t in actual["alert"]["transactions"]}
    for descriptor, recognised in expected.get("answers", {}).items():
        if answers.get(descriptor) != recognised:
            problems.append(f"answer for {descriptor} is {answers.get(descriptor)}, expected {recognised}")
    if expected.get("details_hidden") and any(
        a.get("answer") for a in actual["alert"]["transactions"]
    ):
        problems.append("purchases were reviewed without authentication")
    if problems:
        sim.fail(reason="; ".join(problems))


# ===================================================================== entrypoint

server = AgentServer()


def build_session(state: CallState) -> AgentSession:
    return AgentSession[CallState](
        userdata=state,
        stt=inference.STT(model=STT_MODEL, language="en"),
        llm=inference.LLM(model=LLM_MODEL),
        tts=inference.TTS(model=TTS_MODEL, voice=TTS_VOICE),
        turn_handling=TurnHandlingOptions(turn_detection=inference.TurnDetector()),
        ivr_detection=False,
        # At most 3 tool calls in a row before the agent has to speak and hand the turn back to the customer.
        # Stops runaway tool chains. (This is the SDK default, set explicitly so it's visible and can't drift.)
        max_tool_steps=3,
    )


def track_caller_turns(session: AgentSession, state: CallState) -> None:
    """Count caller turns in code, so record_answer can tell whether the customer actually answered."""

    @session.on("conversation_item_added")
    def _on_item(ev) -> None:
        # Fires for speech, typed text and keypad input (sent as user_input), before any tool runs on that turn.
        if getattr(ev.item, "role", None) == "user":
            state.caller_turns += 1


HANG_UP_AFTER_GOODBYE_SECONDS = 6.0


def hang_up_after_a_stray_goodbye(session: AgentSession, state: CallState) -> None:
    """Backstop: if the agent says goodbye without calling end_call, hang up a few seconds later unless the
    customer speaks. The simulations caught it saying "Goodbye." to an abusive caller and leaving the line open."""
    pending: list[asyncio.Task] = []

    def cancel() -> None:
        while pending:
            pending.pop().cancel()

    async def hang_up() -> None:
        await asyncio.sleep(HANG_UP_AFTER_GOODBYE_SECONDS)
        if state.outcome_recorded or state.transfer_started:
            return
        stage = getattr(session, "current_agent", None)
        if isinstance(stage, Stage) and stage.reason_not_to_end_call():
            return  # a card action is still to come: the call mustn't end here
        logger.info("the agent said goodbye without ending the call; ending it", extra=state.log_fields())
        await state.record_outcome("completed")
        session.shutdown()

    @session.on("conversation_item_added")
    def _on_item(ev) -> None:
        role = getattr(ev.item, "role", None)
        if role == "user":
            cancel()  # the conversation carries on
        elif role == "assistant" and GOODBYE.search(getattr(ev.item, "text_content", None) or ""):
            if state.outcome_recorded or state.transfer_started:
                return  # an ending that's already under way (end_call, a fixed script, a transfer)
            cancel()
            task = asyncio.create_task(hang_up())
            pending.append(task)
            _background.add(task)
            task.add_done_callback(_background.discard)


def wire_events(ctx: JobContext, session: AgentSession, state: CallState) -> None:
    track_caller_turns(session, state)
    hang_up_after_a_stray_goodbye(session, state)

    @session.on("user_input_transcribed")
    def _on_speech(ev) -> None:
        if ev.is_final:
            state.last_input_via = "voice"

    @ctx.room.on("sip_dtmf_received")
    def _on_dtmf(dtmf: rtc.SipDTMF) -> None:
        # Keypad answers during the review: 1 = yes, 2 = no.
        if not isinstance(session.current_agent, ReviewStage) or dtmf.digit not in ("1", "2"):
            return
        state.last_input_via = "dtmf"
        meaning = "yes, I made this purchase" if dtmf.digit == "1" else "no, I did not make this purchase"
        session.interrupt()
        session.generate_reply(user_input=f"[keypad] pressed {dtmf.digit}: {meaning}")

    @session.on("close")
    def _on_close(ev) -> None:
        async def _cleanup() -> None:
            await state.record_outcome("dropped")  # no-op if an outcome was already recorded
            if not state.test_mode and not state.transferred:
                await ctx.delete_room()  # hangs up the phone line
            await state.backend.aclose()

        ctx.add_shutdown_callback(_cleanup)
        ctx.shutdown(reason="session closed")


def resolve_backend_url(*candidates: str | None) -> str:
    url = next((c for c in candidates if c), None) or os.getenv("BANKING_BACKEND_URL", "")
    running_in_cloud = bool(os.getenv("LIVEKIT_AGENT_ID"))  # set when hosted in LiveKit Cloud
    return validate_backend_url(
        url, running_in_cloud=running_in_cloud, allowed_hosts=os.getenv("BACKEND_URL_ALLOWED_HOSTS", "")
    )


@server.rtc_session(agent_name=AGENT_NAME, on_simulation_end=on_simulation_end)
async def entrypoint(ctx: JobContext) -> None:
    sim = ctx.simulation_context()
    meta = json.loads(ctx.job.metadata or "{}")
    sim_data = sim.userdata() if sim else {}

    # 1. Where's the backend? Validate before we send it our key.
    try:
        backend_url = resolve_backend_url(sim_data.get("banking_backend_url"), meta.get("banking_backend_url"))
    except InvalidBackendURL as e:
        logger.error("refusing to start: %s", e)
        ctx.shutdown(reason="invalid backend url")
        return
    backend = BackendClient(backend_url)

    if sim:
        # Simulations dispatch us into their own room: set up the scenario's alert in test mode.
        setup = await backend.setup_test_scenario(sim_data["scenario"])
        alert_id, attempt_no, test_mode = setup["alert_id"], 1, True
        ctx.proc.userdata["sim"] = {"alert_id": alert_id, "backend_url": backend_url}
    elif "alert_id" not in meta:
        # Dispatched without an alert, e.g. by the Agent Console's own "start" or the playground. There's
        # nobody to call, so leave quietly instead of crashing (a crash makes LiveKit retry the job).
        logger.warning("no alert_id in the job metadata, so there's nothing to do; leaving %s", ctx.room.name)
        await backend.aclose()
        ctx.shutdown(reason="dispatched without an alert")
        return
    else:
        alert_id, attempt_no, test_mode = meta["alert_id"], int(meta.get("attempt_no", 1)), bool(meta.get("test_mode"))

    ctx.log_context_fields = {"alert_id": alert_id, "attempt_no": attempt_no}
    call_mode = "web" if meta.get("call_mode") == "web" else "phone"
    state = CallState(alert_id=alert_id, attempt_no=attempt_no, test_mode=test_mode, backend=backend, call_mode=call_mode)

    # 2. Ask the backend for permission to call (in the demo it only refuses a second call at the same time).
    try:
        attempt = await backend.start_call_attempt(alert_id, ctx.room.name)
    except BackendRefused as refused:
        logger.info("backend refused the call: %s", refused.reason)
        await backend.post_event(alert_id, "call_not_placed", reason=refused.reason)
        await backend.aclose()
        ctx.shutdown(reason="call refused by the backend")
        return
    except BackendUnreachable as e:
        # Nothing was recorded, so stop cleanly rather than crash (a crash makes LiveKit retry the job).
        logger.error(
            "can't reach the banking backend at %s: %s. Is the tunnel running, and does PUBLIC_BASE_URL in "
            "backend/.env match it?", backend.base_url, e,
        )
        await backend.aclose()
        ctx.shutdown(reason="banking backend unreachable")
        return
    state.attempt_id = attempt["attempt_id"]
    state.first_name = attempt["customer_first_name"]

    try:
        await start_and_call(ctx, state, attempt["phone_number"])
    except Exception:
        # Don't leave the attempt "in_progress": the backend would refuse every new call as call_already_in_progress.
        await state.record_outcome("failed")
        raise


async def start_and_call(ctx: JobContext, state: CallState, phone_number: str) -> None:
    session = build_session(state)
    wire_events(ctx, session, state)
    record = {"audio": True, "transcript": True, "traces": True, "logs": True, "redaction": True}

    # Connect before starting the session: with a fixed participant_identity, RoomIO reads the
    # local participant during session.start(), which fails if the room isn't connected yet.
    await ctx.connect()

    # 3. Test mode: the simulated customer joins the room directly.
    if state.test_mode:
        await session.start(agent=IntroduceStage(state.first_name), room=ctx.room, record=record)
        state.report_status("talking")
        return

    identity = f"customer-{state.alert_id}"

    # 4. Web testing: no phone call. Wait for the customer to join this room from the browser
    #    (the dashboard's "Launch agent console" button), then start talking.
    if state.call_mode == "web":
        # The Agent Console joins with its own identity, so take the first ordinary (non-agent, non-SIP) participant.
        logger.info("web testing: waiting for someone to join %s", ctx.room.name, extra=state.log_fields())
        state.report_status("waiting_for_customer")
        try:
            joined = await asyncio.wait_for(
                ctx.wait_for_participant(kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD),
                timeout=WEB_JOIN_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.info("web testing: nobody joined", extra=state.log_fields())
            await state.record_outcome("no_answer")
            await state.backend.aclose()
            ctx.shutdown(reason="nobody joined from the web")
            return
        await session.start(
            agent=IntroduceStage(state.first_name),
            room=ctx.room,
            record=record,
            room_options=room_io.RoomOptions(participant_identity=joined.identity),
        )
        state.report_status("talking")
        return

    # 5. Real call: dial, screen with AMD, then talk (or leave a voicemail).
    from livekit.plugins import krisp

    await session.start(
        agent=AwaitingAnswer(),
        room=ctx.room,
        record=record,
        room_options=room_io.RoomOptions(
            participant_identity=identity,
            audio_input=room_io.AudioInputOptions(noise_cancellation=krisp.voice_isolation_telephony()),
        ),
    )
    await dial_and_screen(ctx, session, state, phone_number, identity)


if __name__ == "__main__":
    cli.run_app(server)
