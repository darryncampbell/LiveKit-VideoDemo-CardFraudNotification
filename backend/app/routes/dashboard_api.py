"""Dashboard API and WebSocket: run scenarios, place calls, reset, settings."""

from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from .. import calls
from ..db import CARD_ID, get_session, get_settings, new_id, reset_db
from ..events import log_event
from ..formatting import money
from ..hub import hub
from ..merchants import MERCHANT_PRESETS
from ..models import Alert, Card, Customer, Transaction, utcnow
from ..state import dashboard_state

router = APIRouter()


@router.get("/api/dashboard/state")
async def get_dashboard_state(session: Session = Depends(get_session)):
    return dashboard_state(session)


Currency = Literal["USD", "GBP", "EUR", "CAD", "AUD", "NZD"]


class ScenarioTransaction(BaseModel):
    descriptor: str
    amount_minor: int = Field(gt=0, lt=10_000_000)
    currency: Currency = "USD"
    minutes_ago: int = Field(default=5, ge=0, le=60 * 24 * 7)
    channel: Literal["online", "in_person"] | None = None
    status: Literal["declined", "posted"] = "declined"
    # Flagged purchases make up the alert. Unflagged ones are recorded as ordinary purchases that went through.
    flagged: bool = True


class ScenarioBody(BaseModel):
    customer_id: str = "cust_001"
    transactions: list[ScenarioTransaction] = Field(min_length=1, max_length=5)
    auto_call: bool = True


def raise_alert(session: Session, customer_id: str, items: list[ScenarioTransaction]) -> Alert:
    """The bank's fraud system flags the purchases: decline them, freeze the card, open an alert."""
    customer = session.get(Customer, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="customer not found")
    card = session.exec(select(Card).where(Card.customer_id == customer_id)).first()
    if card.status == "cancelled":
        raise HTTPException(status_code=409, detail="Card is cancelled. Reset the demo first.")
    for item in items:
        if item.descriptor not in MERCHANT_PRESETS:
            raise HTTPException(status_code=422, detail=f"unknown merchant preset {item.descriptor}")
    everyday = [i for i in items if not i.flagged]
    items = [i for i in items if i.flagged]
    if not items:
        raise HTTPException(status_code=422, detail="Flag at least one purchase as fraudulent.")
    card_txns = session.exec(
        select(Transaction).where(Transaction.card_id == card.id).order_by(Transaction.occurred_at.desc())
    ).all()

    def existing(descriptor: str) -> Transaction | None:
        """The card's most recent purchase at this merchant: Freeze flags it rather than adding a new one."""
        return next((t for t in card_txns if t.descriptor == descriptor), None)

    # One alert per fraud event: close anything still open.
    for old in session.exec(
        select(Alert).where(Alert.customer_id == customer_id, Alert.status.in_(["open", "calling", "authenticated"]))
    ).all():
        old.status = "closed"
        session.add(old)

    alert = Alert(id=new_id("alt"), card_id=card.id, customer_id=customer_id)
    session.add(alert)
    now = utcnow()
    for item in everyday:
        if existing(item.descriptor):
            continue  # already in the card's history, nothing to change
        preset = MERCHANT_PRESETS[item.descriptor]
        session.add(
            Transaction(
                id=new_id("txn"),
                card_id=card.id,
                descriptor=item.descriptor,
                display_merchant=preset["display_merchant"],
                amount_minor=item.amount_minor,
                currency=item.currency,
                occurred_at=now - timedelta(minutes=item.minutes_ago),
                channel=item.channel or preset["channel"],
                city=preset["city"],
                status="posted",
            )
        )
    for item in items:
        if txn := existing(item.descriptor):
            # The purchase is already in the card's history: flag it, and decline it if it hasn't gone through.
            txn.alert_id = alert.id
            txn.flagged = True
            txn.status = item.status
            txn.amount_minor = item.amount_minor
            txn.currency = item.currency
            session.add(txn)
            continue
        preset = MERCHANT_PRESETS[item.descriptor]
        session.add(
            Transaction(
                id=new_id("txn"),
                card_id=card.id,
                alert_id=alert.id,
                descriptor=item.descriptor,
                display_merchant=preset["display_merchant"],
                amount_minor=item.amount_minor,
                currency=item.currency,
                occurred_at=now - timedelta(minutes=item.minutes_ago),
                channel=item.channel or preset["channel"],
                city=preset["city"],
                status=item.status,
                flagged=True,
            )
        )
    log_event(
        session, alert.id, "alert_raised", "backend",
        flagged=len(items),
        declined=sum(1 for i in items if i.status == "declined"),
        total=money(sum(i.amount_minor for i in items), items[0].currency),
    )
    card.status = "frozen"
    session.add(card)
    log_event(session, alert.id, "card_frozen", "backend", card_last4=card.last4)
    hub.to_app(customer_id, {"type": "card_updated", "card": {"status": "frozen"}})
    hub.state_changed(customer_id)
    return alert


