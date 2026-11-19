"""Backstop for calls whose end we never heard about.

Normally a call attempt is closed by the agent (it records an outcome) or by LiveKit's `room_finished` and
`participant_left` webhooks. If neither arrives (the webhook isn't set up in LiveKit Cloud, the tunnel was down,
or the agent was restarted mid-call), the attempt would sit "in progress" forever and block the next call.

So every few seconds this asks LiveKit which of the in-progress rooms still exist, and closes the attempts
whose room has gone as `dropped`.
"""

import asyncio
import logging
from datetime import timedelta

from livekit import api
from sqlmodel import Session, select

from . import config, livekit_service
from .db import engine
from .events import log_event
from .models import ContactAttempt, utcnow
from .routes.agent_api import finish_attempt

log = logging.getLogger("room_sweeper")

SWEEP_SECONDS = 15
GRACE = timedelta(seconds=30)  # a brand-new attempt's room may not be listed yet


def close_attempts_for_missing_rooms(session: Session, rooms_checked: list[str], live_rooms: set[str]) -> int:
    """Close in-progress attempts whose room was checked and isn't live any more. Returns how many were closed."""
    closed = 0
    for room in rooms_checked:
        if room in live_rooms:
            continue
        attempt = session.exec(select(ContactAttempt).where(ContactAttempt.room_name == room)).first()
        if attempt is None or attempt.outcome != "in_progress":
            continue
        log_event(session, attempt.alert_id, "livekit_room_gone", "livekit", room=room)
        if finish_attempt(session, attempt, "dropped", "livekit"):
            closed += 1
    return closed


async def sweep_once() -> None:
    with Session(engine) as session:
        cutoff = utcnow() - GRACE
        rooms = [
            a.room_name
            for a in session.exec(
                select(ContactAttempt).where(ContactAttempt.outcome == "in_progress", ContactAttempt.started_at <= cutoff)
            ).all()
            if a.room_name
        ]
    if not rooms:
        return
    async with api.LiveKitAPI(config.LIVEKIT_URL, config.LIVEKIT_API_KEY, config.LIVEKIT_API_SECRET) as lk:
        listed = await lk.room.list_rooms(api.ListRoomsRequest(names=rooms))
    live = {r.name for r in listed.rooms}
    with Session(engine) as session:
        closed = close_attempts_for_missing_rooms(session, rooms, live)
    if closed:
        log.warning(
            "closed %d call attempt(s) whose LiveKit room had gone without a room_finished webhook. "
            "Check the webhook in LiveKit Cloud > Settings > Webhooks (URL %s/livekit/webhook, signed with LIVEKIT_API_KEY).",
            closed,
            config.PUBLIC_BASE_URL,
        )


async def sweep_loop() -> None:
    if not livekit_service.is_configured():
        return
    while True:
        await asyncio.sleep(SWEEP_SECONDS)
        try:
            await sweep_once()
        except Exception:
            log.exception("room sweep failed")
