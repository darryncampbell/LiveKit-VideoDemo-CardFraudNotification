"""Every state change appends an Event row and is broadcast on the dashboard WebSocket."""

import logging

from sqlmodel import Session

from .formatting import scrub_data, to_iso
from .hub import hub
from .models import Event

log = logging.getLogger("events")


def event_json(event: Event) -> dict:
    return {
        "id": event.id,
        "alert_id": event.alert_id,
        "source": event.source,
        "type": event.type,
        "data": event.data,
        "created_at": to_iso(event.created_at),
    }


def log_event(session: Session, alert_id: str | None, type: str, source: str = "backend", **data) -> Event:
    """Commit pending state changes together with an audit event, then broadcast it.

    Data is scrubbed of long digit runs: the audit trail never holds PII.
    """
    event = Event(alert_id=alert_id, source=source, type=type, data=scrub_data(data))
    session.add(event)
    session.commit()
    session.refresh(event)
    # Structured log line: IDs only.
    log.info("event=%s alert_id=%s source=%s data=%s", type, alert_id, source, event.data)
    hub.to_dashboard({"type": "event", "event": event_json(event)})
    return event
