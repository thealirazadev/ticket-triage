"""parse_since: every `since` filter is a timezone-aware UTC instant."""

from datetime import UTC, datetime

import pytest

from app.deps import parse_since
from app.errors import ValidationError


def test_none_passes_through():
    assert parse_since(None) is None


@pytest.mark.parametrize(
    "raw",
    [
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00+00:00",
        "2026-01-01T05:30:00+05:30",
        "2025-12-31T19:00:00-05:00",
        "2026-01-01T00:00:00",  # no offset: taken as UTC
    ],
)
def test_values_normalize_to_the_same_aware_utc_instant(raw):
    parsed = parse_since(raw)
    assert parsed == datetime(2026, 1, 1, tzinfo=UTC)
    assert parsed.tzinfo is UTC


@pytest.mark.parametrize("raw", ["", "yesterday", "2026-13-01", "2026-01-01T25:00:00"])
def test_malformed_value_is_rejected(raw):
    with pytest.raises(ValidationError):
        parse_since(raw)
