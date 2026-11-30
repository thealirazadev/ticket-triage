"""Gold-label JSONL assembly for GET /corrections/export.

Each line carries the ticket fields plus gold labels, using the exact field
names of evals/dataset.jsonl so an exported file loads as eval data without
transformation. Gold labels come from the correction (corrected tickets) or the
machine triage (approved tickets).
"""

import json
from collections.abc import Iterator
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Correction, Ticket, Triage


def _line(ticket: Ticket, intent: str, priority: str, sentiment: str, source: str) -> str:
    return json.dumps(
        {
            "external_id": ticket.external_id,
            "channel": ticket.channel,
            "sender": ticket.sender,
            "subject": ticket.subject,
            "body": ticket.body,
            "intent": intent,
            "priority": priority,
            "sentiment": sentiment,
            "source": source,
        }
    )


def export_lines(db: Session, since: datetime | None) -> Iterator[str]:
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
                _line(ticket, triage.intent, triage.priority, triage.sentiment, "approved"),
            )
        )

    rows.sort(key=lambda row: row[0])
    for _, line in rows:
        yield line + "\n"


def _as_utc(value: datetime) -> datetime:
    """SQLite hands stored UTC timestamps back naive; Postgres returns them aware.
    Normalize so rows from either backend sort together."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
