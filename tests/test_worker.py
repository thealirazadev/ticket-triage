"""Worker: received -> triaged, needs_human fallbacks, containment, resume."""

import threading
import time

import httpx

from app.models import LlmCall, Ticket, Triage
from app.services import worker
from app.services.llm_client import LlmClient
from app.services.worker import process_next_ticket
from tests.conftest import chat_response, triage_json


def _received_ticket(db, external_id="w-1", **overrides):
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


def test_received_becomes_triaged_with_queue(db, settings, make_llm_client):
    ticket = _received_ticket(db)
    client = make_llm_client(
        lambda _r: httpx.Response(
            200, json=chat_response(triage_json(intent="account_access", priority="P2"))
        )
    )
    processed = process_next_ticket(db, client, settings)
    assert processed is True

    db.refresh(ticket)
    assert ticket.status == "triaged"
    assert ticket.queue == "security"  # account_access -> security seeded rule
    assert ticket.triage_error is None
    triage = db.query(Triage).filter_by(ticket_id=ticket.id).one()
    assert triage.intent == "account_access"
    assert triage.attempts == 1
    assert triage.prompt_version == "2"


def test_p1_routes_to_urgent(db, settings, make_llm_client):
    ticket = _received_ticket(db)
    client = make_llm_client(
        lambda _r: httpx.Response(200, json=chat_response(triage_json(intent="bug", priority="P1")))
    )
    process_next_ticket(db, client, settings)
    db.refresh(ticket)
    assert ticket.queue == "urgent"


def test_no_match_routes_to_default_queue(db, settings, make_llm_client):
    ticket = _received_ticket(db)
    client = make_llm_client(
        lambda _r: httpx.Response(
            200, json=chat_response(triage_json(intent="other", priority="P4"))
        )
    )
    process_next_ticket(db, client, settings)
    db.refresh(ticket)
    assert ticket.queue == "general"


def test_parse_failure_sets_needs_human(db, settings, make_llm_client):
    ticket = _received_ticket(db)
    client = make_llm_client(lambda _r: httpx.Response(200, json=chat_response("garbage")))
    process_next_ticket(db, client, settings)

    db.refresh(ticket)
    assert ticket.status == "needs_human"
    assert ticket.queue == "general"
    assert ticket.triage_error == "parse_failed"
    assert db.query(Triage).filter_by(ticket_id=ticket.id).first() is None


def test_provider_error_sets_needs_human(db, settings, make_llm_client, no_backoff):
    ticket = _received_ticket(db)
    client = make_llm_client(lambda _r: httpx.Response(500))
    process_next_ticket(db, client, settings)

    db.refresh(ticket)
    assert ticket.status == "needs_human"
    assert ticket.triage_error == "provider_error"


def test_circuit_open_sets_needs_human_without_call(db, settings):
    ticket = _received_ticket(db)
    calls = {"n": 0}

    def handler(_request):
        calls["n"] += 1
        return httpx.Response(500)

    client = LlmClient(settings, transport=httpx.MockTransport(handler))
    # Force the breaker open so no provider call is made.
    client.breaker.record_failure()
    client.breaker._open_until = float("inf")
    try:
        process_next_ticket(db, client, settings)
    finally:
        client.close()

    db.refresh(ticket)
    assert ticket.status == "needs_human"
    assert ticket.triage_error == "circuit_open"
    assert calls["n"] == 0


def test_unexpected_error_hands_ticket_to_human_and_unblocks_queue(
    db, settings, make_llm_client, monkeypatch
):
    poisoned = _received_ticket(db, external_id="old-1")
    behind = _received_ticket(db, external_id="new-2")
    client = make_llm_client(lambda _r: httpx.Response(200, json=chat_response(triage_json())))

    real_classify = worker.classify_ticket
    failed = []

    def explode_once(*args, **kwargs):
        if not failed:
            failed.append(True)
            raise RuntimeError("unexpected")
        return real_classify(*args, **kwargs)

    monkeypatch.setattr(worker, "classify_ticket", explode_once)
    assert process_next_ticket(db, client, settings) is True
    db.refresh(poisoned)
    assert poisoned.status == "needs_human"
    assert poisoned.queue == "general"
    assert poisoned.triage_error is None

    # The next poll moves on to the ticket behind it instead of retrying the first.
    process_next_ticket(db, client, settings)
    db.refresh(behind)
    assert behind.status == "triaged"


def test_no_received_ticket_returns_false(db, settings, make_llm_client):
    client = make_llm_client(lambda _r: httpx.Response(200, json=chat_response(triage_json())))
    assert process_next_ticket(db, client, settings) is False


def test_oldest_first_and_resume(db, settings, make_llm_client):
    first = _received_ticket(db, external_id="old-1")
    second = _received_ticket(db, external_id="new-2")
    client = make_llm_client(lambda _r: httpx.Response(200, json=chat_response(triage_json())))

    process_next_ticket(db, client, settings)
    db.refresh(first)
    db.refresh(second)
    assert first.status == "triaged"
    assert second.status == "received"  # still queued

    # A subsequent poll picks up the remaining received ticket (restart-resume).
    process_next_ticket(db, client, settings)
    db.refresh(second)
    assert second.status == "triaged"


