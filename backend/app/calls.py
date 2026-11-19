"""Placing calls: gate check and agent dispatch."""

import logging
import time

from sqlmodel import Session, select

from . import livekit_service
from .compliance import check_call_allowed
from .db import get_settings
from .events import log_event
from .hub import hub
from .models import Alert, ContactAttempt, utcnow

log = logging.getLogger("calls")

# No automatic retries in this demo: after voicemail or no answer, press "Call now" on the dashboard to try
# again. The compliance gate still runs on every attempt. (Settings.retry_delay_minutes is kept as a
# talking point only.)
# Dispatched but the agent hasn't registered its attempt yet. Stops a double-click calling twice.
_pending_dispatch: dict[str, float] = {}
PENDING_DISPATCH_SECONDS = 45


def mark_attempt_registered(alert_id: str) -> None:
    _pending_dispatch.pop(alert_id, None)


# Room name -> LiveKit room ID (RM_...), recorded at dispatch and copied onto the attempt the agent starts.
room_sids: dict[str, str] = {}
# Alert ID -> the latest dispatch, so the dashboard can show "agent dispatched" before the agent starts its attempt.
last_dispatch: dict[str, dict] = {}


def dispatch_in_flight(alert_id: str) -> dict | None:
    """The latest dispatch for this alert, if it's recent enough that the agent may still be starting."""
    pending_since = _pending_dispatch.get(alert_id)
    if pending_since is None or time.monotonic() - pending_since >= PENDING_DISPATCH_SECONDS:
        return None
    return last_dispatch.get(alert_id)


async def dispatch_call(session: Session, alert: Alert, trigger: str) -> str | None:
    """Dispatch the agent for an alert if the gate allows it. Returns a refusal reason, or None."""
    gate = check_call_allowed(session, alert)
    if not gate.allowed:
        log_event(session, alert.id, "call_refused", "backend", reason=gate.reason, trigger=trigger)
        return gate.reason

    pending_since = _pending_dispatch.get(alert.id)
    if pending_since and time.monotonic() - pending_since < PENDING_DISPATCH_SECONDS:
        log_event(session, alert.id, "call_refused", "backend", reason="dispatch_already_pending", trigger=trigger)
        return "dispatch_already_pending"

    if not livekit_service.is_configured():
        log_event(session, alert.id, "dispatch_failed", "backend", reason="livekit_not_configured")
        return "livekit_not_configured"

    attempts = session.exec(select(ContactAttempt).where(ContactAttempt.alert_id == alert.id)).all()
    attempt_no = len(attempts) + 1
    call_mode = get_settings(session).call_mode
    try:
        room, sid = await livekit_service.dispatch_fraud_agent(alert.id, attempt_no, call_mode)
    except Exception as exc:  # network or auth problem talking to LiveKit
        log.exception("dispatch failed alert_id=%s", alert.id)
        log_event(session, alert.id, "dispatch_failed", "backend", reason=type(exc).__name__)
        return "dispatch_failed"

    _pending_dispatch[alert.id] = time.monotonic()
    last_dispatch[alert.id] = {"room_name": room, "room_sid": sid, "at": utcnow()}
    if sid:
        room_sids[room] = sid
    log_event(
        session, alert.id, "agent_dispatched", "backend",
        room=room, room_sid=sid, attempt_no=attempt_no, trigger=trigger, call_mode=call_mode,
    )
    hub.state_changed(alert.customer_id)
    return None


def clear_pending_dispatches() -> None:
    _pending_dispatch.clear()
