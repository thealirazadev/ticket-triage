"""Aggregate queries for GET /stats: ticket flow counts and provider spend.

Every figure is computed by the database: counts and sums are aggregates, and
the p95 latency is one ordered lookup at its nearest-rank offset, so the
endpoint never loads llm_calls rows into memory.
"""

import math
from datetime import datetime

from sqlalchemy import case, func, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.models import STATUSES, LlmCall, Ticket, Triage
from app.schemas.stats import LabelBreakdown, LlmStats, StatsOut, TicketCounts

_FAILURE_OUTCOMES = ("timeout", "api_error", "parse_error")


def _nearest_rank(count: int, pct: float) -> int:
    """1-based nearest-rank position of the pct-th percentile among count values."""
    return max(math.ceil(pct / 100 * count), 1)


def _count_where(condition) -> object:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def _llm_stats(db: Session, since: datetime | None) -> LlmStats:
    filters = [LlmCall.created_at >= since] if since is not None else []
    n, ok, failures, input_tokens, output_tokens, cost, latency_total = db.execute(
        select(
            func.count(),
            _count_where(LlmCall.outcome == "ok"),
            _count_where(LlmCall.outcome.in_(_FAILURE_OUTCOMES)),
            func.coalesce(func.sum(LlmCall.input_tokens), 0),
            func.coalesce(func.sum(LlmCall.output_tokens), 0),
            func.coalesce(func.sum(LlmCall.cost_usd), 0),
            func.coalesce(func.sum(LlmCall.latency_ms), 0),
        ).where(*filters)
    ).one()
    p95 = 0
    if n:
        p95 = db.scalar(
            select(LlmCall.latency_ms)
            .where(*filters)
            .order_by(LlmCall.latency_ms)
            .offset(_nearest_rank(n, 95) - 1)
            .limit(1)
        )
    return LlmStats(
        calls=n,
        ok=int(ok),
        failures=int(failures),
        failure_rate=round(int(failures) / n, 4) if n else 0.0,
        input_tokens=int(input_tokens),
        output_tokens=int(output_tokens),
        cost_usd=round(float(cost), 6),
        avg_latency_ms=int(int(latency_total) / n) if n else 0,
        p95_latency_ms=p95 or 0,
    )


def _queue_counts(db: Session, since: datetime | None) -> dict[str, int]:
    stmt = (
        select(Ticket.queue, func.count()).where(Ticket.queue.is_not(None)).group_by(Ticket.queue)
    )
    if since is not None:
        stmt = stmt.where(Ticket.created_at >= since)
    return {queue: count for queue, count in db.execute(stmt).all()}


def _label_counts(
    db: Session, column: InstrumentedAttribute, since: datetime | None
) -> dict[str, int]:
    stmt = select(column, func.count()).group_by(column)
    if since is not None:
        stmt = stmt.where(Triage.created_at >= since)
    return {value: count for value, count in db.execute(stmt).all()}


def compute_stats(db: Session, since: datetime | None, since_raw: str | None) -> StatsOut:
    ticket_stmt = select(Ticket.status, func.count()).group_by(Ticket.status)
    if since is not None:
        ticket_stmt = ticket_stmt.where(Ticket.created_at >= since)
    counts = dict(db.execute(ticket_stmt).all())
    tickets = TicketCounts(
        received=counts.get("received", 0),
        triaged=counts.get("triaged", 0),
        needs_human=counts.get("needs_human", 0),
        approved=counts.get("approved", 0),
        corrected=counts.get("corrected", 0),
        total=sum(counts.get(status, 0) for status in STATUSES),
    )

    queues = _queue_counts(db, since)
    labels = LabelBreakdown(
        intent=_label_counts(db, Triage.intent, since),
        priority=_label_counts(db, Triage.priority, since),
        sentiment=_label_counts(db, Triage.sentiment, since),
    )

    llm = _llm_stats(db, since)
    return StatsOut(tickets=tickets, queues=queues, labels=labels, llm=llm, since=since_raw)
