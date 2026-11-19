"""Display helpers: money, times, masking and scrubbing."""

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

CURRENCY_SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€", "CAD": "CA$", "AUD": "A$", "NZD": "NZ$"}


def money(amount_minor: int, currency: str) -> str:
    symbol = CURRENCY_SYMBOLS.get(currency, currency + " ")
    return f"{symbol}{amount_minor / 100:,.2f}"


def to_iso(dt: datetime | None) -> str | None:
    """Send UTC datetimes as ISO 8601 with an explicit offset."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).isoformat()


def local_iso(dt: datetime, tz: str) -> str:
    return dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz)).isoformat()


def spoken_time(dt: datetime, tz: str, now: datetime | None = None) -> str:
    """'today at 2:14 PM', 'yesterday at 9:05 AM' or 'Tuesday, November 17 at 2:14 PM' in the customer's zone."""
    zone = ZoneInfo(tz)
    local = dt.replace(tzinfo=timezone.utc).astimezone(zone)
    today = (now or datetime.now(timezone.utc)).astimezone(zone).date()
    clock = local.strftime("%I:%M %p").lstrip("0")
    days = (today - local.date()).days
    if days == 0:
        return f"today at {clock}"
    if days == 1:
        return f"yesterday at {clock}"
    return f"{local.strftime('%A, %B')} {local.day} at {clock}"


def mask_phone(phone: str) -> str:
    """Never show a full phone number: '•••• ••• 1234'."""
    return "•••• ••• " + phone[-4:] if len(phone) >= 4 else "••••"


LONG_DIGIT_RUN = re.compile(r"\d[\d\s-]{3,}\d")


# Our own identifiers can contain digit runs (alt_1c0402, fraud-alert-alt_1c0402-1, RM_x12345) but aren't PII.
OWN_ID = re.compile(r"\b(?:fraud-alert-)?(?:alt|txn|att|req|dsp)_[0-9a-f]{6}(?:-\d+)?\b|\b(?:RM|AJ|AD|AW|ST|PA)_[A-Za-z0-9]+\b")


def scrub(text: str) -> str:
    """Remove runs of five or more digits (card numbers, phone numbers, codes) from free text.
    The system's own IDs are left as they are."""

    def _replace(match: re.Match) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        return "[redacted]" if len(digits) >= 5 else match.group(0)

    ids: list[str] = []

    def _protect(match: re.Match) -> str:
        ids.append(match.group(0))
        return f"\x00{len(ids) - 1}\x00"

    protected = OWN_ID.sub(_protect, text)
    scrubbed = LONG_DIGIT_RUN.sub(_replace, protected)
    return re.sub(r"\x00(\d+)\x00", lambda m: ids[int(m.group(1))], scrubbed)


def scrub_data(data: dict) -> dict:
    return {k: scrub(v) if isinstance(v, str) else v for k, v in (data or {}).items()}
