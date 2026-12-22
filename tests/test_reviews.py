"""Review workflow: pending ordering, approve/correct state machine, export."""

import json
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select

from app.models import Correction, Ticket, Triage
from app.services.export import export_lines
from app.services.worker import process_next_ticket
from tests.conftest import ok_handler


def _triaged(db, ext, *, intent="bug", priority="P3", sentiment="neutral", created_at=None):
    ticket = Ticket(
        id=uuid4().hex,
        external_id=ext,
        channel="web",
        sender="a@b.com",
        subject="Something broke",
        body="Details of the problem go here.",
        status="triaged",
        queue="technical",
        created_at=created_at or datetime.now(UTC),
    )
    db.add(ticket)
    db.flush()
    db.add(
        Triage(
            id=uuid4().hex,
            ticket_id=ticket.id,
            intent=intent,
            priority=priority,
            sentiment=sentiment,
            summary="A short machine summary of the ticket.",
            model="example-model-id",
            prompt_version="1",
            attempts=1,
        )
    )
    db.commit()
    return ticket


def _needs_human(db, ext, *, created_at=None, triage_error="parse_failed"):
    ticket = Ticket(
        id=uuid4().hex,
        external_id=ext,
        channel="web",
        sender="a@b.com",
        subject="Unclassifiable",
        body="The provider could not classify this.",
        status="needs_human",
        queue="general",
        triage_error=triage_error,
        created_at=created_at or datetime.now(UTC),
    )
    db.add(ticket)
    db.commit()
    return ticket


def test_pending_lists_oldest_first_with_error_visible(client, db):
    old = datetime.now(UTC) - timedelta(hours=2)
    _triaged(db, "t-old", created_at=old)
    _needs_human(db, "t-new", created_at=datetime.now(UTC))

    body = client.get("/reviews/pending").json()
    assert body["total"] == 2
    assert [t["external_id"] for t in body["tickets"]] == ["t-old", "t-new"]
    needs_human = body["tickets"][1]
    assert needs_human["triage"] is None
    assert needs_human["triage_error"] == "parse_failed"


def test_approve_transitions_and_leaves_pending(client, db):
    ticket = _triaged(db, "t-ap")
    response = client.post(f"/tickets/{ticket.id}/approve")
    assert response.status_code == 200
    assert response.json()["status"] == "approved"
    pending = client.get("/reviews/pending").json()
    assert all(t["id"] != ticket.id for t in pending["tickets"])


def test_approve_again_is_409(client, db):
    ticket = _triaged(db, "t-ap2")
    client.post(f"/tickets/{ticket.id}/approve")
    again = client.post(f"/tickets/{ticket.id}/approve")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "invalid_state"


def test_approve_needs_human_is_409(client, db):
    ticket = _needs_human(db, "t-nh")
    response = client.post(f"/tickets/{ticket.id}/approve")
    assert response.status_code == 409


def test_approve_unknown_id_is_404(client):
    assert client.post("/tickets/nope/approve").status_code == 404


