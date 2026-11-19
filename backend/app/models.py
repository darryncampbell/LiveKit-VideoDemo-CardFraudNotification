"""Data model for Demo Bank.

Card data rule: only the last four digits exist anywhere in this system.
There is no column for a full card number, expiry date or CVV.

Times are stored in UTC.
Money is stored as integer minor units plus an ISO currency code.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Column, JSON
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Customer(SQLModel, table=True):
    id: str = Field(primary_key=True)
    first_name: str
    phone: str  # E.164. Only ever sent to the agent for dialling; never logged.
    timezone: str
    opted_out: bool = False
    opted_out_at: Optional[datetime] = None


class Card(SQLModel, table=True):
    id: str = Field(primary_key=True)
    customer_id: str = Field(foreign_key="customer.id")
    last4: str
    status: str = "active"  # active | frozen | cancelled
    replacement_ordered: bool = False


class Transaction(SQLModel, table=True):
    id: str = Field(primary_key=True)
    card_id: str = Field(foreign_key="card.id")
    alert_id: Optional[str] = Field(default=None, index=True)
    descriptor: str  # as on a statement, e.g. "SQ *BLUEBIRD CAFE"
    display_merchant: str  # e.g. "Bluebird Café, paid through Square"
    amount_minor: int
    currency: str
    occurred_at: datetime
    channel: str  # online | in_person
    city: str
    status: str  # declined | posted
    flagged: bool = False


class Alert(SQLModel, table=True):
    id: str = Field(primary_key=True)
    card_id: str = Field(foreign_key="card.id")
    customer_id: str = Field(foreign_key="customer.id")
    # open | calling | authenticated | resolved_genuine | resolved_fraud | transferred | closed
    status: str = "open"
    created_at: datetime = Field(default_factory=utcnow)
    resolution: Optional[str] = None


class TransactionAnswer(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    alert_id: str = Field(index=True)
    transaction_id: str
    recognised: bool
    answered_via: str  # voice | dtmf
    answered_at: datetime = Field(default_factory=utcnow)


class ContactAttempt(SQLModel, table=True):
    id: str = Field(primary_key=True)
    alert_id: str = Field(index=True)
    attempt_no: int
    channel: str = "call"
    room_name: str
    room_sid: Optional[str] = None  # LiveKit's room ID (RM_...), looked up when the agent is dispatched
    started_at: datetime = Field(default_factory=utcnow)
    ended_at: Optional[datetime] = None
    # in_progress | completed | voicemail | no_answer | busy | failed | not_cardholder
    # | auth_failed | opted_out | transferred | dropped
    outcome: str = "in_progress"
    # What's happening now (see call_status.py): starting, agent_joined, dialling, answered, talking, ended...
    status: str = "starting"


class AppRequest(SQLModel, table=True):
    """A push to the banking app. Authentication is scoped to the call attempt it was sent in."""

    id: str = Field(primary_key=True)
    alert_id: str = Field(index=True)
    attempt_id: Optional[str] = None
    kind: str  # authenticate | unfreeze
    status: str = "pending"  # pending | approved | denied | expired
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime
    responded_at: Optional[datetime] = None


class Dispute(SQLModel, table=True):
    id: str = Field(primary_key=True)
    alert_id: str = Field(index=True)
    transaction_id: str
    created_at: datetime = Field(default_factory=utcnow)


class CardAction(SQLModel, table=True):
    """Idempotency ledger: every card action is keyed by (alert_id, action)."""

    alert_id: str = Field(primary_key=True)
    action: str = Field(primary_key=True)  # unfreeze | resolve_fraud
    result: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)


class Event(SQLModel, table=True):
    """Audit trail and the dashboard's event log. `data` must never contain PII."""

    id: Optional[int] = Field(default=None, primary_key=True)
    alert_id: Optional[str] = Field(default=None, index=True)
    source: str  # backend | agent | app | livekit
    type: str
    data: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)


class Settings(SQLModel, table=True):
    id: int = Field(default=1, primary_key=True)
    max_attempts: int = 3
    attempt_window_hours: int = 72
    calling_window_start: str = "08:00"  # customer local time
    calling_window_end: str = "21:00"
    ignore_calling_window: bool = True  # demo only; on by default so you can record at any hour
    retry_delay_minutes: int = 2  # talking point only: there are no automatic retries in the demo
    test_mode: bool = False
    test_auth_response: str = "approve"  # approve | deny | ignore
    test_unfreeze_response: str = "approve"
    # How the agent reaches the customer: "phone" dials them; "web" waits for them to join the room
    # from the browser (the LiveKit Agent Console). Sent to the agent in the job metadata.
    call_mode: str = "phone"
