"""Call checks. Runs before every call, whoever asks for it.

NOT IMPLEMENTED IN THIS DEMO (a talking point): the compliance rules a real bank would enforce here, such as
- no more than 3 attempts in 72 hours, counting voicemail and no answer;
- an opt-out takes effect immediately;
- only call inside the customer's local calling window (08:00-21:00);
- don't call about an alert that's already resolved or closed.
The dashboard's Compliance panel still shows the inputs (opt-out, calling window), but nothing is enforced.

What stays is an operational guard, not a compliance rule: one call at a time per alert, so a double
click or a second "Call now" can't dial the customer twice at once.
"""

from dataclasses import dataclass
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from .models import Alert, ContactAttempt, Settings, utcnow


@dataclass
class GateResult:
    allowed: bool
    reason: str | None = None

    @classmethod
    def allow(cls) -> "GateResult":
        return cls(True)

    @classmethod
    def refuse(cls, reason: str) -> "GateResult":
        return cls(False, reason)


def check_call_allowed(session: Session, alert: Alert, now: datetime | None = None) -> GateResult:
    in_progress = session.exec(
        select(ContactAttempt).where(ContactAttempt.alert_id == alert.id, ContactAttempt.outcome == "in_progress")
    ).first()
    if in_progress:
        return GateResult.refuse("call_already_in_progress")
    return GateResult.allow()


def customer_local_time(tz: str, now: datetime | None = None) -> datetime:
    now = now or utcnow()
    return now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz))


def in_calling_window(settings: Settings, tz: str, now: datetime | None = None) -> bool:
    local = customer_local_time(tz, now).time()
    start = time.fromisoformat(settings.calling_window_start)
    end = time.fromisoformat(settings.calling_window_end)
    return start <= local < end
