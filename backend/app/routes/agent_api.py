"""Agent API. Every endpoint requires X-Agent-Key.

None of these endpoints accept a card number, phone number or customer ID: the alert ID
scopes everything, so the LLM can't choose which customer or card to act on.
"""

import asyncio
import re
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from .. import calls, config
from ..call_status import set_status
from ..app_requests import create_app_request
from ..compliance import check_call_allowed
from ..db import get_session, new_id
from ..events import log_event
from ..formatting import scrub, to_iso
from ..hub import hub
from ..livekit_service import room_name_for
from ..models import Alert, AppRequest, ContactAttempt, Customer, Transaction, TransactionAnswer, utcnow
from ..rules import (
    RuleViolation,
    check_unfreeze_allowed,
    current_attempt,
    require_authenticated,
    resolve_fraud,
)
from ..state import agent_alert_summary


def require_agent_key(x_agent_key: str = Header(default="")) -> None:
    if not config.AGENT_API_KEY or not secrets.compare_digest(x_agent_key, config.AGENT_API_KEY):
        raise HTTPException(status_code=401, detail="invalid agent key")


router = APIRouter(prefix="/agent", dependencies=[Depends(require_agent_key)])


def refuse(reason: str, status_code: int = 409) -> JSONResponse:
    return JSONResponse({"reason": reason}, status_code=status_code)


def get_alert(session: Session, alert_id: str) -> Alert:
    alert = session.get(Alert, alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="alert not found")
    return alert


# ------------------------------------------------------------------ calls

ROOM_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")


class CallAttemptBody(BaseModel):
    # Optional: in test mode the simulator chooses the room name. IDs only.
    room_name: str | None = None


