"""LiveKit webhooks: track each call's live status, and detect calls that end or drop."""

import logging

from fastapi import APIRouter, HTTPException, Request
from google.protobuf import json_format
from livekit import api
from sqlmodel import Session, select

from .. import livekit_service
from ..call_status import set_status
from ..db import engine
from ..events import log_event
from ..models import ContactAttempt
from .agent_api import finish_attempt

Kind = api.ParticipantInfo.Kind
# sip.callStatus attribute -> our status
SIP_STATUS = {"dialing": "dialling", "ringing": "ringing", "active": "answered", "automation": "answered"}

log = logging.getLogger("livekit")
router = APIRouter()


@router.post("/livekit/webhook")
async def livekit_webhook(request: Request):
    body = (await request.body()).decode()
    auth = request.headers.get("Authorization", "")
    try:
        event = livekit_service.webhook_receiver().receive(body, auth)  # verifies the signature
    except Exception:
        # Demo convenience: LiveKit Cloud may sign webhooks with a different API key from LIVEKIT_API_KEY.
        # Accept them anyway, with a warning. In production, reject them (401): otherwise anyone who can
        # reach this URL can fake call events.
        log.warning(
            "webhook signature didn't verify against LIVEKIT_API_KEY; accepting it anyway (demo only). "
            "To fix, sign webhooks in LiveKit Cloud > Settings > Webhooks with the same key as LIVEKIT_API_KEY."
        )
        try:
            event = json_format.Parse(body, api.WebhookEvent(), ignore_unknown_fields=True)
        except Exception:
            raise HTTPException(status_code=400, detail="not a LiveKit webhook event")

    room = event.room.name if event.HasField("room") else ""
    if not room.startswith("fraud-alert-"):
        return {"ok": True}

    kind = event.participant.kind if event.HasField("participant") else None
    is_customer = kind in (Kind.SIP, Kind.STANDARD)  # the phone call, or someone joining from the browser

    with Session(engine) as session:
        attempt = session.exec(select(ContactAttempt).where(ContactAttempt.room_name == room)).first()
        if attempt is None:
            return {"ok": True}

        # Live status for the dashboard.
        if event.event == "participant_joined":
            if kind == Kind.AGENT:
                set_status(session, attempt, "agent_joined", "livekit")
            elif kind == Kind.SIP:
                sip_status = event.participant.attributes.get("sip.callStatus", "dialing")
                set_status(session, attempt, SIP_STATUS.get(sip_status, "dialling"), "livekit")
            elif kind == Kind.STANDARD:
                set_status(session, attempt, "customer_joined", "livekit")
        elif event.event == "participant_left" and is_customer:
            set_status(session, attempt, "customer_left", "livekit")

        # The customer left or the room closed while the call was still in progress: it dropped.
        if attempt.outcome == "in_progress" and (
            (event.event == "participant_left" and is_customer) or event.event == "room_finished"
        ):
            # Card actions are idempotent and decided by the backend, so a dropped
            # call can never leave a card half-changed. We only close the attempt.
            log_event(session, attempt.alert_id, f"livekit_{event.event}", "livekit", room=room)
            finish_attempt(session, attempt, "dropped", "livekit")
    return {"ok": True}
