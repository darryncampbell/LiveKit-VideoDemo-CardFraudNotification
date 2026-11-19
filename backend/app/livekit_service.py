"""Everything the backend asks of LiveKit: agent dispatch and webhook verification."""

import asyncio
import json

from livekit import api

from . import config


def is_configured() -> bool:
    return bool(config.LIVEKIT_URL and config.LIVEKIT_API_KEY and config.LIVEKIT_API_SECRET)


def room_name_for(alert_id: str, attempt_no: int) -> str:
    # IDs only: never a phone number, name or card digits.
    return f"fraud-alert-{alert_id}-{attempt_no}"


def job_metadata(alert_id: str, attempt_no: int, test_mode: bool = False, call_mode: str = "phone") -> dict:
    # No phone number or name: the agent fetches what it needs from the backend.
    return {
        "alert_id": alert_id,
        "attempt_no": attempt_no,
        "test_mode": test_mode,
        "call_mode": call_mode,  # "phone": dial the customer; "web": wait for them to join from the browser
        "banking_backend_url": config.PUBLIC_BASE_URL,
    }


async def dispatch_fraud_agent(alert_id: str, attempt_no: int, call_mode: str = "phone") -> tuple[str, str | None]:
    """Explicit agent dispatch: creates the room and asks fraud-alert-agent to join it."""
    room = room_name_for(alert_id, attempt_no)
    async with api.LiveKitAPI(config.LIVEKIT_URL, config.LIVEKIT_API_KEY, config.LIVEKIT_API_SECRET) as lk:
        await lk.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name=config.FRAUD_AGENT_NAME,
                deployment=config.AGENT_DEPLOYMENT,
                room=room,
                metadata=json.dumps(job_metadata(alert_id, attempt_no, call_mode=call_mode)),
            )
        )
        return room, await room_sid(lk, room)


async def room_sid(lk: api.LiveKitAPI, room: str) -> str | None:
    """LiveKit's ID for the room (RM_...). The dispatch creates the room, so it's normally there at once."""
    for _ in range(5):
        try:
            rooms = await lk.room.list_rooms(api.ListRoomsRequest(names=[room]))
        except Exception:
            return None
        if rooms.rooms and rooms.rooms[0].sid:
            return rooms.rooms[0].sid
        await asyncio.sleep(0.2)
    return None


def webhook_receiver() -> api.WebhookReceiver:
    return api.WebhookReceiver(api.TokenVerifier(config.LIVEKIT_API_KEY, config.LIVEKIT_API_SECRET))
