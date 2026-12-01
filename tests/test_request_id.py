"""X-Request-ID: a plain client id is reused; anything else is replaced, never logged."""

import json
import logging

import pytest

from app.logging import JsonFormatter
from app.main import resolve_request_id


@pytest.mark.parametrize(
    "supplied",
    [
        "3f2b9c1e-8d4a-4f6b-9e2a-1c7d5b8a0f43",
        "01JD8X3K7Q2M9V5N4R6T8W0Y1Z",
        "req.42_abc:retry-1",
        "a" * 128,
    ],
)
def test_plain_ids_are_kept(supplied):
    assert resolve_request_id(supplied) == supplied


@pytest.mark.parametrize(
    "supplied",
    [
        None,
        "",
        "a" * 129,
        "has space",
        "line\nbreak",
        "café",
        '{"level": "ERROR"}',
        "id\x00nul",
    ],
)
def test_other_values_get_a_fresh_id(supplied):
    resolved = resolve_request_id(supplied)

    assert resolved != supplied
    assert len(resolved) == 32
    assert all(c in "0123456789abcdef" for c in resolved)


def test_valid_header_is_echoed(client):
    response = client.get("/health", headers={"X-Request-ID": "trace-123"})

    assert response.headers["X-Request-ID"] == "trace-123"


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(JsonFormatter())
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def test_oversized_header_is_replaced_and_kept_out_of_logs(client):
    huge = "x" * 5000
    logger = logging.getLogger("app.request")
    collect = _Collect()
    logger.addHandler(collect)
    # Alembic's fileConfig (run by the settings fixture) disables loggers that
    # already exist, this one included; re-enable it for the assertion.
    previous = (logger.level, logger.disabled)
    logger.setLevel(logging.INFO)
    logger.disabled = False
    try:
        response = client.get("/health", headers={"X-Request-ID": huge})
    finally:
        logger.removeHandler(collect)
        logger.setLevel(previous[0])
        logger.disabled = previous[1]

    echoed = response.headers["X-Request-ID"]
    assert echoed != huge and len(echoed) == 32
    assert collect.lines
    for line in collect.lines:
        assert huge not in line
        assert json.loads(line)["request_id"] == echoed


def test_missing_header_gets_a_generated_id(client):
    response = client.get("/health")

    assert len(response.headers["X-Request-ID"]) == 32
