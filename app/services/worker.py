"""The background worker: poll for received tickets and triage them.

The `received` status is the queue: on restart, unprocessed tickets are picked
up again. Each ticket is claimed with a conditional UPDATE before any provider
call, so running more than one worker (several uvicorn processes or replicas on
one database) never triages a ticket twice. One poisoned ticket is contained
(logged, moved to needs_human) and never kills or stalls the loop. There is no
asyncio and no broker; the loop is a plain daemon thread.
"""

import logging
import threading
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import ReplyDraft, Ticket, Triage, utcnow
from app.services.classifier import (
    ReplyDraftFailure,
    TriageFailure,
    TriageOutcome,
    classify_ticket,
    generate_reply_draft,
)
from app.services.llm_client import CircuitBreaker, LlmClient
from app.services.routing import load_rules, resolve_queue

log = logging.getLogger("app.worker")

# How long stop() waits, beyond one poll interval, for an in-flight ticket to finish.
_STOP_GRACE_SECONDS = 5.0


def claim_next_ticket(db: Session, settings: Settings) -> tuple[str, datetime] | None:
    """Atomically claim the oldest received ticket that no live worker holds.

    Returns (ticket_id, claim_timestamp), or None when nothing is claimable. The
    claim is a conditional UPDATE committed before any provider call, so two
    workers (threads, processes, or replicas sharing one database) never triage
    the same ticket concurrently. A claim older than WORKER_CLAIM_TTL_SECONDS is
    treated as abandoned (its worker crashed mid-ticket) and may be retaken, which
    keeps the at-least-once guarantee of decision 5. Every claim adds one to the
    ticket's claim_attempts, which WORKER_MAX_CLAIM_ATTEMPTS caps.
    """
    while True:
        now = utcnow()
        claimable = and_(
            Ticket.status == "received",
            or_(
                Ticket.claimed_at.is_(None),
                Ticket.claimed_at < now - timedelta(seconds=settings.worker_claim_ttl_seconds),
            ),
        )
        ticket_id = db.scalars(
            select(Ticket.id).where(claimable).order_by(Ticket.created_at).limit(1)
        ).first()
        if ticket_id is None:
            db.rollback()
            return None
        result = db.execute(
            update(Ticket)
            .where(Ticket.id == ticket_id, claimable)
            .values(claimed_at=now, claim_attempts=Ticket.claim_attempts + 1)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        if result.rowcount == 1:
            return ticket_id, now
        # Another worker claimed it between the read and the update; try the next.


def _finish(db: Session, ticket_id: str, claimed_at: datetime, **values: object) -> bool:
    """Move a claimed ticket out of received, but only if this worker still owns
    the claim. Returns False when the claim was lost (it expired and another
    worker took the ticket over); the caller must then write nothing else."""
    result = db.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == "received",
            Ticket.claimed_at == claimed_at,
        )
        .values(claimed_at=None, updated_at=utcnow(), **values)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def _claim_lost(db: Session, ticket_id: str) -> bool:
    # Keep the llm_calls rows already flushed: that spend really happened.
    db.commit()
    log.warning("ticket claim lost", extra={"ticket_id": ticket_id})
    return True


def process_next_ticket(db: Session, client: LlmClient, settings: Settings) -> bool:
    """Claim and triage the oldest received ticket. Returns True if one was
    processed.

    A per-ticket failure sets needs_human with a triage_error and is not
    re-raised, so the caller's loop keeps running.
    """
    claim = claim_next_ticket(db, settings)
    if claim is None:
        return False
    ticket_id, claimed_at = claim
    ticket = db.get(Ticket, ticket_id, populate_existing=True)
    if ticket is None:  # pragma: no cover - tickets are never deleted
        return True

    cap = settings.worker_max_claim_attempts
    if cap and ticket.claim_attempts > cap:
        # Every allowed attempt ended without a saved result (typically the final
        # write keeps failing), so another run would only pay the provider again.
        # Hand the ticket to a reviewer instead.
        if not _finish(
            db,
            ticket_id,
            claimed_at,
            status="needs_human",
            queue=settings.default_queue,
            triage_error="attempts_exhausted",
        ):
            return _claim_lost(db, ticket_id)
        db.commit()
        log.error(
            "ticket attempts exhausted",
            extra={
                "ticket_id": ticket_id,
                "error_code": "attempts_exhausted",
                "attempts": cap,
            },
        )
        return True

    try:
        outcome = classify_ticket(
            db,
            client,
            ticket_id=ticket.id,
            subject=ticket.subject,
            sender=ticket.sender,
            channel=ticket.channel,
            body=ticket.body,
        )
    except TriageFailure as failure:
        if not _finish(
            db,
            ticket_id,
            claimed_at,
            status="needs_human",
            queue=settings.default_queue,
            triage_error=failure.reason,
        ):
            return _claim_lost(db, ticket_id)
        db.commit()
        log.info(
            "ticket needs human",
            extra={"ticket_id": ticket_id, "error_code": failure.reason},
        )
        return True
    except Exception:
        # Unexpected failure: roll back, then hand the ticket to a human. Leaving
        # it `received` would make the next poll pick the same oldest ticket at
        # once, retrying it (and paying for provider calls) in a tight loop while
        # every newer ticket waits behind it. triage_error stays NULL: none of its
        # codes fits, and the log line carries the traceback.
        db.rollback()
        log.exception("ticket processing error", extra={"ticket_id": ticket_id})
        try:
            if not _finish(
                db,
                ticket_id,
                claimed_at,
                status="needs_human",
                queue=settings.default_queue,
                triage_error=None,
            ):
                return _claim_lost(db, ticket_id)
            db.commit()
        except Exception:
            # The database itself is failing: leave the ticket and let the loop
            # back off one poll interval instead of spinning. The claim expires
            # after WORKER_CLAIM_TTL_SECONDS and the ticket is retried.
            db.rollback()
            log.exception("ticket fallback failed", extra={"ticket_id": ticket_id})
            return False
        return True

    queue = resolve_queue(
        load_rules(db),
        intent=outcome.result.intent,
        priority=outcome.result.priority,
        sentiment=outcome.result.sentiment,
        default_queue=settings.default_queue,
    )
    if not _finish(db, ticket_id, claimed_at, status="triaged", queue=queue, triage_error=None):
        return _claim_lost(db, ticket_id)
    db.add(
        Triage(
            id=uuid4().hex,
            ticket_id=ticket_id,
            intent=outcome.result.intent,
            priority=outcome.result.priority,
            sentiment=outcome.result.sentiment,
            summary=outcome.result.summary,
            model=settings.llm_model,
            prompt_version=_prompt_version(),
            attempts=outcome.attempts,
        )
    )
    db.commit()
    log.info(
        "ticket triaged",
        extra={"ticket_id": ticket_id, "queue": queue, "attempts": outcome.attempts},
    )

    _generate_draft(db, client, settings, ticket, outcome)
    return True


