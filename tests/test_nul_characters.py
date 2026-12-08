"""NUL characters: Postgres text columns cannot store U+0000, so every path that
writes text must drop or refuse it instead of failing with a database error."""

import json

import httpx
import pytest

from app.models import ReplyDraft, Ticket, Triage
from app.services.worker import process_next_ticket
from tests.conftest import chat_response, triage_json


def test_nul_in_ticket_free_text_is_dropped(client, make_ticket):
    response = make_ticket(subject="Locked\x00 out", body="I cannot\x00 log in.")
    assert response.status_code == 201
    body = response.json()
    assert body["subject"] == "Locked out"
    assert body["body"] == "I cannot log in."


def test_nul_in_webhook_text_is_dropped(client):
    response = client.post(
        "/webhooks/email",
        json={"message_id": "nul-1", "from": "a@b.com", "subject": "Hi\x00", "text": "x\x00y"},
    )
    assert response.status_code == 201
    assert response.json()["subject"] == "Hi"
    assert response.json()["body"] == "xy"


@pytest.mark.parametrize("field", ["external_id", "sender"])
def test_nul_in_identifier_is_rejected(make_ticket, field):
    # Dropping the character would silently turn one id into another.
    response = make_ticket(**{field: "abc\x00def"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_nul_in_webhook_message_id_is_rejected(client):
    response = client.post(
        "/webhooks/email", json={"message_id": "m\x00", "from": "a@b.com", "text": "hello"}
    )
    assert response.status_code == 422


def test_nul_in_path_or_query_is_a_client_error(client):
    # SQLite finds nothing; Postgres refuses the value, which must not be a 500.
    assert client.get("/tickets/abc%00def").status_code in (404, 422)
    assert client.get("/tickets", params={"queue": "billing\x00"}).status_code in (200, 422)


def test_nul_in_correction_note_and_reply_edit_is_dropped(client, db):
    ticket = Ticket(
        id="nul1",
        external_id="nul-note",
        channel="web",
        sender="a@b.com",
        subject="s",
        body="b",
        status="needs_human",
    )
    db.add(ticket)
    db.commit()
    db.add(
        ReplyDraft(
            id="draft1",
            ticket_id="nul1",
            body="Draft",
            state="draft",
            model="m",
            prompt_version="2",
        )
    )
    db.commit()

    corrected = client.post(
        "/tickets/nul1/correct",
        json={"intent": "bug", "priority": "P3", "sentiment": "neutral", "note": "a\x00b"},
    )
    assert corrected.status_code == 200
    assert corrected.json()["correction"]["note"] == "ab"

    edited = client.put("/tickets/nul1/reply", json={"body": "Hello\x00 there"})
    assert edited.status_code == 200
    assert edited.json()["body"] == "Hello there"


def test_nul_in_model_output_is_dropped_before_storage(db, settings, make_llm_client):
    # A ticket can steer the model into writing a \u0000 escape. On Postgres the
    # triage insert then failed after the provider was paid, the ticket stayed
    # claimed, and the worker re-ran it every claim TTL.
    db.add(
        Ticket(
            id="nul2",
            external_id="nul-model",
            channel="web",
            sender="a@b.com",
            subject="s",
            body="b",
            status="received",
        )
    )
    db.commit()
    bodies = iter(
        [
            triage_json(summary="Locked out\u0000 after reset."),
            json.dumps({"reply": "Thanks,\u0000 we are on it."}),
        ]
    )
    client = make_llm_client(lambda _r: httpx.Response(200, json=chat_response(next(bodies))))

    assert process_next_ticket(db, client, settings) is True

    ticket = db.get(Ticket, "nul2", populate_existing=True)
    assert ticket.status == "triaged"
    triage = db.query(Triage).filter_by(ticket_id="nul2").one()
    assert triage.summary == "Locked out after reset."
    draft = db.query(ReplyDraft).filter_by(ticket_id="nul2").one()
    assert draft.body == "Thanks, we are on it."