@router.post("/alerts/{alert_id}/call-attempts")
async def create_call_attempt(alert_id: str, body: CallAttemptBody | None = None, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    calls.mark_attempt_registered(alert.id)

    gate = check_call_allowed(session, alert)
    if not gate.allowed:
        log_event(session, alert.id, "call_refused", "backend", reason=gate.reason, trigger="agent")
        return refuse(gate.reason)

    attempt_no = len(session.exec(select(ContactAttempt).where(ContactAttempt.alert_id == alert.id)).all()) + 1
    room_name = room_name_for(alert.id, attempt_no)
    if body and body.room_name and ROOM_NAME_PATTERN.match(body.room_name):
        room_name = body.room_name
    attempt = ContactAttempt(
        id=new_id("att"), alert_id=alert.id, attempt_no=attempt_no, room_name=room_name, room_sid=calls.room_sids.get(room_name)
    )
    alert.status = "calling"
    session.add_all([attempt, alert])
    log_event(session, alert.id, "call_attempt_started", "agent", attempt_no=attempt_no, room=room_name, room_sid=attempt.room_sid)
    hub.state_changed(alert.customer_id)

    customer = session.get(Customer, alert.customer_id)
    return {
        "attempt_id": attempt.id,
        "attempt_no": attempt_no,
        "room_name": room_name,
        "phone_number": customer.phone,  # needed to dial; never logged
        "customer_first_name": customer.first_name,
    }


Outcome = Literal[
    "completed", "voicemail", "no_answer", "busy", "failed", "not_cardholder",
    "auth_failed", "opted_out", "transferred", "dropped",
]


class OutcomeBody(BaseModel):
    outcome: Outcome


def finish_attempt(session: Session, attempt: ContactAttempt, outcome: str, source: str) -> bool:
    """Record how a call ended. First write wins, so repeats change nothing."""
    if attempt.outcome != "in_progress":
        return False
    attempt.outcome = outcome
    attempt.ended_at = utcnow()
    attempt.status = "ended"
    alert = session.get(Alert, attempt.alert_id)
    # Authentication ends with the call.
    if alert.status in ("calling", "authenticated"):
        alert.status = "open"
    session.add_all([attempt, alert])
    log_event(session, alert.id, "call_attempt_ended", source, attempt_no=attempt.attempt_no, outcome=outcome)
    hub.state_changed(alert.customer_id)
    return True


@router.post("/call-attempts/{attempt_id}/outcome")
async def record_outcome(attempt_id: str, body: OutcomeBody, session: Session = Depends(get_session)):
    attempt = session.get(ContactAttempt, attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="attempt not found")
    finish_attempt(session, attempt, body.outcome, "agent")
    return {"attempt_id": attempt.id, "outcome": attempt.outcome}


# ------------------------------------------------------------------ alert details


@router.get("/alerts/{alert_id}")
async def get_alert_summary(alert_id: str, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    try:
        require_authenticated(session, alert)  # 403 until the app push is approved
    except RuleViolation as rv:
        log_event(session, alert.id, "details_refused", "backend", reason=rv.reason)
        return refuse(rv.reason, 403)
    return agent_alert_summary(session, alert)


# ------------------------------------------------------------------ app requests


@router.post("/alerts/{alert_id}/auth-requests", status_code=201)
async def create_auth_request(alert_id: str, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    attempt = current_attempt(session, alert.id)
    if attempt is None:
        return refuse("no_call_in_progress")
    req = create_app_request(session, alert, "authenticate", attempt.id)
    return {"request_id": req.id, "expires_at": to_iso(req.expires_at)}


@router.get("/app-requests/{request_id}")
async def get_app_request(request_id: str, wait: int = 0, session: Session = Depends(get_session)):
    """Long-polls up to `wait` seconds (max 25) for the request to leave `pending`."""
    req = session.get(AppRequest, request_id)
    if req is None:
        raise HTTPException(status_code=404, detail="request not found")
    deadline = asyncio.get_running_loop().time() + max(0, min(wait, 25))
    while req.status == "pending" and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.5)
        session.expire_all()
        req = session.get(AppRequest, request_id)
        if req is None:  # deleted mid-wait, e.g. a test scenario's setup reset the database
            raise HTTPException(status_code=404, detail="request not found")
    return {"request_id": req.id, "kind": req.kind, "status": req.status}


# ------------------------------------------------------------------ answers


class AnswerBody(BaseModel):
    recognised: bool
    via: Literal["voice", "dtmf"] = "voice"


@router.post("/alerts/{alert_id}/transactions/{transaction_id}/answer")
async def record_answer(alert_id: str, transaction_id: str, body: AnswerBody, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    try:
        require_authenticated(session, alert)
    except RuleViolation as rv:
        return refuse(rv.reason, 403)
    if alert.status in ("resolved_genuine", "resolved_fraud"):
        return refuse("alert_already_resolved")
    txn = session.get(Transaction, transaction_id)
    if txn is None or txn.alert_id != alert.id or not txn.flagged:
        raise HTTPException(status_code=404, detail="transaction is not part of this alert")

    answer = session.exec(
        select(TransactionAnswer).where(
            TransactionAnswer.alert_id == alert.id, TransactionAnswer.transaction_id == txn.id
        )
    ).first() or TransactionAnswer(alert_id=alert.id, transaction_id=txn.id, recognised=body.recognised, answered_via=body.via)
    answer.recognised = body.recognised
    answer.answered_via = body.via
    answer.answered_at = utcnow()
    session.add(answer)
    log_event(
        session, alert.id, "transaction_answered", "agent",
        transaction_id=txn.id, recognised=body.recognised, via=body.via,
    )
    hub.state_changed(alert.customer_id)
    return {"transaction_id": txn.id, "recognised": answer.recognised}


# ------------------------------------------------------------------ card actions


@router.post("/alerts/{alert_id}/unfreeze-requests", status_code=201)
async def create_unfreeze_request(alert_id: str, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    # Idempotent: an unfreeze already approved for this alert is returned as is.
    approved = session.exec(
        select(AppRequest).where(
            AppRequest.alert_id == alert.id, AppRequest.kind == "unfreeze", AppRequest.status == "approved"
        )
    ).first()
    if approved:
        return {"request_id": approved.id, "expires_at": to_iso(approved.expires_at)}
    try:
        check_unfreeze_allowed(session, alert)
    except RuleViolation as rv:
        log_event(session, alert.id, "unfreeze_refused", "backend", reason=rv.reason)
        return refuse(rv.reason, rv.status_code)
    attempt = current_attempt(session, alert.id)
    req = create_app_request(session, alert, "unfreeze", attempt.id if attempt else None)
    return {"request_id": req.id, "expires_at": to_iso(req.expires_at)}


@router.post("/alerts/{alert_id}/resolve-fraud")
async def resolve_fraud_route(alert_id: str, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    try:
        result = resolve_fraud(session, alert)
    except RuleViolation as rv:
        log_event(session, alert.id, "resolve_fraud_refused", "backend", reason=rv.reason)
        return refuse(rv.reason, rv.status_code)
    hub.state_changed(alert.customer_id)
    return result


@router.post("/alerts/{alert_id}/opt-out")
async def opt_out(alert_id: str, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    customer = session.get(Customer, alert.customer_id)
    if not customer.opted_out:
        customer.opted_out = True
        customer.opted_out_at = utcnow()
        session.add(customer)
        log_event(session, alert.id, "customer_opted_out", "agent")
        hub.state_changed(alert.customer_id)
    return {"opted_out": True}


class TransferBody(BaseModel):
    summary: str = Field(default="", max_length=500)


@router.post("/alerts/{alert_id}/transfer")
async def record_transfer(alert_id: str, body: TransferBody, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    if alert.status not in ("resolved_genuine", "resolved_fraud"):
        alert.status = "transferred"
        session.add(alert)
    # Code, not the prompt, keeps card digits out of the summary.
    log_event(session, alert.id, "transfer_started", "agent", summary=scrub(body.summary))
    hub.state_changed(alert.customer_id)
    return {"transferred": True}


class AgentEventBody(BaseModel):
    type: str = Field(pattern=r"^[a-z0-9_]{1,64}$")
    data: dict = Field(default_factory=dict)


@router.post("/alerts/{alert_id}/events")
async def agent_event(alert_id: str, body: AgentEventBody, session: Session = Depends(get_session)):
    alert = get_alert(session, alert_id)
    if body.type == "call_status":
        # Live call progress the agent can see inside the room (sip.callStatus, answering machine detection).
        attempt = current_attempt(session, alert.id)
        if attempt:
            set_status(session, attempt, str(body.data.get("status", "")), "agent")
        return {"ok": True}
    # Only flat, short scalar values; anything else is dropped. log_event scrubs digit runs.
    reserved = {"session", "alert_id", "type", "source"}
    data = {
        k[:40]: v
        for k, v in body.data.items()
        if k not in reserved and isinstance(v, (str, int, float, bool)) and len(str(v)) <= 200
    }
    log_event(session, alert.id, body.type, "agent", **data)
    return {"ok": True}
