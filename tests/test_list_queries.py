"""List endpoints: SQL work per page is constant, not proportional to rows."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.models import Ticket, Triage


def _seed(db, n: int, *, status: str = "triaged", prefix: str = "q") -> None:
    start = datetime.now(UTC) - timedelta(hours=1)
    for i in range(n):
        ticket_id = uuid4().hex
        db.add(
            Ticket(
                id=ticket_id,
                external_id=f"{prefix}-{status}-{i}",
                channel="web",
                sender="a@b.com",
                subject=f"subject {i}",
                body="body",
                status=status,
                queue="general",
                created_at=start + timedelta(seconds=i),
                updated_at=start + timedelta(seconds=i),
            )
        )
        if status != "needs_human":
            db.add(
                Triage(
                    id=uuid4().hex,
                    ticket_id=ticket_id,
                    intent="bug" if i % 2 else "billing",
                    priority="P3",
                    sentiment="neutral",
                    summary="A summary.",
                    model="m",
                    prompt_version="1",
                    attempts=1,
                )
            )
    db.commit()


@pytest.fixture
def selects(session_factory):
    engine = session_factory.kw["bind"]
    statements: list[str] = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    yield statements
    event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/tickets", {}),
        ("/tickets", {"intent": "bug"}),
        ("/reviews/pending", {}),
    ],
)
def test_list_query_count_does_not_grow_with_page_size(client, db, selects, path, params):
    _seed(db, 4)
    selects.clear()
    small = client.get(path, params={**params, "limit": 2})
    small_queries = len(selects)

    _seed(db, 40, prefix="more")  # ten times the rows on the next page
    selects.clear()
    large = client.get(path, params={**params, "limit": 40})

    assert small.status_code == large.status_code == 200
    assert len(large.json()["tickets"]) > len(small.json()["tickets"])
    assert len(selects) == small_queries
    # One COUNT, one page, one batched triage lookup.
    assert len(selects) <= 3


def test_total_counts_all_matches_not_just_the_page(client, db):
    _seed(db, 7)
    _seed(db, 3, status="needs_human")

    body = client.get("/tickets", params={"limit": 2}).json()
    assert body["total"] == 10
    assert len(body["tickets"]) == 2

    body = client.get("/tickets", params={"intent": "bug", "limit": 1}).json()
    assert body["total"] == 3  # odd indexes 1, 3, 5 of the 7 triaged
    assert all(t["triage"]["intent"] == "bug" for t in body["tickets"])

    body = client.get("/reviews/pending", params={"limit": 4, "offset": 8}).json()
    assert body["total"] == 10
    assert len(body["tickets"]) == 2


def test_page_items_keep_their_own_triage(client, db):
    _seed(db, 3)
    _seed(db, 2, status="needs_human")
    items = client.get("/reviews/pending").json()["tickets"]
    by_status = {t["external_id"]: t for t in items}
    assert by_status["q-triaged-1"]["triage"]["intent"] == "bug"
    assert by_status["q-triaged-0"]["triage"]["intent"] == "billing"
    assert by_status["q-needs_human-0"]["triage"] is None


@pytest.mark.parametrize(
    ("path", "newest_first"), [("/tickets", True), ("/reviews/pending", False)]
)
def test_pages_are_stable_when_tickets_share_a_created_at(client, db, path, newest_first):
    _seed(db, 6)
    db.query(Ticket).update({Ticket.created_at: datetime(2026, 1, 1, tzinfo=UTC)})
    db.commit()

    paged = [client.get(path, params={"limit": 2, "offset": o}).json() for o in (0, 2, 4)]
    ids = [t["id"] for page in paged for t in page["tickets"]]

    assert ids == sorted(ids, reverse=newest_first)


@pytest.mark.parametrize("path", ["/tickets", "/reviews/pending"])
def test_an_offset_past_64_bits_is_a_422_not_a_500(client, path):
    assert client.get(path, params={"offset": str(2**63 - 1)}).status_code == 200
    assert client.get(path, params={"offset": str(2**63)}).status_code == 422
