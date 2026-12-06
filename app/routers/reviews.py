"""Review workflow: pending queue, approve, correct, and gold-label export."""

import logging
from uuid import uuid4

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.deps import get_db, parse_since, require_api_key, settings_dep
from app.errors import InvalidStateError, NotFoundError
from app.models import Correction, Ticket, utcnow
from app.routers.tickets import count_rows, ticket_detail, ticket_list_items
from app.schemas.reviews import CorrectRequest, RetriageOut
from app.schemas.tickets import TicketListOut, TicketOut
from app.services.export import export_lines
from app.services.routing import load_rules, resolve_queue

log = logging.getLogger("app.reviews")

_CORRECTABLE_STATUSES = ("triaged", "needs_human")
_PENDING_STATUSES = _CORRECTABLE_STATUSES
# Fallbacks caused by the provider being down, not by the ticket. A parse
# failure would most likely fail again on the same input, so it stays with a
# reviewer.
_OUTAGE_ERRORS = ("provider_error", "circuit_open")

router = APIRouter(dependencies=[Depends(require_api_key)])


def _get_ticket(db: Session, ticket_id: str) -> Ticket:
    ticket = db.get(Ticket, ticket_id)
    if ticket is None:
        raise NotFoundError("No ticket exists with that id.")
    return ticket


@router.get("/reviews/pending")
def pending_reviews(
    db: Session = Depends(get_db),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> TicketListOut:
    """Tickets awaiting review (triaged or needs_human), oldest first."""
    stmt = select(Ticket).where(Ticket.status.in_(_PENDING_STATUSES))
    total = count_rows(db, stmt)
    rows = db.scalars(stmt.order_by(Ticket.created_at).limit(limit).offset(offset)).all()
    return TicketListOut(
        tickets=ticket_list_items(db, rows),
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/tickets/{ticket_id}/approve")
def approve_ticket(ticket_id: str, db: Session = Depends(get_db)) -> TicketOut:
    """Confirm the machine triage. Valid only from triaged."""
    ticket = _get_ticket(db, ticket_id)
    if ticket.status != "triaged":
        raise InvalidStateError("Only tickets in triaged status can be approved.")
    ticket.status = "approved"
    ticket.updated_at = utcnow()
    db.commit()
    log.info("ticket approved", extra={"ticket_id": ticket.id})
    return ticket_detail(db, ticket)


@router.post("/tickets/{ticket_id}/correct")
def correct_ticket(
    ticket_id: str,
    payload: CorrectRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(settings_dep),
) -> TicketOut:
    """Store gold labels and re-route by them. Valid from triaged or needs_human."""
    ticket = _get_ticket(db, ticket_id)
    if ticket.status not in _CORRECTABLE_STATUSES:
        raise InvalidStateError("Only triaged or needs_human tickets can be corrected.")

    db.add(
        Correction(
            id=uuid4().hex,
            ticket_id=ticket.id,
            intent=payload.intent,
            priority=payload.priority,
            sentiment=payload.sentiment,
            note=payload.note,
        )
    )
    ticket.status = "corrected"
    ticket.queue = resolve_queue(
        load_rules(db),
        intent=payload.intent,
        priority=payload.priority,
        sentiment=payload.sentiment,
        default_queue=settings.default_queue,
    )
    ticket.triage_error = None
    ticket.updated_at = utcnow()
    db.commit()
    log.info("ticket corrected", extra={"ticket_id": ticket.id, "queue": ticket.queue})
    return ticket_detail(db, ticket)


@router.post("/reviews/retriage")
def retriage_outage_tickets(db: Session = Depends(get_db)) -> RetriageOut:
    """Send tickets that fell back during a provider outage back to the worker."""
    result = db.execute(
        update(Ticket)
        .where(Ticket.status == "needs_human", Ticket.triage_error.in_(_OUTAGE_ERRORS))
        .values(
            status="received",
            queue=None,
            triage_error=None,
            claimed_at=None,
            updated_at=utcnow(),
        )
    )
    db.commit()
    requeued = result.rowcount
    log.info("outage tickets requeued", extra={"count": requeued})
    return RetriageOut(requeued=requeued)


@router.get("/corrections/export")
def export_corrections(
    db: Session = Depends(get_db),
    since: str | None = Query(default=None),
) -> StreamingResponse:
    """Stream gold-labeled tickets (approved + corrected) as JSONL."""
    since_dt = parse_since(since)
    return StreamingResponse(export_lines(db, since_dt), media_type="application/x-ndjson")
