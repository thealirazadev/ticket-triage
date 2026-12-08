"""Log output must not carry customer PII from ticket text: model-output
snippets and exception text are masked, and SQL parameters never appear in
database error messages."""

import json
import logging
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.exc import IntegrityError

from app.logging import JsonFormatter, redact
from app.models import Ticket
from app.services.classifier import TriageFailure, classify_ticket
from tests.conftest import chat_response


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.setFormatter(JsonFormatter())
        self.lines: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


@pytest.fixture
def capture():
    # Attach to the named loggers directly: the per-test alembic upgrade runs
    # fileConfig, which disables loggers that already exist.
    handler = _Capture()
    loggers = [logging.getLogger(name) for name in ("app.test", "app.classify")]
    saved = [(lg.level, lg.disabled, lg.propagate) for lg in loggers]
    for lg in loggers:
        lg.addHandler(handler)
        lg.setLevel(logging.INFO)
        lg.disabled = False
        lg.propagate = False
    try:
        yield handler
    finally:
        for lg, (level, disabled, propagate) in zip(loggers, saved, strict=True):
            lg.removeHandler(handler)
            lg.setLevel(level)
            lg.disabled = disabled
            lg.propagate = propagate


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("write to dana.k+billing@example.co.uk now", "write to [email] now"),
        ("call +1 (415) 555-0134 today", "call [number] today"),
        ("card 4111 1111 1111 1111 declined", "card [number] declined"),
        ("account 000123456789", "account [number]"),
        ("order 5567 in 2026, line 42", "order 5567 in 2026, line 42"),
        ("ticket c30706b50b2b46bb8757db6dbaa30774", "ticket c30706b50b2b46bb8757db6dbaa30774"),
    ],
)
def test_redact(text, expected):
    assert redact(text) == expected


def test_formatter_masks_snippet_but_not_other_fields(capture):
    log = logging.getLogger("app.test")
    log.warning(
        "triage parse failed",
        extra={"ticket_id": "t-1", "snippet": "Customer dana@example.com, phone 4155550134"},
    )
    line = capture.lines[-1]
    assert line["snippet"] == "Customer [email], phone [number]"
    assert line["ticket_id"] == "t-1"
    assert line["message"] == "triage parse failed"


def test_formatter_masks_exception_text(capture):
    log = logging.getLogger("app.test")
    try:
        raise ValueError("input_value='refund to dana@example.com, card 4111111111111111'")
    except ValueError:
        log.exception("ticket processing error")
    exception = capture.lines[-1]["exception"]
    assert "dana@example.com" not in exception
    assert "4111111111111111" not in exception
    assert "[email]" in exception and "[number]" in exception


def test_parse_failure_snippet_is_masked(db, make_llm_client, capture):
    # The model answers in prose that restates the ticket: the warning keeps the
    # shape of the bad output but not the customer's address or phone number.
    prose = "Sure! dana@example.com (+44 20 7946 0958) was charged twice."
    client = make_llm_client(lambda _r: httpx.Response(200, json=chat_response(prose)))
    with pytest.raises(TriageFailure):
        classify_ticket(
            db,
            client,
            ticket_id=None,
            subject="Charged twice",
            sender="dana@example.com",
            channel="web",
            body="Call me on +44 20 7946 0958.",
        )
    snippets = [line["snippet"] for line in capture.lines if "snippet" in line]
    assert snippets == ["Sure! [email] ([number]) was charged twice."] * 2


def test_database_errors_do_not_embed_ticket_text(db):
    def ticket(body: str) -> Ticket:
        return Ticket(
            id=uuid4().hex,
            external_id="dup-1",
            channel="web",
            sender="dana@example.com",
            subject="Private subject",
            body=body,
            status="received",
        )

    db.add(ticket("first"))
    db.commit()
    db.add(ticket("my card is 4111 1111 1111 1111"))
    with pytest.raises(IntegrityError) as excinfo:
        db.commit()
    db.rollback()
    message = str(excinfo.value)
    assert "unique" in message.lower()
    for secret in ("dana@example.com", "Private subject", "4111"):
        assert secret not in message
    assert "parameters hidden" in message
