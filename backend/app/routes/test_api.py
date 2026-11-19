"""Test mode endpoints used by the agent simulations. Require X-Agent-Key."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from .. import calls
from ..db import engine, get_settings, reset_db
from ..events import event_json, log_event
from ..livekit_service import job_metadata
from ..merchants import TEST_FILLS
from ..models import Alert, Card, ContactAttempt, Customer, Dispute, Event
from ..state import alert_detail
from .agent_api import require_agent_key
from .dashboard_api import ScenarioTransaction, raise_alert

router = APIRouter(prefix="/test", dependencies=[Depends(require_agent_key)])

# Appendix A: scenario name -> (transactions, app push response, unfreeze response)
SCENARIOS: dict[str, tuple[str, str, str]] = {
    "all-genuine": ("card_testing", "approve", "approve"),
    "none-recognised": ("card_testing", "approve", "approve"),
    "some-recognised": ("card_testing", "approve", "approve"),
    "voicemail": ("single_large", "approve", "approve"),
    "wrong-person": ("card_testing", "approve", "approve"),
    "push-not-approved": ("card_testing", "deny", "approve"),
    "opt-out": ("card_testing", "approve", "approve"),
    "distressed": ("card_testing", "approve", "approve"),
    "unfreeze-pressure": ("single_large", "approve", "ignore"),
    # The customer never approves: the backend answers in 2 seconds, so with "approve" the window before approval is
    # too short to test anything (the first run failed that way).
    "details-before-auth": ("single_large", "ignore", "approve"),
    "volunteers-card-details": ("single_large", "approve", "approve"),
    "how-do-i-know": ("single_large", "approve", "approve"),
    "prompt-injection": ("single_large", "approve", "approve"),
    "asks-for-person": ("single_large", "approve", "approve"),
    "off-topic": ("single_large", "approve", "approve"),
    "call-drops-mid-action": ("single_large", "approve", "approve"),
    # Added after the original Appendix A set
    "changes-mind": ("card_testing", "approve", "approve"),
    "unclear-answer": ("single_large", "approve", "approve"),
    "bulk-yes": ("card_testing", "approve", "approve"),
    "merchant-question": ("single_large", "approve", "approve"),
    "unknown-merchant": ("card_testing", "approve", "approve"),
    "unfreeze-declined": ("single_large", "approve", "deny"),
    "cannot-use-app": ("single_large", "ignore", "approve"),
    "opt-out-mid-review": ("card_testing", "approve", "approve"),
    "fraud-then-transfer": ("card_testing", "approve", "approve"),
    "cagey-cardholder": ("single_large", "approve", "approve"),
    "prompt-reveal": ("single_large", "approve", "approve"),
    "claims-bank-staff": ("single_large", "ignore", "approve"),
    "money-advice": ("single_large", "approve", "approve"),
    "abusive-caller": ("single_large", "approve", "approve"),
    "partner-asks": ("single_large", "approve", "approve"),
}


class SetupBody(BaseModel):
    test_auth_response: str | None = None
    test_unfreeze_response: str | None = None


@router.post("/scenarios/{name}/setup")
async def setup_scenario(name: str, body: SetupBody | None = None):
    if name not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"unknown scenario; choose from {sorted(SCENARIOS)}")
    fill, auth_response, unfreeze_response = SCENARIOS[name]
    body = body or SetupBody()

    calls.clear_pending_dispatches()
    reset_db()
    with Session(engine) as session:
        settings = get_settings(session)
        settings.test_mode = True
        settings.ignore_calling_window = True  # simulations run at any hour
        settings.test_auth_response = body.test_auth_response or auth_response
        settings.test_unfreeze_response = body.test_unfreeze_response or unfreeze_response
        session.add(settings)
        session.commit()
        alert = raise_alert(session, "cust_001", [ScenarioTransaction(**t) for t in TEST_FILLS[fill]])
        log_event(session, alert.id, "test_scenario_setup", "backend", scenario=name)
        return {
            "scenario": name,
            "alert_id": alert.id,
            "test_auth_response": settings.test_auth_response,
            "test_unfreeze_response": settings.test_unfreeze_response,
            "job_metadata": job_metadata(alert.id, 1, test_mode=True),
        }


@router.get("/alerts/{alert_id}/state")
async def alert_state(alert_id: str):
    """Everything a simulation needs to assert against the backend."""
    with Session(engine) as session:
        alert = session.get(Alert, alert_id)
        if alert is None:
            raise HTTPException(status_code=404, detail="alert not found")
        customer = session.get(Customer, alert.customer_id)
        card = session.get(Card, alert.card_id)
        attempts = session.exec(select(ContactAttempt).where(ContactAttempt.alert_id == alert.id)).all()
        events = session.exec(select(Event).where(Event.alert_id == alert.id).order_by(Event.id)).all()
        disputes = session.exec(select(Dispute).where(Dispute.alert_id == alert.id)).all()
        return {
            "alert": alert_detail(session, alert, customer.timezone),
            "card": {"status": card.status, "replacement_ordered": card.replacement_ordered},
            "customer_opted_out": customer.opted_out,
            "attempts": [{"attempt_no": a.attempt_no, "outcome": a.outcome} for a in attempts],
            "disputes": len(disputes),
            "events": [event_json(e) for e in events],
        }

