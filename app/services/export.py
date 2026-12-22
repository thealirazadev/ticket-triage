"""Gold-label JSONL assembly for GET /corrections/export.

Each line carries the ticket fields plus gold labels, using the exact field
names of evals/dataset.jsonl so an exported file loads as eval data without
transformation. Gold labels come from the correction (corrected tickets) or the
machine triage (approved tickets).

The lines carry real customer text. With ``redact`` the sender becomes a fixed
placeholder and email addresses and phone-like numbers in the subject and body
are masked, so the file is safer to add to a shared or public eval set. Names
and other free-text details are not detected; review the lines before
committing them.
"""

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Correction, Ticket, Triage

REDACTED_SENDER = "customer@example.com"
REDACTED_EMAIL = "redacted@example.com"
REDACTED_NUMBER = "[number]"

# \w, not [A-Za-z0-9]: an address with a non-ASCII local part or domain (josé@example.com,
# user@exämple.de) is just as personal, and an ASCII-only class left it in the file unmasked.
_EMAIL = re.compile(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)+")
# A run of at least eight digits, optionally led by + and broken by spaces, dots,
# dashes, or parentheses: phone numbers, and card or account numbers as well.
_PHONE = re.compile(r"\+?\d(?:[\s().-]*\d){7,}")


def redact_text(text: str) -> str:
    """Mask email addresses and phone-like digit runs in free text."""
    return _PHONE.sub(REDACTED_NUMBER, _EMAIL.sub(REDACTED_EMAIL, text))


def _line(
    ticket: Ticket,
    intent: str,
    priority: str,
    sentiment: str,
    source: str,
    redact: bool = False,
) -> str:
    clean = redact_text if redact else (lambda text: text)
    return json.dumps(
        {
            "external_id": ticket.external_id,
            "channel": ticket.channel,
            "sender": REDACTED_SENDER if redact else ticket.sender,
            "subject": clean(ticket.subject),
            "body": clean(ticket.body),
            "intent": intent,
            "priority": priority,
            "sentiment": sentiment,
            "source": source,
        }
    )


def export_lines(db: Session, since: datetime | None, redact: bool = False) -> Iterator[str]:
    """Yield JSONL lines for corrected and approved tickets, oldest first.

    ``since`` (timezone-aware UTC) is applied in SQL against the correction time
    or the approval time, so the comparison is done by the database in the
    column's own type instead of mixing naive and aware datetimes in Python.
    All rows are gathered and sorted before the first line is yielded, so the
    stream does not depend on the request session staying open.
    """
    rows: list[tuple[datetime, str]] = []

    corrected = (
        select(Ticket, Correction)
        .join(Correction, Correction.ticket_id == Ticket.id)
        .where(Ticket.status == "corrected")
    )
    if since is not None:
        corrected = corrected.where(Correction.created_at >= since)
    for ticket, correction in db.execute(corrected):
        rows.append(
            (
                _as_utc(correction.created_at),
                _line(
                    ticket,
                    correction.intent,
                    correction.priority,
                    correction.sentiment,
                    "corrected",
                    redact,
                ),
            )
        )

    approved = (
        select(Ticket, Triage)
        .join(Triage, Triage.ticket_id == Ticket.id)
        .where(Ticket.status == "approved")
    )
    if since is not None:
        approved = approved.where(Ticket.updated_at >= since)
    for ticket, triage in db.execute(approved):
        rows.append(
            (
                _as_utc(ticket.updated_at),
                _line(ticket, triage.intent, triage.priority, triage.sentiment, "approved", redact),
            )
        )

    rows.sort(key=lambda row: row[0])
    for _, line in rows:
        yield line + "\n"


def _as_utc(value: datetime) -> datetime:
    """SQLite hands stored UTC timestamps back naive; Postgres returns them aware.
    Normalize so rows from either backend sort together."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
