"""Live status of a call attempt, for the dashboard's Contact attempts table.

`ContactAttempt.outcome` records how a call *ended* (completed, voicemail, dropped...).
`ContactAttempt.status` says what's happening *now*. It comes from two places:

- LiveKit webhooks (routes/livekit_routes.py): the agent joined, the phone or web participant joined or left,
  the room finished.
- The agent (a `call_status` event): things only visible inside the room, such as the SIP participant's
  `sip.callStatus` attribute (dialing, active) and the answering machine detection result. LiveKit doesn't
  send webhooks for attribute changes.

Webhooks and agent events can arrive out of order, so the status only ever moves forwards.
"""

from sqlmodel import Session

from .events import log_event
from .hub import hub
from .models import Alert, ContactAttempt

# status -> rank. A new status is applied only if its rank is at least the current one.
STATUS_RANK = {
    "starting": 1,  # the agent asked to call and the compliance gate allowed it
    "agent_joined": 2,  # webhook: the agent joined the room
    "waiting_for_customer": 3,  # web testing: waiting for someone to join from the browser
    "dialling": 3,  # phone: dialling the customer, until they pick up
    "ringing": 4,
    "answered": 5,  # phone: picked up (sip.callStatus = active)
    "customer_joined": 5,  # web testing: someone joined from the browser
    "screening": 6,  # phone: answering machine detection is listening
    "talking": 7,  # the agent is talking with the customer
    "leaving_voicemail": 7,
    "customer_left": 9,  # webhook: the phone or web participant left
    "ended": 10,  # the attempt has an outcome
}


def set_status(session: Session, attempt: ContactAttempt, status: str, source: str) -> bool:
    """Move an attempt's live status forwards. Returns False if it's unknown, stale or unchanged."""
    if status not in STATUS_RANK or attempt.status == status:
        return False
    if STATUS_RANK[status] < STATUS_RANK.get(attempt.status, 0):
        return False
    attempt.status = status
    session.add(attempt)
    log_event(session, attempt.alert_id, "call_status", source, attempt_no=attempt.attempt_no, status=status)
    alert = session.get(Alert, attempt.alert_id)
    hub.state_changed(alert.customer_id if alert else None)
    return True