@router.post("/api/scenarios/run")
async def run_scenario(body: ScenarioBody, session: Session = Depends(get_session)):
    alert = raise_alert(session, body.customer_id, body.transactions)
    refusal = None
    if body.auto_call:
        refusal = await calls.dispatch_call(session, alert, trigger="auto_call")
    return {"alert_id": alert.id, "dispatched": body.auto_call and refusal is None, "refusal_reason": refusal}


@router.post("/api/alerts/{alert_id}/call-now")
async def call_now(alert_id: str, session: Session = Depends(get_session)):
    alert = session.get(Alert, alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="alert not found")
    refusal = await calls.dispatch_call(session, alert, trigger="call_now")
    if refusal:
        return JSONResponse({"reason": refusal}, status_code=409)
    return {"dispatched": True}


class ResetBody(BaseModel):
    currency: Currency = "USD"  # the dashboard sends the viewer's local currency for the seed history


@router.post("/api/reset")
async def reset(body: ResetBody | None = None):
    calls.clear_pending_dispatches()
    reset_db((body or ResetBody()).currency)
    from ..db import engine

    with Session(engine) as session:
        settings = get_settings(session)
        settings.test_mode = False  # only simulations use it, and they switch it on themselves
        session.add(settings)
        log_event(session, None, "demo_reset", "backend")
    hub.state_changed("cust_001")
    return {"reset": True}


class SettingsPatch(BaseModel):
    ignore_calling_window: bool | None = None
    retry_delay_minutes: int | None = Field(default=None, ge=1, le=24 * 60)
    test_mode: bool | None = None
    test_auth_response: Literal["approve", "deny", "ignore"] | None = None
    test_unfreeze_response: Literal["approve", "deny", "ignore"] | None = None
    call_mode: Literal["phone", "web"] | None = None


@router.patch("/api/settings")
async def patch_settings(body: SettingsPatch, session: Session = Depends(get_session)):
    settings = get_settings(session)
    changes = body.model_dump(exclude_none=True)
    for key, value in changes.items():
        setattr(settings, key, value)
    session.add(settings)
    log_event(session, None, "settings_changed", "backend", **changes)  # commits
    session.refresh(settings)
    hub.state_changed()
    return settings.model_dump()


@router.post("/api/customers/{customer_id}/clear-opt-out")
async def clear_opt_out(customer_id: str, session: Session = Depends(get_session)):
    customer = session.get(Customer, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="customer not found")
    customer.opted_out = False
    customer.opted_out_at = None
    session.add(customer)
    log_event(session, None, "opt_out_cleared", "backend", customer_id=customer.id)
    hub.state_changed(customer_id)
    return {"opted_out": False}


@router.websocket("/ws/dashboard")
async def dashboard_socket(ws: WebSocket):
    await ws.accept()
    hub.dashboards.add(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        hub.dashboards.discard(ws)


__all__ = ["router", "raise_alert", "ScenarioTransaction", "CARD_ID"]