def _generate_draft(
    db: Session, client: LlmClient, settings: Settings, ticket: Ticket, outcome: TriageOutcome
) -> None:
    """Best-effort suggested reply draft, generated after the ticket is triaged
    and committed. A draft failure never disturbs the triaged ticket: it leaves
    no draft (a human writes one). Cost/latency of the draft calls are still
    recorded as llm_calls rows, exactly like triage."""
    try:
        draft = generate_reply_draft(
            db,
            client,
            ticket_id=ticket.id,
            subject=ticket.subject,
            sender=ticket.sender,
            channel=ticket.channel,
            body=ticket.body,
            intent=outcome.result.intent,
            priority=outcome.result.priority,
            sentiment=outcome.result.sentiment,
            summary=outcome.result.summary,
        )
    except ReplyDraftFailure as failure:
        # Persist the recorded llm_calls rows even though no draft is stored.
        db.commit()
        log.info(
            "reply draft skipped",
            extra={"ticket_id": ticket.id, "error_code": failure.reason},
        )
        return
    except Exception:
        db.rollback()
        log.exception("reply draft error", extra={"ticket_id": ticket.id})
        return

    db.add(
        ReplyDraft(
            id=uuid4().hex,
            ticket_id=ticket.id,
            body=draft.result.reply,
            state="draft",
            model=settings.llm_model,
            prompt_version=_reply_prompt_version(),
            attempts=draft.attempts,
        )
    )
    db.commit()
    log.info("reply draft generated", extra={"ticket_id": ticket.id, "attempts": draft.attempts})


def _prompt_version() -> str:
    from app.prompts import PROMPT_VERSION

    return PROMPT_VERSION


def _reply_prompt_version() -> str:
    from app.prompts import REPLY_PROMPT_VERSION

    return REPLY_PROMPT_VERSION


class Worker:
    """Owns the polling thread and the shared provider client."""

    def __init__(self, settings: Settings, session_factory: sessionmaker[Session]):
        self._settings = settings
        self._session_factory = session_factory
        self._client = LlmClient(settings)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def breaker(self) -> CircuitBreaker:
        """The shared provider client's circuit breaker, exposed for the
        readiness probe."""
        return self._client.breaker

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="triage-worker", daemon=True)
        self._thread.start()
        log.info("worker started", extra={"poll_seconds": self._settings.worker_poll_seconds})

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._settings.worker_poll_seconds + _STOP_GRACE_SECONDS)
            if self._thread.is_alive():
                # Closing the client under an in-flight provider call would fail that
                # ticket over to needs_human. Left alone, the daemon thread either
                # finishes it or dies with the process, and its claim expires so the
                # ticket is retried.
                log.warning("worker stopped mid-ticket; the ticket will be retried")
                return
        self._client.close()
        log.info("worker stopped")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with self._session_factory() as db:
                    processed = process_next_ticket(db, self._client, self._settings)
            except Exception:
                # A loop-level failure (e.g. DB unavailable) must not kill the
                # thread silently; log and back off one interval.
                log.critical("worker loop error", exc_info=True)
                processed = False
            if not processed:
                self._stop.wait(self._settings.worker_poll_seconds)
