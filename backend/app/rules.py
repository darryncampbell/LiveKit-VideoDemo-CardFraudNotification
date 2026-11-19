"""Hard rules for card actions. The agent can only ask; these functions decide.

- Nothing about the alert is revealed until the customer approves the push in their app,
  and that approval only counts for the call it was sent in.
- The card is unfrozen only after the customer approves it in their app,
  and only if every flagged purchase was recognised.
- Every card action is keyed by (alert_id, action): repeating it returns the first result.
"""

from typing import Callable

from sqlmodel import Session, select

from .db import new_id
from .events import log_event
from .hub import hub
from .models import (
    Alert,
    AppRequest,
    Card,
    CardAction,
    ContactAttempt,
    Dispute,
    Transaction,
    TransactionAnswer,
)


class RuleViolation(Exception):
    """Raised when a request breaks a hard rule. Routes turn it into 403/409."""

    def __init__(self, reason: str, status_code: int = 409):
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


# ---------------------------------------------------------------- idempotency


def run_once(session: Session, alert_id: str, action: str, apply: Callable[[], dict]) -> dict:
    """Apply a card action at most once per alert. A repeat returns the original result."""
    done = session.get(CardAction, (alert_id, action))
    if done is not None:
        return done.result
    result = apply()
    session.add(CardAction(alert_id=alert_id, action=action, result=result))
    session.commit()
    return result


# ---------------------------------------------------------------- authentication


def current_attempt(session: Session, alert_id: str) -> ContactAttempt | None:
    return session.exec(
        select(ContactAttempt).where(
            ContactAttempt.alert_id == alert_id, ContactAttempt.outcome == "in_progress"
        )
    ).first()


def is_authenticated(session: Session, alert: Alert) -> bool:
    """True only if the customer approved the authentication push during the call in progress."""
    attempt = current_attempt(session, alert.id)
    if attempt is None:
        return False
    approved = session.exec(
        select(AppRequest).where(
            AppRequest.alert_id == alert.id,
            AppRequest.attempt_id == attempt.id,
            AppRequest.kind == "authenticate",
            AppRequest.status == "approved",
        )
    ).first()
    return approved is not None


def require_authenticated(session: Session, alert: Alert) -> None:
    if not is_authenticated(session, alert):
        raise RuleViolation("not_authenticated", status_code=403)


# ---------------------------------------------------------------- answers


def flagged_transactions(session: Session, alert_id: str) -> list[Transaction]:
    return list(
        session.exec(
            select(Transaction)
            .where(Transaction.alert_id == alert_id, Transaction.flagged == True)  # noqa: E712
            .order_by(Transaction.occurred_at)
        ).all()
    )


def answers_by_transaction(session: Session, alert_id: str) -> dict[str, TransactionAnswer]:
    rows = session.exec(select(TransactionAnswer).where(TransactionAnswer.alert_id == alert_id)).all()
    return {a.transaction_id: a for a in rows}


# ---------------------------------------------------------------- unfreeze


def check_unfreeze_allowed(session: Session, alert: Alert) -> None:
    """Unfreeze needs authentication AND every flagged purchase answered as recognised."""
    require_authenticated(session, alert)
    if alert.status == "resolved_fraud":
        raise RuleViolation("card_already_cancelled")
    answers = answers_by_transaction(session, alert.id)
    for txn in flagged_transactions(session, alert.id):
        answer = answers.get(txn.id)
        if answer is None:
            raise RuleViolation("not_every_purchase_answered")
        if not answer.recognised:
            raise RuleViolation("purchase_not_recognised")


def apply_unfreeze(session: Session, alert: Alert) -> dict:
    """Called only when the customer approves the unfreeze in their app. Idempotent."""

    def _apply() -> dict:
        card = session.get(Card, alert.card_id)
        if card.status != "frozen":
            return {"unfrozen": False, "card_status": card.status}
        card.status = "active"
        alert.status = "resolved_genuine"
        alert.resolution = "genuine: card unfrozen after app approval"
        session.add_all([card, alert])
        log_event(session, alert.id, "card_unfrozen", "backend", card_status="active")
        hub.to_app(alert.customer_id, {"type": "card_updated", "card": {"status": "active"}})
        return {"unfrozen": True, "card_status": "active"}

    return run_once(session, alert.id, "unfreeze", _apply)


# ---------------------------------------------------------------- fraud


def resolve_fraud(session: Session, alert: Alert) -> dict:
    """Cancel the card, order a replacement, open disputes for unrecognised posted charges. Idempotent."""
    done = session.get(CardAction, (alert.id, "resolve_fraud"))
    if done is not None:
        return done.result

    require_authenticated(session, alert)
    answers = answers_by_transaction(session, alert.id)
    unrecognised = [a.transaction_id for a in answers.values() if not a.recognised]
    if not unrecognised:
        raise RuleViolation("no_unrecognised_purchase")

    def _apply() -> dict:
        card = session.get(Card, alert.card_id)
        card.status = "cancelled"
        card.replacement_ordered = True
        disputes = 0
        for txn in flagged_transactions(session, alert.id):
            if txn.id in unrecognised and txn.status == "posted":
                session.add(Dispute(id=new_id("dsp"), alert_id=alert.id, transaction_id=txn.id))
                disputes += 1
        # Any pending unfreeze request can no longer be approved.
        for req in session.exec(
            select(AppRequest).where(AppRequest.alert_id == alert.id, AppRequest.status == "pending")
        ).all():
            req.status = "expired"
            session.add(req)
        alert.status = "resolved_fraud"
        alert.resolution = f"fraud: card cancelled, replacement ordered, {disputes} dispute(s) opened"
        session.add_all([card, alert])
        log_event(
            session, alert.id, "card_cancelled", "backend",
            replacement_ordered=True, disputes_opened=disputes,
        )
        hub.to_app(alert.customer_id, {"type": "card_updated", "card": {"status": "cancelled"}})
        return {"replacement_ordered": True, "disputes_opened": disputes}

    return run_once(session, alert.id, "resolve_fraud", _apply)