# --- claims: safe with more than one worker -----------------------------------


def test_claimed_ticket_is_skipped_by_another_worker(db, session_factory, settings):
    held = _received_ticket(db, external_id="held-1")
    free = _received_ticket(db, external_id="free-2")

    first = worker.claim_next_ticket(db, settings)
    assert first is not None and first[0] == held.id

    with session_factory() as other:
        second = worker.claim_next_ticket(other, settings)
        assert second is not None and second[0] == free.id
        # Both received tickets are now held; a third worker finds nothing.
        assert worker.claim_next_ticket(other, settings) is None


def test_stale_claim_is_retaken(db, session_factory, settings, monkeypatch):
    ticket = _received_ticket(db)
    assert worker.claim_next_ticket(db, settings) is not None

    with session_factory() as other:
        assert worker.claim_next_ticket(other, settings) is None
        # The first worker died; once its claim outlives the TTL it is retaken.
        monkeypatch.setattr(settings, "worker_claim_ttl_seconds", -1.0)
        retaken = worker.claim_next_ticket(other, settings)
    assert retaken is not None and retaken[0] == ticket.id


def test_lost_claim_writes_no_triage_but_keeps_spend(
    db, session_factory, settings, make_llm_client
):
    ticket = _received_ticket(db)

    def handler(_request):
        # While this worker waits on the provider its claim expires and another
        # worker finishes the ticket first.
        with session_factory() as other:
            row = other.get(Ticket, ticket.id)
            row.status = "needs_human"
            row.queue = "general"
            row.claimed_at = None
            other.commit()
        return httpx.Response(200, json=chat_response(triage_json()))

    client = make_llm_client(handler)
    assert process_next_ticket(db, client, settings) is True

    db.refresh(ticket)
    assert ticket.status == "needs_human"  # the other worker's result stands
    assert db.query(Triage).filter_by(ticket_id=ticket.id).first() is None
    assert db.query(LlmCall).filter_by(ticket_id=ticket.id).count() == 1


def test_lost_claim_on_failure_path_does_not_overwrite(
    db, session_factory, settings, make_llm_client, no_backoff
):
    ticket = _received_ticket(db)

    def handler(_request):
        with session_factory() as other:
            row = other.get(Ticket, ticket.id)
            row.status = "triaged"
            row.queue = "security"
            row.claimed_at = None
            other.commit()
        return httpx.Response(400)

    client = make_llm_client(handler)
    assert process_next_ticket(db, client, settings) is True
    db.refresh(ticket)
    assert ticket.status == "triaged"
    assert ticket.triage_error is None


def test_claim_is_released_on_finish(db, settings, make_llm_client):
    ticket = _received_ticket(db)
    client = make_llm_client(lambda _r: httpx.Response(200, json=chat_response(triage_json())))
    process_next_ticket(db, client, settings)
    db.refresh(ticket)
    assert ticket.status == "triaged"
    assert ticket.claimed_at is None


def test_two_concurrent_workers_triage_each_ticket_once(session_factory, settings, db):
    ids = [_received_ticket(db, external_id=f"c-{i}").id for i in range(8)]
    classify_requests = []
    lock = threading.Lock()

    def handler(request):
        if b"Classify the following support ticket" in request.content:
            with lock:
                classify_requests.append(request)
        time.sleep(0.01)  # widen the window in which both workers poll
        return httpx.Response(200, json=chat_response(triage_json()))

    def run() -> None:
        client = LlmClient(settings, transport=httpx.MockTransport(handler))
        try:
            with session_factory() as session:
                while process_next_ticket(session, client, settings):
                    pass
        finally:
            client.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(classify_requests) == len(ids)  # no ticket paid for twice
    assert db.query(Triage).count() == len(ids)
    assert db.query(LlmCall).filter_by(purpose="classify").count() == len(ids)
    assert db.query(Ticket).filter_by(status="triaged").count() == len(ids)


def test_stop_does_not_fail_an_in_flight_ticket(db, session_factory, settings, monkeypatch):
    ticket = _received_ticket(db)
    first_call, release = threading.Event(), threading.Event()
    answers = iter(["not json", triage_json()])

    def handler(request):
        if not first_call.is_set():
            first_call.set()
            release.wait(10)
        return httpx.Response(200, json=chat_response(next(answers, triage_json())))

    monkeypatch.setattr(
        worker, "LlmClient", lambda s: LlmClient(s, transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(worker, "_STOP_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(settings, "worker_poll_seconds", 0.05)
    background = worker.Worker(settings, session_factory)
    background.start()
    assert first_call.wait(10)

    background.stop()  # returns while the first call is still in flight
    release.set()
    background._thread.join(10)

    db.expire_all()
    assert db.get(Ticket, ticket.id).status == "triaged"  # the repair call still went out
    background._client.close()
