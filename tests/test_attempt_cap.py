"""A ticket whose triage keeps failing to save is not re-run forever.

The worker counts claims per ticket. When the post-triage write fails every
time (here: a row the database refuses), each retry after the claim TTL paid
for new provider calls. WORKER_MAX_CLAIM_ATTEMPTS caps that: the claim after
the last allowed attempt moves the ticket to needs_human with
triage_error = attempts_exhausted, without calling the provider again.
"""

import httpx
import pytest
from sqlalchemy.exc import IntegrityError

from app.models import Ticket, Triage
from app.services import worker
from app.services.worker import process_next_ticket
from tests.conftest import chat_response, triage_json


def _received_ticket(db, external_id="cap-1", **overrides):
    fields = {
        "id": external_id.replace("-", ""),
        "external_id": external_id,
        "channel": "web",
        "sender": "a@b.com",
        "subject": "Locked out",
        "body": "I reset my password and cannot log in.",
        "status": "received",
    }
    fields.update(overrides)
    ticket = Ticket(**fields)
    db.add(ticket)
    db.commit()
    return ticket


def _refused_triage(**values):
    # A value the CHECK constraint refuses on SQLite and Postgres alike, so the
    # post-triage commit fails the same way on every attempt.
    values["intent"] = "not-a-label"
    return Triage(**values)


@pytest.fixture
def counting_client(make_llm_client):
    calls = {"n": 0}

    def handler(_request):
        calls["n"] += 1
        return httpx.Response(200, json=chat_response(triage_json()))

    return make_llm_client(handler), calls


def test_failing_save_stops_after_the_attempt_cap(db, settings, counting_client, monkeypatch):
    client, calls = counting_client
    ticket = _received_ticket(db)
    monkeypatch.setattr(worker, "Triage", _refused_triage)
    monkeypatch.setattr(settings, "worker_max_claim_attempts", 3)
    # Every claim is immediately stale, standing in for the TTL passing.
    monkeypatch.setattr(settings, "worker_claim_ttl_seconds", -1.0)

    for _ in range(3):
        with pytest.raises(IntegrityError):
            process_next_ticket(db, client, settings)
        db.rollback()
    assert calls["n"] == 3

    assert process_next_ticket(db, client, settings) is True
    assert calls["n"] == 3  # no provider call for the exhausted ticket

    db.refresh(ticket)
    assert ticket.status == "needs_human"
    assert ticket.triage_error == "attempts_exhausted"
    assert ticket.queue == settings.default_queue
    assert ticket.claimed_at is None
    # Visible to reviewers, and never claimed again.
    assert process_next_ticket(db, client, settings) is False


def test_exhausted_ticket_is_listed_for_review(
    client, db, session_factory, settings, make_llm_client, monkeypatch
):
    ticket = _received_ticket(db)
    monkeypatch.setattr(settings, "worker_max_claim_attempts", 1)
    monkeypatch.setattr(settings, "worker_claim_ttl_seconds", -1.0)
    assert worker.claim_next_ticket(db, settings) is not None  # attempt 1, then a crash

    llm = make_llm_client(lambda _r: httpx.Response(200, json=chat_response(triage_json())))
    with session_factory() as other:
        assert process_next_ticket(other, llm, settings) is True

    body = client.get("/reviews/pending").json()
    listed = {t["id"]: t for t in body["tickets"]}
    assert listed[ticket.id]["status"] == "needs_human"
    assert listed[ticket.id]["triage_error"] == "attempts_exhausted"


def test_successful_triage_within_the_cap_is_unaffected(db, settings, counting_client, monkeypatch):
    client, calls = counting_client
    ticket = _received_ticket(db)
    monkeypatch.setattr(settings, "worker_max_claim_attempts", 1)
    assert process_next_ticket(db, client, settings) is True
    db.refresh(ticket)
    assert ticket.status == "triaged"
    assert ticket.claim_attempts == 1


def test_zero_means_no_cap(db, settings, counting_client, monkeypatch):
    client, calls = counting_client
    ticket = _received_ticket(db)
    monkeypatch.setattr(worker, "Triage", _refused_triage)
    monkeypatch.setattr(settings, "worker_max_claim_attempts", 0)
    monkeypatch.setattr(settings, "worker_claim_ttl_seconds", -1.0)

    for _ in range(5):
        with pytest.raises(IntegrityError):
            process_next_ticket(db, client, settings)
        db.rollback()
    assert calls["n"] == 5
    db.refresh(ticket)
    assert ticket.status == "received"
    assert ticket.claim_attempts == 5


def test_default_cap_is_three(settings):
    assert settings.worker_max_claim_attempts == 3


def test_retriage_resets_the_attempt_count(client, db, settings):
    ticket = _received_ticket(
        db, status="needs_human", queue="general", triage_error="provider_error"
    )
    db.execute(Ticket.__table__.update().where(Ticket.id == ticket.id).values(claim_attempts=3))
    db.commit()

    assert client.post("/reviews/retriage").json() == {"requeued": 1}
    db.refresh(ticket)
    assert ticket.status == "received"
    assert ticket.claim_attempts == 0


def test_retriage_leaves_exhausted_tickets_for_a_reviewer(client, db):
    ticket = _received_ticket(
        db, status="needs_human", queue="general", triage_error="attempts_exhausted"
    )
    assert client.post("/reviews/retriage").json() == {"requeued": 0}
    db.refresh(ticket)
    assert ticket.status == "needs_human"


def test_migration_keeps_existing_tickets_and_downgrades_cleanly(settings):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    engine = create_engine(settings.database_url)
    try:
        command.downgrade(cfg, "0004")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO tickets (id, external_id, channel, sender, subject, body,"
                    " status, created_at, updated_at) VALUES ('m1', 'm-1', 'web', 'a@b.com',"
                    " 's', 'b', 'received', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
        command.upgrade(cfg, "head")
        with engine.begin() as conn:
            assert conn.execute(text("SELECT claim_attempts FROM tickets")).scalar() == 0
            conn.execute(
                text(
                    "UPDATE tickets SET status = 'needs_human',"
                    " triage_error = 'attempts_exhausted'"
                )
            )
        command.downgrade(cfg, "0004")
        with engine.begin() as conn:
            row = conn.execute(text("SELECT status, triage_error FROM tickets")).one()
        assert tuple(row) == ("needs_human", None)
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()