def test_correct_needs_human_reroutes_and_stores_snapshot(client, db):
    ticket = _needs_human(db, "t-corr")
    response = client.post(
        f"/tickets/{ticket.id}/correct",
        json={
            "intent": "account_access",
            "priority": "P2",
            "sentiment": "negative",
            "note": "Locked out, not a parse issue.",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "corrected"
    assert body["queue"] == "security"  # account_access -> security seeded rule
    assert body["correction"]["intent"] == "account_access"
    assert body["correction"]["note"] == "Locked out, not a parse issue."
    assert body["triage_error"] is None


def test_correct_triaged_reroutes_by_priority(client, db):
    ticket = _triaged(db, "t-corr2", intent="bug", priority="P3")
    response = client.post(
        f"/tickets/{ticket.id}/correct",
        json={"intent": "bug", "priority": "P1", "sentiment": "negative"},
    )
    assert response.json()["queue"] == "urgent"  # P1 -> urgent


def test_second_correct_is_409(client, db):
    ticket = _triaged(db, "t-corr3")
    labels = {"intent": "bug", "priority": "P3", "sentiment": "neutral"}
    client.post(f"/tickets/{ticket.id}/correct", json=labels)
    again = client.post(f"/tickets/{ticket.id}/correct", json=labels)
    assert again.status_code == 409


def test_correct_missing_label_is_422(client, db):
    ticket = _triaged(db, "t-corr4")
    response = client.post(
        f"/tickets/{ticket.id}/correct", json={"intent": "bug", "priority": "P3"}
    )
    assert response.status_code == 422


def test_correct_unknown_id_is_404(client):
    response = client.post(
        "/tickets/nope/correct",
        json={"intent": "bug", "priority": "P3", "sentiment": "neutral"},
    )
    assert response.status_code == 404


def test_correct_oversized_note_is_422_in_error_envelope(client, db):
    ticket = _triaged(db, "t-corr5")
    response = client.post(
        f"/tickets/{ticket.id}/correct",
        json={"intent": "bug", "priority": "P3", "sentiment": "neutral", "note": "x" * 1001},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    # The oversized correction is rejected, so the ticket stays reviewable.
    assert client.get(f"/tickets/{ticket.id}").json()["status"] == "triaged"


def test_export_covers_approved_and_corrected(client, db):
    approved = _triaged(db, "t-exp-a", intent="billing", priority="P2", sentiment="negative")
    client.post(f"/tickets/{approved.id}/approve")
    corrected = _needs_human(db, "t-exp-c")
    client.post(
        f"/tickets/{corrected.id}/correct",
        json={"intent": "refund", "priority": "P3", "sentiment": "negative"},
    )

    response = client.get("/corrections/export")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    lines = [json.loads(line) for line in response.text.splitlines() if line]
    by_source = {line["source"]: line for line in lines}
    assert set(by_source) == {"approved", "corrected"}
    assert by_source["approved"]["intent"] == "billing"  # from the triage
    assert by_source["corrected"]["intent"] == "refund"  # from the correction
    # Field names match the eval dataset shape.
    expected_keys = {
        "external_id",
        "channel",
        "sender",
        "subject",
        "body",
        "intent",
        "priority",
        "sentiment",
        "source",
    }
    assert set(lines[0]) == expected_keys


def test_export_roundtrips_into_eval_loader(client, db, tmp_path):
    ticket = _triaged(db, "t-rt", intent="bug", priority="P1", sentiment="negative")
    client.post(f"/tickets/{ticket.id}/approve")
    exported = client.get("/corrections/export").text

    from evals.run import load_dataset

    path = tmp_path / "extra.jsonl"
    path.write_text(exported)
    rows = load_dataset(str(path))
    assert rows[0]["intent"] == "bug"
    assert rows[0]["external_id"] == "t-rt"


def test_export_since_filter(client, db):
    old = _triaged(db, "t-old-exp", created_at=datetime.now(UTC) - timedelta(days=2))
    client.post(f"/tickets/{old.id}/approve")
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    response = client.get("/corrections/export", params={"since": future})
    assert response.status_code == 200
    assert response.text.strip() == ""


def test_export_empty_database(client):
    response = client.get("/corrections/export")
    assert response.status_code == 200
    assert response.text == ""


def test_export_since_with_offset_is_compared_in_utc(client, db):
    early = _triaged(db, "t-early")
    late = _triaged(db, "t-late")
    client.post(f"/tickets/{early.id}/approve")
    client.post(f"/tickets/{late.id}/approve")
    # Pin the approval times three hours apart.
    now = datetime.now(UTC)
    db.get(Ticket, early.id).updated_at = now - timedelta(hours=3)
    db.get(Ticket, late.id).updated_at = now
    db.commit()

    # One hour ago, written in a +05:00 offset: only the later approval qualifies.
    cutoff = (now - timedelta(hours=1)).astimezone(timezone(timedelta(hours=5)))
    response = client.get("/corrections/export", params={"since": cutoff.isoformat()})
    assert response.status_code == 200
    ids = [json.loads(line)["external_id"] for line in response.text.splitlines()]
    assert ids == ["t-late"]


def test_export_lines_handles_aware_since(client, db, session_factory):
    # The parsed `since` is aware, while rows come back naive from SQLite and
    # aware from Postgres; the filter must never compare the two in Python.
    ticket = _triaged(db, "t-aware")
    client.post(f"/tickets/{ticket.id}/approve")
    since = datetime.now(UTC) - timedelta(minutes=5)

    with session_factory() as fresh:  # rows loaded from the database, not cached
        lines = list(export_lines(fresh, since))
        assert [json.loads(line)["external_id"] for line in lines] == ["t-aware"]
        assert list(export_lines(fresh, datetime.now(UTC) + timedelta(minutes=5))) == []


def test_retriage_requeues_only_outage_fallbacks(client, db):
    outage = _needs_human(db, "t-provider", triage_error="provider_error")
    breaker = _needs_human(db, "t-breaker", triage_error="circuit_open")
    unparsable = _needs_human(db, "t-parse")
    unexpected = _needs_human(db, "t-crash", triage_error=None)
    triaged = _triaged(db, "t-ok")

    resp = client.post("/reviews/retriage")
    assert resp.status_code == 200
    assert resp.json() == {"requeued": 2}

    db.expire_all()
    for ticket in (outage, breaker):
        row = db.get(Ticket, ticket.id)
        assert (row.status, row.queue, row.triage_error) == ("received", None, None)
    assert db.get(Ticket, unparsable.id).status == "needs_human"
    assert db.get(Ticket, unexpected.id).status == "needs_human"
    assert db.get(Ticket, triaged.id).status == "triaged"

    assert client.post("/reviews/retriage").json() == {"requeued": 0}


def test_retriaged_ticket_is_classified_again(client, db, settings, make_llm_client):
    ticket = _needs_human(db, "t-again", triage_error="circuit_open")
    client.post("/reviews/retriage")

    llm = make_llm_client(ok_handler())
    assert process_next_ticket(db, llm, settings)
    db.expire_all()
    row = db.get(Ticket, ticket.id)
    assert row.status == "triaged"
    assert row.triage_error is None


def test_correct_loses_to_a_concurrent_approve(client, db, session_factory, monkeypatch):
    """Two reviewers act on one ticket at once: the second write must not win
    silently. The approve lands after correct has read the ticket."""
    ticket = _triaged(db, "t-race-correct")
    real_load_rules = __import__("app.routers.reviews", fromlist=["load_rules"]).load_rules

    def approve_meanwhile(session):
        other = session_factory()
        try:
            row = other.get(Ticket, ticket.id)
            row.status = "approved"
            other.commit()
        finally:
            other.close()
        return real_load_rules(session)

    monkeypatch.setattr("app.routers.reviews.load_rules", approve_meanwhile)
    response = client.post(
        f"/tickets/{ticket.id}/correct",
        json={"intent": "bug", "priority": "P1", "sentiment": "negative"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"

    db.expire_all()
    assert db.get(Ticket, ticket.id).status == "approved"
    assert db.scalars(select(Correction).where(Correction.ticket_id == ticket.id)).all() == []


def test_approve_loses_to_a_concurrent_correct(client, db, session_factory, monkeypatch):
    ticket = _triaged(db, "t-race-approve")
    real_utcnow = __import__("app.routers.reviews", fromlist=["utcnow"]).utcnow

    def correct_meanwhile():
        other = session_factory()
        try:
            row = other.get(Ticket, ticket.id)
            row.status = "corrected"
            other.commit()
        finally:
            other.close()
        return real_utcnow()

    monkeypatch.setattr("app.routers.reviews.utcnow", correct_meanwhile)
    response = client.post(f"/tickets/{ticket.id}/approve")
    assert response.status_code == 409

    db.expire_all()
    assert db.get(Ticket, ticket.id).status == "corrected"


def test_export_redact_masks_contact_details(client, db):
    ticket = _triaged(db, "t-redact")
    ticket.sender = "jane.doe@corp.example"
    ticket.subject = "Call me on +1 (415) 555-0134"
    ticket.body = "Send the invoice to billing@corp.example, card 4111 1111 1111 1111. Order 12345."
    db.commit()
    client.post(f"/tickets/{ticket.id}/approve")

    plain = json.loads(client.get("/corrections/export").text)
    assert plain["sender"] == "jane.doe@corp.example"

    line = json.loads(client.get("/corrections/export", params={"redact": "true"}).text)
    assert line["sender"] == "customer@example.com"
    assert line["subject"] == "Call me on [number]"
    assert line["body"] == "Send the invoice to redacted@example.com, card [number]. Order 12345."
    assert line["intent"] == "bug" and line["external_id"] == "t-redact"


def test_redact_masks_addresses_with_non_ascii_characters():
    from app.services.export import redact_text

    text = "Write to josé@example.com or user@exämple.de, not ünïcode."
    assert redact_text(text) == (
        "Write to redacted@example.com or redacted@example.com, not ünïcode."
    )
