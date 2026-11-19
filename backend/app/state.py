"""Read models: what the dashboard, the banking app and the agent each get to see."""

from sqlmodel import Session, select

from . import calls, config
from .app_requests import request_json
from .compliance import customer_local_time, in_calling_window
from .db import CARD_ID, CUSTOMER_ID, get_settings
from .events import event_json
from .formatting import local_iso, mask_phone, money, spoken_time, to_iso
from .merchants import DEMO_PURCHASES, MERCHANT_PRESETS
from .models import (
    Alert,
    AppRequest,
    Card,
    ContactAttempt,
    Customer,
    Dispute,
    Event,
    Transaction,
)
from .rules import answers_by_transaction, flagged_transactions


def card_json(card: Card) -> dict:
    return {"id": card.id, "last4": card.last4, "status": card.status, "replacement_ordered": card.replacement_ordered}


def transaction_json(txn: Transaction, tz: str) -> dict:
    return {
        "id": txn.id,
        "descriptor": txn.descriptor,
        "display_merchant": txn.display_merchant,
        "amount_minor": txn.amount_minor,
        "currency": txn.currency,
        "amount_display": money(txn.amount_minor, txn.currency),
        "occurred_at": local_iso(txn.occurred_at, tz),
        "occurred_at_display": spoken_time(txn.occurred_at, tz),
        "channel": txn.channel,
        "city": txn.city,
        "status": txn.status,
        "flagged": txn.flagged,
    }


def latest_alert(session: Session) -> Alert | None:
    return session.exec(select(Alert).order_by(Alert.created_at.desc())).first()


def agent_alert_summary(session: Session, alert: Alert) -> dict:
    """What the agent sees after authentication: last four digits, and each purchase's merchant, amount, time
    and where it happened. Nothing more."""
    customer = session.get(Customer, alert.customer_id)
    card = session.get(Card, alert.card_id)
    answers = answers_by_transaction(session, alert.id)
    txns = []
    for t in flagged_transactions(session, alert.id):
        item = transaction_json(t, customer.timezone)
        item.pop("flagged")
        preset = MERCHANT_PRESETS.get(t.descriptor, {})
        item["where"] = preset.get("where")  # store address, or the website or app for online purchases
        item["answer"] = None if t.id not in answers else ("recognised" if answers[t.id].recognised else "not_recognised")
        txns.append(item)
    return {"alert_id": alert.id, "status": alert.status, "card_last4": card.last4, "card_status": card.status, "flagged_transactions": txns}


def alert_detail(session: Session, alert: Alert, tz: str) -> dict:
    answers = answers_by_transaction(session, alert.id)
    txns = []
    for t in flagged_transactions(session, alert.id):
        item = transaction_json(t, tz)
        a = answers.get(t.id)
        item["answer"] = None if a is None else {"recognised": a.recognised, "via": a.answered_via}
        txns.append(item)
    disputes = session.exec(select(Dispute).where(Dispute.alert_id == alert.id)).all()
    return {
        "id": alert.id,
        "status": alert.status,
        "created_at": to_iso(alert.created_at),
        "resolution": alert.resolution,
        "transactions": txns,
        "disputes": [{"id": d.id, "transaction_id": d.transaction_id} for d in disputes],
    }


def dashboard_state(session: Session) -> dict:
    settings = get_settings(session)
    customer = session.get(Customer, CUSTOMER_ID)
    card = session.get(Card, CARD_ID)
    alert = latest_alert(session)

    alert_body = attempts = requests = None
    if alert:
        alert_body = alert_detail(session, alert, customer.timezone)
        attempts = [
            {
                "id": a.id,
                "attempt_no": a.attempt_no,
                "room_name": a.room_name,
                "room_sid": a.room_sid,
                "status": a.status,
                "started_at": to_iso(a.started_at),
                "ended_at": to_iso(a.ended_at),
                "outcome": a.outcome,
            }
            for a in session.exec(
                select(ContactAttempt).where(ContactAttempt.alert_id == alert.id).order_by(ContactAttempt.attempt_no)
            ).all()
        ]
        requests = [
            request_json(session, r)
            for r in session.exec(
                select(AppRequest).where(AppRequest.alert_id == alert.id).order_by(AppRequest.created_at)
            ).all()
        ]

    local = customer_local_time(customer.timezone)
    events = session.exec(select(Event).order_by(Event.id.desc()).limit(200)).all()
    return {
        "customer": {
            "id": customer.id,
            "first_name": customer.first_name,
            "phone_masked": mask_phone(customer.phone),
            "timezone": customer.timezone,
            "opted_out": customer.opted_out,
            "opted_out_at": to_iso(customer.opted_out_at),
        },
        "card": card_json(card),
        "alert": alert_body,
        "attempts": attempts or [],
        # Dispatched, but the agent hasn't started its attempt yet: shown as a placeholder row.
        "dispatching": dispatching_row(alert, attempts or []),
        "app_requests": requests or [],
        "compliance": {
            "max_attempts": settings.max_attempts,
            "attempt_window_hours": settings.attempt_window_hours,
            "calling_window": f"{settings.calling_window_start}-{settings.calling_window_end}",
            "customer_local_time": local.strftime("%H:%M"),
            "in_calling_window": in_calling_window(settings, customer.timezone),
        },
        "settings": settings.model_dump(),
        # For the "Launch agent console" link.
        "agent_console": {"project_id": config.LIVEKIT_PROJECT_ID},
        "demo_purchases": [
            {**p, "display_merchant": MERCHANT_PRESETS[p["descriptor"]]["display_merchant"]} for p in DEMO_PURCHASES
        ],
        "events": [event_json(e) for e in events],
    }


def dispatching_row(alert, attempts: list[dict]) -> dict | None:
    if alert is None:
        return None
    d = calls.dispatch_in_flight(alert.id)
    if d is None or any(a["room_name"] == d["room_name"] for a in attempts):
        return None
    return {"room_name": d["room_name"], "room_sid": d["room_sid"], "dispatched_at": to_iso(d["at"])}


def app_state(session: Session, customer_id: str) -> dict:
    customer = session.get(Customer, customer_id)
    card = session.exec(select(Card).where(Card.customer_id == customer_id)).first()
    txns = session.exec(
        select(Transaction).where(Transaction.card_id == card.id).order_by(Transaction.occurred_at.desc()).limit(20)
    ).all()
    alerts = session.exec(select(Alert).where(Alert.customer_id == customer_id)).all()
    alert_ids = [a.id for a in alerts]
    open_alerts = {a.id for a in alerts if a.status in ("open", "calling", "authenticated")}
    requests = session.exec(
        select(AppRequest).where(AppRequest.alert_id.in_(alert_ids)).order_by(AppRequest.created_at.desc())
    ).all() if alert_ids else []
    pending = [r for r in requests if r.status == "pending"]
    return {
        "customer": {"first_name": customer.first_name},
        "card": card_json(card),
        "transactions": [
            {**transaction_json(t, customer.timezone), "needs_review": t.flagged and t.alert_id in open_alerts}
            for t in txns
        ],
        "pending_requests": [request_json(session, r) for r in pending],
        # Every push the app has received, newest first, for the "Recent notifications" list.
        "notifications": [request_json(session, r) for r in requests[:10]],
    }
