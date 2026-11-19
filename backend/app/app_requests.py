"""Pushes to the banking app (authenticate, unfreeze), their responses and expiry.

In real life these would be secure mobile push notifications. In the demo the backend
sends them to the banking app web page over a WebSocket.
"""

import asyncio
import logging
from datetime import timedelta

from sqlmodel import Session, select

from . import config
from .db import engine, get_settings, new_id
from .events import log_event
from .formatting import money, to_iso
from .hub import hub
from .models import Alert, AppRequest, utcnow
from .rules import RuleViolation, answers_by_transaction, apply_unfreeze, flagged_transactions

log = logging.getLogger("app_requests")


def request_json(session: Session, req: AppRequest) -> dict:
    body = {
        "id": req.id,
        "alert_id": req.alert_id,
        "kind": req.kind,
        "status": req.status,
        "created_at": to_iso(req.created_at),
        "expires_at": to_iso(req.expires_at),
        "responded_at": to_iso(req.responded_at),
    }
    if req.kind == "unfreeze":
        # The unfreeze sheet lists the purchases the customer confirmed.
        answers = answers_by_transaction(session, req.alert_id)
        body["confirmed_purchases"] = [
            {"display_merchant": t.display_merchant, "amount_display": money(t.amount_minor, t.currency)}
            for t in flagged_transactions(session, req.alert_id)
            if answers.get(t.id) and answers[t.id].recognised
        ]
    return body


def create_app_request(session: Session, alert: Alert, kind: str, attempt_id: str | None) -> AppRequest:
    # Idempotent: an unanswered request of the same kind is reused.
    existing = session.exec(
        select(AppRequest).where(
            AppRequest.alert_id == alert.id,
            AppRequest.kind == kind,
            AppRequest.status == "pending",
            AppRequest.attempt_id == attempt_id,
        )
    ).first()
    if existing:
        return existing

    now = utcnow()
    req = AppRequest(
        id=new_id("req"),
        alert_id=alert.id,
        attempt_id=attempt_id,
        kind=kind,
        created_at=now,
        expires_at=now + timedelta(seconds=config.APP_REQUEST_TTL_SECONDS),
    )
    session.add(req)
    log_event(session, alert.id, "app_request_sent", "backend", request_id=req.id, kind=kind)
    hub.to_app(alert.customer_id, {"type": "app_request_created", "request": request_json(session, req)})
    hub.state_changed(alert.customer_id)

    settings = get_settings(session)
    if settings.test_mode:
        response = settings.test_auth_response if kind == "authenticate" else settings.test_unfreeze_response
        if response in ("approve", "deny"):
            _schedule_test_response(req.id, response == "approve")
    return req


def respond(session: Session, req: AppRequest, approve: bool, via: str = "app") -> AppRequest:
    """The customer tapped a button in the banking app."""
    if req.status == "pending" and req.expires_at <= utcnow():
        expire(session, req)
    if req.status != "pending":
        raise RuleViolation(f"request_{req.status}")

    alert = session.get(Alert, req.alert_id)
    req.status = "approved" if approve else "denied"
    req.responded_at = utcnow()
    session.add(req)

    if req.kind == "authenticate" and approve and alert.status in ("open", "calling"):
        alert.status = "authenticated"
        session.add(alert)

    log_event(session, alert.id, f"{req.kind}_{req.status}", "app", request_id=req.id, via=via)
    hub.to_app(alert.customer_id, {"type": "app_request_updated", "request": request_json(session, req)})

    if req.kind == "unfreeze" and approve:
        # The backend unfreezes the card itself. The agent only finds out by asking.
        apply_unfreeze(session, alert)

    hub.state_changed(alert.customer_id)
    return req


def expire(session: Session, req: AppRequest) -> None:
    req.status = "expired"
    session.add(req)
    alert = session.get(Alert, req.alert_id)
    log_event(session, req.alert_id, "app_request_expired", "backend", request_id=req.id, kind=req.kind)
    hub.to_app(alert.customer_id, {"type": "app_request_updated", "request": request_json(session, req)})
    hub.state_changed(alert.customer_id)


async def expiry_loop() -> None:
    """Requests that pass expires_at become expired and are broadcast."""
    while True:
        await asyncio.sleep(1)
        try:
            with Session(engine) as session:
                overdue = session.exec(
                    select(AppRequest).where(AppRequest.status == "pending", AppRequest.expires_at <= utcnow())
                ).all()
                for req in overdue:
                    expire(session, req)
        except Exception:
            log.exception("expiry loop failed")


def _schedule_test_response(request_id: str, approve: bool) -> None:
    """Test mode: the backend plays the customer's thumb on the app."""

    async def _later():
        await asyncio.sleep(2)
        with Session(engine) as session:
            req = session.get(AppRequest, request_id)
            if req and req.status == "pending":
                respond(session, req, approve, via="test_mode")

    try:
        asyncio.get_running_loop().create_task(_later())
    except RuntimeError:
        pass
